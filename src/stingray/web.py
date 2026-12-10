"""Web UI: browse the leaderboard with copyability labels, follow anyone, see results.

Served from the bot process. JSON API under /api, one static page at /.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import ipaddress
import logging
import re
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from aiohttp import web

from .config import Config
from .leaders import WINDOW_DAYS, Scanner, fetch_leaderboard
from .report import book_summary, build_report
from .store import EPS, Store

log = logging.getLogger(__name__)

ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")
# The Astryx UI in web/ builds into this folder (npm run build).
STATIC = Path(__file__).parent / "static"
NOT_BUILT = """<!doctype html><title>stingray</title>
<h1>stingray</h1><p>The web UI hasn't been built yet. Run <code>npm ci && npm run build</code>
in the <code>web/</code> folder, then reload. The JSON API is available under <code>/api</code>.</p>"""
BOARD_TTL_S = 300


# Runs a backtest for (wallet, evaluate?), reporting (stage, done, total) as it goes.
BacktestRunner = Callable[[str, Callable[[str, int, int], None], bool], Awaitable[Any]]
BACKTEST_MODES = ("rules", "evaluate")


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _auth_middleware(password: str) -> Callable[..., Awaitable[web.StreamResponse]]:
    @web.middleware
    async def check(request: web.Request, handler: Any) -> web.StreamResponse:
        header = request.headers.get("Authorization", "")
        ok = False
        if header.startswith("Basic "):
            try:
                _, _, given = base64.b64decode(header[6:]).decode().partition(":")
                ok = hmac.compare_digest(given.encode(), password.encode())
            except Exception:
                ok = False
        if not ok:
            return web.Response(status=401, text="password required",
                                headers={"WWW-Authenticate": 'Basic realm="stingray"'})
        return await handler(request)

    return check


class WebApp:
    def __init__(
        self,
        cfg: Config,
        store: Store,
        scanner: Scanner,
        on_leaders_changed: Callable[[], Any] = lambda: None,
        status: Callable[[], dict[str, Any]] = lambda: {},
        backtest: BacktestRunner | None = None,
    ):
        self.cfg = cfg
        self.store = store
        self.scanner = scanner
        self.on_leaders_changed = on_leaders_changed
        self.status = status
        self.backtest_runner = backtest
        self._boards: dict[str, tuple[float, list[Any]]] = {}
        self._jobs: dict[str, asyncio.Task[Any]] = {}
        # Backtests in progress or just finished, per (wallet, mode); results live in the store.
        self._backtests: dict[tuple[str, str], dict[str, Any]] = {}
        self._backtest_slots = asyncio.Semaphore(2)  # don't hammer the free RPC

    # ------------------------------------------------------------ plumbing

    def build(self) -> web.Application:
        middlewares = [_auth_middleware(self.cfg.ui.password)] if self.cfg.ui.password else []
        app = web.Application(middlewares=middlewares)
        if (STATIC / "assets").is_dir():
            app.router.add_static("/assets", STATIC / "assets")
        app.add_routes([
            web.get("/", self.index),
            web.get("/api/leaderboard", self.leaderboard),
            web.post("/api/scan", self.rescan),
            web.get("/api/wallet/{address}", self.wallet),
            web.post("/api/follow", self.follow),
            web.post("/api/unfollow", self.unfollow),
            web.get("/api/following", self.following),
            web.get("/api/report", self.report),
            web.get("/api/status", self.get_status),
            web.get("/api/backtest/{address}", self.get_backtest),
            web.post("/api/backtest/{address}", self.start_backtest),
        ])
        return app

    async def start(self) -> web.AppRunner:
        runner = web.AppRunner(self.build(), access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, self.cfg.ui.host, self.cfg.ui.port)
        await site.start()
        log.info("web UI on http://%s:%d", self.cfg.ui.host, self.cfg.ui.port)
        return runner

    def _window(self, request: web.Request) -> str:
        window = request.query.get("window", "month")
        if window not in WINDOW_DAYS:
            raise web.HTTPBadRequest(text="window must be day, week, month or all")
        return window

    def _leader_state(self) -> dict[str, str]:
        held = {r["leader"] for r in self.store.q(
            "SELECT DISTINCT leader FROM positions WHERE shares > ?", (EPS,))}
        out = {}
        for r in self.store.list_leaders():
            if r["enabled"]:
                out[r["address"]] = "following"
            elif r["address"] in held:
                out[r["address"]] = "exiting"
        return out

    def start_scan(self, window: str, max_age_s: float) -> None:
        task = self._jobs.get(window)
        if task and not task.done():
            return
        top = self.cfg.ui.leaderboard_top
        # Show the job as running straight away; the scanner fills in the totals.
        self.scanner.jobs[window] = dict(total=0, done=0, running=True, started_at=time.time())

        async def job() -> None:
            try:
                await self.scanner.scan_leaderboard(window, top, max_age_s=max_age_s)
            except Exception:
                log.exception("leaderboard scan failed (%s)", window)

        self._jobs[window] = asyncio.create_task(job(), name=f"scan-{window}")

    async def _board(self, window: str) -> list[Any]:
        cached = self._boards.get(window)
        if cached and time.time() - cached[0] < BOARD_TTL_S:
            return cached[1]
        entries = await fetch_leaderboard(self.scanner.client, window, self.cfg.ui.leaderboard_top)
        self._boards[window] = (time.time(), entries)
        return entries

    def _job_state(self, window: str) -> dict[str, Any]:
        job = self.scanner.jobs.get(window)
        if not job:
            return dict(running=False, done=0, total=0)
        return dict(running=job["running"], done=job["done"], total=job["total"])

    # ------------------------------------------------------------ pages / API

    async def index(self, request: web.Request) -> web.Response:
        page = STATIC / "index.html"
        html = page.read_text() if page.is_file() else NOT_BUILT
        return web.Response(text=html, content_type="text/html")

    async def leaderboard(self, request: web.Request) -> web.Response:
        window = self._window(request)
        try:
            entries = await self._board(window)
        except Exception as exc:
            log.warning("leaderboard fetch failed: %r", exc)
            raise web.HTTPBadGateway(text="could not reach the Polymarket leaderboard")
        state = self._leader_state()
        max_age = self.cfg.ui.rescan_hours * 3600
        rows, stale = [], 0
        for e in entries:
            wallet = str(e.wallet).lower()
            score = self.scanner.cached(wallet, window)
            if score is None or time.time() - score.scanned_at > max_age:
                stale += 1
            rows.append(dict(
                rank=e.rank, wallet=wallet, name=e.user_name, pnl=float(e.pnl),
                volume=float(e.volume), following=state.get(wallet),
                score=score.as_dict() if score else None,
            ))
        if stale:
            self.start_scan(window, max_age)
        return web.json_response(dict(window=window, rows=rows, job=self._job_state(window)))

    async def rescan(self, request: web.Request) -> web.Response:
        window = self._window(request)
        self.start_scan(window, max_age_s=0)
        return web.json_response(dict(started=True, job=self._job_state(window)))

    async def wallet(self, request: web.Request) -> web.Response:
        address = request.match_info["address"].lower()
        if not ADDRESS.match(address):
            raise web.HTTPBadRequest(text="not a 0x wallet address")
        window = self._window(request)
        score = self.scanner.cached(address, window)
        if score is None or request.query.get("refresh") == "1":
            try:
                score = await self.scanner.score(address, window)
            except Exception as exc:
                log.warning("wallet analysis failed for %s: %r", address, exc)
                raise web.HTTPBadGateway(text="could not analyse this wallet right now")
        return web.json_response(dict(score=score.as_dict(),
                                      following=self._leader_state().get(address)))

    async def _address(self, request: web.Request) -> tuple[str, dict[str, Any]]:
        body = await request.json()
        address = str(body.get("address", "")).strip()
        if not ADDRESS.match(address):
            raise web.HTTPBadRequest(text="not a 0x wallet address")
        return address.lower(), body

    async def follow(self, request: web.Request) -> web.Response:
        address, body = await self._address(request)
        label = (body.get("label") or "").strip()[:60] or None
        self.store.upsert_leader(address, label=label, enabled=True, notes="ui")
        self.on_leaders_changed()
        return web.json_response(dict(address=address, following="following"))

    async def unfollow(self, request: web.Request) -> web.Response:
        address, _ = await self._address(request)
        self.store.set_leader_enabled(address, False)
        self.on_leaders_changed()
        return web.json_response(dict(address=address,
                                      following=self._leader_state().get(address)))

    async def following(self, request: web.Request) -> web.Response:
        report = build_report(self.store)
        per = {r["address"]: r for r in report["per_leader"]}
        state = self._leader_state()
        rows = []
        for r in self.store.list_leaders():
            a = r["address"]
            score = self.scanner.cached(a, "month") or self.scanner.cached(a, "all")
            open_positions = self.store.q1(
                "SELECT COUNT(*) AS n FROM positions WHERE book = 'paper' AND leader = ? "
                "AND shares > ?", (a, EPS))["n"]
            stats = per.get(a, {})
            rows.append(dict(
                address=a, label=r["label"], status=state.get(a, "stopped"),
                added_at=r["added_at"], score=score.as_dict() if score else None,
                trades=stats.get("trades", 0), copied=stats.get("paper_copied", 0),
                paper_pnl=stats.get("paper_pnl", 0.0), shadow_pnl=stats.get("shadow_pnl", 0.0),
                open_positions=open_positions,
            ))
        return web.json_response(dict(rows=rows))

    async def report(self, request: web.Request) -> web.Response:
        r = build_report(self.store)
        positions = []
        for p in self.store.open_positions("paper"):
            m = self.store.get_market(p["token_id"])
            mark = self.store.mark(p["token_id"])
            positions.append(dict(
                leader=p["leader"], title=m.title if m else None, outcome=m.outcome if m else None,
                slug=m.slug if m else None, shares=p["shares"],
                avg_price=p["cost_basis"] / p["shares"], mark=mark,
                unrealized=(p["shares"] * mark - p["cost_basis"]) if mark is not None else None,
            ))
        r["open_positions"] = positions
        r["books"] = {b: book_summary(self.store, b) for b in ("shadow", "paper")}
        return web.json_response(r)

    # ------------------------------------------------------------ backtests

    def _backtest_state(self, address: str, mode: str) -> dict[str, Any]:
        from .backtest_data import load

        job = self._backtests.get((address, mode), {})
        return dict(
            mode=mode,
            status=job.get("status", "idle"),
            stage=job.get("stage"),
            done=job.get("done", 0),
            total=job.get("total", 0),
            error=job.get("error"),
            result=load(self.store, address, mode),
        )

    def _backtest_args(self, request: web.Request) -> tuple[str, str]:
        address = request.match_info["address"].lower()
        if not ADDRESS.match(address):
            raise web.HTTPBadRequest(text="not a 0x wallet address")
        mode = request.query.get("mode", "rules")
        if mode not in BACKTEST_MODES:
            raise web.HTTPBadRequest(text="mode must be rules or evaluate")
        return address, mode

    async def get_backtest(self, request: web.Request) -> web.Response:
        address, mode = self._backtest_args(request)
        return web.json_response(self._backtest_state(address, mode))

    async def start_backtest(self, request: web.Request) -> web.Response:
        address, mode = self._backtest_args(request)
        if self.backtest_runner is None:
            raise web.HTTPServiceUnavailable(text="backtesting isn't available here")
        if self._backtests.get((address, mode), {}).get("status") == "running":
            return web.json_response(self._backtest_state(address, mode))
        job: dict[str, Any] = dict(status="running", stage="Waiting for a free slot", done=0, total=0)
        self._backtests[(address, mode)] = job
        runner = self.backtest_runner

        def progress(stage: str, done: int, total: int) -> None:
            job.update(stage=stage, done=done, total=total)

        async def work() -> None:
            try:
                async with self._backtest_slots:
                    await runner(address, progress, mode == "evaluate")
                job.update(status="done", stage=None)
            except Exception as exc:
                log.exception("backtest failed for %s", address)
                job.update(status="error", error=str(exc) or type(exc).__name__)

        job["task"] = asyncio.create_task(work(), name=f"backtest-{mode}-{address}")
        return web.json_response(self._backtest_state(address, mode))

    async def get_status(self, request: web.Request) -> web.Response:
        return web.json_response(self.status())
