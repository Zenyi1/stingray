import time
from types import SimpleNamespace

import pytest

from stingray.config import PaperConfig
from stingray.models import BUY, SELL, LeaderTrade, MarketInfo
from stingray.paper import PaperEngine
from stingray.store import Store

L = "0xleader"
YES, NO = "1001", "1002"


def market(token=YES, **kw):
    base = dict(
        token_id=token, condition_id="cond", opposite_token_id=NO if token == YES else YES,
        outcome="Yes" if token == YES else "No", title="Will it happen?", slug="will-it",
        version="v2", neg_risk=False, tick_size=0.01, min_order_size=5.0, fees_enabled=True,
        fee_rate=0.05, fee_exponent=1.0, seconds_delay=0.0, taker_delay_ms=0.0,
        accepting_orders=True, closed=False, end_date=None, updated_at=time.time(),
    )
    base.update(kw)
    return MarketInfo(**base)


class FakeMarkets:
    def __init__(self, infos):
        self.infos = {m.token_id: m for m in infos}
        self.resolved: dict[str, float] = {}
        self.mids: dict[str, float] = {}

    async def get(self, token_id, max_age_s=None):
        return self.infos.get(token_id)

    async def resolutions(self, token_ids):
        return {t: p for t, p in self.resolved.items() if t in token_ids}

    async def midpoints(self, token_ids):
        return {t: p for t, p in self.mids.items() if t in token_ids}


class FakeClient:
    def __init__(self):
        self.books = {}

    async def get_order_book(self, token_id):
        asks, bids = self.books[token_id]
        return SimpleNamespace(asks=asks, bids=bids)


def trade(side=BUY, shares=100.0, price=0.40, token=YES, age=1.0, tx="0xabc", idx=1):
    now = time.time()
    return LeaderTrade(tx_hash=tx, leader=L, token_id=token, side=side, shares=shares,
                       usdc=shares * price, fee=0.0, block_number=1, block_ts=int(now - age),
                       detected_at=now, first_log_index=idx, exchange="0xex")


@pytest.fixture
def env():
    store = Store(":memory:")
    cfg = PaperConfig(exec_latency_ms=0, fixed_usd=20.0)
    store.ensure_accounts(cfg.starting_cash)
    store.upsert_leader(L)
    markets = FakeMarkets([market(YES), market(NO)])
    client = FakeClient()
    client.books[YES] = ([(0.41, 100), (0.45, 1000)], [(0.39, 100), (0.30, 1000)])
    client.books[NO] = ([(0.61, 100)], [(0.59, 100)])
    engine = PaperEngine(cfg, store, markets, client)
    yield SimpleNamespace(store=store, cfg=cfg, markets=markets, client=client, engine=engine)
    store.close()


def orders(store, book):
    return store.q("SELECT * FROM orders WHERE book = ? ORDER BY id", (book,))


async def test_buy_is_copied_into_both_books(env):
    await env.engine.handle(trade())
    shadow, paper = orders(env.store, "shadow")[0], orders(env.store, "paper")[0]
    assert shadow["status"] == "filled" and shadow["avg_price"] == pytest.approx(0.40)
    assert paper["status"] == "filled"
    assert paper["avg_price"] == pytest.approx(0.41)  # crossed the live ask
    assert paper["gross_usd"] == pytest.approx(20.0, abs=0.01)
    assert paper["fee_usd"] == pytest.approx(paper["filled_shares"] * 0.05 * 0.41 * 0.59)
    assert env.store.cash("paper") < 1000 - 20


async def test_duplicate_trade_is_ignored(env):
    await env.engine.handle(trade())
    await env.engine.handle(trade())
    assert len(orders(env.store, "paper")) == 1


@pytest.mark.parametrize(
    "kwargs, market_kw, reason",
    [
        (dict(age=600), {}, "stale"),
        (dict(shares=10, price=0.40), {}, "leader_trade_too_small"),
        (dict(price=0.99), {}, "price_out_of_range"),
        ({}, dict(seconds_delay=3.0), "delayed_market"),
        ({}, dict(accepting_orders=False), "market_closed"),
    ],
)
async def test_buy_filters(env, kwargs, market_kw, reason):
    env.markets.infos[YES] = market(YES, **market_kw)
    await env.engine.handle(trade(**kwargs))
    for book in ("shadow", "paper"):
        o = orders(env.store, book)[0]
        assert o["status"] == "skipped" and o["skip_reason"] == reason


