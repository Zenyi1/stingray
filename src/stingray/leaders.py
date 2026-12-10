"""Classify wallets by how copyable they are.

The leaderboard ranks by profit, but most top earners can't be copied:
market makers and arbitrage bots profit from quoting both sides or reacting
in milliseconds, scalpers hold for minutes, and some wallets made one lucky
bet. This module analyses a wallet's recent trades and income and labels it.
It advises; the user decides whom to follow.
"""

from __future__ import annotations

import asyncio
import json
import logging
import statistics
import time
from collections import defaultdict, deque
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from polymarket import AsyncPublicClient

from .config import ScanConfig
from .store import Store

log = logging.getLogger(__name__)

WINDOW_DAYS = {"day": 1, "week": 7, "month": 30, "all": None}

# Flag code -> (label, severity). "avoid": the edge won't survive copying.
# "caution": copyable, but the track record is thin or lumpy.
# "info": context only; never changes the verdict.
FLAGS: dict[str, tuple[str, str]] = {
    "market_maker": ("Market maker", "avoid"),
    "hf_bot": ("High-frequency bot", "avoid"),
    "crypto_updown": ("Short-term crypto bot", "avoid"),
    "scalper": ("Scalper", "avoid"),
    "inactive": ("Inactive", "avoid"),
    "unprofitable": ("Not profitable", "avoid"),
    # Info only: the market data showed sports order delays are 1 s, small next
    # to our ~2 s copy delay, so trading sports isn't a reason for caution.
    "sports": ("Sports bettor", "info"),
    "one_big_bet": ("One big bet", "caution"),
    "few_markets": ("Few markets", "caution"),
    "small_trades": ("Small trades", "caution"),
}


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
    rank: int | None
    pnl: float
    volume: float
    window: str = "month"
    lifetime_trades: int | None = None
    lifetime_markets: int | None = None
    trades_per_day: float | None = None
    rewards_usd: float | None = None
    rewards_share: float | None = None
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
    flags: list[dict[str, str]] = field(default_factory=list)
    verdict: str = "copyable"  # copyable | caution | avoid
    label: str = "Copyable"
    scanned_at: float = 0.0

    @property
    def passed(self) -> bool:
        return self.verdict == "copyable"

    @property
    def reasons(self) -> list[str]:
        return [f["detail"] for f in self.flags]

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "WalletScore":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in d.items() if k in known})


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


def classify(s: WalletScore, cfg: ScanConfig) -> None:
    """Set flags, verdict and label from the wallet's stats."""
    flags: list[tuple[str, str]] = []

    def add(code: str, detail: str) -> None:
        flags.append((code, detail))

    mm_reasons = []
    if s.two_sided_share > cfg.max_two_sided_share:
        mm_reasons.append(f"buys both sides in {s.two_sided_share:.0%} of markets")
    if (s.rewards_share is not None and s.rewards_usd is not None
            and s.rewards_usd >= cfg.min_rewards_usd and s.rewards_share > cfg.max_rewards_share):
        mm_reasons.append(f"{s.rewards_share:.0%} of income from liquidity rewards/rebates "
                          f"(${s.rewards_usd:,.0f})")
    if mm_reasons:
        add("market_maker", "; ".join(mm_reasons))
    if s.trades_per_day is not None and s.trades_per_day > cfg.max_trades_per_day:
        add("hf_bot", f"{s.trades_per_day:,.0f} trades/day")
    if s.updown_share > cfg.max_updown_share:
        add("crypto_updown", f"{s.updown_share:.0%} of trades in 5-15 min crypto up/down markets")
    if s.short_hold_share > cfg.max_short_hold_share:
        add("scalper", f"{s.short_hold_share:.0%} of exits within "
                       f"{cfg.short_hold_seconds // 60} min of buying")
    if s.days_since_last_trade is None or s.days_since_last_trade > cfg.max_days_inactive:
        add("inactive", "no recent trades" if s.days_since_last_trade is None
            else f"last trade {s.days_since_last_trade:.0f} days ago")
    if s.pnl <= 0:
        add("unprofitable", f"PnL ${s.pnl:,.0f} this {s.window}")
    if s.delayed_share is not None and s.delayed_share > cfg.max_delayed_share:
        add("sports", f"{s.delayed_share:.0%} of recent markets are sports (markets with an "
                      "order delay are skipped by default: paper.skip_delayed_markets)")
    if s.pnl_concentration is not None and s.pnl_concentration > cfg.max_pnl_concentration:
        add("one_big_bet", f"one position = {s.pnl_concentration:.0%} of profit")
    if s.sample_markets < cfg.min_markets:
        add("few_markets", f"only {s.sample_markets} markets traded")
    if s.median_trade_usd < cfg.min_median_trade_usd:
        add("small_trades", f"median trade ${s.median_trade_usd:,.0f}")

    s.flags = [dict(code=c, label=FLAGS[c][0], severity=FLAGS[c][1], detail=d) for c, d in flags]
    # Info flags are listed but never change the verdict or the main label.
    ranked = [f for f in s.flags if f["severity"] != "info"]
    severities = {f["severity"] for f in ranked}
    s.verdict = "avoid" if "avoid" in severities else "caution" if severities else "copyable"
    s.label = ranked[0]["label"] if ranked else "Copyable"


