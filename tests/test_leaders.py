from stingray.config import ScanConfig
from stingray.leaders import TradeRow, WalletScore, analyse_trades, classify


def row(ts, cond, token, idx, side, size=100.0, price=0.5, slug="some-market"):
    return TradeRow(ts=ts, condition_id=cond, token_id=token, outcome_index=idx, side=side,
                    size=size, price=price, slug=slug)


def score(**kw):
    base = dict(wallet="0x1", name=None, rank=1, pnl=50_000, volume=1e6, trades_per_day=10,
                sample_markets=40, median_trade_usd=200, pnl_concentration=0.2,
                days_since_last_trade=1, rewards_usd=0.0, rewards_share=0.0, delayed_share=0.0)
    base.update(kw)
    s = WalletScore(**base)
    classify(s, ScanConfig())
    return s


def codes(s):
    return [f["code"] for f in s.flags]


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


def test_conviction_trader_is_copyable():
    s = score()
    assert s.verdict == "copyable" and s.label == "Copyable" and s.flags == []
    assert s.passed


def test_market_maker_from_two_sided_buying():
    s = score(two_sided_share=0.6)
    assert s.verdict == "avoid" and s.label == "Market maker"


def test_market_maker_from_rewards_income():
    s = score(rewards_usd=168_000, rewards_share=0.5)
    assert codes(s) == ["market_maker"]
    assert "liquidity rewards" in s.flags[0]["detail"]


def test_small_rewards_are_ignored():
    assert score(rewards_usd=200, rewards_share=0.9).verdict == "copyable"


def test_bot_is_labelled_market_maker_first():
    s = score(trades_per_day=3000, two_sided_share=0.6, median_trade_usd=4)
    assert codes(s) == ["market_maker", "hf_bot", "small_trades"]
    assert s.label == "Market maker" and s.verdict == "avoid"


def test_other_avoid_labels():
    assert score(updown_share=0.9).label == "Short-term crypto bot"
    assert score(short_hold_share=0.8).label == "Scalper"
    assert score(days_since_last_trade=200).label == "Inactive"
    assert score(days_since_last_trade=None).label == "Inactive"
    assert score(pnl=-5).label == "Not profitable"


def test_caution_labels():
    s = score(pnl_concentration=0.8)
    assert s.verdict == "caution" and s.label == "One big bet"
    assert score(sample_markets=3).verdict == "caution"



def test_sports_is_information_only():
    s = score(delayed_share=0.9)
    assert s.verdict == "copyable" and s.label == "Copyable"
    assert [(f["code"], f["severity"]) for f in s.flags] == [("sports", "info")]
    # Alongside a real flag, the label comes from the real flag.
    s = score(delayed_share=0.9, pnl_concentration=0.8)
    assert s.verdict == "caution" and s.label == "One big bet"


def test_cached_scores_get_current_labels():
    import json
    import time

    from stingray.leaders import Scanner
    from stingray.store import Store

    store = Store(":memory:")
    old = score(delayed_share=0.9)
    old.verdict, old.label = "caution", "Sports bettor"  # as stored under the old rule
    old.flags[0]["severity"] = "caution"
    store.conn.execute("INSERT INTO wallet_scores(wallet, period, data, scanned_at) VALUES(?,?,?,?)",
                       (old.wallet, "month", json.dumps(old.as_dict()), time.time()))
    cached = Scanner(store, client=None, cfg=ScanConfig()).cached(old.wallet, "month")
    assert cached.verdict == "copyable" and cached.flags[0]["severity"] == "info"


def test_roundtrip_through_dict():
    s = score(two_sided_share=0.6)
    again = WalletScore.from_dict(s.as_dict() | {"unknown_future_field": 1})
    assert again.flags == s.flags and again.verdict == "avoid"
