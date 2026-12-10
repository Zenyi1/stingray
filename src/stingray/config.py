"""Configuration: a YAML file plus a few environment-variable overrides."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any

import yaml

# Polymarket exchange contracts on Polygon that emit OrderFilled.
# Source: https://docs.polymarket.com/resources/contracts
DEFAULT_EXCHANGES = [
    "0xE111180000d2663C0091e4f400237545B87B996B",  # CTF Exchange (CTF / v1 markets)
    "0xe2222d279d744050d28e00520010520000310F59",  # Neg Risk CTF Exchange
    "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa",  # ExchangeV3 (Protocol V2 markets)
]


@dataclass
class ChainConfig:
    rpc_http: str = "https://polygon-bor-rpc.publicnode.com"
    rpc_ws: str | None = "wss://polygon-bor-rpc.publicnode.com"
    exchanges: list[str] = field(default_factory=lambda: list(DEFAULT_EXCHANGES))
    # How often the eth_getLogs safety net polls for blocks the websocket missed.
    poll_interval_s: float = 2.0
    # Max blocks per eth_getLogs call (public RPCs reject wide ranges).
    max_block_range: int = 500
    # How long to wait for more fills from the same transaction before
    # emitting one aggregated leader trade.
    aggregate_window_ms: int = 150


@dataclass
class PaperConfig:
    starting_cash: float = 1000.0
    # "fixed": spend fixed_usd per copied buy.
    # "proportional": spend leader_usd * proportional_ratio.
    sizing_mode: str = "fixed"
    fixed_usd: float = 20.0
    proportional_ratio: float = 0.01
    # Max price we will pay above (buys) / accept below (sells) the leader's price.
    max_slippage: float = 0.02
    # Exits get a wider limit: being stuck in a position the leader dumped is
    # usually worse than a few cents of slippage.
    max_sell_slippage: float = 0.05
    max_usd_per_market: float = 100.0
    max_buys_per_leader_per_day: int = 5
    # Ignore leader buys smaller than this (dust, tests, rebalancing noise).
    min_leader_trade_usd: float = 10.0
    # Simulated time between detecting a trade and our order reaching the book.
    exec_latency_ms: int = 250
    # Sports-style markets hold taker orders for seconds; skip them by default.
    skip_delayed_markets: bool = True
    copy_sells: bool = True
    # Don't copy buys detected more than this long after their block (e.g. while
    # catching up after a restart). Sells are always mirrored.
    max_trade_age_s: float = 60.0
    # Don't copy buys at extreme prices (little upside, fees dominate).
    min_price: float = 0.03
    max_price: float = 0.97


@dataclass
class ScanConfig:
    window: str = "month"  # day | week | month | all
    top: int = 50
    trades_per_wallet: int = 1000
    min_markets: int = 10
    max_trades_per_day: float = 150.0
    max_two_sided_share: float = 0.3
    # Market-maker signal: share of all-time income from liquidity rewards and
    # maker rebates, counted only above min_rewards_usd.
    max_rewards_share: float = 0.2
    min_rewards_usd: float = 10000.0
    max_short_hold_share: float = 0.5
    max_updown_share: float = 0.3
    # Share of a wallet's recent markets that are sports (flagged as caution).
    max_delayed_share: float = 0.5
    max_pnl_concentration: float = 0.5
    min_median_trade_usd: float = 10.0
    # Skip wallets that have gone quiet (e.g. all-time winners who stopped trading).
    max_days_inactive: float = 14.0
    short_hold_seconds: int = 3600


@dataclass
class BacktestConfig:
    """Replay a wallet's past trades as if we had copied them.

    Sizing and risk rules come from `paper`, so a backtest and the live paper
    run copy the same trades the same way.
    """

    days: int = 30
    # Copy delays to test, in seconds after the leader's trade landed on-chain.
    # Live paper trading measured ~2 s (detection + order); 10 s and 30 s show
    # how fast the edge decays if we're slower.
    latencies_s: list[float] = field(default_factory=lambda: [2.0, 10.0, 30.0])
    # After the copy moment, how long to look for real trades to fill against.
    # No real trade in this window = no fill (we never invent a price).
    fill_window_s: float = 60.0
    # Most leader trades replayed per wallet (newest kept).
    max_trades: int = 400
    # Evaluate mode: one fixed-stake bet per market the leader enters, no caps.
    # It only fetches chain data for the trades it copies, so it can afford
    # a much longer history.
    evaluate_stake_usd: float = 20.0
    evaluate_max_trades: int = 5000
    # Polygon block time, used to turn seconds into a block range.
    block_time_s: float = 2.0


@dataclass
class UiConfig:
    enabled: bool = True
    # Loopback by default. Any other host requires a password.
    host: str = "127.0.0.1"
    port: int = 8080
    password: str | None = None
    leaderboard_top: int = 100
    # Re-analyse leaderboard wallets whose labels are older than this.
    rescan_hours: float = 24.0


@dataclass
class Config:
    db_path: str = "data/stingray.db"
    log_level: str = "INFO"
    # Wallets to follow from the first start, so a fresh deployment needs no
    # shell access. Added once if missing; later `leaders disable/remove` sticks.
    leaders: list[str] = field(default_factory=list)
    # How often to check resolutions and refresh mid-prices for open positions.
    maintenance_interval_s: float = 120.0
    chain: ChainConfig = field(default_factory=ChainConfig)
    paper: PaperConfig = field(default_factory=PaperConfig)
    scan: ScanConfig = field(default_factory=ScanConfig)
    backtest: BacktestConfig = field(default_factory=BacktestConfig)
    ui: UiConfig = field(default_factory=UiConfig)


def _merge(obj: Any, data: dict[str, Any]) -> Any:
    known = {f.name: f for f in fields(obj)}
    for key, value in data.items():
        if key not in known:
            raise ValueError(f"unknown config key: {key}")
        current = getattr(obj, key)
        if is_dataclass(current) and isinstance(value, dict):
            _merge(current, value)
        else:
            setattr(obj, key, value)
    return obj


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    cfg = Config()
    path = path or os.environ.get("STINGRAY_CONFIG")
    if path is None and Path("config.yaml").exists():
        path = "config.yaml"
    if path is not None:
        with open(path) as fh:
            data = yaml.safe_load(fh) or {}
        _merge(cfg, data)

    # Environment overrides, handy for containers.
    if v := os.environ.get("STINGRAY_DB"):
        cfg.db_path = v
    if v := os.environ.get("STINGRAY_RPC_HTTP"):
        cfg.chain.rpc_http = v
    if v := os.environ.get("STINGRAY_RPC_WS"):
        cfg.chain.rpc_ws = v
    if v := os.environ.get("STINGRAY_LOG_LEVEL"):
        cfg.log_level = v
    if v := os.environ.get("STINGRAY_UI_HOST"):
        cfg.ui.host = v
    if v := os.environ.get("STINGRAY_UI_PORT") or os.environ.get("PORT"):
        cfg.ui.port = int(v)
    if v := os.environ.get("STINGRAY_UI_PASSWORD"):
        cfg.ui.password = v
    if v := os.environ.get("STINGRAY_LEADERS"):
        cfg.leaders = [a.strip() for a in v.replace(",", " ").split() if a.strip()]

    bad = [a for a in cfg.leaders if not re.fullmatch(r"0x[0-9a-fA-F]{40}", a)]
    if bad:
        raise ValueError(f"leaders must be 0x wallet addresses, got: {bad}")

    if cfg.paper.sizing_mode not in ("fixed", "proportional"):
        raise ValueError("paper.sizing_mode must be 'fixed' or 'proportional'")
    return cfg