# Kept for callers/tests that use the older name.
apply_filters = classify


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


async def _delayed_share(client: AsyncPublicClient, trades: list[TradeRow],
                         sample: int = 20) -> float | None:
    """Share of recently traded markets that are sports or delay taker orders."""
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


def _f(v: Any) -> float:
    return float(v) if v is not None else 0.0


async def score_wallet(
    client: AsyncPublicClient,
    wallet: str,
    cfg: ScanConfig,
    window: str,
    *,
    name: str | None = None,
    rank: int | None = None,
    pnl: float | None = None,
    volume: float | None = None,
) -> WalletScore:
    """Analyse one wallet. PnL/volume/rank are looked up if not given."""
    wallet = wallet.lower()
    if pnl is None:
        standing = await client.get_trader_leaderboard_standing(user=wallet, window=window)
        if standing is not None:
            pnl, volume = float(standing.pnl), float(standing.volume)
            rank, name = standing.pnl_rank, name or standing.user_name
    s = WalletScore(wallet=wallet, name=name, rank=rank, pnl=pnl or 0.0, volume=volume or 0.0,
                    window=window, scanned_at=time.time())
    s.edge_per_volume = s.pnl / s.volume if s.volume else 0.0
    days = WINDOW_DAYS.get(window)
    start = int(time.time() - days * 86400) if days else None

    stats = await client.get_user_stats(user=wallet)
    if stats is not None:
        s.lifetime_markets = stats.traded_market_count
        ap = stats.all_time_pnl
        if ap is not None:
            s.lifetime_trades = ap.trade_count
            s.rewards_usd = _f(ap.reward_income) + _f(ap.maker_rebate)
            # Compare with the largest all-time profit figure: much of a trader's
            # profit can be settled or unrealized rather than "realized". Window
            # PnL isn't comparable with all-time rewards, so it is left out.
            total = max(_f(ap.economic_pnl), _f(ap.realized_pnl), _f(ap.settled_pnl),
                        _f(ap.position_pnl), s.rewards_usd, 1.0)
            s.rewards_share = s.rewards_usd / total
        if stats.join_date and s.lifetime_trades:
            age_days = max(1.0, (datetime.now(UTC) - stats.join_date).total_seconds() / 86400)
            s.trades_per_day = s.lifetime_trades / age_days

    trades = await _fetch_trades(client, wallet, start, cfg.trades_per_wallet)
    if not trades and start is not None:
        # Quiet in this window: look further back so we can still describe the wallet.
        trades = await _fetch_trades(client, wallet, None, cfg.trades_per_wallet)
    s.sample_trades = len(trades)
    if trades:
        s.days_since_last_trade = (time.time() - max(t.ts for t in trades)) / 86400
    for k, v in analyse_trades(trades, cfg.short_hold_seconds).items():
        setattr(s, k, v)
    s.delayed_share = await _delayed_share(client, trades)

    try:
        top = await client.list_positions(user=wallet, status="CLOSED", sort_by="REALIZED_PNL",
                                          sort_direction="DESC", start=start,
                                          page_size=1).first_page()
        if top.items and s.pnl > 0:
            s.pnl_concentration = float(top.items[0].realized_pnl) / s.pnl
    except Exception as exc:
        log.debug("closed positions lookup failed for %s: %r", wallet, exc)

    classify(s, cfg)
    return s


