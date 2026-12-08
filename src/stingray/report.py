"""Summaries of paper-trading results."""

from __future__ import annotations

import statistics
import time
from datetime import UTC, datetime
from typing import Any

from .store import EPS, Store


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    idx = min(len(values) - 1, max(0, round(q * (len(values) - 1))))
    return values[idx]


def _fmt(v: float | None, spec: str = ".2f", suffix: str = "") -> str:
    return "-" if v is None else f"{v:{spec}}{suffix}"


def book_summary(store: Store, book: str) -> dict[str, Any]:
    acct = store.q1("SELECT * FROM accounts WHERE book = ?", (book,))
    if acct is None:
        return {}
    value = cost = 0.0
    for p in store.open_positions(book):
        mark = store.mark(p["token_id"])
        value += p["shares"] * (mark if mark is not None else p["cost_basis"] / p["shares"])
        cost += p["cost_basis"]
    realized = store.q1(
        "SELECT COALESCE(SUM(realized_pnl), 0) AS r FROM positions WHERE book = ?", (book,)
    )["r"]
    fees = store.q1("SELECT COALESCE(SUM(fee_usd), 0) AS f FROM orders WHERE book = ?",
                    (book,))["f"]
    equity = acct["cash"] + value
    return dict(
        book=book, starting_cash=acct["starting_cash"], cash=acct["cash"], position_value=value,
        equity=equity, pnl=equity - acct["starting_cash"],
        return_pct=(equity / acct["starting_cash"] - 1) if acct["starting_cash"] else 0.0,
        realized=realized, unrealized=value - cost, fees=fees,
    )


# Trades first seen later than this after their block were recovered by the
# catch-up scan after a restart, not detected live; they'd distort speed stats.
LIVE_DETECTION_S = 60.0


def build_report(store: Store) -> dict[str, Any]:
    first = store.q1("SELECT MIN(detected_at) AS t FROM leader_trades")["t"]
    lt_counts = {r["side"]: r["n"] for r in store.q(
        "SELECT side, COUNT(*) AS n FROM leader_trades GROUP BY side")}
    books = {b: book_summary(store, b) for b in ("shadow", "paper")}

    all_lags = [r["v"] for r in store.q(
        "SELECT detected_at - block_ts AS v FROM leader_trades")]
    detect = [v for v in all_lags if v <= LIVE_DETECTION_S]
    total = [r["v"] for r in store.q(
        "SELECT total_lag_s AS v FROM orders WHERE book = 'paper' "
        "AND status IN ('filled', 'partial')")]
    buy_slip = [r["v"] * 100 for r in store.q(
        "SELECT avg_price - leader_price AS v FROM orders WHERE book = 'paper' AND side = 'BUY' "
        "AND status IN ('filled', 'partial')")]
    sell_slip = [r["v"] * 100 for r in store.q(
        "SELECT leader_price - avg_price AS v FROM orders WHERE book = 'paper' AND side = 'SELL' "
        "AND status IN ('filled', 'partial')")]
    statuses = {(r["book"], r["status"]): r["n"] for r in store.q(
        "SELECT book, status, COUNT(*) AS n FROM orders GROUP BY book, status")}
    skips = [dict(r) for r in store.q(
        "SELECT skip_reason AS reason, "
        "SUM(book = 'shadow') AS shadow, SUM(book = 'paper') AS paper "
        "FROM orders WHERE status = 'skipped' GROUP BY skip_reason ORDER BY paper DESC")]

    per_leader = []
    for ldr in store.q("SELECT address, label, enabled FROM leaders ORDER BY added_at"):
        a = ldr["address"]
        row: dict[str, Any] = dict(address=a, label=ldr["label"], enabled=bool(ldr["enabled"]))
        row["trades"] = store.q1("SELECT COUNT(*) AS n FROM leader_trades WHERE leader = ?",
                                 (a,))["n"]
        for book in ("shadow", "paper"):
            row[f"{book}_copied"] = store.q1(
                "SELECT COUNT(*) AS n FROM orders WHERE book = ? AND leader = ? "
                "AND status IN ('filled', 'partial')", (book, a))["n"]
            pnl = 0.0
            for p in store.q("SELECT * FROM positions WHERE book = ? AND leader = ?", (book, a)):
                pnl += p["realized_pnl"]
                if p["shares"] > EPS:
                    mark = store.mark(p["token_id"])
                    if mark is not None:
                        pnl += p["shares"] * mark - p["cost_basis"]
            row[f"{book}_pnl"] = pnl
        per_leader.append(row)

    return dict(
        generated_at=time.time(), first_trade_at=first, leader_trades=lt_counts, books=books,
        detect_lag_s=dict(p50=_pct(detect, 0.5), p90=_pct(detect, 0.9),
                          max=max(detect) if detect else None, n=len(detect),
                          recovered=len(all_lags) - len(detect)),
        fill_lag_s=dict(p50=_pct(total, 0.5), p90=_pct(total, 0.9), n=len(total)),
        buy_slippage_cents=dict(mean=statistics.fmean(buy_slip) if buy_slip else None,
                                p50=_pct(buy_slip, 0.5), p90=_pct(buy_slip, 0.9), n=len(buy_slip)),
        sell_slippage_cents=dict(mean=statistics.fmean(sell_slip) if sell_slip else None,
                                 p50=_pct(sell_slip, 0.5), p90=_pct(sell_slip, 0.9),
                                 n=len(sell_slip)),
        statuses={f"{b}:{s}": n for (b, s), n in statuses.items()},
        skips=skips,
        per_leader=per_leader,
    )


