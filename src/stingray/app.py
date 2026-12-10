"""The long-running paper-trading service."""

from __future__ import annotations

import asyncio
import logging
import time

from polymarket import AsyncPublicClient

from .backtest_data import run_backtest
from .chain import ChainWatcher, RpcClient
from .config import Config
from .leaders import Scanner
from .markets import MarketCache
from .models import LeaderTrade
from .paper import PaperEngine
from .store import Store
from .web import WebApp, is_loopback

log = logging.getLogger(__name__)


async def run(cfg: Config, duration_s: float | None = None) -> None:
    store = Store(cfg.db_path)
    store.ensure_accounts(cfg.paper.starting_cash)
    if cfg.leaders and (n := store.seed_leaders(cfg.leaders)):
        log.info("following %d leaders from config", n)
    if not store.enabled_leader_addresses():
        log.warning("not following anyone yet: pick wallets in the web UI, or use "
                    "`stingray leaders add <address>`")
    rpc = RpcClient(cfg.chain.rpc_http)
    queue: asyncio.Queue[LeaderTrade] = asyncio.Queue()
    inflight: set[asyncio.Task[None]] = set()

    async with AsyncPublicClient() as client:
        markets = MarketCache(store, client)
        engine = PaperEngine(cfg.paper, store, markets, client)
        watcher = ChainWatcher(cfg.chain, store, rpc, queue.put_nowait)
        scanner = Scanner(store, client, cfg.scan)
        started = time.time()

        def status() -> dict[str, object]:
            st = watcher.stats
            return dict(block=st.last_poll_block, ws_connected=st.ws_connected,
                        watching=len(watcher.leaders), errors=st.errors,
                        uptime_s=time.time() - started)

        runner = None
        if cfg.ui.enabled:
            if not is_loopback(cfg.ui.host) and not cfg.ui.password:
                log.error("web UI not started: host %s is reachable from outside, so set "
                          "STINGRAY_UI_PASSWORD (or ui.password)", cfg.ui.host)
            else:
                async def backtest(address: str, progress, evaluate: bool) -> object:  # type: ignore[no-untyped-def]
                    return await run_backtest(address, cfg, client, rpc, store, markets, progress,
                                              evaluate=evaluate)

                web_app = WebApp(cfg, store, scanner, on_leaders_changed=watcher.refresh_leaders,
                                 status=status, backtest=backtest)
                runner = await web_app.start()

        async def consume() -> None:
            while True:
                lt = await queue.get()
                task = asyncio.create_task(engine.handle_safe(lt))
                inflight.add(task)
                task.add_done_callback(inflight.discard)

        async def refresh_leaders() -> None:
            while True:
                await asyncio.sleep(30)
                watcher.refresh_leaders()

        async def upkeep() -> None:
            while True:
                try:
                    await engine.maintenance()
                except Exception:
                    log.exception("maintenance failed")
                await asyncio.sleep(cfg.maintenance_interval_s)

        async def relabel_followed() -> None:
            """Keep followed wallets' labels fresh and warn when one turns bad."""
            while True:
                await asyncio.sleep(60)
                max_age = cfg.ui.rescan_hours * 3600
                for address in sorted(store.enabled_leader_addresses()):
                    if scanner.is_fresh(address, "month", max_age):
                        continue
                    before = scanner.cached(address, "month")
                    try:
                        after = await scanner.score(address, "month")
                    except Exception as exc:
                        log.warning("could not relabel %s: %r", address, exc)
                        continue
                    if after.verdict == "avoid" and (before is None or before.verdict != "avoid"):
                        log.warning("followed wallet %s is now labelled %s: %s", address,
                                    after.label, "; ".join(after.reasons))
                await asyncio.sleep(max_age)

        async def heartbeat() -> None:
            while True:
                await asyncio.sleep(60)
                s = watcher.stats
                log.info(
                    "heartbeat: block %d, ws %s, fills first seen ws=%d poll=%d, errors=%d, "
                    "cash paper=$%.2f shadow=$%.2f",
                    s.last_poll_block, "up" if s.ws_connected else "down", s.ws_first,
                    s.poll_first, s.errors, store.cash("paper"), store.cash("shadow"),
                )

        tasks = [
            asyncio.create_task(watcher.run(), name="watcher"),
            asyncio.create_task(consume(), name="consume"),
            asyncio.create_task(refresh_leaders(), name="leaders"),
            asyncio.create_task(upkeep(), name="upkeep"),
            asyncio.create_task(heartbeat(), name="heartbeat"),
            asyncio.create_task(relabel_followed(), name="relabel"),
        ]
        try:
            if duration_s is None:
                await asyncio.gather(*tasks)
            else:
                done, _ = await asyncio.wait(tasks, timeout=duration_s,
                                             return_when=asyncio.FIRST_EXCEPTION)
                for t in done:
                    t.result()  # surface crashes
                log.info("ran for %.0fs; stopping", time.time() - started)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if inflight:
                await asyncio.wait(inflight, timeout=15)
            if runner is not None:
                await runner.cleanup()
            await rpc.close()
            store.close()