async def fetch_leaderboard(client: AsyncPublicClient, window: str, top: int) -> list[Any]:
    entries: list[Any] = []
    pages = client.list_trader_leaderboard(window=window, sort_by="PNL",
                                           page_size=min(top, 100))
    async for page in pages:
        entries.extend(page.items)
        if len(entries) >= top:
            break
    return entries[:top]


class Scanner:
    """Scores wallets with bounded concurrency and caches results in the store."""

    def __init__(self, store: Store, client: AsyncPublicClient, cfg: ScanConfig,
                 concurrency: int = 4):
        self.store = store
        self.client = client
        self.cfg = cfg
        self.sem = asyncio.Semaphore(concurrency)
        self.jobs: dict[str, dict[str, Any]] = {}  # window -> progress

    def cached(self, wallet: str, window: str) -> WalletScore | None:
        row = self.store.q1("SELECT data FROM wallet_scores WHERE wallet = ? AND period = ?",
                            (wallet.lower(), window))
        if row is None:
            return None
        # Re-apply today's labelling rules to the stored stats, so a rule change
        # shows up immediately instead of after the next re-analysis.
        score = WalletScore.from_dict(json.loads(row["data"]))
        classify(score, self.cfg)
        return score

    def _save(self, s: WalletScore) -> None:
        self.store.conn.execute(
            "INSERT INTO wallet_scores(wallet, period, data, scanned_at) VALUES(?, ?, ?, ?) "
            "ON CONFLICT(wallet, period) DO UPDATE SET data = excluded.data, "
            "scanned_at = excluded.scanned_at",
            (s.wallet, s.window, json.dumps(s.as_dict()), s.scanned_at),
        )

    async def score(self, wallet: str, window: str, **known: Any) -> WalletScore:
        async with self.sem:
            s = await score_wallet(self.client, wallet, self.cfg, window, **known)
        self._save(s)
        return s

    def is_fresh(self, wallet: str, window: str, max_age_s: float) -> bool:
        s = self.cached(wallet, window)
        return s is not None and time.time() - s.scanned_at < max_age_s

    async def scan_leaderboard(self, window: str, top: int,
                               max_age_s: float = 0.0) -> list[WalletScore]:
        """Score the top wallets on a leaderboard, skipping fresh cached scores."""
        entries = await fetch_leaderboard(self.client, window, top)
        job = self.jobs[window] = dict(total=len(entries), done=0, running=True,
                                       started_at=time.time())
        out: list[WalletScore] = []

        async def one(e: Any) -> None:
            wallet = str(e.wallet).lower()
            try:
                if max_age_s and self.is_fresh(wallet, window, max_age_s):
                    s = self.cached(wallet, window)
                else:
                    s = await self.score(wallet, window, name=e.user_name, rank=e.rank,
                                         pnl=float(e.pnl), volume=float(e.volume))
                if s:
                    out.append(s)
            except Exception as exc:
                log.warning("could not score %s: %r", wallet, exc)
            finally:
                job["done"] += 1

        try:
            await asyncio.gather(*(one(e) for e in entries))
        finally:
            job["running"] = False
        out.sort(key=lambda s: (s.rank or 10**9))
        return out


async def scan(cfg: ScanConfig, store: Store, concurrency: int = 4) -> list[WalletScore]:
    async with AsyncPublicClient() as client:
        scanner = Scanner(store, client, cfg, concurrency)
        results = await scanner.scan_leaderboard(cfg.window, cfg.top)
    order = {"copyable": 0, "caution": 1, "avoid": 2}
    results.sort(key=lambda s: (order[s.verdict], -s.pnl))
    return results


def format_table(scores: list[WalletScore]) -> str:
    head = (f"{'#':>3} {'wallet':<42} {'name':<18} {'pnl $':>11} {'tr/day':>7} "
            f"{'mkts':>5} {'med $':>7}  {'verdict':<9} details")
    lines = [head, "-" * len(head)]
    for s in scores:
        details = "; ".join(f"{f['label']}: {f['detail']}" for f in s.flags) or "-"
        lines.append(
            f"{(s.rank or 0):>3} {s.wallet:<42} {(s.name or '')[:18]:<18} {s.pnl:>11,.0f} "
            f"{(f'{s.trades_per_day:.0f}' if s.trades_per_day is not None else '?'):>7} "
            f"{s.sample_markets:>5} {s.median_trade_usd:>7.0f}  {s.verdict.upper():<9} {details}"
        )
    return "\n".join(lines)
