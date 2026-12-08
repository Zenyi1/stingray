# stingray

Paper copy-trading for [Polymarket](https://polymarket.com). It finds wallets
worth copying, watches their trades on-chain within about a second, and simulates
copying each one against the live order book. No money, keys or API keys are
needed.

## How it works

```
 Polymarket leaderboard ──► leaders scan ──► leaders table (SQLite)
                                                   │
 Polygon (OrderFilled events) ──websocket + poll──►│ chain watcher ──► leader trade
                                                   ▼
                      ┌──────────── paper engine ────────────┐
                      │ shadow: fill at the leader's price   │
                      │ paper:  wait latency, fetch live     │
                      │         book, fill within slippage,  │
                      │         pay taker fees               │
                      └──────────────────┬───────────────────┘
                                         ▼
                        ledger ──► resolutions / marks ──► report
```

**Detection.** Every Polymarket fill settles on Polygon through one of three
exchange contracts (CTF Exchange, Neg Risk CTF Exchange, and ExchangeV3 for
Protocol V2 markets), each emitting `OrderFilled`. The wallet that signed an
order is always the event's indexed `maker`. A single log filter on
`maker IN (leaders)` therefore catches every fill of every leader order,
whether it rested on the book or took liquidity. A websocket subscription
gives the lowest latency. An `eth_getLogs` poll from the last processed block
catches anything missed. Fills are de-duplicated and grouped per
transaction into one leader trade.

The Data API is not used for detection. Its responses are CDN-cached for up
to 5 minutes, and the public market websocket doesn't name wallets.

**Two books.** Each leader trade is copied twice, with identical sizing rules:

- `shadow` fills instantly at the leader's own price. This is the best a
  copier could possibly do.
- `paper` is the realistic copy. It waits `exec_latency_ms` plus any taker
  delay the market imposes, then fetches the live order book. It fills as a
  fill-and-kill order capped at the leader's price ± slippage, and pays the
  taker fee `shares × rate × p(1−p)`.

**Cost of copying** = paper PnL − shadow PnL. If a wallet is profitable in
`shadow` but not in `paper`, its edge doesn't survive being copied.

**Exits.** When a leader sells, we sell the same fraction of our position.
We size this from the leader inventory we watched them build. Exits get a wider
slippage limit, because holding a position the leader dumped is usually worse
than paying a few cents. Positions in resolved markets settle at the final
price.

## Measured so far (Dec 2026, free public RPC)

| | |
|---|---|
| Leader fill on-chain → seen by us | p50 0.5 s, max 1.0 s |
| Leader fill on-chain → simulated copy filled | p50 ~1.9 s |
| Buy slippage vs leader price | ~1 cent |

Settlement on-chain happens after Polymarket's off-chain match. That gap isn't
published (our estimate is 1–3 s), so expect roughly 2–5 s behind the leader
end to end.

## Quick start

Requires Python 3.13 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
```

```bash
uv run stingray init
```

```bash
uv run stingray leaders scan --window month --top 100 --save 5
```

```bash
uv run stingray run
```

Then, from another terminal, at any time:

```bash
uv run stingray report
```

To use non-default settings, copy `config.example.yaml` to `config.yaml` and
edit it. Every key is documented there.

## Commands

| Command | What it does |
|---|---|
| `stingray init` | Create the database and the two $1,000 paper accounts |
| `stingray leaders scan [--window W] [--top N] [--save K]` | Score leaderboard wallets and follow the best K that pass |
| `stingray leaders list` / `add ADDR [--label L]` / `remove` / `enable` / `disable` | Manage followed wallets. Changes are picked up by a running bot within 30 s |
| `stingray run [--duration S]` | Run the bot. Restarts resume from the last processed block |
| `stingray report [--json]` | PnL per book and leader, latency, slippage, skip reasons, open positions |

## Choosing leaders

Most top earners can't be copied. `leaders scan` rejects wallets that are:

- **Bots / market makers:** too many trades a day, or buying both sides of a
  market. They earn the spread and liquidity rewards; a copier pays the spread.
- **Scalpers:** most exits within an hour, so the edge is gone after a few
  seconds of delay.
- **Short-term crypto up/down traders, or mostly live sports:** speed-driven,
  or markets that hold taker orders for seconds.
- **One-bet wonders:** a single position is most of the profit.
- **Tiny traders:** median trade under $10.

In a scan of the monthly top 40, only 2 wallets passed. Scan wider (`--top 100`,
`--window week|all`) to find more, and let the paper results decide.

## Reading the report

- **Cost of copying** near zero, with `shadow` profitable: copyable.
- **Skip reasons:**
  - `no_liquidity_in_limit` means the price moved past our slippage cap.
  - `delayed_market` means a sports market.
  - `leader_trade_too_small`, `daily_cap` and `market_cap` come from the risk
    limits in the config.
  - `holding_opposite_side` means we refused to hold both outcomes of one
    market.
- Give it at least 1–2 weeks. Conviction traders trade a few times a day, and
  markets take days to resolve.

## Deploying (Fly.io)

One always-on machine with a 1 GB volume for the SQLite file (roughly a few
dollars a month). The bot creates its database on first start and follows the
wallets listed in `STINGRAY_LEADERS` in `fly.toml`, so no shell step is needed.

Run these from the repository root, logged in with `fly auth login`:

```bash
fly launch --copy-config --no-deploy --name <unique-app-name>
```

```bash
fly volumes create stingray_data --size 1 --region iad --yes
```

```bash
fly deploy
```

```bash
fly logs
```

Check results at any time:

```bash
fly ssh console -C "stingray report"
```

Change who you follow, either by editing `STINGRAY_LEADERS` and redeploying,
or live (picked up within 30 s):

```bash
fly ssh console -C "stingray leaders scan --window all --top 100 --save 5"
```

Any small always-on Linux box works the same way: `docker build -t stingray .`
and run it with a volume mounted at `/data`.

## Layout

```
src/stingray/
  chain.py    OrderFilled decoding, websocket + eth_getLogs watcher, fill aggregation
  markets.py  token → market metadata (fees, tick, min size, delays), resolutions, mids
  sim.py      order-book walk (fill-and-kill), fees per level
  paper.py    shadow/paper copy engine, risk limits, exits, settlement
  leaders.py  leaderboard scan and copyability filters
  report.py   results summary
  store.py    SQLite schema and ledger
  app.py      long-running service
  cli.py      `stingray` command
```

## Known limits / next steps

- Leader positions opened before we started following can't be sized
  proportionally. If such a leader sells, we exit fully.
- Splits, merges and conversions aren't tracked as trades. That affects some
  multi-outcome strategies.
- Paper fills assume our order doesn't move the book, so they're optimistic
  for large sizes.
- Going live will need a funded Polymarket wallet, the SDK's
  `AsyncSecureClient` for order signing, a paid RPC, and running from a
  location where Polymarket allows trading.
