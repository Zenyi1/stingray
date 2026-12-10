"""Backtest simulator: every copy must be priced from real later trades."""

import pytest

from stingray.backtest import LeaderEvent, TapeTrade, fill_from_tape, simulate
from stingray.config import PaperConfig
from stingray.models import BUY, SELL, MarketInfo, taker_fee

YES, NO = "1", "2"
T0 = 1_700_000_000  # leader's trade time
B0 = 100  # leader's block


def market(token, closed_time=None, **kw):
    base = dict(token_id=token, condition_id="c1", opposite_token_id=NO if token == YES else YES,
                outcome="Yes" if token == YES else "No", title="Q?", slug="q", version="v2",
                neg_risk=False, tick_size=0.01, min_order_size=5.0, fees_enabled=True,
                fee_rate=0.05, fee_exponent=1.0, seconds_delay=0.0, taker_delay_ms=0.0,
                accepting_orders=True, closed=False, end_date=None, closed_time=closed_time)
    base.update(kw)
    return MarketInfo(**base)


def tape(*rows):
    """rows: (seconds after T0, side, shares, price); block advances 1 per 2 s."""
    return [TapeTrade(ts=T0 + dt, block=B0 + max(1, dt // 2) if dt > 0 else B0, log_index=i,
                      side=side, shares=shares, price=price)
            for i, (dt, side, shares, price) in enumerate(rows)]


def buy(price=0.40, shares=1000.0, dt=0, rows=(), token=YES, tx="0xb"):
    return LeaderEvent(kind="TRADE", ts=T0 + dt, block=B0 + dt // 2, log_index=0, tx_hash=tx,
                       condition_id="c1", token_id=token, side=BUY, shares=shares,
                       usdc=shares * price, tapes={token: tape(*rows)})


def sell(price, shares, dt, rows=(), token=YES, tx="0xs"):
    ev = buy(price, shares, dt, (), token, tx)
    ev.side = SELL
    # tape times are relative to this event
    ev.tapes = {token: [TapeTrade(ts=ev.ts + r[0], block=ev.block + max(1, r[0] // 2), log_index=i,
                                  side=r[1], shares=r[2], price=r[3]) for i, r in enumerate(rows)]}
    return ev


def run(events, latencies=(2.0,), finals=None, marks=None, cfg=None, markets=None, window=60.0):
    markets = markets or {YES: market(YES), NO: market(NO)}
    return simulate(events, markets, finals or {}, marks or {}, cfg or PaperConfig(),
                    list(latencies), window, end_ts=T0 + 10**6)


def by_label(runs):
    return {r.label: r for r in runs}


def test_copy_fills_at_first_real_trade_after_delay_not_leader_price():
    ev = buy(0.40, rows=[(0, BUY, 500, 0.40),   # leader's own block: ignored
                         (4, BUY, 500, 0.41)])  # first trade a copier could hit
    r = by_label(run([ev]))
    shadow, real = r["shadow"], r["2s"]
    assert shadow.copies[0].avg_price == pytest.approx(0.40)
    c = real.copies[0]
    assert c.status == "filled" and c.avg_price == pytest.approx(0.41)
    assert c.fill_lag_s == 4
    assert c.fee == pytest.approx(c.shares * 0.05 * 0.41 * 0.59)
    assert real.buy_slippage_c == pytest.approx(1.0)


def test_price_beyond_slippage_cap_is_not_filled():
    ev = buy(0.40, rows=[(4, BUY, 500, 0.45)])  # cap is 0.42
    c = by_label(run([ev]))["2s"].copies[0]
    assert c.status == "skipped" and c.reason == "price_moved_past_limit"


def test_nobody_buying_afterwards_still_fills_at_an_unflattering_estimate():
    # Only sellers after the leader: the asks we'd have hit were still there.
    ev = buy(0.40, rows=[(4, SELL, 500, 0.39)])
    c = by_label(run([ev]))["2s"].copies[0]
    assert c.status == "filled" and c.price_source == "estimated"
    assert c.avg_price == pytest.approx(0.41)  # max(leader 0.40 + tick, best bid 0.39 + tick)


def test_estimate_uses_best_bid_plus_tick_when_worse_than_leader():
    ev = buy(0.40, rows=[(4, SELL, 500, 0.405)])  # bids traded above the leader's price
    c = by_label(run([ev]))["2s"].copies[0]
    assert c.avg_price == pytest.approx(0.415) and c.price_source == "estimated"  # bid + tick, within cap


def test_estimate_beyond_cap_is_not_filled():
    ev = buy(0.40, rows=[(4, SELL, 500, 0.45)])  # ask must be >= 0.46, cap is 0.42
    assert by_label(run([ev]))["2s"].copies[0].reason == "price_moved_past_limit"


def test_falling_market_does_not_let_the_copier_dodge_losses():
    """The look-ahead bias this module guards against: after the leader buys, only
    sellers trade (the price falls) and the market resolves NO. The copier must
    lose like the leader, not skip the trade for lack of buyers."""
    ev = buy(0.40, rows=[(4, SELL, 500, 0.30), (8, SELL, 500, 0.20)])
    r = by_label(run([ev], finals={YES: 0.0}))
    # Both lose the whole $20 stake plus fees (the realistic copy paid a tick
    # more per share, so held fewer shares and paid a cent less in fees).
    assert r["2s"].buys_copied == 1 and r["2s"].total_pnl < -20
    assert r["2s"].total_pnl == pytest.approx(r["shadow"].total_pnl, abs=0.05)


def test_longer_delay_sees_later_prices():
    ev = buy(0.40, rows=[(4, BUY, 500, 0.41), (12, BUY, 500, 0.44)])
    r = by_label(run([ev], latencies=(2.0, 10.0)))
    assert r["2s"].copies[0].avg_price == pytest.approx(0.41)
    assert r["10s"].copies[0].reason == "price_moved_past_limit"


def test_fill_size_never_depends_on_how_much_others_traded_later():
    """A small later trade sets the price, but our order still fills in full: sizing it
    by later volume would leak the future (few buyers after a losing bet)."""
    thin = buy(0.40, rows=[(4, BUY, 1, 0.41)], tx="0x1")
    thick = buy(0.40, rows=[(4, BUY, 10_000, 0.41)], tx="0x2")
    a = by_label(run([thin]))["2s"].copies[0]
    b = by_label(run([thick]))["2s"].copies[0]
    assert a.status == b.status == "filled"
    assert a.shares == b.shares == pytest.approx(48.78)


def test_fill_window_is_respected():
    ev = buy(0.40, rows=[(80, BUY, 500, 0.50)])  # after 2 s + 60 s window: not used
    c = by_label(run([ev]))["2s"].copies[0]
    assert c.price_source == "estimated" and c.avg_price == pytest.approx(0.41)


def test_exit_mirrors_fraction_at_real_bids():
    b = buy(0.40, rows=[(4, BUY, 500, 0.40)])
    s = sell(0.60, 500, dt=100, rows=[(4, SELL, 1000, 0.59)])  # leader sold half
    real = by_label(run([b, s]))["2s"]
    held = 20 / 0.40
    exit_ = real.copies[1]
    assert exit_.side == SELL and exit_.shares == pytest.approx(held / 2, abs=0.01)
    assert exit_.avg_price == pytest.approx(0.59)
    expected = exit_.shares * 0.59 - exit_.fee - (real.copies[0].shares * 0.40 + real.copies[0].fee) / 2
    assert exit_.realized_pnl == pytest.approx(expected, abs=0.01)


def test_exit_estimated_when_nobody_sold():
    b = buy(0.40, rows=[(4, BUY, 500, 0.40)])
    s = sell(0.60, 1000, dt=100, rows=[(4, BUY, 100, 0.61)])  # only buyers afterwards
    exit_ = by_label(run([b, s]))["2s"].copies[1]
    assert exit_.price_source == "estimated" and exit_.avg_price == pytest.approx(0.59)


def test_exit_below_floor_keeps_position_open_and_marks_it():
    b = buy(0.40, rows=[(4, BUY, 500, 0.40)])
    s = sell(0.60, 1000, dt=100, rows=[(4, SELL, 100, 0.50)])  # sellers got less than our floor
    real = by_label(run([b, s], marks={YES: 0.30}))["2s"]
    assert real.exits_unfilled == 1 and real.open_positions == 1
    shares = real.copies[0].shares
    assert real.unrealized_pnl == pytest.approx(shares * 0.30 - (shares * 0.40 + real.copies[0].fee))


def test_settlement_at_close_frees_capital():
    closed = "2023-11-15T00:00:00+00:00"  # after T0 (2023-11-14)
    markets = {YES: market(YES, closed_time=closed), NO: market(NO, closed_time=closed)}
    b1 = buy(0.40, rows=[(4, BUY, 500, 0.40)], tx="0x1")
    b2 = buy(0.40, dt=200_000, rows=[(4, BUY, 500, 0.40)], tx="0x2")  # after the close
    real = by_label(run([b1, b2], finals={YES: 1.0}, markets=markets,
                        cfg=PaperConfig(max_usd_per_market=1000)))["2s"]
    cost = real.copies[0].shares * 0.40 + real.copies[0].fee
    assert real.copies[1].kind == "SETTLE" and real.copies[1].avg_price == 1.0
    # capital was freed before the second buy, so the peak is one position, not two
    assert real.peak_capital == pytest.approx(cost)
    assert real.realized_pnl > 0 and real.roi == pytest.approx(real.total_pnl / real.peak_capital)


def test_merge_exits_at_real_bids():
    b = buy(0.40, rows=[(4, BUY, 500, 0.40)])
    m = LeaderEvent(kind="MERGE", ts=T0 + 500, block=B0 + 250, log_index=0, tx_hash="0xm",
                    condition_id="c1", shares=100, usdc=100,
                    tapes={YES: [TapeTrade(T0 + 504, B0 + 252, 0, SELL, 1000, 0.55)]})
    real = by_label(run([b, m]))["2s"]
    assert real.copies[-1].kind == "MERGE" and real.copies[-1].avg_price == pytest.approx(0.55)
    assert real.open_positions == 0


def test_filters_match_paper_engine():
    cfg = PaperConfig(max_buys_per_leader_per_day=1, max_usd_per_market=1000)
    rows = [(4, BUY, 500, 0.40)]
    events = [buy(0.40, rows=rows, tx="0x1"), buy(0.40, dt=10, rows=rows, tx="0x2"),
              buy(0.40, shares=10, dt=20, rows=rows, tx="0x3"),
              buy(0.99, dt=30, rows=rows, tx="0x4")]
    reasons = [c.reason for c in by_label(run(events, cfg=cfg))["shadow"].copies]
    assert reasons == [None, "daily_cap", "leader_trade_too_small", "price_out_of_range"]


def test_opposite_side_guard():
    events = [buy(0.40, rows=[(4, BUY, 500, 0.40)], tx="0x1"),
              buy(0.60, dt=10, token=NO, rows=[(4, BUY, 500, 0.60)], tx="0x2")]
    assert by_label(run(events))["2s"].copies[-1].reason == "holding_opposite_side"


def test_open_position_without_any_price_is_flagged():
    real = by_label(run([buy(0.40, rows=[(4, BUY, 500, 0.40)])]))["2s"]
    # No mid-price: counted at cost (zero gain or loss) and flagged, not guessed.
    assert real.open_positions == 1 and real.unpriced_open == 1 and real.unrealized_pnl == 0


def test_fill_from_tape_never_uses_leader_block():
    rows = [TapeTrade(T0 + 3, B0, 0, BUY, 100, 0.40)]
    assert fill_from_tape(rows, BUY, T0, 60, 0.5, budget_usd=10, min_block=B0) == []


def test_fee_formula_used_for_copies():
    assert taker_fee(100, 0.41, 0.05) == pytest.approx(100 * 0.05 * 0.41 * 0.59)


def test_missed_copy_does_not_free_a_daily_slot():
    """Every copier attempts the same trades, so shadow vs realistic is a fair comparison."""
    cfg = PaperConfig(max_buys_per_leader_per_day=1, max_usd_per_market=1000)
    first = buy(0.40, rows=[(4, BUY, 500, 0.50)], tx="0x1")  # price ran away: realistic misses
    second = buy(0.40, dt=10, rows=[(4, BUY, 500, 0.40)], tx="0x2")
    r = by_label(run([first, second], cfg=cfg))
    assert [c.reason for c in r["shadow"].copies] == [None, "daily_cap"]
    assert [c.reason for c in r["2s"].copies] == ["price_moved_past_limit", "daily_cap"]


def test_realistic_copy_cannot_beat_the_leaders_price_on_the_same_trade():
    b = buy(0.40, rows=[(4, BUY, 500, 0.41)])
    r = by_label(run([b], finals={YES: 1.0}))
    assert r["2s"].total_pnl < r["shadow"].total_pnl
    assert r["shadow"].return_on_invested > r["2s"].return_on_invested


# ------------------------------------------------------------- evaluate mode


def ev_run(events, finals=None, markets=None):
    markets = markets or {}
    return by_label(simulate(events, markets, finals or {}, {}, PaperConfig(), [2.0], 60.0,
                             end_ts=T0 + 10**6, evaluate=True, stake_usd=20.0))


def many_markets(n):
    """n separate markets, each with its own YES token."""
    return {f"y{i}": market(f"y{i}", condition_id=f"c{i}", opposite_token_id=f"n{i}") for i in range(n)}


def test_evaluate_bets_once_per_market():
    rows = [(4, BUY, 500, 0.40)]
    chunks = [buy(0.40, dt=i * 10, rows=rows, tx=f"0x{i}") for i in range(3)]  # same market x3
    r = ev_run(chunks, markets={YES: market(YES), NO: market(NO)})["2s"]
    assert r.buys_copied == 1 and r.skip_reasons == {"repeat_buy_same_market": 2}
    assert r.bets == 1 and r.invested == pytest.approx(20.0 + r.fees, abs=0.05)


def test_evaluate_ignores_daily_cap_and_minimum_leader_size():
    mk = many_markets(12)
    events = [buy(0.40, shares=5, dt=i, rows=[(4, BUY, 500, 0.40)], token=f"y{i}", tx=f"0x{i}")
              for i in range(12)]  # 12 markets in one day, each leader buy only $2
    r = ev_run(events, markets=mk)["2s"]
    assert r.buys_copied == 12 and r.bets == 12


def test_bet_statistics_and_confidence_range():
    mk = many_markets(4)
    events = [buy(0.50, dt=i, rows=[(4, BUY, 500, 0.50)], token=f"y{i}", tx=f"0x{i}") for i in range(4)]
    finals = {"y0": 1.0, "y1": 1.0, "y2": 0.0, "y3": 1.0}  # 3 wins, 1 loss
    r = ev_run(events, finals=finals, markets=mk)["shadow"]
    assert r.bets == r.bets_closed == 4 and r.bet_wins == 3
    # $20 at 0.50 buys 40 shares plus a $0.50 fee (2.5% at 50c): a win returns
    # 40 - 20.5 = +95.1%, the loss -100%; mean = (3 x 0.951 - 1) / 4
    assert r.mean_bet_return == pytest.approx((3 * 19.5 / 20.5 - 1) / 4)
    low, high = r.bet_return_ci95
    assert low < r.mean_bet_return < high and low < 0  # 4 bets can't rule out luck


def test_market_order_delay_is_added_to_ours():
    mk = {YES: market(YES, seconds_delay=1.0), NO: market(NO)}
    # A trade 2 s after the leader would suit a 2 s copier, but with the market's
    # 1 s delay our order only reaches the book at 3 s.
    ev = buy(0.40, rows=[(2, BUY, 500, 0.40), (4, BUY, 500, 0.41)])
    c = simulate([ev], mk, {}, {}, PaperConfig(skip_delayed_markets=False), [2.0], 60.0,
                 end_ts=T0 + 10**6)[1].copies[0]
    assert c.avg_price == pytest.approx(0.41)


def test_evaluate_entry_is_the_first_buy_even_if_filtered():
    rows = [(4, BUY, 500, 0.50)]
    first = buy(0.99, rows=rows, tx="0x1")  # out of the price range
    later = buy(0.50, dt=10, rows=rows, tx="0x2")  # a top-up must not become the entry
    r = ev_run([first, later], markets={YES: market(YES), NO: market(NO)})["2s"]
    assert r.buys_copied == 0
    assert r.skip_reasons == {"price_out_of_range": 1, "repeat_buy_same_market": 1}



def test_long_shots_carrying_the_average_are_exposed():
    """19 losses and one 4c long shot that pays 25x: the average looks positive,
    the median and the trimmed average show there's no edge without that one bet."""
    mk = many_markets(20)
    events, finals = [], {}
    for i in range(20):
        price = 0.04 if i == 0 else 0.50
        events.append(buy(price, shares=1000, dt=i, rows=[(4, BUY, 500, price)], token=f"y{i}", tx=f"0x{i}"))
        finals[f"y{i}"] = 1.0 if i == 0 else 0.0
    r = ev_run(events, finals=finals, markets=mk)["shadow"]
    assert r.mean_bet_return > 0  # one 25x win outweighs 19 losses
    assert r.median_bet_return < -0.9
    assert r.trimmed_bet_return < -0.9 and r.trimmed_bet_return_ci95[1] < 0
    assert r.top_bets_pnl > 300
