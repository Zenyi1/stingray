from stingray.config import ScanConfig
from stingray.leaders import TradeRow, WalletScore, analyse_trades, apply_filters


def row(ts, cond, token, idx, side, size=100.0, price=0.5, slug="some-market"):
    return TradeRow(ts=ts, condition_id=cond, token_id=token, outcome_index=idx, side=side,
                    size=size, price=price, slug=slug)


def test_two_sided_markets_detected():
    trades = [
        row(1, "a", "a0", 0, "BUY"), row(2, "a", "a1", 1, "BUY"),  # both sides
        row(3, "b", "b0", 0, "BUY"),
    ]
    stats = analyse_trades(trades, 3600)
    assert stats["sample_markets"] == 2
    assert stats["two_sided_share"] == 0.5


def test_short_holds_measured_fifo():
    trades = [
        row(0, "a", "t", 0, "BUY", size=100),
        row(100, "a", "t", 0, "BUY", size=100),
        row(600, "a", "t", 0, "SELL", size=100),     # matches first lot, held 10 min
        row(10_000, "a", "t", 0, "SELL", size=100),  # matches second lot, held ~2.7h
    ]
    assert analyse_trades(trades, 3600)["short_hold_share"] == 0.5


def test_updown_share_and_median():
    trades = [row(1, "a", "t", 0, "BUY", size=10, price=0.5, slug="btc-updown-5m-123"),
              row(2, "b", "u", 0, "BUY", size=100, price=0.5)]
    stats = analyse_trades(trades, 3600)
    assert stats["updown_share"] == 0.5
    assert stats["median_trade_usd"] == 27.5


def test_filters_pass_a_conviction_trader():
    s = WalletScore(wallet="0x1", name=None, rank=1, pnl=50_000, volume=1e6,
                    trades_per_day=10, sample_markets=40, median_trade_usd=200,
                    pnl_concentration=0.2, days_since_last_trade=1)
    apply_filters(s, ScanConfig())
    assert s.passed and s.reasons == []


def test_filters_reject_market_maker():
    s = WalletScore(wallet="0x1", name=None, rank=1, pnl=50_000, volume=1e8,
                    trades_per_day=3000, sample_markets=400, two_sided_share=0.6,
                    median_trade_usd=4)
    apply_filters(s, ScanConfig())
    assert not s.passed
    assert any("bot-like" in r for r in s.reasons)
    assert any("both sides" in r for r in s.reasons)


def test_filters_reject_dormant_wallet():
    s = WalletScore(wallet="0x1", name=None, rank=1, pnl=5e6, volume=1e7, trades_per_day=2,
                    sample_markets=40, median_trade_usd=5000, days_since_last_trade=200)
    apply_filters(s, ScanConfig())
    assert s.reasons == ["inactive (200d)"]
