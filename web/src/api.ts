// Typed client for the stingray JSON API (src/stingray/web.py).

export type Verdict = 'copyable' | 'caution' | 'avoid';
export type Period = 'day' | 'week' | 'month' | 'all';
export type FollowState = 'following' | 'exiting' | null;

export interface Flag {
  code: string;
  label: string;
  severity: 'avoid' | 'caution' | 'info'; // info: context only, never changes the verdict
  detail: string;
}

export interface WalletScore {
  wallet: string;
  name: string | null;
  rank: number | null;
  pnl: number;
  volume: number;
  window: Period;
  trades_per_day: number | null;
  rewards_usd: number | null;
  rewards_share: number | null;
  sample_trades: number;
  sample_markets: number;
  two_sided_share: number;
  short_hold_share: number;
  updown_share: number;
  delayed_share: number | null;
  median_trade_usd: number;
  days_since_last_trade: number | null;
  pnl_concentration: number | null;
  flags: Flag[];
  verdict: Verdict;
  label: string;
  scanned_at: number;
}

export interface LeaderboardRow {
  rank: number;
  wallet: string;
  name: string | null;
  pnl: number;
  volume: number;
  following: FollowState;
  score: WalletScore | null;
}

export interface ScanJob {
  running: boolean;
  done: number;
  total: number;
}

export interface Leaderboard {
  window: Period;
  rows: LeaderboardRow[];
  job: ScanJob;
}

export interface FollowingRow {
  address: string;
  label: string | null;
  status: 'following' | 'exiting' | 'stopped';
  score: WalletScore | null;
  trades: number;
  copied: number;
  open_positions: number;
  paper_pnl: number;
  shadow_pnl: number;
}

export interface BookSummary {
  book: string;
  starting_cash: number;
  cash: number;
  position_value: number;
  equity: number;
  pnl: number;
  return_pct: number;
  realized: number;
  unrealized: number;
  fees: number;
}

export interface Quantiles {
  p50: number | null;
  p90: number | null;
  n: number;
}

export interface OpenPosition {
  leader: string;
  title: string | null;
  outcome: string | null;
  slug: string | null;
  shares: number;
  avg_price: number;
  mark: number | null;
  unrealized: number | null;
}

export interface Report {
  books: {paper: BookSummary; shadow: BookSummary};
  detect_lag_s: Quantiles & {max: number | null; recovered: number};
  fill_lag_s: Quantiles;
  buy_slippage_cents: Quantiles & {mean: number | null};
  sell_slippage_cents: Quantiles & {mean: number | null};
  skips: {reason: string | null; shadow: number; paper: number}[];
  open_positions: OpenPosition[];
}

/** One simulated copier in a backtest: the ideal baseline, or a copy delay. */
export interface BacktestRun {
  label: string; // "shadow" or e.g. "2s"
  latency_s: number | null;
  buys_copied: number;
  buys_skipped: number;
  exits_mirrored: number;
  exits_unfilled: number;
  fills_observed: number;
  fills_estimated: number;
  skip_reasons: Record<string, number>;
  invested: number;
  fees: number;
  realized_pnl: number;
  unrealized_pnl: number;
  total_pnl: number;
  peak_capital: number;
  roi: number | null;
  return_on_invested: number | null;
  open_positions: number;
  unpriced_open: number;
  buy_slippage_c: number | null;
  // Per bet: a bet is the whole position in one market outcome.
  bets: number;
  bets_closed: number;
  bet_wins: number;
  mean_bet_return: number | null;
  bet_return_ci95: [number, number] | null;
  median_bet_return: number | null;
  trimmed_bet_return: number | null; // average without the best 5% of bets
  trimmed_bet_return_ci95: [number, number] | null;
  top_bets_pnl: number | null; // profit from the best 5% of bets alone
}

export type BacktestMode = 'evaluate' | 'rules';

export interface BacktestResult {
  wallet: string;
  days: number;
  start_ts: number;
  end_ts: number;
  leader_buys: number;
  leader_sells: number;
  leader_merges: number;
  leader_buy_usdc: number;
  truncated: boolean;
  first_event_ts: number | null;
  runs: BacktestRun[];
  caveats: string[];
  notes: string[];
  generated_at: number;
  mode: BacktestMode;
}

export interface BacktestState {
  mode: BacktestMode;
  status: 'idle' | 'running' | 'done' | 'error';
  stage: string | null;
  done: number;
  total: number;
  error: string | null;
  result: BacktestResult | null;
}

export interface Status {
  block: number;
  ws_connected: boolean;
  watching: number;
  errors: number;
  uptime_s: number;
}

async function request<T>(path: string, body?: unknown): Promise<T> {
  const res = await fetch(
    path,
    body === undefined
      ? undefined
      : {method: 'POST', headers: {'content-type': 'application/json'}, body: JSON.stringify(body)},
  );
  if (!res.ok) {
    throw new Error((await res.text()) || `${res.status} ${res.statusText}`);
  }
  return (await res.json()) as T;
}

export const api = {
  leaderboard: (period: Period) => request<Leaderboard>(`/api/leaderboard?window=${period}`),
  rescan: (period: Period) => request<{started: boolean}>(`/api/scan?window=${period}`, {}),
  wallet: (address: string, period: Period, refresh: boolean) =>
    request<{score: WalletScore; following: FollowState}>(
      `/api/wallet/${address}?window=${period}${refresh ? '&refresh=1' : ''}`,
    ),
  follow: (address: string, label: string | null) =>
    request<{following: FollowState}>('/api/follow', {address, label}),
  unfollow: (address: string) => request<{following: FollowState}>('/api/unfollow', {address}),
  following: () => request<{rows: FollowingRow[]}>('/api/following'),
  report: () => request<Report>('/api/report'),
  status: () => request<Status>('/api/status'),
  backtest: (address: string, mode: BacktestMode) =>
    request<BacktestState>(`/api/backtest/${address}?mode=${mode}`),
  startBacktest: (address: string, mode: BacktestMode) =>
    request<BacktestState>(`/api/backtest/${address}?mode=${mode}`, {}),
};

export const isAddress = (value: string) => /^0x[0-9a-fA-F]{40}$/.test(value.trim());
