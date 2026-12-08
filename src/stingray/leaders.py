"""Find wallets worth copying.

The leaderboard ranks by profit, but most top earners can't be copied:
market makers and arbitrage bots profit from quoting both sides or reacting
in milliseconds, scalpers hold for minutes, and some wallets made one lucky
bet. This module pulls the leaderboard, analyses each wallet's recent trades,
and filters for traders whose edge should survive a few seconds of delay.
"""

from __future__ import annotations

import asyncio
import logging
import statistics
import time
from collections import defaultdict, deque
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from polymarket import AsyncPublicClient

from .config import ScanConfig

log = logging.getLogger(__name__)

WINDOW_DAYS = {"day": 1, "week": 7, "month": 30, "all": None}


@dataclass
class TradeRow:
    ts: float
    condition_id: str
    token_id: str
    outcome_index: int | None
    side: str
    size: float
    price: float
    slug: str


@dataclass
class WalletScore:
    wallet: str
    name: str | None
    rank: int
    pnl: float
    volume: float
    lifetime_trades: int | None = None
    lifetime_markets: int | None = None
    trades_per_day: float | None = None
    sample_trades: int = 0
    sample_markets: int = 0
    two_sided_share: float = 0.0
    short_hold_share: float = 0.0
    updown_share: float = 0.0
    delayed_share: float | None = None
    median_trade_usd: float = 0.0
    days_since_last_trade: float | None = None
    pnl_concentration: float | None = None
    edge_per_volume: float = 0.0
    passed: bool = False
    reasons: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def analyse_trades(trades: list[TradeRow], short_hold_s: float) -> dict[str, float]:
    """Behavioural stats from a wallet's trades (any order)."""
    if not trades:
        return dict(sample_markets=0, two_sided_share=0.0, short_hold_share=0.0,
                    updown_share=0.0, median_trade_usd=0.0)
    trades = sorted(trades, key=lambda t: t.ts)
    markets: dict[str, set[int]] = defaultdict(set)
    for t in trades:
        if t.side == "BUY" and t.outcome_index is not None:
            markets[t.condition_id].add(t.outcome_index)
    all_markets = {t.condition_id for t in trades}
    two_sided = sum(1 for idx in markets.values() if len(idx) > 1)

    # FIFO-match sells against earlier buys of the same token to estimate holding time.
    lots: dict[str, deque[list[float]]] = defaultdict(deque)  # token -> [ts, shares]
    sold = short = 0.0
    for t in trades:
        if t.side == "BUY":
            lots[t.token_id].append([t.ts, t.size])
            continue
        remaining = t.size
        q = lots[t.token_id]
        while remaining > 1e-9 and q:
            lot = q[0]
            take = min(lot[1], remaining)
            sold += take
            if t.ts - lot[0] < short_hold_s:
                short += take
            lot[1] -= take
            remaining -= take
            if lot[1] <= 1e-9:
                q.popleft()

    updown = sum(1 for t in trades if "updown" in t.slug or "up-or-down" in t.slug)
    return dict(
        sample_markets=len(all_markets),
        two_sided_share=two_sided / len(all_markets),
        short_hold_share=short / sold if sold else 0.0,
        updown_share=updown / len(trades),
        median_trade_usd=statistics.median(t.size * t.price for t in trades),
    )


def apply_filters(s: WalletScore, cfg: ScanConfig) -> None:
    r = s.reasons
    if s.pnl <= 0:
        r.append("no profit")
    if s.trades_per_day is not None and s.trades_per_day > cfg.max_trades_per_day:
        r.append(f"bot-like: {s.trades_per_day:.0f} trades/day")
    if s.days_since_last_trade is None or s.days_since_last_trade > cfg.max_days_inactive:
        idle = "no trades" if s.days_since_last_trade is None else f"{s.days_since_last_trade:.0f}d"
        r.append(f"inactive ({idle})")
    if s.sample_markets < cfg.min_markets:
        r.append(f"few markets ({s.sample_markets})")
    if s.two_sided_share > cfg.max_two_sided_share:
        r.append(f"buys both sides in {s.two_sided_share:.0%} of markets")
    if s.short_hold_share > cfg.max_short_hold_share:
        r.append(f"{s.short_hold_share:.0%} of exits within {cfg.short_hold_seconds // 60}m")
    if s.updown_share > cfg.max_updown_share:
        r.append(f"{s.updown_share:.0%} short-term up/down markets")
    if s.median_trade_usd < cfg.min_median_trade_usd:
        r.append(f"median trade ${s.median_trade_usd:.0f}")
    if s.delayed_share is not None and s.delayed_share > cfg.max_delayed_share:
        r.append(f"{s.delayed_share:.0%} delayed (live sports) markets")
    if s.pnl_concentration is not None and s.pnl_concentration > cfg.max_pnl_concentration:
        r.append(f"one bet = {s.pnl_concentration:.0%} of profit")
    s.passed = not r


