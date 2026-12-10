"""Plain data types shared across modules."""

from __future__ import annotations

from dataclasses import dataclass

BUY = "BUY"
SELL = "SELL"


@dataclass(frozen=True)
class Fill:
    """One decoded OrderFilled event: one signed order filled (partly) in one tx.

    `maker` is the wallet that signed the order being filled. When that order was
    the aggressive (taker) order, `taker` is the exchange contract itself.
    """

    tx_hash: str
    log_index: int
    block_number: int
    block_ts: int
    exchange: str
    order_hash: str
    maker: str
    taker: str
    side: str  # BUY | SELL, from the maker's point of view
    token_id: str
    maker_amount: int  # raw 6-decimal units: USDC for BUY, shares for SELL
    taker_amount: int  # raw 6-decimal units: shares for BUY, USDC for SELL
    fee: int  # raw 6-decimal units
    removed: bool = False

    @property
    def shares(self) -> float:
        raw = self.taker_amount if self.side == BUY else self.maker_amount
        return raw / 1e6

    @property
    def usdc(self) -> float:
        raw = self.maker_amount if self.side == BUY else self.taker_amount
        return raw / 1e6


@dataclass
class LeaderTrade:
    """A leader's fills for one token and side within one transaction, aggregated."""

    tx_hash: str
    leader: str
    token_id: str
    side: str
    shares: float
    usdc: float
    fee: float
    block_number: int
    block_ts: int
    detected_at: float  # unix seconds when we first saw the first fill
    first_log_index: int
    exchange: str
    id: int | None = None

    @property
    def price(self) -> float:
        return self.usdc / self.shares if self.shares else 0.0


@dataclass
class MarketInfo:
    token_id: str
    condition_id: str
    opposite_token_id: str | None
    outcome: str | None
    title: str | None
    slug: str | None
    version: str | None
    neg_risk: bool
    tick_size: float
    min_order_size: float
    fees_enabled: bool
    fee_rate: float
    fee_exponent: float
    seconds_delay: float
    taker_delay_ms: float
    accepting_orders: bool
    closed: bool
    end_date: str | None
    resolved: bool = False
    # When trading stopped (ISO time), if the market has closed. The backtest
    # frees a position's capital at this moment.
    closed_time: str | None = None
    final_price: float | None = None
    updated_at: float = 0.0


def taker_fee(shares: float, price: float, rate: float, exponent: float = 1.0) -> float:
    """Polymarket taker fee in USDC: shares * rate * (p * (1 - p)) ** exponent.

    https://docs.polymarket.com/trading/fees
    """
    if shares <= 0 or rate <= 0:
        return 0.0
    p = min(max(price, 0.0), 1.0)
    return shares * rate * (p * (1.0 - p)) ** exponent
