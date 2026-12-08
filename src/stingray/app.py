"""The long-running paper-trading service."""

from __future__ import annotations

import asyncio
import logging
import time

from polymarket import AsyncPublicClient

from .chain import ChainWatcher, RpcClient
from .config import Config
from .markets import MarketCache
from .models import LeaderTrade
from .paper import PaperEngine
from .store import Store

log = logging.getLogger(__name__)


async def run(cfg: Config, duration_s: float | None = None) -> None:
    store = Store(cfg.db_path)
    store.ensure_accounts(cfg.paper.starting_cash)
    if cfg.leaders and (n := store.seed_leaders(cfg.leaders)):
        log.info("following %d leaders from config", n)
    if not store.enabled_leader_addresses():
        log.warning("no enabled leaders: add some with `stingray leaders scan --save N` "
                    "or `stingray leaders add <address>`; waiting for leaders…")
    rpc = RpcClient(cfg.chain.rpc_http)
    queue: asyncio.Queue[LeaderTrade] = asyncio.Queue()
    inflight: set[asyncio.Task[None]] = set()

    async with AsyncPublicClient() as client:
        markets = MarketCache(store, client)
        engine = PaperEngine(cfg.paper, store, markets, client)
        watcher = ChainWatcher(cfg.chain, store, rpc, queue.put_nowait)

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
        ]
        started = time.time()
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
            await rpc.close()
            store.close()
