"""Paper-trading engine: turn leader trades into simulated copy trades.

Every leader trade is copied into two books with identical sizing rules:

* ``shadow``: filled instantly at the leader's own average price. The best
  case for a copier: what you would earn with zero delay and zero slippage.
* ``paper``: waits the configured execution latency (plus any taker delay the
  market imposes), fetches the live order book, and fills as a fill-and-kill
  order capped at the leader's price +/- ``max_slippage`` (``max_sell_slippage``
  for exits), paying taker fees.

The gap between the two books is the cost of being a copier rather than the
leader: latency, slippage, missed fills. That gap is the number that decides
whether a wallet is worth copying.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Any

from polymarket import AsyncPublicClient

from .config import PaperConfig
from .markets import MarketCache
from .models import BUY, LeaderTrade, MarketInfo, taker_fee
from .sim import SimFill, round_to_tick, simulate_buy, simulate_sell
from .store import EPS, Store

log = logging.getLogger(__name__)

MIN_ORDER_USD = 1.0


def _day_start(ts: float) -> float:
    d = datetime.fromtimestamp(ts, UTC)
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


class PaperEngine:
    def __init__(
        self,
        cfg: PaperConfig,
        store: Store,
        markets: MarketCache,
        client: AsyncPublicClient,
    ):
        self.cfg = cfg
        self.store = store
        self.markets = markets
        self.client = client
        self.lock = asyncio.Lock()  # serialises ledger mutations

    # ------------------------------------------------------------------ entry

    async def handle(self, lt: LeaderTrade) -> None:
        lt_id = self.store.insert_leader_trade(lt)
        if lt_id is None:
            return  # already processed
        lt.id = lt_id
        tracked_before = self.store.leader_position(lt.leader, lt.token_id)
        delta = lt.shares if lt.side == BUY else -lt.shares
        self.store.add_leader_position(lt.leader, lt.token_id, delta)

        if lt.side == BUY and lt.leader not in self.store.enabled_leader_addresses():
            return  # unfollowed: we only mirror their exits now

        market = await self.markets.get(lt.token_id)
        log.info(
            "leader %s %s %.2f @ %.3f ($%.2f) %s [%s] lag %.1fs",
            lt.leader[:10],
            lt.side,
            lt.shares,
            lt.price,
            lt.usdc,
            (market.outcome if market else "?"),
            (market.title[:60] if market and market.title else lt.token_id[:12]),
            lt.detected_at - lt.block_ts,
        )
        if lt.side == BUY:
            await self._copy_buy(lt, market)
        else:
            await self._copy_sell(lt, market, tracked_before)

    async def handle_safe(self, lt: LeaderTrade) -> None:
        try:
            await self.handle(lt)
        except Exception:
            log.exception("failed to process leader trade %s", lt.tx_hash)

    # ------------------------------------------------------------------ helpers

    def _record(
        self, book: str, lt: LeaderTrade, market: MarketInfo | None, status: str, **extra: Any
    ) -> None:
        self.store.insert_order(
            book=book,
            leader_trade_id=lt.id,
            leader=lt.leader,
            token_id=lt.token_id,
            condition_id=market.condition_id if market else None,
            side=lt.side,
            status=status,
            leader_price=lt.price,
            detect_lag_s=lt.detected_at - lt.block_ts,
            **extra,
        )

    def _skip_all(self, lt: LeaderTrade, market: MarketInfo | None, reason: str) -> None:
        log.info("  skip (%s)", reason)
        for book in ("shadow", "paper"):
            self._record(book, lt, market, "skipped", skip_reason=reason)

    def _buy_budget(self, book: str, lt: LeaderTrade, market: MarketInfo) -> tuple[float, str | None]:
        p = self.cfg
        target = p.fixed_usd if p.sizing_mode == "fixed" else lt.usdc * p.proportional_ratio
        if market.opposite_token_id and self.store.holds_token(book, market.opposite_token_id):
            # Holding both outcomes of one market locks in a loss of spread + fees.
            return 0.0, "holding_opposite_side"
        if self.store.buys_since(book, lt.leader, _day_start(time.time())) >= p.max_buys_per_leader_per_day:
            return 0.0, "daily_cap"
        room = p.max_usd_per_market - self.store.condition_exposure(book, market.condition_id)
        cash = self.store.cash(book)
        budget = min(target, room, cash)
        if budget < MIN_ORDER_USD:
            return 0.0, "market_cap" if room < target else "no_cash"
        return budget, None

    async def _exec_delay(self, market: MarketInfo) -> float:
        delay = self.cfg.exec_latency_ms / 1000 + market.taker_delay_ms / 1000
        if not self.cfg.skip_delayed_markets:
            delay += market.seconds_delay
        if delay > 0:
            await asyncio.sleep(delay)
        return delay

    # ------------------------------------------------------------------ buys

    def _buy_filter(self, lt: LeaderTrade, market: MarketInfo | None) -> str | None:
        p = self.cfg
        if time.time() - lt.block_ts > p.max_trade_age_s:
            return "stale"
        if market is None:
            return "unknown_market"
        if market.closed or not market.accepting_orders:
            return "market_closed"
        if p.skip_delayed_markets and market.seconds_delay > 0:
            return "delayed_market"
        if lt.usdc < p.min_leader_trade_usd:
            return "leader_trade_too_small"
        if not (p.min_price <= lt.price <= p.max_price):
            return "price_out_of_range"
        return None

    async def _copy_buy(self, lt: LeaderTrade, market: MarketInfo | None) -> None:
        reason = self._buy_filter(lt, market)
        if reason:
            self._skip_all(lt, market, reason)
            return
        assert market is not None
        fee_rate = market.fee_rate if market.fees_enabled else 0.0

        # Shadow: the leader's exact price, instantly.
        async with self.lock:
            budget, reason = self._buy_budget("shadow", lt, market)
            if reason:
                self._record("shadow", lt, market, "skipped", skip_reason=reason)
            elif budget / lt.price < market.min_order_size:
                self._record("shadow", lt, market, "skipped", skip_reason="below_min_size")
            else:
                shares = budget / lt.price
                fee = taker_fee(shares, lt.price, fee_rate, market.fee_exponent)
                self.store.apply_buy(
                    "shadow", lt.leader, lt.token_id, market.condition_id, shares, budget, fee
                )
                self._record(
                    "shadow", lt, market, "filled",
                    target_usd=budget, filled_shares=shares, avg_price=lt.price,
                    gross_usd=budget, fee_usd=fee, total_lag_s=0.0,
                )

        # Paper: latency, live book, slippage cap.
        async with self.lock:
            budget, reason = self._buy_budget("paper", lt, market)
        if reason:
            self._record("paper", lt, market, "skipped", skip_reason=reason)
            log.info("  paper skip (%s)", reason)
            return
        limit = round_to_tick(min(lt.price + self.cfg.max_slippage, 1 - market.tick_size),
                              market.tick_size, up=False)
        if budget / limit < market.min_order_size:
            self._record("paper", lt, market, "skipped", skip_reason="below_min_size",
                         target_usd=budget, limit_price=limit)
            return

        await self._exec_delay(market)
        try:
            book = await self.client.get_order_book(token_id=lt.token_id)
        except Exception as exc:
            log.warning("  order book fetch failed: %r", exc)
            self._record("paper", lt, market, "skipped", skip_reason="book_unavailable",
                         target_usd=budget, limit_price=limit)
            return
        filled_at = time.time()
        fill = simulate_buy(book.asks, limit, budget)

        async with self.lock:
            # Cash or market room may have changed while we waited.
            room = min(
                self.store.cash("paper"),
                self.cfg.max_usd_per_market
                - self.store.condition_exposure("paper", market.condition_id),
            )
            fill = fill.scaled(max(room, 0.0))
            self._finish_buy(lt, market, fill, budget, limit, fee_rate, filled_at)

    def _finish_buy(
        self, lt: LeaderTrade, market: MarketInfo, fill: SimFill, budget: float, limit: float,
        fee_rate: float, filled_at: float,
    ) -> None:
        common = dict(target_usd=budget, limit_price=limit, best_price=fill.best_price,
                      total_lag_s=filled_at - lt.block_ts)
        if fill.shares <= EPS:
            self._record("paper", lt, market, "skipped", skip_reason="no_liquidity_in_limit", **common)
            log.info("  paper: no asks <= %.3f (best %s)", limit, fill.best_price)
            return
        fee = fill.fee(fee_rate, market.fee_exponent)
        self.store.apply_buy("paper", lt.leader, lt.token_id, market.condition_id,
                             fill.shares, fill.gross_usd, fee)
        status = "filled" if fill.gross_usd >= budget * 0.99 else "partial"
        self._record("paper", lt, market, status, filled_shares=fill.shares,
                     avg_price=fill.avg_price, gross_usd=fill.gross_usd, fee_usd=fee, **common)
        log.info("  paper BUY %.2f @ %.4f (leader %.4f) $%.2f fee $%.3f [%s]",
                 fill.shares, fill.avg_price or 0, lt.price, fill.gross_usd, fee, status)

    # ------------------------------------------------------------------ sells

    def _sell_qty(self, pos_shares: float, lt: LeaderTrade, tracked_before: float,
                  min_size: float) -> float:
        # Sell the same fraction of our position as the leader sold of theirs.
        # If the leader is selling inventory we never saw them buy, exit fully.
        frac = 1.0 if tracked_before <= EPS else min(1.0, lt.shares / tracked_before)
        qty = pos_shares * frac
        if qty < min_size or pos_shares - qty < min_size:
            qty = pos_shares  # avoid unsellable dust on either side
        return qty

    async def _copy_sell(self, lt: LeaderTrade, market: MarketInfo | None,
                         tracked_before: float) -> None:
        if not self.cfg.copy_sells:
            return
        books = [b for b in ("shadow", "paper")
                 if (pos := self.store.position(b, lt.leader, lt.token_id)) and pos["shares"] > EPS]
        if not books:
            return  # nothing to mirror; don't clutter the order log
        if market is None:
            for b in books:
                self._record(b, lt, market, "skipped", skip_reason="unknown_market")
            return
        if market.closed or not market.accepting_orders:
            for b in books:
                self._record(b, lt, market, "skipped", skip_reason="market_closed")
            return
        fee_rate = market.fee_rate if market.fees_enabled else 0.0
        min_size = market.min_order_size

        if "shadow" in books:
            async with self.lock:
                pos = self.store.position("shadow", lt.leader, lt.token_id)
                qty = self._sell_qty(pos["shares"], lt, tracked_before, min_size)
                if qty < min_size:
                    self._record("shadow", lt, market, "skipped", skip_reason="below_min_size")
                else:
                    gross = qty * lt.price
                    fee = taker_fee(qty, lt.price, fee_rate, market.fee_exponent)
                    pnl = self.store.apply_sell("shadow", lt.leader, lt.token_id, qty, gross, fee)
                    self._record("shadow", lt, market, "filled", target_shares=qty,
                                 filled_shares=qty, avg_price=lt.price, gross_usd=gross,
                                 fee_usd=fee, realized_pnl=pnl, total_lag_s=0.0)

        if "paper" not in books:
            return
        pos = self.store.position("paper", lt.leader, lt.token_id)
        qty = self._sell_qty(pos["shares"], lt, tracked_before, min_size)
        if qty < min_size:
            self._record("paper", lt, market, "skipped", skip_reason="below_min_size",
                         target_shares=qty)
            return
        limit = round_to_tick(max(lt.price - self.cfg.max_sell_slippage, market.tick_size),
                              market.tick_size, up=True)
        await self._exec_delay(market)
        try:
            book = await self.client.get_order_book(token_id=lt.token_id)
        except Exception as exc:
            log.warning("  order book fetch failed: %r", exc)
            self._record("paper", lt, market, "skipped", skip_reason="book_unavailable",
                         target_shares=qty, limit_price=limit)
            return
        filled_at = time.time()
        async with self.lock:
            pos = self.store.position("paper", lt.leader, lt.token_id)
            qty = min(qty, pos["shares"]) if pos else 0.0
            fill = simulate_sell(book.bids, limit, qty)
            common = dict(target_shares=qty, limit_price=limit, best_price=fill.best_price,
                          total_lag_s=filled_at - lt.block_ts)
            if fill.shares <= EPS:
                self._record("paper", lt, market, "skipped",
                             skip_reason="no_liquidity_in_limit", **common)
                log.info("  paper: no bids >= %.3f (best %s)", limit, fill.best_price)
                return
            fee = fill.fee(fee_rate, market.fee_exponent)
            pnl = self.store.apply_sell("paper", lt.leader, lt.token_id, fill.shares,
                                        fill.gross_usd, fee)
            status = "filled" if fill.shares >= qty - 0.011 else "partial"
            self._record("paper", lt, market, status, filled_shares=fill.shares,
                         avg_price=fill.avg_price, gross_usd=fill.gross_usd, fee_usd=fee,
                         realized_pnl=pnl, **common)
            log.info("  paper SELL %.2f @ %.4f (leader %.4f) pnl $%.2f [%s]",
                     fill.shares, fill.avg_price or 0, lt.price, pnl, status)

    # ------------------------------------------------------------------ upkeep

    async def maintenance(self) -> None:
        """Settle resolved markets and refresh mid-prices of open positions."""
        positions = self.store.open_positions()
        tokens = sorted({p["token_id"] for p in positions})
        if not tokens:
            return
        resolved = await self.markets.resolutions(tokens)
        if resolved:
            async with self.lock:
                for p in positions:
                    price = resolved.get(p["token_id"])
                    if price is not None:
                        pnl = self.store.settle_position(p["book"], p["leader"], p["token_id"], price)
                        log.info("settled %s %s… at %.2f: pnl $%.2f",
                                 p["book"], p["token_id"][:12], price, pnl)
                        self.store.set_mark(p["token_id"], price)
        live = [t for t in tokens if t not in resolved]
        for token, mid in (await self.markets.midpoints(live)).items():
            self.store.set_mark(token, mid)