async def _fetch_trades(client: AsyncPublicClient, wallet: str, start: int | None,
                        limit: int) -> list[TradeRow]:
    rows: list[TradeRow] = []
    pages = client.list_trades(user=wallet, taker_only=False, start=start,
                               page_size=min(500, limit))
    async for page in pages:
        for t in page.items:
            rows.append(TradeRow(
                ts=t.timestamp.timestamp(),
                condition_id=str(t.condition_id),
                token_id=str(t.token_id or t.asset_id),
                outcome_index=t.outcome_index,
                side=str(getattr(t.side, "value", t.side)),
                size=float(t.size),
                price=float(t.price),
                slug=t.slug or "",
            ))
        if len(rows) >= limit:
            break
    return rows[:limit]


async def score_wallet(client: AsyncPublicClient, entry: Any, cfg: ScanConfig) -> WalletScore:
    s = WalletScore(wallet=str(entry.wallet).lower(), name=entry.user_name, rank=entry.rank,
                    pnl=float(entry.pnl), volume=float(entry.volume))
    s.edge_per_volume = s.pnl / s.volume if s.volume else 0.0
    days = WINDOW_DAYS.get(cfg.window)
    start = int(time.time() - days * 86400) if days else None

    stats = await client.get_user_stats(user=s.wallet)
    if stats is not None:
        s.lifetime_markets = stats.traded_market_count
        if stats.all_time_pnl is not None:
            s.lifetime_trades = stats.all_time_pnl.trade_count
        if stats.join_date and s.lifetime_trades:
            age_days = max(1.0, (datetime.now(UTC) - stats.join_date).total_seconds() / 86400)
            s.trades_per_day = s.lifetime_trades / age_days

    trades = await _fetch_trades(client, s.wallet, start, cfg.trades_per_wallet)
    s.sample_trades = len(trades)
    if trades:
        s.days_since_last_trade = (time.time() - max(t.ts for t in trades)) / 86400
    for k, v in analyse_trades(trades, cfg.short_hold_seconds).items():
        setattr(s, k, v)

    try:
        top = await client.list_positions(user=s.wallet, status="CLOSED", sort_by="REALIZED_PNL",
                                          sort_direction="DESC", start=start,
                                          page_size=1).first_page()
        if top.items and s.pnl > 0:
            s.pnl_concentration = float(top.items[0].realized_pnl) / s.pnl
    except Exception as exc:
        log.debug("closed positions lookup failed for %s: %r", s.wallet, exc)

    apply_filters(s, cfg)
    if s.passed:
        # Only worth the extra lookups for wallets that pass everything else.
        s.delayed_share = await _delayed_share(client, trades)
        apply_filters(s, cfg)
    return s


async def _delayed_share(client: AsyncPublicClient, trades: list[TradeRow],
                         sample: int = 20) -> float | None:
    """Share of recently traded markets that delay taker orders (live sports)."""
    recent: list[str] = []
    for t in sorted(trades, key=lambda t: -t.ts):
        if t.condition_id not in recent:
            recent.append(t.condition_id)
        if len(recent) >= sample:
            break
    if not recent:
        return None
    found: dict[str, bool] = {}
    for closed in (None, True):
        try:
            page = await client.list_markets(condition_ids=recent, closed=closed,
                                             page_size=sample).first_page()
        except Exception as exc:
            log.debug("market lookup failed: %r", exc)
            continue
        for m in page.items:
            delay = m.trading.seconds_delay or 0
            found[str(m.condition_id)] = float(delay) > 0 or bool(m.sports.game_id)
    if not found:
        return None
    return sum(found.values()) / len(found)


async def scan(cfg: ScanConfig, concurrency: int = 4) -> list[WalletScore]:
    async with AsyncPublicClient() as client:
        board = await client.list_trader_leaderboard(
            window=cfg.window, sort_by="PNL", page_size=min(cfg.top, 100)
        ).first_page()
        entries = list(board.items)[: cfg.top]
        sem = asyncio.Semaphore(concurrency)

        async def one(e: Any) -> WalletScore | None:
            async with sem:
                try:
                    return await score_wallet(client, e, cfg)
                except Exception as exc:
                    log.warning("could not score %s: %r", e.wallet, exc)
                    return None

        results = [r for r in await asyncio.gather(*(one(e) for e in entries)) if r]
    results.sort(key=lambda s: (not s.passed, -s.pnl))
    return results


def format_table(scores: list[WalletScore]) -> str:
    head = (f"{'#':>3} {'wallet':<42} {'name':<18} {'pnl $':>11} {'pnl/vol':>7} {'tr/day':>7} "
            f"{'mkts':>5} {'2side':>6} {'<1h':>5} {'updn':>5} {'dlay':>5} {'med $':>7}  verdict")
    lines = [head, "-" * len(head)]
    for s in scores:
        verdict = "COPYABLE" if s.passed else "; ".join(s.reasons)
        lines.append(
            f"{s.rank:>3} {s.wallet:<42} {(s.name or '')[:18]:<18} {s.pnl:>11,.0f} "
            f"{s.edge_per_volume:>7.1%} "
            f"{(f'{s.trades_per_day:.0f}' if s.trades_per_day is not None else '?'):>7} "
            f"{s.sample_markets:>5} {s.two_sided_share:>6.0%} {s.short_hold_share:>5.0%} "
            f"{s.updown_share:>5.0%} "
            f"{(f'{s.delayed_share:.0%}' if s.delayed_share is not None else '-'):>5} "
            f"{s.median_trade_usd:>7.0f}  {verdict}"
        )
    return "\n".join(lines)
