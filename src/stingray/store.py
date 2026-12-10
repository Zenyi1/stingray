"""SQLite persistence. All database access goes through this module."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any, Iterator

from .models import Fill, LeaderTrade, MarketInfo

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS leaders (
    address TEXT PRIMARY KEY,          -- lowercase 0x address
    label TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    added_at REAL NOT NULL,
    notes TEXT,
    score_json TEXT
);

-- Raw OrderFilled events where a followed leader is the order's maker.
CREATE TABLE IF NOT EXISTS fills (
    tx_hash TEXT NOT NULL,
    log_index INTEGER NOT NULL,
    block_number INTEGER NOT NULL,
    block_ts INTEGER NOT NULL,
    exchange TEXT NOT NULL,
    order_hash TEXT NOT NULL,
    maker TEXT NOT NULL,
    taker TEXT NOT NULL,
    side TEXT NOT NULL,
    token_id TEXT NOT NULL,
    maker_amount INTEGER NOT NULL,
    taker_amount INTEGER NOT NULL,
    fee INTEGER NOT NULL,
    removed INTEGER NOT NULL DEFAULT 0,
    seen_at REAL NOT NULL,
    PRIMARY KEY (tx_hash, log_index)
);

CREATE TABLE IF NOT EXISTS leader_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tx_hash TEXT NOT NULL,
    leader TEXT NOT NULL,
    token_id TEXT NOT NULL,
    side TEXT NOT NULL,
    shares REAL NOT NULL,
    usdc REAL NOT NULL,
    price REAL NOT NULL,
    fee REAL NOT NULL,
    block_number INTEGER NOT NULL,
    block_ts INTEGER NOT NULL,
    detected_at REAL NOT NULL,
    first_log_index INTEGER NOT NULL,
    exchange TEXT NOT NULL,
    UNIQUE (tx_hash, leader, token_id, side, first_log_index)
);

CREATE TABLE IF NOT EXISTS markets (
    token_id TEXT PRIMARY KEY,
    data TEXT NOT NULL,                -- MarketInfo as JSON
    updated_at REAL NOT NULL
);

-- book = 'paper' (realistic: latency, live book, slippage cap, fees)
--      | 'shadow' (ideal: filled at the leader's exact price, same sizing)
CREATE TABLE IF NOT EXISTS accounts (
    book TEXT PRIMARY KEY,
    starting_cash REAL NOT NULL,
    cash REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    book TEXT NOT NULL,
    leader_trade_id INTEGER NOT NULL REFERENCES leader_trades(id),
    leader TEXT NOT NULL,
    token_id TEXT NOT NULL,
    condition_id TEXT,
    side TEXT NOT NULL,
    status TEXT NOT NULL,              -- filled | partial | skipped
    skip_reason TEXT,
    target_usd REAL,
    target_shares REAL,
    limit_price REAL,
    leader_price REAL NOT NULL,
    filled_shares REAL NOT NULL DEFAULT 0,
    avg_price REAL,
    gross_usd REAL NOT NULL DEFAULT 0, -- shares * price, before fees
    fee_usd REAL NOT NULL DEFAULT 0,
    realized_pnl REAL,                 -- sells only
    best_price REAL,                   -- best ask (buy) / bid (sell) when simulated
    detect_lag_s REAL,                 -- detected_at - block_ts
    total_lag_s REAL,                  -- simulated fill time - block_ts
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS orders_book_leader ON orders(book, leader, created_at);

CREATE TABLE IF NOT EXISTS positions (
    book TEXT NOT NULL,
    leader TEXT NOT NULL,
    token_id TEXT NOT NULL,
    condition_id TEXT,
    shares REAL NOT NULL DEFAULT 0,
    cost_basis REAL NOT NULL DEFAULT 0,  -- USDC paid incl. buy fees, for shares still held
    realized_pnl REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (book, leader, token_id)
);

-- Leader inventory accumulated while we followed them: used to size proportional sells.
CREATE TABLE IF NOT EXISTS leader_positions (
    leader TEXT NOT NULL,
    token_id TEXT NOT NULL,
    shares REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (leader, token_id)
);

CREATE TABLE IF NOT EXISTS settlements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    book TEXT NOT NULL,
    leader TEXT NOT NULL,
    token_id TEXT NOT NULL,
    shares REAL NOT NULL,
    final_price REAL NOT NULL,
    payout REAL NOT NULL,
    realized_pnl REAL NOT NULL,
    settled_at REAL NOT NULL
);

-- Cached wallet classifications, per leaderboard window.
CREATE TABLE IF NOT EXISTS wallet_scores (
    wallet TEXT NOT NULL,
    period TEXT NOT NULL,
    data TEXT NOT NULL,
    scanned_at REAL NOT NULL,
    PRIMARY KEY (wallet, period)
);

-- Backtest inputs fetched from Polygon, cached so re-runs don't refetch.
-- One row per leader transaction: its block, exact fills and the real taker
-- trades in the blocks that followed (JSON).
CREATE TABLE IF NOT EXISTS bt_tx (
    tx_hash TEXT PRIMARY KEY,
    to_block INTEGER NOT NULL,       -- last block of the following trades we fetched
    data TEXT NOT NULL
);

-- Latest backtest result per wallet and mode ("rules" or "evaluate").
-- Replaces the earlier single-mode `backtests` cache.
DROP TABLE IF EXISTS backtests;
CREATE TABLE IF NOT EXISTS backtest_results (
    wallet TEXT NOT NULL,
    mode TEXT NOT NULL,
    created_at REAL NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (wallet, mode)
);

CREATE TABLE IF NOT EXISTS marks (
    token_id TEXT PRIMARY KEY,
    price REAL NOT NULL,
    updated_at REAL NOT NULL
);
"""

