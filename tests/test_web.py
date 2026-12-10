import base64
import time
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from stingray import web as web_mod
from stingray.config import Config, ScanConfig
from stingray.leaders import WalletScore, classify
from stingray.store import Store
from stingray.web import WebApp, is_loopback

A = "0x" + "a" * 40
B = "0x" + "b" * 40


def make_score(wallet, **kw):
    base = dict(wallet=wallet, name="trader", rank=1, pnl=10_000, volume=1e5,
                trades_per_day=5, sample_markets=30, median_trade_usd=100,
                days_since_last_trade=1, scanned_at=time.time())
    base.update(kw)
    s = WalletScore(**base)
    classify(s, ScanConfig())
    return s


class FakeScanner:
    def __init__(self):
        self.client = object()
        self.jobs = {}
        self.scores = {}
        self.scanned = []

    def cached(self, wallet, window):
        return self.scores.get((wallet, window))

    def is_fresh(self, wallet, window, max_age):
        return (wallet, window) in self.scores

    async def score(self, wallet, window, **kw):
        s = make_score(wallet, window=window)
        self.scores[(wallet, window)] = s
        return s

    async def scan_leaderboard(self, window, top, max_age_s=0.0):
        self.scanned.append(window)
        return []


@pytest.fixture
async def env(monkeypatch):
    store = Store(":memory:")
    store.ensure_accounts(1000)
    scanner = FakeScanner()
    changed = []
    entries = [SimpleNamespace(rank=1, wallet=A, user_name="alice", pnl=5000, volume=1e5),
               SimpleNamespace(rank=2, wallet=B, user_name="bob", pnl=4000, volume=1e5)]

    async def fake_board(client, window, top):
        return entries

    monkeypatch.setattr(web_mod, "fetch_leaderboard", fake_board)
    cfg = Config()
    app = WebApp(cfg, store, scanner, on_leaders_changed=lambda: changed.append(1),
                 status=lambda: {"block": 1})
    client = TestClient(TestServer(app.build()))
    await client.start_server()
    yield SimpleNamespace(client=client, store=store, scanner=scanner, changed=changed, cfg=cfg,
                          app=app)
    await client.close()
    store.close()


async def test_index_served(env):
    r = await env.client.get("/")
    assert r.status == 200 and "stingray" in await r.text()


async def test_leaderboard_merges_scores_and_starts_scan(env):
    env.scanner.scores[(A, "month")] = make_score(A, two_sided_share=0.9)
    r = await env.client.get("/api/leaderboard?window=month")
    data = await r.json()
    assert [row["wallet"] for row in data["rows"]] == [A, B]
    assert data["rows"][0]["score"]["label"] == "Market maker"
    assert data["rows"][1]["score"] is None
    task = env.app._jobs["month"]
    await task
    assert env.scanner.scanned == ["month"]  # B had no score, so a scan was started


async def test_bad_window_rejected(env):
    r = await env.client.get("/api/leaderboard?window=year")
    assert r.status == 400


async def test_follow_and_unfollow_anyone(env):
    r = await env.client.post("/api/follow", json={"address": A.upper().replace("0X", "0x"),
                                                    "label": "alice"})
    assert r.status == 200
    assert env.store.enabled_leader_addresses() == {A}
    assert env.changed  # watcher told to refresh

    r = await env.client.post("/api/unfollow", json={"address": A})
    assert (await r.json())["following"] is None
    assert env.store.enabled_leader_addresses() == set()


async def test_follow_rejects_bad_address(env):
    r = await env.client.post("/api/follow", json={"address": "0x123"})
    assert r.status == 400


async def test_unfollow_with_open_position_is_exiting(env):
    await env.client.post("/api/follow", json={"address": A})
    env.store.apply_buy("paper", A, "tok", "cond", 10, 5.0, 0.0)
    r = await env.client.post("/api/unfollow", json={"address": A})
    assert (await r.json())["following"] == "exiting"
    rows = (await (await env.client.get("/api/following")).json())["rows"]
    assert rows[0]["status"] == "exiting" and rows[0]["open_positions"] == 1


