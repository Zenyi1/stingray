import pytest

from stingray.store import Store

L = "0xleader"
TOK = "111"


@pytest.fixture
def store():
    s = Store(":memory:")
    s.ensure_accounts(1000.0)
    yield s
    s.close()


def test_buy_then_partial_sell_realizes_average_cost(store):
    store.apply_buy("paper", L, TOK, "cond", shares=40, gross_usd=20.0, fee_usd=0.5)
    assert store.cash("paper") == pytest.approx(979.5)
    assert store.condition_exposure("paper", "cond") == pytest.approx(20.5)

    pnl = store.apply_sell("paper", L, TOK, shares=10, gross_usd=6.0, fee_usd=0.1)
    # cost out = 20.5 * 10/40 = 5.125; proceeds 5.9
    assert pnl == pytest.approx(5.9 - 5.125)
    pos = store.position("paper", L, TOK)
    assert pos["shares"] == pytest.approx(30)
    assert pos["cost_basis"] == pytest.approx(20.5 - 5.125)
    assert store.cash("paper") == pytest.approx(979.5 + 5.9)


def test_settlement_pays_final_price(store):
    store.apply_buy("shadow", L, TOK, "cond", shares=50, gross_usd=20.0, fee_usd=0.0)
    pnl = store.settle_position("shadow", L, TOK, 1.0)
    assert pnl == pytest.approx(30.0)
    assert store.cash("shadow") == pytest.approx(1030.0)
    assert store.open_positions("shadow") == []
    assert store.settle_position("shadow", L, TOK, 1.0) == 0.0  # idempotent


def test_books_are_independent(store):
    store.apply_buy("paper", L, TOK, "cond", shares=10, gross_usd=5.0, fee_usd=0.0)
    assert store.cash("shadow") == 1000.0
    assert store.holds_token("paper", TOK)
    assert not store.holds_token("shadow", TOK)


def test_leader_position_never_negative(store):
    store.add_leader_position(L, TOK, 10)
    store.add_leader_position(L, TOK, -25)
    assert store.leader_position(L, TOK) == 0.0


def test_fill_dedupe(store):
    import json
    from pathlib import Path

    from stingray.chain import decode_order_filled

    log = json.loads((Path(__file__).parent / "fixtures" / "order_filled_logs.json").read_text())[0]
    fill = decode_order_filled(log)
    assert store.insert_fill(fill, 1.0) is True
    assert store.insert_fill(fill, 2.0) is False


def test_failed_transaction_rolls_back(store):
    with pytest.raises(ValueError):
        store.apply_sell("paper", L, TOK, shares=1, gross_usd=1.0, fee_usd=0.0)
    assert store.cash("paper") == 1000.0


def test_seed_leaders_adds_once_and_respects_removal(store):
    a, b = "0x" + "a" * 40, "0x" + "B" * 40
    assert store.seed_leaders([a, b]) == 2
    assert store.enabled_leader_addresses() == {a, b.lower()}
    store.remove_leader(a)
    assert store.seed_leaders([a, b]) == 0  # a stays removed after a restart
    assert store.enabled_leader_addresses() == {b.lower()}


def test_report_separates_recovered_trades_from_live_lag(store):
    from stingray.models import LeaderTrade
    from stingray.report import build_report

    def lt(tx, lag):
        return LeaderTrade(tx_hash=tx, leader=L, token_id=TOK, side="BUY", shares=1, usdc=0.5,
                           fee=0, block_number=1, block_ts=1000, detected_at=1000 + lag,
                           first_log_index=0, exchange="0x")

    for i, lag in enumerate([0.5, 0.7, 1.0, 400.0]):
        store.insert_leader_trade(lt(f"0x{i}", lag))
    d = build_report(store)["detect_lag_s"]
    assert d["n"] == 3 and d["recovered"] == 1 and d["max"] == 1.0