BOOKS = ("paper", "shadow")
EPS = 1e-9


class Store:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self._depth = 0

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """Run several statements atomically. Nested calls join the outer transaction."""
        if self._depth == 0:
            self.conn.execute("BEGIN IMMEDIATE")
        self._depth += 1
        try:
            yield self.conn
        except BaseException:
            self._depth -= 1
            if self._depth == 0:
                self.conn.execute("ROLLBACK")
            raise
        else:
            self._depth -= 1
            if self._depth == 0:
                self.conn.execute("COMMIT")

    def q(self, sql: str, params: Any = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def q1(self, sql: str, params: Any = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    # -- meta -------------------------------------------------------------

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.q1("SELECT value FROM meta WHERE key = ?", (key,))
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    # -- leaders ----------------------------------------------------------

    def upsert_leader(
        self,
        address: str,
        label: str | None = None,
        enabled: bool = True,
        notes: str | None = None,
        score: dict[str, Any] | None = None,
    ) -> None:
        self.conn.execute(
            """INSERT INTO leaders(address, label, enabled, added_at, notes, score_json)
               VALUES(?, ?, ?, ?, ?, ?)
               ON CONFLICT(address) DO UPDATE SET
                 label = COALESCE(excluded.label, leaders.label),
                 enabled = excluded.enabled,
                 notes = COALESCE(excluded.notes, leaders.notes),
                 score_json = COALESCE(excluded.score_json, leaders.score_json)""",
            (
                address.lower(),
                label,
                int(enabled),
                time.time(),
                notes,
                json.dumps(score) if score is not None else None,
            ),
        )

    def seed_leaders(self, addresses: list[str]) -> int:
        """Follow these wallets once. Never touches leaders already known."""
        if self.get_meta("leaders_seeded") is not None:
            seeded = set(self.get_meta("leaders_seeded", "").split(","))
        else:
            seeded = set()
        added = 0
        for address in addresses:
            a = address.lower()
            if a in seeded:
                continue
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO leaders(address, enabled, added_at, notes) "
                "VALUES(?, 1, ?, 'config')",
                (a, time.time()),
            )
            added += cur.rowcount
            seeded.add(a)
        self.set_meta("leaders_seeded", ",".join(sorted(seeded - {""})))
        return added

    def remove_leader(self, address: str) -> bool:
        cur = self.conn.execute("DELETE FROM leaders WHERE address = ?", (address.lower(),))
        return cur.rowcount > 0

    def set_leader_enabled(self, address: str, enabled: bool) -> bool:
        cur = self.conn.execute(
            "UPDATE leaders SET enabled = ? WHERE address = ?", (int(enabled), address.lower())
        )
        return cur.rowcount > 0

    def list_leaders(self, enabled_only: bool = False) -> list[sqlite3.Row]:
        sql = "SELECT * FROM leaders"
        if enabled_only:
            sql += " WHERE enabled = 1"
        return self.q(sql + " ORDER BY added_at")

    def enabled_leader_addresses(self) -> set[str]:
        return {r["address"] for r in self.list_leaders(enabled_only=True)}

    def watched_leader_addresses(self) -> set[str]:
        """Enabled leaders, plus unfollowed ones we still hold copied positions from
        (their exits must still be mirrored)."""
        held = {r["leader"] for r in self.q(
            "SELECT DISTINCT leader FROM positions WHERE shares > ?", (EPS,))}
        return self.enabled_leader_addresses() | held

    # -- fills & leader trades -------------------------------------------

    def insert_fill(self, fill: Fill, seen_at: float) -> bool:
        """Store a raw fill. Returns False if we had already seen it."""
        cur = self.conn.execute(
            """INSERT OR IGNORE INTO fills(tx_hash, log_index, block_number, block_ts, exchange,
                 order_hash, maker, taker, side, token_id, maker_amount, taker_amount, fee,
                 removed, seen_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                fill.tx_hash,
                fill.log_index,
                fill.block_number,
                fill.block_ts,
                fill.exchange,
                fill.order_hash,
                fill.maker,
                fill.taker,
                fill.side,
                fill.token_id,
                fill.maker_amount,
                fill.taker_amount,
                fill.fee,
                int(fill.removed),
                seen_at,
            ),
        )
        return cur.rowcount > 0

    def mark_fill_removed(self, tx_hash: str, log_index: int) -> None:
        self.conn.execute(
            "UPDATE fills SET removed = 1 WHERE tx_hash = ? AND log_index = ?", (tx_hash, log_index)
        )

    def insert_leader_trade(self, lt: LeaderTrade) -> int | None:
        cur = self.conn.execute(
            """INSERT OR IGNORE INTO leader_trades(tx_hash, leader, token_id, side, shares, usdc,
                 price, fee, block_number, block_ts, detected_at, first_log_index, exchange)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                lt.tx_hash,
                lt.leader,
                lt.token_id,
                lt.side,
                lt.shares,
                lt.usdc,
                lt.price,
                lt.fee,
                lt.block_number,
                lt.block_ts,
                lt.detected_at,
                lt.first_log_index,
                lt.exchange,
            ),
        )
        return cur.lastrowid if cur.rowcount > 0 else None

    # -- markets ----------------------------------------------------------

    def get_market(self, token_id: str) -> MarketInfo | None:
        row = self.q1("SELECT data FROM markets WHERE token_id = ?", (token_id,))
        return MarketInfo(**json.loads(row["data"])) if row else None

    def upsert_market(self, info: MarketInfo) -> None:
        self.conn.execute(
            "INSERT INTO markets(token_id, data, updated_at) VALUES(?, ?, ?) "
            "ON CONFLICT(token_id) DO UPDATE SET data = excluded.data, "
            "updated_at = excluded.updated_at",
            (info.token_id, json.dumps(asdict(info)), info.updated_at),
        )

    # -- accounts ---------------------------------------------------------

    def ensure_accounts(self, starting_cash: float) -> None:
        for book in BOOKS:
            self.conn.execute(
                "INSERT OR IGNORE INTO accounts(book, starting_cash, cash) VALUES(?, ?, ?)",
                (book, starting_cash, starting_cash),
            )

    def cash(self, book: str) -> float:
        row = self.q1("SELECT cash FROM accounts WHERE book = ?", (book,))
        if row is None:
            raise KeyError(f"no account for book {book!r}; run `stingray init`")
        return row["cash"]

    def _add_cash(self, book: str, delta: float) -> None:
        self.conn.execute("UPDATE accounts SET cash = cash + ? WHERE book = ?", (delta, book))

    # -- positions --------------------------------------------------------

    def position(self, book: str, leader: str, token_id: str) -> sqlite3.Row | None:
        return self.q1(
            "SELECT * FROM positions WHERE book = ? AND leader = ? AND token_id = ?",
            (book, leader, token_id),
        )

    def condition_exposure(self, book: str, condition_id: str) -> float:
        """Cost basis currently held in one market across all leaders."""
        row = self.q1(
            "SELECT COALESCE(SUM(cost_basis), 0) AS c FROM positions "
            "WHERE book = ? AND condition_id = ? AND shares > ?",
            (book, condition_id, EPS),
        )
        return row["c"] if row else 0.0

    def holds_token(self, book: str, token_id: str) -> bool:
        row = self.q1(
            "SELECT 1 FROM positions WHERE book = ? AND token_id = ? AND shares > ? LIMIT 1",
            (book, token_id, EPS),
        )
        return row is not None

    def buys_since(self, book: str, leader: str, since: float) -> int:
        row = self.q1(
            "SELECT COUNT(*) AS n FROM orders WHERE book = ? AND leader = ? AND side = 'BUY' "
            "AND status IN ('filled', 'partial') AND created_at >= ?",
            (book, leader, since),
        )
        return row["n"] if row else 0

    def apply_buy(
        self,
        book: str,
        leader: str,
        token_id: str,
        condition_id: str | None,
        shares: float,
        gross_usd: float,
        fee_usd: float,
    ) -> None:
        cost = gross_usd + fee_usd
        now = time.time()
        with self.tx():
            self.conn.execute(
                """INSERT INTO positions(book, leader, token_id, condition_id, shares, cost_basis,
                     realized_pnl, updated_at)
                   VALUES(?, ?, ?, ?, ?, ?, 0, ?)
                   ON CONFLICT(book, leader, token_id) DO UPDATE SET
                     shares = positions.shares + excluded.shares,
                     cost_basis = positions.cost_basis + excluded.cost_basis,
                     condition_id = COALESCE(positions.condition_id, excluded.condition_id),
                     updated_at = excluded.updated_at""",
                (book, leader, token_id, condition_id, shares, cost, now),
            )
            self._add_cash(book, -cost)

    def apply_sell(
        self, book: str, leader: str, token_id: str, shares: float, gross_usd: float, fee_usd: float
    ) -> float:
        """Reduce a position at average cost. Returns realized PnL for this sale."""
        with self.tx():
            pos = self.position(book, leader, token_id)
            if pos is None or pos["shares"] <= EPS:
                raise ValueError("sell without position")
            shares = min(shares, pos["shares"])
            cost_out = pos["cost_basis"] * (shares / pos["shares"])
            proceeds = gross_usd - fee_usd
            pnl = proceeds - cost_out
            remaining = pos["shares"] - shares
            self.conn.execute(
                """UPDATE positions SET shares = ?, cost_basis = ?, realized_pnl = realized_pnl + ?,
                     updated_at = ? WHERE book = ? AND leader = ? AND token_id = ?""",
                (
                    remaining if remaining > EPS else 0.0,
                    pos["cost_basis"] - cost_out if remaining > EPS else 0.0,
                    pnl,
                    time.time(),
                    book,
                    leader,
                    token_id,
                ),
            )
            self._add_cash(book, proceeds)
        return pnl

    def settle_position(self, book: str, leader: str, token_id: str, final_price: float) -> float:
        """Close a position at its resolution price. Returns realized PnL."""
        with self.tx():
            pos = self.position(book, leader, token_id)
            if pos is None or pos["shares"] <= EPS:
                return 0.0
            payout = pos["shares"] * final_price
            pnl = payout - pos["cost_basis"]
            now = time.time()
            self.conn.execute(
                """UPDATE positions SET shares = 0, cost_basis = 0,
                     realized_pnl = realized_pnl + ?, updated_at = ?
                   WHERE book = ? AND leader = ? AND token_id = ?""",
                (pnl, now, book, leader, token_id),
            )
            self.conn.execute(
                """INSERT INTO settlements(book, leader, token_id, shares, final_price, payout,
                     realized_pnl, settled_at) VALUES(?,?,?,?,?,?,?,?)""",
                (book, leader, token_id, pos["shares"], final_price, payout, pnl, now),
            )
            self._add_cash(book, payout)
        return pnl

    def open_positions(self, book: str | None = None) -> list[sqlite3.Row]:
        if book:
            return self.q("SELECT * FROM positions WHERE book = ? AND shares > ?", (book, EPS))
        return self.q("SELECT * FROM positions WHERE shares > ?", (EPS,))

    # -- leader inventory -------------------------------------------------

    def leader_position(self, leader: str, token_id: str) -> float:
        row = self.q1(
            "SELECT shares FROM leader_positions WHERE leader = ? AND token_id = ?",
            (leader, token_id),
        )
        return row["shares"] if row else 0.0

    def add_leader_position(self, leader: str, token_id: str, delta: float) -> None:
        self.conn.execute(
            """INSERT INTO leader_positions(leader, token_id, shares) VALUES(?, ?, MAX(?, 0))
               ON CONFLICT(leader, token_id) DO UPDATE SET
                 shares = MAX(leader_positions.shares + ?, 0)""",
            (leader, token_id, delta, delta),
        )

    # -- orders -----------------------------------------------------------

    def insert_order(self, **fields: Any) -> int:
        fields.setdefault("created_at", time.time())
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        cur = self.conn.execute(
            f"INSERT INTO orders({cols}) VALUES({marks})", tuple(fields.values())
        )
        return int(cur.lastrowid or 0)

    # -- marks ------------------------------------------------------------

    def set_mark(self, token_id: str, price: float) -> None:
        self.conn.execute(
            "INSERT INTO marks(token_id, price, updated_at) VALUES(?, ?, ?) "
            "ON CONFLICT(token_id) DO UPDATE SET price = excluded.price, "
            "updated_at = excluded.updated_at",
            (token_id, price, time.time()),
        )

    def mark(self, token_id: str) -> float | None:
        row = self.q1("SELECT price FROM marks WHERE token_id = ?", (token_id,))
        return row["price"] if row else None
