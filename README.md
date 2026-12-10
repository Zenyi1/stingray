# stingray

Paper copy-trading for [Polymarket](https://polymarket.com). Browse the
leaderboard in a web UI where every wallet is labelled (copyable, market maker,
bot, scalper, ...), follow anyone you choose, and the bot watches their trades
on-chain within about a second and simulates copying each one against the live
order book. No money, keys or API keys are needed.

## How it works

```
 Polymarket leaderboard ──► labels ──► web UI: you pick ──► followed wallets
                                                                     │
 Polygon (OrderFilled events) ──websocket + poll──► chain watcher ──► leader trade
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

Requires Python 3.13, [uv](https://docs.astral.sh/uv/) and Node 22 (for the
web UI).

```bash
uv sync
```

```bash
npm --prefix web ci && npm --prefix web run build
```

```bash
uv run stingray run
```

Open http://127.0.0.1:8080. The **Leaderboard** tab labels the top 100 wallets
(the first analysis takes ~3 minutes), and you can paste any wallet address to
analyse it. Click **Follow** on whoever you want. **Following** shows per-wallet
results, and **Results** shows overall paper PnL, speed and slippage. The same
results are available in the terminal with `uv run stingray report`.

To use non-default settings, copy `config.example.yaml` to `config.yaml` and
edit it. Every key is documented there.

## Commands

| Command | What it does |
|---|---|
| `stingray run [--duration S]` | Run the bot and the web UI. Restarts resume from the last processed block |
| `stingray init` | Create the database and the two $1,000 paper accounts (`run` also does this) |
| `stingray leaders scan [--window W] [--top N] [--save K]` | Label leaderboard wallets in the terminal; optionally follow the best K copyable ones |
| `stingray leaders list` / `add ADDR [--label L]` / `remove` / `enable` / `disable` | Manage followed wallets. Changes are picked up by a running bot within 30 s |
| `stingray backtest ADDR [--evaluate] [--days N] [--latency 2,10,30] [--json]` | Replay a wallet's past trades as if copied; `--evaluate` judges the wallet with one bet per market, no caps |
| `stingray report [--json]` | PnL per book and leader, latency, slippage, skip reasons, open positions |

## Web UI

The UI in `web/` is a React 19 app built with [Astryx](https://astryx.atmeta.com),
Meta's open-source design system, on its neutral theme. `npm run build` writes it to
`src/stingray/static/`, which the bot serves (the Docker image builds it for
you). The built files are not committed.

To work on the UI with live reload, run the bot, then:

```bash
npm --prefix web run dev
```

That serves the UI on http://127.0.0.1:5173 and proxies `/api` to the bot on
port 8080.

The Astryx agent skill lives in `web/.claude/skills/astryx-project/` (a copy
for other agents is in `web/.agents/`). Coding agents working in `web/` pick it
up and follow its rules: start pages from Astryx templates, use components and
tokens instead of raw HTML and CSS, and run `npx astryx doctor --built .`
before shipping. After upgrading Astryx, refresh it with
`npx astryx upgrade --from <old version> --apply`.

## Backtesting a wallet

Before following a wallet, check what copying it would actually have
earned. Open it in the Leaderboard tab and click **Backtest last 30 days**,
or from the terminal:

```bash
uv run stingray backtest 0x492442eab586f242b53bda933fd5de859c8a3782 --days 30 --latency 2,10,30
```

It replays the wallet's real trades through your paper rules (sizing,
caps, filters) and reports, for an ideal copier at the leader's exact
price and for each copy delay: what was copied, fees, realized and
unrealized profit, return per dollar invested, and peak capital.

How it prices copies, and why you can trust the direction of the result:

- **Leader trades are exact**: taken from each transaction's on-chain fills.
- **Copies are priced from what really traded next.** Historical order
  books don't exist, so a copy placed N seconds after the leader fills at
  the price of the first real trade in that market after the delay, if it's
  within your slippage cap. If the price ran past the cap, the copy is missed.
- **No dodging losers.** If nobody traded our way after the delay (typical
  when the price falls after a buy), the copy still fills, at an estimate
  a tick worse than the leader's price, and is counted as "estimated".
  Skipping those would quietly drop exactly the losing trades.
- **Fill size never depends on later volume.** Our small order is assumed
  to fill in full at the first traded price. Sizing it by how much others
  traded afterwards would leak the future (few buyers after a losing bet).
- **Fees**: every copy pays the market's taker fee.
- **Fair comparison**: every copier attempts exactly the same trades, so
  "cost of copying" is purely delay and worse prices.

**Two modes.** *Evaluate wallet* (the panel's default, or `--evaluate`)
judges the wallet itself: a fixed $20 bet on every market it entered,
ignoring your risk limits. Its later buys in the same market count as the
same bet, so a wallet buying one game in 20 chunks is one bet, not 20.
*With my rules* replays what your bot would actually have done.

**Is it skill or luck?** Each backtest reports bets (one per market
outcome), how many won, the average return per bet, and a 95% range for
that average. If the range spans zero, the result can't be told apart
from luck, whatever the total profit says. Ten bets almost never settle
it; it takes dozens.

**Leaderboard profit isn't recent skill.** Polymarket credits profit when
a market resolves, so a wallet's "this month" profit can come from bets
placed months ago. A backtest only replays bets placed in its window,
which is what a copier could actually have followed. Example: a wallet up
over $1M on the monthly board lost money on the 25 markets it entered in
those 30 days.

Read the result with its caveats (shown with every report): today's fee
schedules are applied to past trades, large sizes would move prices, and a
wallet chosen for its past profit will usually do worse in the future.
A busy wallet's newest 400 trades may cover only hours; the report says so.

## Wallet labels

You can follow anyone; the labels are advice. Each wallet gets a verdict and the
reasons behind it:

| Verdict | Label | Why it matters for a copier |
|---|---|---|
| Avoid | **Market maker** | Buys both sides of markets, or earns a large share of income from liquidity rewards and maker rebates. It earns the spread; you pay it. |
| Avoid | **High-frequency bot** | Over 150 trades a day. Its edge per trade is smaller than your slippage and fees. |
| Avoid | **Short-term crypto bot** | Mostly 5–15 minute crypto up/down markets, where speed is the edge. |
| Avoid | **Scalper** | Most exits within an hour of buying, so the move is over before you copy it. |
| Avoid | **Inactive** / **Not profitable** | No trades in 14 days, or no profit in the chosen period. |
| Info | **Sports bettor** | Mostly sports. Shown for context only; it doesn't change the verdict. Sports order delays seen so far are 1 s, small next to the ~2 s copy delay. Markets with a delay are still skipped by default (`paper.skip_delayed_markets`). |
| Caution | **One big bet** / **Few markets** / **Small trades** | Thin or lumpy track record. |
| Copyable | | None of the above. Its edge should survive a ~2 s copy delay. |

Following an "avoid" wallet asks for confirmation first. Followed wallets are
re-labelled daily, and the log warns if one turns "avoid". On the monthly top
100 in December 2026, 2 wallets were copyable, 18 caution and 80 avoid.

If you unfollow a wallet while holding positions copied from it, it moves to
**exiting**: no new copies, but its sells are still mirrored until those
positions close.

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
dollars a month). The web UI is served over HTTPS at `https://<app>.fly.dev`,
behind a password: any username, your chosen password.

Run these from the repository root, logged in with `fly auth login`:

```bash
fly launch --copy-config --no-deploy --name <unique-app-name>
```

```bash
fly volumes create stingray_data --size 1 --region iad --yes
```

```bash
fly secrets set STINGRAY_UI_PASSWORD=<choose-a-password>
```

```bash
fly deploy
```

```bash
fly open
```

Logs: `fly logs`. Terminal report: `fly ssh console -C "stingray report"`.

Any small always-on Linux box works the same way: `docker build -t stingray .`
and run it with a volume at `/data`, `STINGRAY_UI_HOST=0.0.0.0`,
`STINGRAY_UI_PASSWORD` set and port 8080 published.

## Layout

```
src/stingray/
  chain.py    OrderFilled decoding, websocket + eth_getLogs watcher, fill aggregation
  markets.py  token → market metadata (fees, tick, min size, delays), resolutions, mids
  sim.py      order-book walk (fill-and-kill), fees per level
  paper.py    shadow/paper copy engine, risk limits, exits, settlement
  leaders.py  wallet analysis and labels (market maker, bot, scalper, ...)
  backtest.py backtest simulator: prices copies from real later trades
  backtest_data.py  gathers backtest inputs from Polygon and the Data API
  web.py      web UI JSON API; serves the built UI from static/
  report.py   results summary
  store.py    SQLite schema and ledger
  app.py      long-running service
  cli.py      `stingray` command
web/src/
  App.tsx     app frame: top navigation, bot status
  pages/      Leaderboard, Following, Results
  components/ verdict label, wallet detail panel, follow flow
  api.ts      typed client for the JSON API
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
