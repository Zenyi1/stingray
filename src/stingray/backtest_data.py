"""Gather the real data a wallet backtest needs, then run it.

Sources, in order of trust:
- Polygon receipts: each leader transaction's ``OrderFilled`` events give the
  leader's exact shares, USDC and block. These override the Data API's
  rounded numbers whenever they can be matched.
- Polygon logs for the blocks right after each leader trade: every taker
  order filled in that token. These are the only prices a copy can fill at.
- Polymarket Data API: the list of the leader's trades and merges (which
  transactions to look at), and resolution outcomes.
- Gamma: market rules (fees, tick, minimum size, delays, close time).

Everything fetched from the chain is cached in SQLite (``bt_tx``), so trying
other delays or re-running later doesn't refetch it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from polymarket import AsyncPublicClient

from .backtest import CAVEATS, BacktestResult, LeaderEvent, TapeTrade, simulate
from .chain import ORDER_FILLED_TOPIC, RpcClient, address_topic, decode_order_filled
from .config import Config
from .markets import MarketCache
from .models import BUY
from .store import Store

log = logging.getLogger(__name__)

Progress = Callable[[str, int, int], None]


@dataclass
class _Group:
    """Data API rows for one (transaction, token, side), or one merge."""

    kind: str
    tx: str
    wallet: str
    condition_id: str
    token_id: str | None = None
    side: str | None = None
    shares: float = 0.0
    usdc: float = 0.0
    ts: int = 0


@dataclass
class Inputs:
    events: list[LeaderEvent] = field(default_factory=list)
    markets: dict[str, Any] = field(default_factory=dict)
    finals: dict[str, float] = field(default_factory=dict)
    marks: dict[str, float] = field(default_factory=dict)
    start_ts: int = 0
    end_ts: int = 0
    truncated: bool = False
    notes: list[str] = field(default_factory=list)


def _enum(v: Any) -> str:
    return str(getattr(v, "value", v))


async def _leader_activity(client: AsyncPublicClient, wallet: str, start: int,
                           max_trades: int) -> tuple[list[_Group], bool]:
    """The leader's trades (grouped per tx, token, side) and merges, newest first."""
    groups: dict[tuple[str, ...], _Group] = {}
    trades = 0
    truncated = False
    pages = client.list_activity(user=wallet, activity_types=["TRADE", "MERGE"], start=start,
                                 page_size=500)
    async for page in pages:
        for a in page.items:
            if getattr(a, "is_combo", False):
                continue  # multi-leg combos aren't copied by the bot either
            kind = _enum(a.type)
            ts = int(a.timestamp.timestamp())
            if kind == "TRADE":
                token = str(a.token_id or a.asset_id)
                key = (a.transaction_hash, token, _enum(a.side))
                g = groups.get(key)
                if g is None:
                    if trades >= max_trades:
                        truncated = True
                        continue
                    trades += 1
                    g = groups[key] = _Group("TRADE", a.transaction_hash.lower(), str(a.wallet).lower(),
                                             str(a.condition_id), token, _enum(a.side), ts=ts)
                g.shares += float(a.shares)
                g.usdc += float(a.amount)
            elif kind == "MERGE":
                key = (a.transaction_hash, str(a.condition_id), "MERGE")
                if key not in groups:
                    groups[key] = _Group("MERGE", a.transaction_hash.lower(), str(a.wallet).lower(),
                                         str(a.condition_id), shares=float(a.amount),
                                         usdc=float(a.amount), ts=ts)
        if truncated:
            break
    return list(groups.values()), truncated


async def _tx_data(rpc: RpcClient, store: Store, tx: str, tokens: set[str], n_blocks: int,
                   exchanges: list[str], sem: asyncio.Semaphore) -> dict[str, Any] | None:
    """Receipt fills plus the real taker trades in ``tokens`` over the next blocks."""
    row = store.q1("SELECT to_block, data FROM bt_tx WHERE tx_hash = ?", (tx,))
    if row is not None:
        data = json.loads(row["data"])
        if row["to_block"] >= data["block"] + n_blocks and tokens <= set(data["tape"]):
            return data
    async with sem:
        receipt = await rpc.call("eth_getTransactionReceipt", [tx])
    if not receipt:
        return None
    block = int(receipt["blockNumber"], 16)
    fills = [f for f in (decode_order_filled(e) for e in receipt["logs"]) if f]
    block_ts = fills[0].block_ts if fills and fills[0].block_ts else await rpc.block_timestamp(block)
    # Only taker rows (taker = the exchange contract): one row per aggressive
    # order, with that taker's side and average price.
    taker_topics = [address_topic(a) for a in exchanges]
    async with sem:
        logs = await rpc.get_logs(block + 1, block + n_blocks, exchanges,
                                  [ORDER_FILLED_TOPIC, None, None, taker_topics])
    tape: dict[str, list[list[Any]]] = {t: [] for t in tokens}
    for entry in logs:
        f = decode_order_filled(entry)
        if f is None or f.token_id not in tape or f.shares <= 0:
            continue
        tape[f.token_id].append([f.block_ts, f.block_number, f.log_index, f.side, f.shares,
                                 f.usdc / f.shares])
    data = {
        "block": block,
        "ts": block_ts,
        "fills": [[f.maker, f.token_id, f.side, f.shares, f.usdc, f.log_index] for f in fills],
        "tape": tape,
    }
    store.conn.execute(
        "INSERT INTO bt_tx(tx_hash, to_block, data) VALUES(?, ?, ?) ON CONFLICT(tx_hash) "
        "DO UPDATE SET to_block = excluded.to_block, data = excluded.data",
        (tx, block + n_blocks, json.dumps(data)),
    )
    return data


