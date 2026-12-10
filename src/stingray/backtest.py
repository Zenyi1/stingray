"""Wallet backtest: what would copying this wallet actually have earned?

This replays a leader's past trades through the same sizing and risk rules as
the live paper engine, and prices every copy as honestly as the data allows.

Honesty rules (the reason this module exists):

1. Leader trades are exact. They come from the on-chain ``OrderFilled`` events
   in each trade's transaction receipt, not from rounded API numbers.
2. Copies are priced from real trades wherever possible. Historical order
   books don't exist, so a copy placed ``latency`` seconds after the leader's
   block fills against *real taker trades in the same token* that happened at
   or after that moment (within ``fill_window_s``): a taker BUY at price p
   shows what an ask cost then; a taker SELL shows what a bid paid.
   When nobody crossed the spread our way in the window, the resting orders
   we'd have hit were still there, so the copy still fills, at a deliberately
   unflattering estimate (see ``estimate_price``), and is counted as
   "estimated". Skipping those copies instead would be look-ahead bias: it
   quietly dodges trades where the market moved against the leader (only
   sellers afterwards), making copying look better than it is.
3. The slippage cap applies: a buy only fills at or below the leader's price
   + ``max_slippage``; an exit at or above the leader's price minus
   ``max_sell_slippage``. That's what our fill-and-kill orders would do.
4. Every copy is a taker order and pays the market's taker fee
   (shares x rate x (p(1-p))^exponent), per fill.
5. What can't be known is reported, not hidden: unfilled copies, positions
   still open at the end (marked at today's mid-price and reported separately
   as unrealized), and how many copies could be priced at all.

Known approximations (also listed in every report):
- The first real trade after the copy moment stands in for the order book at
  that moment, and our whole order is assumed to fill at its price (true for
  small sizes like $20, not for $10k). Fill size never depends on how much
  others traded afterwards, which would leak the future into the result.
- Fee schedules and order-size minimums are today's; they may have been
  different in the past.
- Capital isn't capped at the paper starting cash: the report shows the peak
  capital the copies needed instead, and ROI is measured against that peak.

The simulator is pure (no network): ``backtest_data.py`` gathers the inputs.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from .config import PaperConfig
from .models import BUY, SELL, MarketInfo, taker_fee
from .sim import round_to_tick

EPS = 1e-9
SHARE_STEP = 0.01  # CLOB sizes have 2 decimals
MIN_ORDER_USD = 1.0  # same floor as the paper engine


# --------------------------------------------------------------------- inputs


@dataclass(frozen=True)
class TapeTrade:
    """A real taker trade in one token, taken from its on-chain OrderFilled row.

    ``side`` is the taker's side, ``price`` the taker's average price.
    """

    ts: int
    block: int
    log_index: int
    side: str
    shares: float
    price: float


@dataclass
class LeaderEvent:
    """One thing the leader did that a copier reacts to.

    TRADE: the leader's fills for one token and side in one transaction.
    MERGE: the leader turned YES+NO back into cash, i.e. exited the market.
    ``tapes`` holds the real taker trades that followed, per token.
    """

    kind: str  # "TRADE" | "MERGE"
    ts: int
    block: int
    log_index: int
    tx_hash: str
    condition_id: str
    token_id: str | None = None
    side: str | None = None
    shares: float = 0.0
    usdc: float = 0.0
    tapes: dict[str, list[TapeTrade]] = field(default_factory=dict)

    @property
    def price(self) -> float:
        return self.usdc / self.shares if self.shares > EPS else 0.0


# -------------------------------------------------------------------- outputs


@dataclass
class CopyRecord:
    """What our copy did for one leader event, in one run."""

    ts: int
    kind: str
    side: str
    token_id: str
    title: str | None
    outcome: str | None
    leader_price: float | None
    leader_usdc: float
    status: str  # filled | partial | skipped | settled
    reason: str | None = None
    shares: float = 0.0
    avg_price: float | None = None
    fee: float = 0.0
    realized_pnl: float | None = None
    fill_lag_s: float | None = None  # leader's block -> first real trade we filled against
    price_source: str | None = None  # leader (shadow) | observed (real trades) | estimated


@dataclass
class RunResult:
    label: str  # "shadow" or e.g. "2s"
    latency_s: float | None
    buys_copied: int = 0
    buys_partial: int = 0
    buys_skipped: int = 0
    exits_mirrored: int = 0
    exits_unfilled: int = 0
    fills_observed: int = 0  # copies priced from real trades after the delay
    fills_estimated: int = 0  # copies priced by estimate_price (nobody traded our way)
    skip_reasons: dict[str, int] = field(default_factory=dict)
    invested: float = 0.0  # USDC spent on buys, fees included
    fees: float = 0.0
    realized_pnl: float = 0.0
    unrealized_pnl: float = 0.0
    total_pnl: float = 0.0
    peak_capital: float = 0.0
    roi: float | None = None  # total_pnl / peak_capital
    return_on_invested: float | None = None  # total_pnl / invested: profit per dollar put in
    open_positions: int = 0
    unpriced_open: int = 0  # still open and no mid-price to mark them at
    buy_slippage_c: float | None = None  # mean (our avg price - leader price), cents
    # Per-bet view: a bet is our whole position in one market outcome. Closed
    # bets (sold out or resolved) give the win rate and the return statistics.
    bets: int = 0
    bets_closed: int = 0
    bet_wins: int = 0
    mean_bet_return: float | None = None  # average pnl/stake over closed bets
    bet_return_ci95: list[float] | None = None  # 95% range for that average
    # Robustness: long-shot payoffs (a 5c bet returning 20x) can carry the
    # average on their own. These show what's left without them.
    median_bet_return: float | None = None
    trimmed_bet_return: float | None = None  # average without the best 5% of bets
    trimmed_bet_return_ci95: list[float] | None = None
    top_bets_pnl: float | None = None  # profit from the best 5% of bets alone
    bet_list: list[dict[str, Any]] = field(default_factory=list)
    copies: list[CopyRecord] = field(default_factory=list)


@dataclass
class BacktestResult:
    wallet: str
    days: int
    start_ts: int
    end_ts: int
    leader_buys: int
    leader_sells: int
    leader_merges: int
    leader_buy_usdc: float
    truncated: bool
    # Earliest leader event replayed. Equals start_ts unless the trade cap cut
    # the window short (a bot's newest 400 trades can span only hours).
    first_event_ts: int | None
    runs: list[RunResult]
    caveats: list[str]
    generated_at: float
    notes: list[str] = field(default_factory=list)
    # "rules": copied with your paper rules. "evaluate": one fixed stake on each
    # market the leader entered, no caps, to judge the wallet itself.
    mode: str = "rules"

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


CAVEATS = [
    "Copies are priced at the first real trade after the copy delay and assumed to fill in "
    "full there (fine for small sizes; large sizes would move the price).",
    "When nobody traded our way after the delay, the copy fills at an estimate: a tick worse "
    "than the leader's price, or a tick past the best opposite trade if that's worse. "
    "The report counts these.",
    "Today's fee schedules and order-size minimums are applied to past trades.",
    "Capital isn't capped: ROI is measured against the peak capital the copies needed.",
    "Positions still open are marked at today's mid-price and shown as unrealized.",
    "Past results on wallets picked for their past profit overstate the future: "
    "check the latest weeks separately before trusting a wallet.",
]


# ------------------------------------------------------------------ simulator


def _floor_shares(x: float) -> float:
    return math.floor(x / SHARE_STEP + 1e-7) * SHARE_STEP


def _iso_ts(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def _day(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d")


@dataclass
class _Position:
    token_id: str
    condition_id: str
    shares: float = 0.0
    cost: float = 0.0  # USDC paid incl. fees, for the shares still held


def fill_from_tape(
    tape: list[TapeTrade],
    side: str,
    after_ts: float,
    window_s: float,
    limit: float,
    *,
    budget_usd: float | None = None,
    shares: float | None = None,
    min_block: int = 0,
) -> list[tuple[float, float, int]]:
    """Price a fill-and-kill order from the first real taker trade after the delay.

    Looks at taker trades on ``side`` from ``after_ts`` to ``after_ts +
    window_s`` (strictly after ``min_block``, so never in the leader's own
    block). The first one sets the price: if it respects ``limit`` the whole
    order fills there; if it doesn't, the market moved past what our order
    accepts and nothing fills. Returns ``[(price, shares, ts)]`` or ``[]``.

    The order always fills in full. Sizing it by how much *other* people
    traded afterwards would leak the future in: after a buy into a losing
    bet, few others buy, so the copy would "lose less". Assuming our small
    order fits at the first traded price is the stated no-impact assumption.
    """
    for t in tape:
        if t.side != side or t.block <= min_block or t.ts < after_ts:
            continue
        if t.ts > after_ts + window_s:
            return []
        if (side == BUY and t.price > limit + EPS) or (side != BUY and t.price < limit - EPS):
            return []
        qty = budget_usd / t.price if budget_usd is not None else (shares or 0.0)
        qty = _floor_shares(qty)
        return [(t.price, qty, t.ts)] if qty > EPS else []
    return []


def estimate_price(
    tape: list[TapeTrade], side: str, after_ts: float, window_s: float, leader_price: float | None,
    tick: float, min_block: int = 0,
) -> float | None:
    """Price for a copy when nobody traded our way in the fill window.

    Nobody crossing the spread our way means the resting orders we'd have hit
    were still there; their exact price is unknown, so use the least
    flattering value the evidence allows:
    - buy: one tick above the leader's price, or one tick above the best bid
      that traded (taker sells) in the window, whichever is higher;
    - sell: one tick below the leader's price, or one tick below the best ask
      that traded (taker buys), whichever is lower.
    Why a tick past the leader: if the leader took liquidity, they cleared the
    cheaper asks, so the next ask is at least their top fill; if their resting
    order was hit, the asks sat at least a tick above it.
    Returns None when there's no leader price and no opposite trade to go on.
    """
    opposite = [t.price for t in tape if t.side != side and t.block > min_block
                and after_ts <= t.ts <= after_ts + window_s]
    if side == BUY:
        candidates = [leader_price + tick] if leader_price is not None else []
        candidates += [max(opposite) + tick] if opposite else []
        return round(max(candidates), 6) if candidates else None
    candidates = [leader_price - tick] if leader_price is not None else []
    candidates += [min(opposite) - tick] if opposite else []
    return round(min(candidates), 6) if candidates else None


def _mean_ci(xs: list[float]) -> tuple[float, list[float] | None]:
    """Mean and a normal-approximation 95% range (mean +/- 1.96 standard errors)."""
    mean = sum(xs) / len(xs)
    if len(xs) < 2:
        return mean, None
    var = sum((x - mean) ** 2 for x in xs) / (len(xs) - 1)
    half = 1.96 * math.sqrt(var / len(xs))
    return mean, [mean - half, mean + half]


class _Book:
    """One simulated copier: shadow (ideal) or realistic at a given latency."""

    def __init__(self, label: str, latency_s: float | None, cfg: PaperConfig, window_s: float,
                 markets: dict[str, MarketInfo], evaluate: bool = False, stake_usd: float = 20.0):
        self.r = RunResult(label=label, latency_s=latency_s)
        self.evaluate = evaluate
        self.stake = stake_usd
        self.entered: set[str] = set()  # evaluate mode: outcomes already bet on
        self.bets: dict[str, dict[str, Any]] = {}
        self.latency = latency_s
        self.cfg = cfg
        self.window = window_s
        self.markets = markets
        self.positions: dict[str, _Position] = {}
        self.buys_per_day: Counter[str] = Counter()
        self.deployed = 0.0  # cost basis currently tied up in open positions
        self.skips: Counter[str] = Counter()
        self.slippage: list[float] = []

    # -- helpers ----------------------------------------------------------

    @property
    def is_shadow(self) -> bool:
        return self.latency is None

    def _record(self, ev: LeaderEvent, token: str, side: str, status: str, **kw: Any) -> CopyRecord:
        m = self.markets.get(token)
        rec = CopyRecord(ts=ev.ts, kind=ev.kind, side=side, token_id=token,
                         title=m.title if m else None, outcome=m.outcome if m else None,
                         leader_price=ev.price if ev.kind == "TRADE" else None,
                         leader_usdc=ev.usdc, status=status, **kw)
        self.r.copies.append(rec)
        return rec

    def _count_source(self, source: str) -> None:
        if source == "observed":
            self.r.fills_observed += 1
        elif source == "estimated":
            self.r.fills_estimated += 1

    def _skip(self, ev: LeaderEvent, reason: str) -> None:
        self.skips[reason] += 1
        self.r.buys_skipped += 1
        self._record(ev, ev.token_id or "", BUY, "skipped", reason=reason)

    def _exposure(self, condition_id: str) -> float:
        return sum(p.cost for p in self.positions.values()
                   if p.condition_id == condition_id and p.shares > EPS)

    def _deploy(self, delta: float) -> None:
        self.deployed = max(self.deployed + delta, 0.0)
        self.r.peak_capital = max(self.r.peak_capital, self.deployed)

    def _close(self, pos: _Position, shares: float, proceeds: float) -> float:
        """Remove shares at average cost; returns realized PnL."""
        shares = min(shares, pos.shares)
        cost_out = pos.cost * (shares / pos.shares) if pos.shares > EPS else 0.0
        pos.shares -= shares
        pos.cost -= cost_out
        if pos.shares <= EPS:
            pos.shares = pos.cost = 0.0
        self._deploy(-cost_out)
        pnl = proceeds - cost_out
        self.r.realized_pnl += pnl
        bet = self.bets.get(pos.token_id)
        if bet is not None:
            bet["pnl"] += pnl
            bet["closed"] = pos.shares <= EPS
        return pnl

    # -- settlement -------------------------------------------------------

    def settle_closed(self, now_ts: float, finals: dict[str, float]) -> None:
        """Pay out positions whose market closed (and resolved) before ``now_ts``."""
        for token, pos in self.positions.items():
            if pos.shares <= EPS or token not in finals:
                continue
            m = self.markets.get(token)
            closed = _iso_ts(m.closed_time) if m else None
            if closed is not None and closed <= now_ts:
                self._settle(token, pos, finals[token], closed)

    def _settle(self, token: str, pos: _Position, final: float, ts: float) -> None:
        shares = pos.shares
        pnl = self._close(pos, shares, shares * final)
        m = self.markets.get(token)
        self.r.copies.append(CopyRecord(
            ts=int(ts), kind="SETTLE", side=SELL, token_id=token,
            title=m.title if m else None, outcome=m.outcome if m else None,
            leader_price=None, leader_usdc=0.0, status="settled",
            shares=shares, avg_price=final, realized_pnl=pnl))

    def finish(self, end_ts: float, finals: dict[str, float], marks: dict[str, float]) -> RunResult:
        for token, pos in self.positions.items():
            if pos.shares <= EPS:
                continue
            if token in finals:
                m = self.markets.get(token)
                closed = _iso_ts(m.closed_time) if m else None
                self._settle(token, pos, finals[token], closed or end_ts)
            else:
                self.r.open_positions += 1
                mark = marks.get(token)
                if mark is None:
                    self.r.unpriced_open += 1
                    mark = pos.cost / pos.shares  # no market price: count it at cost, flagged
                self.r.unrealized_pnl += pos.shares * mark - pos.cost
                if token in self.bets:
                    self.bets[token]["pnl"] += pos.shares * mark - pos.cost
        r = self.r
        self._bet_stats()
        r.total_pnl = r.realized_pnl + r.unrealized_pnl
        r.roi = r.total_pnl / r.peak_capital if r.peak_capital > EPS else None
        r.return_on_invested = r.total_pnl / r.invested if r.invested > EPS else None
        r.skip_reasons = dict(self.skips.most_common())
        r.buy_slippage_c = (sum(self.slippage) / len(self.slippage)) if self.slippage else None
        return r

    def _bet_stats(self) -> None:
        """Win rate and average return per closed bet, with a 95% range.

        The range (mean +/- 1.96 standard errors) is what tells skill from
        luck: if it spans zero, the backtest can't distinguish this wallet
        from a coin flip, whatever the total profit says.
        """
        r = self.r
        r.bet_list = [dict(token_id=t, **b) for t, b in self.bets.items()]
        closed = [b for b in self.bets.values() if b["closed"] and b["cost"] > EPS]
        r.bets, r.bets_closed = len(self.bets), len(closed)
        r.bet_wins = sum(1 for b in closed if b["pnl"] > 0)
        returns = [b["pnl"] / b["cost"] for b in closed]
        if returns:
            r.mean_bet_return, r.bet_return_ci95 = _mean_ci(returns)
            ordered = sorted(returns)
            mid = len(ordered) // 2
            r.median_bet_return = (ordered[mid] if len(ordered) % 2
                                   else (ordered[mid - 1] + ordered[mid]) / 2)
            if len(returns) >= 20:
                # Drop the best 5% of bets (at least one) and see what's left.
                cut = max(1, len(returns) // 20)
                r.trimmed_bet_return, r.trimmed_bet_return_ci95 = _mean_ci(ordered[:-cut])
                best = sorted(closed, key=lambda b: b["pnl"] / b["cost"])[-cut:]
                r.top_bets_pnl = sum(b["pnl"] for b in best)

    # -- leader actions ---------------------------------------------------

    def decide(self, ev: LeaderEvent) -> str | None:
        """Should this leader buy be copied? Returns a skip reason, or None to copy.

        Called on the shadow copier only, and every copier then attempts exactly
        the trades it chose. That keeps the comparison fair: a realistic copy
        that can't fill is a missed trade, not a freed daily slot that quietly
        swaps in a different trade.
        """
        cfg, m = self.cfg, self.markets.get(ev.token_id or "")
        price = ev.price
        if m is None:
            return "unknown_market"
        if self.evaluate:
            # One bet per market outcome: the leader's first buy is the entry;
            # their later top-ups are the same bet, not new ones.
            # The first buy defines the entry even if it's then filtered out, so
            # a later top-up never stands in for it.
            token = ev.token_id or ""
            if token in self.entered:
                return "repeat_buy_same_market"
            self.entered.add(token)
            if not (cfg.min_price <= price <= cfg.max_price):
                return "price_out_of_range"
            limit = round_to_tick(min(price + cfg.max_slippage, 1 - m.tick_size), m.tick_size, up=False)
            if self.stake / limit < m.min_order_size:
                return "below_min_size"
            return None
        if ev.usdc < cfg.min_leader_trade_usd:
            return "leader_trade_too_small"
        if not (cfg.min_price <= price <= cfg.max_price):
            return "price_out_of_range"
        if cfg.skip_delayed_markets and m.seconds_delay > 0:
            return "delayed_market"
        if self.buys_per_day[_day(ev.ts)] >= cfg.max_buys_per_leader_per_day:
            return "daily_cap"
        limit = round_to_tick(min(price + cfg.max_slippage, 1 - m.tick_size), m.tick_size, up=False)
        if self._target(ev) / limit < m.min_order_size:
            return "below_min_size"
        return None

    def _target(self, ev: LeaderEvent) -> float:
        if self.evaluate:
            return self.stake
        cfg = self.cfg
        return cfg.fixed_usd if cfg.sizing_mode == "fixed" else ev.usdc * cfg.proportional_ratio

    def on_buy(self, ev: LeaderEvent, skip_reason: str | None) -> None:
        if skip_reason is not None:
            return self._skip(ev, skip_reason)
        cfg, token = self.cfg, ev.token_id or ""
        m = self.markets[token]
        price = ev.price
        # Checks that depend on this copier's own positions.
        held_opposite = m.opposite_token_id and (
            self.positions.get(m.opposite_token_id, _Position("", "")).shares > EPS)
        if held_opposite:
            return self._skip(ev, "holding_opposite_side")
        budget = self._target(ev)
        if not self.evaluate:
            budget = min(budget, cfg.max_usd_per_market - self._exposure(m.condition_id))
        if budget < MIN_ORDER_USD:
            return self._skip(ev, "market_cap")
        fee_rate = m.fee_rate if m.fees_enabled else 0.0

        if self.is_shadow:
            fills = [(price, _floor_shares(budget / price), ev.ts)]
            source = "leader"
        else:
            limit = round_to_tick(min(price + cfg.max_slippage, 1 - m.tick_size), m.tick_size, up=False)
            tape = ev.tapes.get(token, [])
            assert self.latency is not None
            # Our order reaches the book after our delay plus the market's own
            # taker delay (1 s on some sports markets).
            after = ev.ts + self.latency + m.seconds_delay
            fills = fill_from_tape(tape, BUY, after, self.window, limit,
                                   budget_usd=budget, min_block=ev.block)
            source = "observed"
            if not fills:
                bought = [t for t in tape if t.side == BUY and t.block > ev.block
                          and after <= t.ts <= after + self.window]
                if bought:
                    # Real buyers paid more than our cap: the price ran away.
                    return self._skip(ev, "price_moved_past_limit")
                est = estimate_price(tape, BUY, after, self.window, price, m.tick_size, ev.block)
                if est is None or est > limit + EPS:
                    return self._skip(ev, "price_moved_past_limit")
                fills = [(est, _floor_shares(budget / est), int(after))]
                source = "estimated"

        # A fill-and-kill order may fill partly; only the order itself has to
        # meet the minimum size, which decide() checked.
        shares = sum(s for _, s, _ in fills)
        if shares <= EPS:
            return self._skip(ev, "below_min_size")
        gross = sum(p * s for p, s, _ in fills)
        fee = sum(taker_fee(s, p, fee_rate, m.fee_exponent) for p, s, _ in fills)
        pos = self.positions.setdefault(token, _Position(token, m.condition_id))
        pos.shares += shares
        pos.cost += gross + fee
        self._deploy(gross + fee)
        self.buys_per_day[_day(ev.ts)] += 1
        self.r.invested += gross + fee
        self.r.fees += fee
        avg = gross / shares
        status = "filled" if gross >= budget * 0.99 else "partial"
        self.r.buys_copied += 1
        if status == "partial":
            self.r.buys_partial += 1
        if not self.is_shadow:
            self.slippage.append((avg - price) * 100)
            self._count_source(source)
        bet = self.bets.setdefault(token, dict(title=m.title, outcome=m.outcome, entry_ts=ev.ts,
                                               cost=0.0, pnl=0.0, closed=False))
        bet["cost"] += gross + fee
        bet["closed"] = False
        self._record(ev, token, BUY, status, shares=shares, avg_price=avg, fee=fee,
                     fill_lag_s=fills[0][2] - ev.ts, price_source=source)

    def _exit(self, ev: LeaderEvent, token: str, qty: float, limit: float,
              ideal_price: float | None) -> None:
        pos = self.positions[token]
        m = self.markets.get(token)
        fee_rate = m.fee_rate if m and m.fees_enabled else 0.0
        exponent = m.fee_exponent if m else 1.0
        tape = ev.tapes.get(token, [])
        if self.is_shadow and ideal_price is not None:
            fills, source = [(ideal_price, qty, ev.ts)], "leader"
        else:
            after = ev.ts + (self.latency or 0.0) + (m.seconds_delay if m else 0.0)
            fills = fill_from_tape(tape, SELL, after, self.window, limit, shares=qty,
                                   min_block=ev.block)
            source = "observed"
            if not fills:
                sold_below = [t for t in tape if t.side == SELL and t.block > ev.block
                              and after <= t.ts <= after + self.window]
                tick = m.tick_size if m else 0.01
                est = None if sold_below else estimate_price(tape, SELL, after, self.window,
                                                             ideal_price, tick, ev.block)
                if est is not None and est >= limit - EPS:
                    fills, source = [(est, qty, int(after))], "estimated"
        if not fills:
            # Real sellers got less than our floor (or there's nothing to go on):
            # the position stays open, as it would live.
            self.r.exits_unfilled += 1
            self._record(ev, token, SELL, "skipped", reason="no_exit_fill")
            return
        sold = sum(s for _, s, _ in fills)
        gross = sum(p * s for p, s, _ in fills)
        fee = sum(taker_fee(s, p, fee_rate, exponent) for p, s, _ in fills)
        self.r.fees += fee
        pnl = self._close(pos, sold, gross - fee)
        self.r.exits_mirrored += 1
        if source != "leader":
            self._count_source(source)
        self._record(ev, token, SELL, "filled" if sold >= qty - 0.011 else "partial",
                     shares=sold, avg_price=gross / sold, fee=fee, realized_pnl=pnl,
                     fill_lag_s=fills[0][2] - ev.ts, price_source=source)

    def on_sell(self, ev: LeaderEvent, tracked_before: float) -> None:
        token = ev.token_id or ""
        pos = self.positions.get(token)
        if pos is None or pos.shares <= EPS:
            return  # nothing copied, nothing to mirror
        m = self.markets.get(token)
        min_size = m.min_order_size if m else 5.0
        # Same rule as the paper engine: sell the fraction of our position that
        # the leader sold of the inventory we watched them build.
        frac = 1.0 if tracked_before <= EPS else min(1.0, ev.shares / tracked_before)
        qty = pos.shares * frac
        if qty < min_size or pos.shares - qty < min_size:
            qty = pos.shares
        if qty < min_size:
            self.r.exits_unfilled += 1
            self._record(ev, token, SELL, "skipped", reason="below_min_size")
            return
        tick = m.tick_size if m else 0.01
        limit = round_to_tick(max(ev.price - self.cfg.max_sell_slippage, tick), tick, up=True)
        self._exit(ev, token, qty, limit, ideal_price=ev.price)

    def on_merge(self, ev: LeaderEvent) -> None:
        # The leader cashed out of this market entirely; we sell whatever we
        # hold in it into real bids. There's no single leader price for one
        # side of a merge, so even the shadow copier sells at observed bids.
        for token, pos in list(self.positions.items()):
            if pos.condition_id != ev.condition_id or pos.shares <= EPS:
                continue
            m = self.markets.get(token)
            tick = m.tick_size if m else 0.01
            self._exit(ev, token, pos.shares, tick, ideal_price=None)


def simulate(
    events: list[LeaderEvent],
    markets: dict[str, MarketInfo],
    finals: dict[str, float],
    marks: dict[str, float],
    cfg: PaperConfig,
    latencies_s: list[float],
    window_s: float,
    end_ts: float,
    evaluate: bool = False,
    stake_usd: float = 20.0,
) -> list[RunResult]:
    """Run the shadow copier and one realistic copier per latency over the same events.

    ``evaluate`` switches from your paper rules (caps, minimums, skips) to a
    wallet evaluation: one ``stake_usd`` bet on each market the leader
    enters, so a busy wallet yields many independent bets to judge it by.
    """
    books = [_Book("shadow", None, cfg, window_s, markets, evaluate, stake_usd)]
    books += [_Book(f"{lat:g}s", lat, cfg, window_s, markets, evaluate, stake_usd)
              for lat in latencies_s]
    leader_inventory: dict[str, float] = defaultdict(float)
    # Events without chain data (evaluate mode only fetches what it copies)
    # have block 0, so order by time first.
    for ev in sorted(events, key=lambda e: (e.ts, e.block, e.log_index)):
        for book in books:
            book.settle_closed(ev.ts, finals)
        if ev.kind == "MERGE":
            for book in books:
                book.on_merge(ev)
            continue
        token = ev.token_id or ""
        tracked_before = leader_inventory[token]
        leader_inventory[token] = max(
            tracked_before + (ev.shares if ev.side == BUY else -ev.shares), 0.0)
        # The shadow copier decides which buys to attempt; everyone attempts those.
        decision = books[0].decide(ev) if ev.side == BUY else None
        for book in books:
            if ev.side == BUY:
                book.on_buy(ev, decision)
            else:
                book.on_sell(ev, tracked_before)
    return [book.finish(end_ts, finals, marks) for book in books]