async def test_no_liquidity_within_slippage(env):
    env.client.books[YES] = ([(0.50, 1000)], [])
    await env.engine.handle(trade(price=0.40))
    paper = orders(env.store, "paper")[0]
    assert paper["skip_reason"] == "no_liquidity_in_limit"
    assert paper["best_price"] == 0.50
    assert orders(env.store, "shadow")[0]["status"] == "filled"


async def test_wont_buy_opposite_side(env):
    await env.engine.handle(trade(token=YES, tx="0x1"))
    await env.engine.handle(trade(token=NO, price=0.60, tx="0x2"))
    o = orders(env.store, "paper")[-1]
    assert o["skip_reason"] == "holding_opposite_side"


async def test_per_market_cap(env):
    env.cfg.max_usd_per_market = 30.0
    await env.engine.handle(trade(tx="0x1"))
    await env.engine.handle(trade(tx="0x2"))
    second = orders(env.store, "shadow")[-1]
    assert second["status"] == "filled"
    assert second["gross_usd"] + second["fee_usd"] <= 30.0 - 20.0 + 1e-6 + second["fee_usd"]
    await env.engine.handle(trade(tx="0x3"))
    assert orders(env.store, "shadow")[-1]["skip_reason"] == "market_cap"


async def test_daily_cap(env):
    env.cfg.max_buys_per_leader_per_day = 1
    env.cfg.max_usd_per_market = 1000
    await env.engine.handle(trade(tx="0x1"))
    await env.engine.handle(trade(tx="0x2"))
    assert orders(env.store, "paper")[-1]["skip_reason"] == "daily_cap"


async def test_sell_mirrors_leader_fraction(env):
    await env.engine.handle(trade(side=BUY, shares=100, tx="0x1"))
    held = env.store.position("shadow", L, YES)["shares"]  # 50 shares at 0.40
    await env.engine.handle(trade(side=SELL, shares=40, price=0.50, tx="0x2"))
    pos = env.store.position("shadow", L, YES)
    assert pos["shares"] == pytest.approx(held * 0.6)
    sell = orders(env.store, "shadow")[-1]
    assert sell["side"] == SELL and sell["realized_pnl"] > 0


async def test_full_exit_when_remainder_is_dust(env):
    env.client.books[YES] = ([(0.41, 100)], [(0.48, 1000)])
    await env.engine.handle(trade(side=BUY, shares=100, tx="0x1"))
    await env.engine.handle(trade(side=SELL, shares=95, price=0.50, tx="0x2"))
    assert env.store.position("shadow", L, YES)["shares"] == 0
    assert env.store.position("paper", L, YES)["shares"] == 0


async def test_sell_without_position_records_nothing(env):
    await env.engine.handle(trade(side=SELL, shares=50))
    assert orders(env.store, "paper") == []


async def test_maintenance_settles_and_marks(env):
    await env.engine.handle(trade(tx="0x1"))
    env.markets.resolved[YES] = 1.0
    await env.engine.maintenance()
    assert env.store.open_positions() == []
    assert env.store.cash("shadow") > 1000  # bought at 0.40, paid out 1.00
    settled = env.store.q("SELECT * FROM settlements")
    assert len(settled) == 2


async def test_maintenance_updates_marks(env):
    await env.engine.handle(trade(tx="0x1"))
    env.markets.mids[YES] = 0.55
    await env.engine.maintenance()
    assert env.store.mark(YES) == 0.55


async def test_sell_uses_wider_exit_slippage(env):
    await env.engine.handle(trade(side=BUY, shares=100, tx="0x1"))
    env.client.books[YES] = ([], [(0.46, 1000), (0.44, 1000)])
    await env.engine.handle(trade(side=SELL, shares=100, price=0.50, tx="0x2"))
    sell = orders(env.store, "paper")[-1]
    assert sell["status"] == "filled" and sell["avg_price"] == pytest.approx(0.46)
    assert sell["limit_price"] == pytest.approx(0.45)


async def test_unfollowed_leader_exits_still_mirrored(env):
    await env.engine.handle(trade(side=BUY, shares=100, tx="0x1"))
    env.store.set_leader_enabled(L, False)
    assert L in env.store.watched_leader_addresses()  # still watched: we hold a position
    await env.engine.handle(trade(side=BUY, shares=100, tx="0x2"))
    assert len(orders(env.store, "paper")) == 1  # no new buys copied
    env.client.books[YES] = ([], [(0.50, 1000)])
    await env.engine.handle(trade(side=SELL, shares=200, price=0.50, tx="0x3"))
    assert env.store.position("paper", L, YES)["shares"] == 0
    assert L not in env.store.watched_leader_addresses()