def _needed_for_evaluate(groups: list[_Group]) -> set[str]:
    """Transactions evaluate mode needs chain data for.

    It copies only the leader's first buy in each market outcome, then
    mirrors their sells and merges in those markets. Later top-up buys only
    update the leader's tracked inventory, for which Data API sizes suffice.
    """
    needed: set[str] = set()
    first_buy: dict[str, _Group] = {}
    for g in sorted(groups, key=lambda g: g.ts):
        if g.kind == "TRADE" and g.side == BUY and g.token_id and g.token_id not in first_buy:
            first_buy[g.token_id] = g
            needed.add(g.tx)
    entered_conditions = {g.condition_id for g in first_buy.values()}
    for g in groups:
        if (g.kind == "TRADE" and g.side != BUY and g.token_id in first_buy) or (
                g.kind == "MERGE" and g.condition_id in entered_conditions):
            needed.add(g.tx)
    return needed


async def gather(wallet: str, cfg: Config, client: AsyncPublicClient, rpc: RpcClient,
                 store: Store, markets: MarketCache, progress: Progress | None = None,
                 concurrency: int = 6, evaluate: bool = False) -> Inputs:
    bt = cfg.backtest
    wallet = wallet.lower()
    now = int(time.time())
    out = Inputs(start_ts=now - bt.days * 86400, end_ts=now)
    report = progress or (lambda stage, done, total: None)
    max_trades = bt.evaluate_max_trades if evaluate else bt.max_trades

    report("Reading the wallet's trades", 0, 1)
    groups, out.truncated = await _leader_activity(client, wallet, out.start_ts, max_trades)
    if out.truncated:
        out.notes.append(f"Only the newest {max_trades} trades were replayed.")
    if not groups:
        return out
    needed = _needed_for_evaluate(groups) if evaluate else {g.tx for g in groups}

    # Token ids for merges: a merge names a market, and we may hold either side.
    merge_conditions = sorted({g.condition_id for g in groups if g.kind == "MERGE"})
    condition_tokens: dict[str, set[str]] = defaultdict(set)
    for i in range(0, len(merge_conditions), 10):  # the API takes at most 10 per call
        for ref in await client.get_token_references(condition_ids=merge_conditions[i:i + 10]):
            condition_tokens[str(ref.condition_id)].add(str(ref.asset_id))

    # Which tokens to collect trades for, per transaction.
    tx_tokens: dict[str, set[str]] = defaultdict(set)
    for g in groups:
        if g.tx not in needed:
            continue
        if g.kind == "TRADE" and g.token_id:
            tx_tokens[g.tx].add(g.token_id)
        else:
            tx_tokens[g.tx] |= condition_tokens.get(g.condition_id, set())

    n_blocks = math.ceil((max(bt.latencies_s, default=0) + bt.fill_window_s) / bt.block_time_s) + 1
    exchanges = [a.lower() for a in cfg.chain.exchanges]
    sem = asyncio.Semaphore(concurrency)
    done = 0
    report("Reading trades on Polygon", 0, len(tx_tokens))

    async def one(tx: str) -> tuple[str, dict[str, Any] | None]:
        nonlocal done
        try:
            return tx, await _tx_data(rpc, store, tx, tx_tokens[tx], n_blocks, exchanges, sem)
        except Exception as exc:
            log.warning("backtest: could not read %s: %r", tx, exc)
            return tx, None
        finally:
            done += 1
            report("Reading trades on Polygon", done, len(tx_tokens))

    tx_data = dict(await asyncio.gather(*(one(tx) for tx in tx_tokens)))
    missing = sum(1 for d in tx_data.values() if d is None)
    if missing:
        out.notes.append(f"{missing} transactions couldn't be read from Polygon and were left out.")

    approximated = 0
    for g in groups:
        if g.tx not in needed:
            # Evaluate mode: a top-up buy we won't copy. Data API sizes are
            # enough to track the leader's inventory for proportional exits.
            if g.kind == "TRADE" and g.token_id:
                out.events.append(LeaderEvent("TRADE", g.ts, 0, 0, g.tx, g.condition_id,
                                              token_id=g.token_id, side=g.side,
                                              shares=g.shares, usdc=g.usdc))
            continue
        data = tx_data.get(g.tx)
        if data is None:
            continue
        tapes = {
            token: [TapeTrade(int(r[0]), int(r[1]), int(r[2]), str(r[3]), float(r[4]), float(r[5]))
                    for r in rows]
            for token, rows in data["tape"].items()
            if token in tx_tokens[g.tx]
        }
        if g.kind == "MERGE":
            out.events.append(LeaderEvent("MERGE", int(data["ts"]), int(data["block"]), 0, g.tx,
                                          g.condition_id, shares=g.shares, usdc=g.usdc,
                                          tapes=tapes))
            continue
        # Exact fills from the receipt: this wallet's own orders for this token
        # and side. The Data API can list trades of other wallets the same
        # account owns; if none match on-chain, fall back to its numbers.
        own = [f for f in data["fills"] if f[0] == g.wallet and f[1] == g.token_id and f[2] == g.side]
        if own:
            shares, usdc = sum(f[3] for f in own), sum(f[4] for f in own)
            log_index = min(f[5] for f in own)
        else:
            shares, usdc, log_index = g.shares, g.usdc, 0
            approximated += 1
        if shares <= 0:
            continue
        out.events.append(LeaderEvent("TRADE", int(data["ts"]), int(data["block"]), log_index, g.tx,
                                      g.condition_id, token_id=g.token_id, side=g.side,
                                      shares=shares, usdc=usdc, tapes=tapes))
    if approximated:
        out.notes.append(f"{approximated} trades used Data API sizes (no matching on-chain fill).")

    # Market rules and outcomes for every token involved.
    tokens = sorted({e.token_id for e in out.events if e.token_id}
                    | {t for e in out.events for t in e.tapes})
    report("Reading market rules and outcomes", 0, len(tokens))
    msem = asyncio.Semaphore(concurrency)

    async def market(token: str) -> None:
        async with msem:
            # Refresh hourly so recently closed markets get their close time.
            info = await markets.get(token, max_age_s=3600)
        if info is not None:
            out.markets[token] = info

    await asyncio.gather(*(market(t) for t in tokens))
    out.finals = await markets.resolutions(tokens)
    out.marks = await markets.midpoints([t for t in tokens if t not in out.finals])
    report("Simulating copies", 0, 1)
    return out


