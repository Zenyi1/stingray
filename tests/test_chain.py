import asyncio
import json
from pathlib import Path

from stingray.chain import (
    ORDER_FILLED_TOPIC,
    FillAggregator,
    address_topic,
    decode_order_filled,
    topic_address,
)
from stingray.models import BUY, SELL

LOGS = json.loads((Path(__file__).parent / "fixtures" / "order_filled_logs.json").read_text())
LEADER = "0xad5353afe30c2da57709e2704ef3ccdcf67eef24"
EXCHANGE_V3 = "0xe3333700ca9d93003f00f0f71f8515005f6c00aa"


def test_topic_matches_event_signature():
    from eth_utils import keccak

    sig = "OrderFilled(bytes32,address,address,uint8,uint256,uint256,uint256,uint256,bytes32,bytes32)"
    assert "0x" + keccak(text=sig).hex() == ORDER_FILLED_TOPIC


def test_address_topic_roundtrip():
    assert topic_address(address_topic(LEADER.upper().replace("0X", "0x"))) == LEADER


def test_decode_resting_order_fill():
    # Leader's resting BUY: 20 shares for $3.00 (price 0.15), as reported by the Data API.
    fill = decode_order_filled(LOGS[0])
    assert fill is not None
    assert fill.maker == LEADER
    assert fill.side == BUY
    assert fill.exchange == EXCHANGE_V3
    assert fill.shares == 20.0
    assert fill.usdc == 3.0
    assert fill.fee == 0
    assert fill.block_ts > 1_700_000_000
    assert fill.token_id.startswith("133679032165")


def test_decode_taker_summary_fill():
    # The aggressive order's own fill: taker field is the exchange contract.
    fill = decode_order_filled(LOGS[1])
    assert fill is not None
    assert fill.taker == EXCHANGE_V3
    assert fill.side == SELL
    assert fill.shares == 20.0 and fill.usdc == 3.0
    assert fill.fee == 25500  # 0.0255 USDC = 20 * 0.01 * 0.15 * 0.85


def test_decode_ignores_other_events():
    other = dict(LOGS[0], topics=["0x" + "11" * 32] + LOGS[0]["topics"][1:])
    assert decode_order_filled(other) is None


def _fill(log_index, shares_raw, usdc_raw):
    entry = dict(LOGS[0])
    data = entry["data"][2:]
    words = [data[i : i + 64] for i in range(0, len(data), 64)]
    words[2] = f"{usdc_raw:064x}"
    words[3] = f"{shares_raw:064x}"
    entry["data"] = "0x" + "".join(words)
    entry["logIndex"] = hex(log_index)
    return decode_order_filled(entry)


async def test_aggregator_merges_fills_in_one_tx():
    out = []
    agg = FillAggregator(0.05, out.append)
    agg.add(_fill(5, 10_000_000, 4_000_000), seen_at=100.0)
    agg.add(_fill(3, 5_000_000, 2_500_000), seen_at=100.2)
    assert out == []
    await asyncio.sleep(0.1)
    assert len(out) == 1
    t = out[0]
    assert t.shares == 15.0 and t.usdc == 6.5
    assert abs(t.price - 6.5 / 15) < 1e-12
    assert t.first_log_index == 3
    assert t.detected_at == 100.0


def test_aggregator_without_window_emits_immediately():
    out = []
    agg = FillAggregator(0, out.append)
    agg.add(_fill(1, 1_000_000, 500_000), seen_at=1.0)
    assert len(out) == 1
