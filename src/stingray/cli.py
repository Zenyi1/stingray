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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="stingray", description="Polymarket paper copy-trader")
    parser.add_argument("--config", help="path to config.yaml (default: ./config.yaml if present)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the database and paper accounts")

    p = sub.add_parser("run", help="watch leaders and paper-trade their moves")
    p.add_argument("--duration", type=float, help="stop after this many seconds")

    p = sub.add_parser("report", help="show paper-trading results")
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
    handlers = {"init": cmd_init, "run": cmd_run, "report": cmd_report, "leaders": cmd_leaders}
    return handlers[args.command](cfg, args)


if __name__ == "__main__":
    raise SystemExit(main())