def summarize(wallet: str, cfg: Config, inputs: Inputs, evaluate: bool = False) -> BacktestResult:
    bt = cfg.backtest
    runs = simulate(inputs.events, inputs.markets, inputs.finals, inputs.marks, cfg.paper,
                    list(bt.latencies_s), bt.fill_window_s, inputs.end_ts,
                    evaluate=evaluate, stake_usd=bt.evaluate_stake_usd)
    trades = [e for e in inputs.events if e.kind == "TRADE"]
    buys = [e for e in trades if e.side == BUY]
    return BacktestResult(
        wallet=wallet.lower(), days=bt.days, start_ts=inputs.start_ts, end_ts=inputs.end_ts,
        leader_buys=len(buys), leader_sells=len(trades) - len(buys),
        leader_merges=sum(1 for e in inputs.events if e.kind == "MERGE"),
        leader_buy_usdc=sum(e.usdc for e in buys), truncated=inputs.truncated,
        first_event_ts=min((e.ts for e in inputs.events), default=None), runs=runs,
        caveats=list(CAVEATS) + (EVALUATE_CAVEATS if evaluate else []),
        generated_at=time.time(), notes=inputs.notes, mode="evaluate" if evaluate else "rules",
    )


EVALUATE_CAVEATS = [
    "Evaluate mode ignores your risk limits on purpose: it bets a fixed stake on every market "
    "the leader entered, to judge the wallet on as many separate bets as possible.",
    "The 95% range is a rough guide: bet outcomes aren't independent when one event drives "
    "several markets, and a few big wins can dominate the average; check the median and the "
    "average without the best 5% of bets before believing an edge.",
]


def save(store: Store, result: BacktestResult) -> None:
    store.conn.execute(
        "INSERT INTO backtest_results(wallet, mode, created_at, data) VALUES(?, ?, ?, ?) "
        "ON CONFLICT(wallet, mode) DO UPDATE SET created_at = excluded.created_at, "
        "data = excluded.data",
        (result.wallet, result.mode, result.generated_at, json.dumps(result.as_dict())),
    )


def load(store: Store, wallet: str, mode: str = "rules") -> dict[str, Any] | None:
    row = store.q1("SELECT data FROM backtest_results WHERE wallet = ? AND mode = ?",
                   (wallet.lower(), mode))
    return json.loads(row["data"]) if row else None


async def run_backtest(wallet: str, cfg: Config, client: AsyncPublicClient, rpc: RpcClient,
                       store: Store, markets: MarketCache, progress: Progress | None = None,
                       evaluate: bool = False) -> BacktestResult:
    inputs = await gather(wallet, cfg, client, rpc, store, markets, progress, evaluate=evaluate)
    result = summarize(wallet, cfg, inputs, evaluate=evaluate)
    save(store, result)
    return result
