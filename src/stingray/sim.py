"""Order-book fill simulation for paper trading (fill-and-kill semantics)."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field

from .models import taker_fee

SHARE_STEP = 0.01  # CLOB sizes have 2 decimals
_EPS = 1e-9


@dataclass
class SimFill:
    shares: float = 0.0
    gross_usd: float = 0.0
    best_price: float | None = None
    levels: list[tuple[float, float]] = field(default_factory=list)  # (price, shares)

    @property
    def avg_price(self) -> float | None:
        return self.gross_usd / self.shares if self.shares > _EPS else None

    def fee(self, rate: float, exponent: float = 1.0) -> float:
        return sum(taker_fee(s, p, rate, exponent) for p, s in self.levels)

    def scaled(self, max_gross: float) -> "SimFill":
        """Trim the fill (from the worst level) so gross_usd <= max_gross."""
        if self.gross_usd <= max_gross + _EPS:
            return self
        out = SimFill(best_price=self.best_price)
        for price, shares in self.levels:
            room = max_gross - out.gross_usd
            take = min(shares, _floor_step(room / price)) if price > 0 else 0.0
            if take <= _EPS:
                break
            out.levels.append((price, take))
            out.shares += take
            out.gross_usd += take * price
        return out


def _floor_step(x: float, step: float = SHARE_STEP) -> float:
    return math.floor(x / step + 1e-7) * step


def _levels(raw: Iterable[object]) -> list[tuple[float, float]]:
    out = []
    for lvl in raw:
        if hasattr(lvl, "price"):
            price, size = float(lvl.price), float(lvl.size)  # type: ignore[attr-defined]
        else:
            price, size = float(lvl[0]), float(lvl[1])  # type: ignore[index]
        if size > 0:
            out.append((price, size))
    return out


def simulate_buy(asks: Iterable[object], limit_price: float, budget_usd: float) -> SimFill:
    """Spend up to budget_usd on asks priced <= limit_price, cheapest first."""
    levels = sorted(_levels(asks))
    fill = SimFill(best_price=levels[0][0] if levels else None)
    for price, size in levels:
        if price > limit_price + _EPS:
            break
        room = budget_usd - fill.gross_usd
        take = min(size, _floor_step(room / price))
        if take <= _EPS:
            break
        fill.levels.append((price, take))
        fill.shares += take
        fill.gross_usd += take * price
    return fill


def simulate_sell(bids: Iterable[object], limit_price: float, shares: float) -> SimFill:
    """Sell up to `shares` into bids priced >= limit_price, best first."""
    levels = sorted(_levels(bids), reverse=True)
    fill = SimFill(best_price=levels[0][0] if levels else None)
    for price, size in levels:
        if price < limit_price - _EPS:
            break
        take = min(size, _floor_step(shares - fill.shares))
        if take <= _EPS:
            break
        fill.levels.append((price, take))
        fill.shares += take
        fill.gross_usd += take * price
    return fill


def round_to_tick(price: float, tick: float, up: bool) -> float:
    n = price / tick
    n = math.ceil(n - 1e-9) if up else math.floor(n + 1e-9)
    return round(n * tick, 6)