def format_report(r: dict[str, Any], store: Store) -> str:
    out: list[str] = []
    since = (datetime.fromtimestamp(r["first_trade_at"], UTC).strftime("%Y-%m-%d %H:%M UTC")
             if r["first_trade_at"] else "-")
    lt = r["leader_trades"]
    out.append(f"STINGRAY paper report   first leader trade: {since}")
    out.append(f"Leader trades seen: {lt.get('BUY', 0)} buys, {lt.get('SELL', 0)} sells")
    out.append("")
    out.append(f"{'book':<8}{'cash':>11}{'positions':>11}{'equity':>11}{'pnl':>10}{'return':>8}"
               f"{'realized':>10}{'unreal.':>10}{'fees':>8}")
    for b in r["books"].values():
        if not b:
            continue
        out.append(f"{b['book']:<8}{b['cash']:>11,.2f}{b['position_value']:>11,.2f}"
                   f"{b['equity']:>11,.2f}{b['pnl']:>10,.2f}{b['return_pct']:>8.2%}"
                   f"{b['realized']:>10,.2f}{b['unrealized']:>10,.2f}{b['fees']:>8,.2f}")
    sp, pp = r["books"].get("shadow", {}), r["books"].get("paper", {})
    if sp and pp:
        out.append(f"Cost of copying (paper pnl - shadow pnl): {pp['pnl'] - sp['pnl']:+,.2f}")
    out.append("  shadow = filled instantly at the leader's price; paper = realistic copy "
               "(latency, live book, slippage cap, fees)")
    out.append("")
    d, f = r["detect_lag_s"], r["fill_lag_s"]
    out.append(f"Detection lag (block -> seen):  p50 {_fmt(d['p50'], '.1f', 's')}  "
               f"p90 {_fmt(d['p90'], '.1f', 's')}  max {_fmt(d['max'], '.1f', 's')}  (n={d['n']})"
               + (f"  [{d['recovered']} recovered after restarts]" if d["recovered"] else ""))
    out.append(f"Fill lag (block -> paper fill): p50 {_fmt(f['p50'], '.1f', 's')}  "
               f"p90 {_fmt(f['p90'], '.1f', 's')}  (n={f['n']})")
    bs, ss = r["buy_slippage_cents"], r["sell_slippage_cents"]
    out.append(f"Buy slippage vs leader:  mean {_fmt(bs['mean'], '.2f', 'c')}  "
               f"p50 {_fmt(bs['p50'], '.2f', 'c')}  p90 {_fmt(bs['p90'], '.2f', 'c')}  (n={bs['n']})")
    out.append(f"Sell slippage vs leader: mean {_fmt(ss['mean'], '.2f', 'c')}  "
               f"p50 {_fmt(ss['p50'], '.2f', 'c')}  p90 {_fmt(ss['p90'], '.2f', 'c')}  (n={ss['n']})")
    out.append("")
    st = r["statuses"]
    out.append("Orders: " + ", ".join(f"{k}={v}" for k, v in sorted(st.items())) if st
               else "Orders: none yet")
    if r["skips"]:
        out.append(f"  {'skip reason':<26}{'shadow':>8}{'paper':>8}")
        for s in r["skips"]:
            out.append(f"  {s['reason'] or '?':<26}{s['shadow']:>8}{s['paper']:>8}")
    out.append("")
    out.append(f"{'leader':<44}{'label':<16}{'trades':>7}{'copied':>8}{'paper pnl':>11}"
               f"{'shadow pnl':>12}")
    for l in r["per_leader"]:
        flag = "" if l["enabled"] else " (off)"
        out.append(f"{l['address'] + flag:<44}{(l['label'] or '')[:15]:<16}{l['trades']:>7}"
                   f"{l['paper_copied']:>8}{l['paper_pnl']:>11,.2f}{l['shadow_pnl']:>12,.2f}")
    positions = store.open_positions("paper")
    if positions:
        out.append("")
        out.append("Open paper positions:")
        for p in positions:
            m = store.get_market(p["token_id"])
            mark = store.mark(p["token_id"])
            avg = p["cost_basis"] / p["shares"]
            title = f"{(m.title or '')[:48]} [{m.outcome}]" if m else p["token_id"][:16]
            unreal = (p["shares"] * mark - p["cost_basis"]) if mark is not None else None
            out.append(f"  {title:<60} {p['shares']:>9.2f} sh @ {avg:.3f}  mark "
                       f"{_fmt(mark, '.3f')}  unreal {_fmt(unreal, '+.2f')}")
    return "\n".join(out)
