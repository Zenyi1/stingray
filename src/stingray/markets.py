"""Token -> market metadata, cached in SQLite."""

from __future__ import annotations

import logging
import time
from typing import Any

from polymarket import AsyncPublicClient

from .models import MarketInfo
from .store import Store

log = logging.getLogger(__name__)


def _f(v: Any, default: float = 0.0) -> float:
    try:
        return float(v) if v is not None else default
    except (TypeError, ValueError):
        return default


def market_info_from_gamma(m: Any, token_id: str) -> MarketInfo:
    yes, no = m.outcomes.yes, m.outcomes.no
    ids = {str(yes.token_id): (yes, no), str(no.token_id): (no, yes)}
    mine, other = ids.get(token_id, (None, None))
    trading, state = m.trading, m.state
    fee = trading.fee_schedule
    return MarketInfo(
        token_id=token_id,
        condition_id=str(m.condition_id),
        opposite_token_id=str(other.token_id) if other else None,
        outcome=mine.label if mine else None,
        title=m.question,
        slug=m.slug,
        version=str(getattr(m.version, "value", m.version)) if m.version else None,
        neg_risk=bool(state.neg_risk),
        tick_size=_f(trading.minimum_tick_size, 0.01),
        min_order_size=_f(trading.minimum_order_size, 5.0),
        fees_enabled=bool(trading.fees_enabled),
        fee_rate=_f(fee.rate) if fee else 0.0,
        fee_exponent=_f(fee.exponent, 1.0) if fee else 1.0,
        seconds_delay=_f(trading.seconds_delay),
        taker_delay_ms=_f(trading.taker_delay_ms),
        accepting_orders=bool(state.accepting_orders),
        closed=bool(state.closed),
        end_date=state.end_date.isoformat() if state.end_date else None,
        closed_time=state.closed_time.isoformat() if getattr(state, "closed_time", None) else None,
        updated_at=time.time(),
    )


class MarketCache:
    """Fetches market metadata from Gamma and keeps it in the database.

    Static fields (tick size, fees, outcome names) rarely change; `max_age_s`
    controls how often we re-check mutable state such as `accepting_orders`.
    """

    def __init__(self, store: Store, client: AsyncPublicClient, max_age_s: float = 600.0):
        self.store = store
        self.client = client
        self.max_age_s = max_age_s

    async def get(self, token_id: str, max_age_s: float | None = None) -> MarketInfo | None:
        max_age = self.max_age_s if max_age_s is None else max_age_s
        cached = self.store.get_market(token_id)
        if cached and time.time() - cached.updated_at < max_age:
            return cached
        try:
            fresh = await self._fetch(token_id)
        except Exception as exc:
            log.warning("market lookup failed for %s…: %r", token_id[:12], exc)
            return cached
        if fresh is None:
            return cached
        if cached:
            fresh.resolved, fresh.final_price = cached.resolved, cached.final_price
        self.store.upsert_market(fresh)
        return fresh

    async def _fetch(self, token_id: str) -> MarketInfo | None:
        for closed in (None, True):
            page = await self.client.list_markets(clob_token_ids=[token_id], closed=closed).first_page()
            if page.items:
                return market_info_from_gamma(page.items[0], token_id)
        return None

    async def resolutions(self, token_ids: list[str]) -> dict[str, float]:
        """Return {token_id: final_price} for tokens whose market has resolved."""
        out: dict[str, float] = {}
        for i in range(0, len(token_ids), 20):
            batch = token_ids[i : i + 20]
            try:
                refs = await self.client.get_token_references(asset_ids=batch)
            except Exception as exc:
                log.warning("token reference lookup failed: %r", exc)
                continue
            for r in refs:
                if r.resolved and r.final_price is not None:
                    out[str(r.asset_id)] = float(r.final_price)
        for token_id, price in out.items():
            info = self.store.get_market(token_id)
            if info and not info.resolved:
                info.resolved, info.final_price = True, price
                self.store.upsert_market(info)
        return out

    async def midpoints(self, token_ids: list[str]) -> dict[str, float]:
        out: dict[str, float] = {}
        for i in range(0, len(token_ids), 50):
            batch = token_ids[i : i + 50]
            try:
                mids = await self.client.get_midpoints(token_ids=batch)
            except Exception as exc:
                log.warning("midpoint lookup failed: %r", exc)
                continue
            out.update({str(k): float(v) for k, v in mids.items()})
        return out
