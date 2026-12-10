"""Command-line entry point: `stingray <command>`."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import sys

from .config import load_config

ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    for noisy in ("httpx", "httpcore", "websockets"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _store(cfg):  # type: ignore[no-untyped-def]
    from .store import Store

    store = Store(cfg.db_path)
    store.ensure_accounts(cfg.paper.starting_cash)
    return store


def cmd_init(cfg, args) -> int:  # type: ignore[no-untyped-def]
    store = _store(cfg)
    print(f"database ready at {cfg.db_path}; paper and shadow books start with "
          f"${cfg.paper.starting_cash:,.2f}")
    store.close()
    return 0


def cmd_run(cfg, args) -> int:  # type: ignore[no-untyped-def]
    from .app import run

    try:
        asyncio.run(run(cfg, duration_s=args.duration))
    except KeyboardInterrupt:
        pass
    return 0


def cmd_report(cfg, args) -> int:  # type: ignore[no-untyped-def]
    from .report import build_report, format_report

    store = _store(cfg)
    r = build_report(store)
    print(json.dumps(r, indent=2, default=str) if args.json else format_report(r, store))
    store.close()
    return 0


def cmd_leaders(cfg, args) -> int:  # type: ignore[no-untyped-def]
    store = _store(cfg)
    try:
        if args.action == "list":
            rows = store.list_leaders()
            if not rows:
                print("no leaders yet")
            for r in rows:
                state = "on " if r["enabled"] else "off"
                print(f"{state} {r['address']}  {r['label'] or ''}  {r['notes'] or ''}")
        elif args.action in ("add", "remove", "enable", "disable"):
            if not args.address or not ADDRESS.match(args.address):
                print("give a 0x wallet address (the proxy wallet shown on Polymarket)")
                return 2
            if args.action == "add":
                store.upsert_leader(args.address, label=args.label, enabled=True, notes="manual")
                print(f"following {args.address.lower()}")
            elif args.action == "remove":
                print("removed" if store.remove_leader(args.address) else "not found")
            else:
                ok = store.set_leader_enabled(args.address, args.action == "enable")
                print(f"{args.action}d" if ok else "not found")
        elif args.action == "scan":
            from .leaders import format_table, scan

            if args.window:
                cfg.scan.window = args.window
            if args.top:
                cfg.scan.top = args.top
            print(f"scanning top {cfg.scan.top} wallets by {cfg.scan.window} PnL…", file=sys.stderr)
            scores = asyncio.run(scan(cfg.scan, store))
            print(format_table(scores))
            passed = [s for s in scores if s.passed]
            counts = {v: sum(s.verdict == v for s in scores) for v in ("copyable", "caution", "avoid")}
            print(f"\n{len(scores)} wallets: {counts['copyable']} copyable, "
                  f"{counts['caution']} caution, {counts['avoid']} avoid.")
            if args.save:
                for s in passed[: args.save]:
                    store.upsert_leader(s.wallet, label=s.name, enabled=True,
                                        notes=f"scan {cfg.scan.window}", score=s.as_dict())
                print(f"following the top {min(args.save, len(passed))} copyable wallets; "
                      "run `stingray leaders list`")
        return 0
    finally:
        store.close()


def format_backtest(r: dict) -> str:  # type: ignore[type-arg]
    """Plain-text backtest report: one row per copier (shadow, then each delay)."""
    from datetime import UTC, datetime

    def day(ts: float) -> str:
        return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d")

    def money(v: float | None) -> str:
        return "-" if v is None else f"{v:+,.2f}"

    mode = r.get("mode", "rules")
    out = [
        f"Backtest {r['wallet']}  last {r['days']} days ({day(r['start_ts'])} to {day(r['end_ts'])})"
        + ("  EVALUATE: one fixed-stake bet per market entered, no caps" if mode == "evaluate"
           else "  with your paper rules"),
        f"Leader: {r['leader_buys']} buys (${r['leader_buy_usdc']:,.0f}), {r['leader_sells']} sells, "
        f"{r['leader_merges']} merges"
        + (f"  [newest trades only, from {day(r['first_event_ts'])}]"
           if r.get("truncated") and r.get("first_event_ts") else ""),
        "",
        f"{'copier':<9}{'copied':>7}{'partial':>8}{'skipped':>8}{'exits':>6}{'invested':>10}"
        f"{'fees':>8}{'realized':>10}{'unreal.':>9}{'total':>10}{'per $':>8}{'peak cap':>10}{'ROI':>8}"
        f"{'slip':>7}",
    ]
    for run in r["runs"]:
        roi = "-" if run["roi"] is None else f"{run['roi']:+.1%}"
        per = "-" if run["return_on_invested"] is None else f"{run['return_on_invested']:+.1%}"
        slip = "-" if run["buy_slippage_c"] is None else f"{run['buy_slippage_c']:.2f}c"
        out.append(
            f"{run['label']:<9}{run['buys_copied']:>7}{run['buys_partial']:>8}{run['buys_skipped']:>8}"
            f"{run['exits_mirrored']:>6}{run['invested']:>10,.2f}{run['fees']:>8,.2f}"
            f"{money(run['realized_pnl']):>10}{money(run['unrealized_pnl']):>9}"
            f"{money(run['total_pnl']):>10}{per:>8}{run['peak_capital']:>10,.2f}{roi:>8}{slip:>7}"
        )
    out.append("  shadow = copied instantly at the leader's own price (best case); "
               "Ns = copy placed N seconds after the leader's trade, filled only at real later trades")
    out.append("  per $ = total profit per dollar invested; ROI = profit on the peak capital tied up "
               "at once (high when markets resolve fast and capital is reused)")
    out.append("")
    out.append(f"{'copier':<9}{'bets':>6}{'closed':>8}{'won':>6}{'win %':>7}{'avg/bet':>9}"
               f"{'95% range':>20}{'median':>9}{'w/o best 5%':>13}{'its 95% range':>20}")
    for run in r["runs"]:
        closed = run.get("bets_closed", 0)
        win = f"{run['bet_wins'] / closed:.0%}" if closed else "-"
        avg = "-" if run.get("mean_bet_return") is None else f"{run['mean_bet_return']:+.1%}"
        ci = run.get("bet_return_ci95")
        rng = "-" if not ci else f"{ci[0]:+.1%} to {ci[1]:+.1%}"
        med = "-" if run.get("median_bet_return") is None else f"{run['median_bet_return']:+.1%}"
        trim = "-" if run.get("trimmed_bet_return") is None else f"{run['trimmed_bet_return']:+.1%}"
        tci = run.get("trimmed_bet_return_ci95")
        trng = "-" if not tci else f"{tci[0]:+.1%} to {tci[1]:+.1%}"
        out.append(f"{run['label']:<9}{run.get('bets', 0):>6}{closed:>8}{run.get('bet_wins', 0):>6}"
                   f"{win:>7}{avg:>9}{rng:>20}{med:>9}{trim:>13}{trng:>20}")
    out.append("  a bet = our whole position in one market outcome; if the 95% range spans 0%, "
               "this can't be told apart from luck")
    out.append("  w/o best 5% = the average after dropping the best 5% of bets: if it turns negative, "
               "a few long shots carry the result")
    for run in r["runs"]:
        if run["skip_reasons"]:
            reasons = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in run["skip_reasons"].items())
            out.append(f"  skipped ({run['label']}): {reasons}")
        if run["latency_s"] is not None and (run["fills_observed"] or run["fills_estimated"]):
            total = run["fills_observed"] + run["fills_estimated"]
            out.append(f"  priced ({run['label']}): {run['fills_observed']} of {total} fills from real "
                       f"later trades, {run['fills_estimated']} estimated (nobody traded our way)")
        if run["open_positions"]:
            out.append(f"  open at end ({run['label']}): {run['open_positions']} positions marked at "
                       f"mid-price ({run['unpriced_open']} had no price, counted at cost)")
    for note in r.get("notes", []):
        out.append(f"Note: {note}")
    out.append("")
    out.append("How to read this honestly:")
    out.extend(f"  - {c}" for c in r["caveats"])
    return "\n".join(out)


def cmd_backtest(cfg, args) -> int:  # type: ignore[no-untyped-def]
    from polymarket import AsyncPublicClient

    from .backtest_data import run_backtest
    from .chain import RpcClient
    from .markets import MarketCache

    if not ADDRESS.match(args.address):
        print("give a 0x wallet address")
        return 2
    if args.days:
        cfg.backtest.days = args.days
    if args.latency:
        cfg.backtest.latencies_s = [float(x) for x in args.latency.split(",") if x.strip()]

    def progress(stage: str, done: int, total: int) -> None:
        print(f"\r{stage}: {done}/{total}   ", end="", file=sys.stderr, flush=True)

    async def go():  # type: ignore[no-untyped-def]
        store = _store(cfg)
        rpc = RpcClient(cfg.chain.rpc_http)
        try:
            async with AsyncPublicClient() as client:
                return await run_backtest(args.address, cfg, client, rpc, store,
                                          MarketCache(store, client), progress,
                                          evaluate=args.evaluate)
        finally:
            await rpc.close()
            store.close()

    result = asyncio.run(go())
    print(file=sys.stderr)
    print(json.dumps(result.as_dict(), indent=2) if args.json else format_backtest(result.as_dict()))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="stingray", description="Polymarket paper copy-trader")
    parser.add_argument("--config", help="path to config.yaml (default: ./config.yaml if present)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the database and paper accounts")

    p = sub.add_parser("run", help="watch leaders and paper-trade their moves")
    p.add_argument("--duration", type=float, help="stop after this many seconds")

    p = sub.add_parser("report", help="show paper-trading results")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("backtest", help="replay a wallet's past trades as if copied")
    p.add_argument("address")
    p.add_argument("--days", type=int, help="how far back (default from config: 30)")
    p.add_argument("--latency", help="copy delays in seconds, comma-separated (default 2,10,30)")
    p.add_argument("--evaluate", action="store_true",
                   help="judge the wallet: one fixed-stake bet per market it entered, no caps")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("leaders", help="find and manage wallets to copy")
    p.add_argument("action", choices=["scan", "list", "add", "remove", "enable", "disable"])
    p.add_argument("address", nargs="?")
    p.add_argument("--label")
    p.add_argument("--window", choices=["day", "week", "month", "all"])
    p.add_argument("--top", type=int, help="how many leaderboard wallets to analyse")
    p.add_argument("--save", type=int, default=0, help="follow the best N passing wallets")

    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    _setup_logging(cfg.log_level)
    handlers = {"init": cmd_init, "run": cmd_run, "report": cmd_report, "leaders": cmd_leaders,
                "backtest": cmd_backtest}
    return handlers[args.command](cfg, args)


if __name__ == "__main__":
    raise SystemExit(main())