async def test_analyse_any_wallet(env):
    r = await env.client.get(f"/api/wallet/{A}?window=week")
    data = await r.json()
    assert data["score"]["wallet"] == A and data["score"]["window"] == "week"
    assert data["score"]["verdict"] == "copyable"


async def test_report(env):
    data = await (await env.client.get("/api/report")).json()
    assert data["books"]["paper"]["equity"] == 1000
    assert data["open_positions"] == []


async def test_password_required_when_set(env):
    env.cfg.ui.password = "s3cret"
    client = TestClient(TestServer(env.app.build()))
    await client.start_server()
    try:
        assert (await client.get("/api/report")).status == 401
        bad = base64.b64encode(b"x:wrong").decode()
        assert (await client.get("/api/report", headers={"Authorization": f"Basic {bad}"})).status == 401
        good = base64.b64encode(b"any:s3cret").decode()
        assert (await client.get("/api/report", headers={"Authorization": f"Basic {good}"})).status == 200
    finally:
        await client.close()


def test_is_loopback():
    assert is_loopback("127.0.0.1") and is_loopback("::1") and is_loopback("localhost")
    assert not is_loopback("0.0.0.0") and not is_loopback("fly-local-6pn")


async def test_backtest_runs_in_background_and_stores_result(env):
    import asyncio

    from stingray.backtest import BacktestResult, RunResult
    from stingray.backtest_data import save

    async def runner(address, progress, evaluate):
        progress("Reading trades on Polygon", 1, 2)
        await asyncio.sleep(0.05)
        save(env.store, BacktestResult(wallet=address, days=30, start_ts=0, end_ts=1, leader_buys=3,
                                       leader_sells=0, leader_merges=0, leader_buy_usdc=100.0,
                                       truncated=False, first_event_ts=0,
                                       runs=[RunResult("shadow", None)],
                                       caveats=["c"], generated_at=1.0))

    env.app.backtest_runner = runner
    assert (await (await env.client.get(f"/api/backtest/{A}")).json())["status"] == "idle"
    started = await (await env.client.post(f"/api/backtest/{A}")).json()
    assert started["status"] == "running"
    for _ in range(50):
        state = await (await env.client.get(f"/api/backtest/{A}")).json()
        if state["status"] != "running":
            break
        await asyncio.sleep(0.02)
    assert state["status"] == "done"
    assert state["result"]["leader_buys"] == 3 and state["result"]["runs"][0]["label"] == "shadow"


async def test_backtest_error_is_reported(env):
    async def runner(address, progress, evaluate):
        raise RuntimeError("rpc down")

    import asyncio

    env.app.backtest_runner = runner
    await env.client.post(f"/api/backtest/{B}")
    for _ in range(50):
        state = await (await env.client.get(f"/api/backtest/{B}")).json()
        if state["status"] != "running":
            break
        await asyncio.sleep(0.02)
    assert state["status"] == "error" and "rpc down" in state["error"]


async def test_backtest_rejects_bad_address(env):
    assert (await env.client.post("/api/backtest/0x12")).status == 400



async def test_backtest_modes_are_kept_apart(env):
    import asyncio

    from stingray.backtest import BacktestResult
    from stingray.backtest_data import save

    seen = []

    async def runner(address, progress, evaluate):
        seen.append(evaluate)
        save(env.store, BacktestResult(wallet=address, days=30, start_ts=0, end_ts=1, leader_buys=1,
                                       leader_sells=0, leader_merges=0, leader_buy_usdc=1.0,
                                       truncated=False, first_event_ts=0, runs=[], caveats=[],
                                       generated_at=1.0, mode="evaluate" if evaluate else "rules"))

    env.app.backtest_runner = runner
    await env.client.post(f"/api/backtest/{A}?mode=evaluate")
    for _ in range(50):
        state = await (await env.client.get(f"/api/backtest/{A}?mode=evaluate")).json()
        if state["status"] == "done":
            break
        await asyncio.sleep(0.02)
    assert seen == [True] and state["result"]["mode"] == "evaluate"
    rules = await (await env.client.get(f"/api/backtest/{A}?mode=rules")).json()
    assert rules["status"] == "idle" and rules["result"] is None
    assert (await env.client.get(f"/api/backtest/{A}?mode=other")).status == 400
