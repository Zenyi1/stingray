import pytest

from stingray.models import taker_fee
from stingray.sim import round_to_tick, simulate_buy, simulate_sell

ASKS = [(0.52, 10), (0.50, 20), (0.55, 100)]  # unsorted on purpose
BIDS = [(0.47, 10), (0.49, 20), (0.40, 100)]


def test_fee_matches_docs_table():
    # docs: 100 shares at $0.50 with rate 0.05 -> $1.25; at $0.30 -> $1.05
    assert taker_fee(100, 0.5, 0.05) == pytest.approx(1.25)
    assert taker_fee(100, 0.3, 0.05) == pytest.approx(1.05)
    assert taker_fee(100, 0.5, 0.0) == 0.0


def test_buy_walks_cheapest_first_within_budget():
    fill = simulate_buy(ASKS, limit_price=0.55, budget_usd=12.0)
    assert fill.best_price == 0.50
    assert fill.levels[0] == (0.50, 20)
    assert fill.gross_usd <= 12.0 + 1e-9
    assert fill.shares == pytest.approx(20 + 3.84)  # $2 left at 0.52 -> 3.84 shares


def test_buy_respects_limit():
    fill = simulate_buy(ASKS, limit_price=0.51, budget_usd=1000)
    assert fill.shares == 20 and fill.avg_price == pytest.approx(0.50)


def test_buy_nothing_within_limit():
    fill = simulate_buy(ASKS, limit_price=0.45, budget_usd=100)
    assert fill.shares == 0 and fill.avg_price is None and fill.best_price == 0.50


def test_sell_walks_best_bid_first():
    fill = simulate_sell(BIDS, limit_price=0.45, shares=25)
    assert fill.levels == [(0.49, 20), (0.47, 5)]
    assert fill.gross_usd == pytest.approx(20 * 0.49 + 5 * 0.47)


def test_sell_respects_limit():
    fill = simulate_sell(BIDS, limit_price=0.48, shares=100)
    assert fill.shares == 20


def test_fee_per_level():
    fill = simulate_buy(ASKS, limit_price=0.52, budget_usd=1000)
    expected = taker_fee(20, 0.50, 0.05) + taker_fee(10, 0.52, 0.05)
    assert fill.fee(0.05) == pytest.approx(expected)


def test_scaled_trims_worst_levels():
    fill = simulate_buy(ASKS, limit_price=0.55, budget_usd=1000)
    small = fill.scaled(10.0)
    assert small.gross_usd <= 10.0 + 1e-9
    assert small.levels == [(0.50, 20)]


def test_round_to_tick():
    assert round_to_tick(0.537, 0.01, up=False) == 0.53
    assert round_to_tick(0.531, 0.01, up=True) == 0.54
    assert round_to_tick(0.53, 0.01, up=True) == 0.53
    assert round_to_tick(0.5374, 0.001, up=False) == 0.537
