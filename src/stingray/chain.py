"""Detect leader trades on Polygon.

Every Polymarket fill settles on-chain through one of the exchange contracts,
which emits:

    OrderFilled(bytes32 indexed orderHash, address indexed maker, address indexed taker,
                uint8 side, uint256 tokenId, uint256 makerAmountFilled,
                uint256 takerAmountFilled, uint256 fee, bytes32 builder, bytes32 metadata)

One event is emitted per signed order filled in a match. `maker` is always the
wallet that signed that order, whether the order was resting (maker) or
aggressive (then `taker` is the exchange contract). So filtering on
`maker IN leaders` gives every fill of every leader order, from the leader's
own point of view, with exact sizes and prices.

Two sources feed the same handler, deduplicated by (tx_hash, log_index):
  * a websocket `eth_subscribe("logs")` subscription: lowest latency;
  * an `eth_getLogs` poll over [cursor, head]: catches anything the websocket
    missed (disconnects, restarts).
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import websockets

from .config import ChainConfig
from .models import BUY, SELL, Fill, LeaderTrade
from .store import Store

log = logging.getLogger(__name__)

ORDER_FILLED_TOPIC = "0xd543adfd945773f1a62f74f0ee55a5e3b9b1a28262980ba90b1a89f2ea84d8ee"
# keccak256("OrderFilled(bytes32,address,address,uint8,uint256,uint256,uint256,uint256,bytes32,bytes32)")


def address_topic(address: str) -> str:
    return "0x" + "0" * 24 + address.lower().removeprefix("0x")


def topic_address(topic: str) -> str:
    return "0x" + topic[-40:].lower()


def _hex_int(v: str | int) -> int:
    return v if isinstance(v, int) else int(v, 16)


def decode_order_filled(entry: dict[str, Any], block_ts: int | None = None) -> Fill | None:
    topics = entry.get("topics") or []
    if len(topics) != 4 or topics[0].lower() != ORDER_FILLED_TOPIC:
        return None
    data = entry["data"].removeprefix("0x")
    if len(data) < 64 * 5:
        return None
    words = [int(data[i : i + 64], 16) for i in range(0, 64 * 5, 64)]
    side_raw, token_id, maker_amount, taker_amount, fee = words
    if block_ts is None:
        ts = entry.get("blockTimestamp")
        block_ts = _hex_int(ts) if ts is not None else 0
    return Fill(
        tx_hash=entry["transactionHash"].lower(),
        log_index=_hex_int(entry["logIndex"]),
        block_number=_hex_int(entry["blockNumber"]),
        block_ts=block_ts,
        exchange=entry["address"].lower(),
        order_hash=topics[1].lower(),
        maker=topic_address(topics[2]),
        taker=topic_address(topics[3]),
        side=BUY if side_raw == 0 else SELL,
        token_id=str(token_id),
        maker_amount=maker_amount,
        taker_amount=taker_amount,
        fee=fee,
        removed=bool(entry.get("removed", False)),
    )


class RpcError(Exception):
    pass


class RpcClient:
    def __init__(self, url: str, timeout: float = 15.0):
        self.url = url
        self.http = httpx.AsyncClient(timeout=timeout)
        self._id = 0
        self._block_ts: dict[int, int] = {}

    async def close(self) -> None:
        await self.http.aclose()

    async def call(self, method: str, params: list[Any], retries: int = 3) -> Any:
        last: Exception | None = None
        for attempt in range(retries):
            self._id += 1
            try:
                resp = await self.http.post(
                    self.url,
                    json={"jsonrpc": "2.0", "id": self._id, "method": method, "params": params},
                )
                resp.raise_for_status()
                body = resp.json()
                if "error" in body:
                    raise RpcError(f"{method}: {body['error']}")
                return body["result"]
            except RpcError:
                raise
            except Exception as exc:  # network errors, 5xx, 429
                last = exc
                await asyncio.sleep(0.5 * 2**attempt)
        raise RpcError(f"{method} failed after {retries} attempts: {last!r}")

    async def block_number(self) -> int:
        return _hex_int(await self.call("eth_blockNumber", []))

    async def block_timestamp(self, number: int) -> int:
        if number not in self._block_ts:
            block = await self.call("eth_getBlockByNumber", [hex(number), False])
            self._block_ts[number] = _hex_int(block["timestamp"])
            if len(self._block_ts) > 5000:
                self._block_ts.pop(next(iter(self._block_ts)))
        return self._block_ts[number]

    async def get_logs(
        self, from_block: int, to_block: int, addresses: list[str], topics: list[Any]
    ) -> list[dict[str, Any]]:
        return await self.call(
            "eth_getLogs",
            [
                {
                    "fromBlock": hex(from_block),
                    "toBlock": hex(to_block),
                    "address": addresses,
                    "topics": topics,
                }
            ],
        )


@dataclass
class _Pending:
    trade: LeaderTrade
    handle: asyncio.TimerHandle | None = None


class FillAggregator:
    """Merge a leader's fills for one (tx, token, side) into a single LeaderTrade.

    A leader order can be filled against several counter-orders in one tx, and
    websocket logs arrive one by one, so we wait `window_s` after the first fill
    before emitting.
    """

    def __init__(self, window_s: float, emit: Callable[[LeaderTrade], None]):
        self.window_s = window_s
        self.emit = emit
        self.pending: dict[tuple[str, str, str, str], _Pending] = {}

    def add(self, fill: Fill, seen_at: float) -> None:
        key = (fill.tx_hash, fill.maker, fill.token_id, fill.side)
        p = self.pending.get(key)
        if p is None:
            trade = LeaderTrade(
                tx_hash=fill.tx_hash,
                leader=fill.maker,
                token_id=fill.token_id,
                side=fill.side,
                shares=fill.shares,
                usdc=fill.usdc,
                fee=fill.fee / 1e6,
                block_number=fill.block_number,
                block_ts=fill.block_ts,
                detected_at=seen_at,
                first_log_index=fill.log_index,
                exchange=fill.exchange,
            )
            p = self.pending[key] = _Pending(trade)
            if self.window_s > 0:
                loop = asyncio.get_running_loop()
                p.handle = loop.call_later(self.window_s, self._flush, key)
        else:
            t = p.trade
            t.shares += fill.shares
            t.usdc += fill.usdc
            t.fee += fill.fee / 1e6
            t.first_log_index = min(t.first_log_index, fill.log_index)
        if self.window_s <= 0:
            self._flush(key)

    def _flush(self, key: tuple[str, str, str, str]) -> None:
        p = self.pending.pop(key, None)
        if p is not None:
            self.emit(p.trade)

    def flush_all(self) -> None:
        for key in list(self.pending):
            p = self.pending[key]
            if p.handle:
                p.handle.cancel()
            self._flush(key)


@dataclass
class WatcherStats:
    ws_first: int = 0
    poll_first: int = 0
    ws_connected: bool = False
    last_poll_block: int = 0
    errors: int = 0
    started_at: float = field(default_factory=time.time)


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    extra = os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE")
    if extra and os.path.exists(extra):
        ctx.load_verify_locations(extra)
    return ctx


class ChainWatcher:
    def __init__(
        self,
        cfg: ChainConfig,
        store: Store,
        rpc: RpcClient,
        on_trade: Callable[[LeaderTrade], None],
        catchup_blocks: int = 300,
    ):
        self.cfg = cfg
        self.store = store
        self.rpc = rpc
        self.exchanges = [a.lower() for a in cfg.exchanges]
        self.aggregator = FillAggregator(cfg.aggregate_window_ms / 1000, on_trade)
        self.catchup_blocks = catchup_blocks
        self.leaders: set[str] = set()
        self._leaders_version = 0
        self.stats = WatcherStats()

    # -- leader set -------------------------------------------------------

    def refresh_leaders(self) -> bool:
        current = self.store.watched_leader_addresses()
        if current != self.leaders:
            added, removed = current - self.leaders, self.leaders - current
            self.leaders = current
            self._leaders_version += 1
            log.info(
                "following %d leaders (+%d / -%d)", len(current), len(added), len(removed)
            )
            return True
        return False

    def _topics(self) -> list[Any]:
        return [ORDER_FILLED_TOPIC, None, sorted(address_topic(a) for a in self.leaders)]

    # -- log handling -----------------------------------------------------

    def handle_log(self, entry: dict[str, Any], source: str, block_ts: int | None = None) -> None:
        fill = decode_order_filled(entry, block_ts)
        if fill is None or fill.maker not in self.leaders:
            return
        if fill.removed:
            log.warning("fill removed by reorg: %s#%d", fill.tx_hash, fill.log_index)
            self.store.mark_fill_removed(fill.tx_hash, fill.log_index)
            return
        now = time.time()
        if self.store.insert_fill(fill, now):
            if source == "ws":
                self.stats.ws_first += 1
            else:
                self.stats.poll_first += 1
            self.aggregator.add(fill, now)

    # -- loops ------------------------------------------------------------

    async def run(self) -> None:
        self.refresh_leaders()
        tasks = [asyncio.create_task(self._poll_loop(), name="poll")]
        if self.cfg.rpc_ws:
            tasks.append(asyncio.create_task(self._ws_loop(), name="ws"))
        try:
            await asyncio.gather(*tasks)
        finally:
            for t in tasks:
                t.cancel()
            self.aggregator.flush_all()

    async def _initial_cursor(self) -> int:
        head = await self.rpc.block_number()
        saved = self.store.get_meta("last_block")
        start = head - 1
        if saved is not None:
            start = max(int(saved), head - self.catchup_blocks)
        log.info("chain head %d, resuming after block %d", head, start)
        return start

    async def _poll_loop(self) -> None:
        cursor = await self._initial_cursor()
        while True:
            try:
                head = await self.rpc.block_number()
                if head > cursor:
                    if not self.leaders:
                        cursor = head
                    else:
                        cursor = await self._scan(cursor + 1, head)
                    self.store.set_meta("last_block", str(cursor))
                    self.stats.last_poll_block = cursor
            except Exception as exc:
                self.stats.errors += 1
                log.warning("poll error: %r", exc)
            await asyncio.sleep(self.cfg.poll_interval_s)

    async def _scan(self, start: int, end: int) -> int:
        """Fetch logs for [start, end]. Returns the last block fully scanned."""
        step = self.cfg.max_block_range
        lo = start
        while lo <= end:
            hi = min(lo + step - 1, end)
            try:
                entries = await self.rpc.get_logs(lo, hi, self.exchanges, self._topics())
            except RpcError as exc:
                if step > 1 and ("range" in str(exc).lower() or "limit" in str(exc).lower()):
                    step = max(1, step // 2)
                    continue
                raise
            for entry in entries:
                ts = entry.get("blockTimestamp")
                block_ts = (
                    _hex_int(ts)
                    if ts is not None
                    else await self.rpc.block_timestamp(_hex_int(entry["blockNumber"]))
                )
                self.handle_log(entry, "poll", block_ts)
            lo = hi + 1
        return end

    async def _ws_loop(self) -> None:
        assert self.cfg.rpc_ws
        backoff = 1.0
        while True:
            if not self.leaders:
                await asyncio.sleep(2)
                continue
            try:
                async with websockets.connect(
                    self.cfg.rpc_ws,
                    ssl=_ssl_context(),
                    ping_interval=20,
                    ping_timeout=20,
                    max_size=2**22,
                    open_timeout=15,
                ) as ws:
                    version = self._leaders_version
                    await ws.send(
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": "eth_subscribe",
                                "params": [
                                    "logs",
                                    {"address": self.exchanges, "topics": self._topics()},
                                ],
                            }
                        )
                    )
                    reply = json.loads(await asyncio.wait_for(ws.recv(), 15))
                    if "error" in reply:
                        raise RpcError(f"eth_subscribe: {reply['error']}")
                    log.info("websocket subscribed (%d leaders)", len(self.leaders))
                    self.stats.ws_connected = True
                    backoff = 1.0
                    while version == self._leaders_version:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), 5)
                        except TimeoutError:
                            continue
                        msg = json.loads(raw)
                        result = msg.get("params", {}).get("result")
                        if isinstance(result, dict):
                            self.handle_log(result, "ws")
                    log.info("leader set changed; resubscribing")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.stats.errors += 1
                log.warning("websocket error: %r (retry in %.0fs)", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
            finally:
                self.stats.ws_connected = False
