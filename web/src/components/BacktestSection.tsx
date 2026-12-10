import {useCallback, useEffect, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Heading} from '@astryxdesign/core/Heading';
import {HStack} from '@astryxdesign/core/HStack';
import {List, ListItem} from '@astryxdesign/core/List';
import {ProgressBar} from '@astryxdesign/core/ProgressBar';
import {Table, pixel, proportional} from '@astryxdesign/core/Table';
import type {TableColumn} from '@astryxdesign/core/Table';
import {Text} from '@astryxdesign/core/Text';
import {VStack} from '@astryxdesign/core/VStack';
import {api} from '../api';
import type {BacktestResult, BacktestRun, BacktestState} from '../api';
import {count, plural, returnPct, signedUsd, span, usd} from '../format';

type Row = BacktestRun & {id: string; [key: string]: unknown};

function copierName(run: BacktestRun): string {
  return run.latency_s == null ? 'Ideal copy' : `${run.latency_s} s late`;
}

const columns: TableColumn<Row>[] = [
  {key: 'label', header: 'Copier', width: proportional(1), renderCell: r => copierName(r)},
  {
    key: 'total_pnl',
    header: 'Profit',
    width: pixel(88),
    align: 'end',
    renderCell: r => <Text hasTabularNumbers>{signedUsd(r.total_pnl)}</Text>,
  },
  {
    key: 'return_on_invested',
    header: 'Per $',
    width: pixel(72),
    align: 'end',
    renderCell: r => <Text hasTabularNumbers>{returnPct(r.return_on_invested)}</Text>,
  },
  {
    key: 'fees',
    header: 'Fees',
    width: pixel(80),
    align: 'end',
    renderCell: r => <Text hasTabularNumbers>{usd(r.fees, 2)}</Text>,
  },
];

function reasons(run: BacktestRun): string {
  return Object.entries(run.skip_reasons)
    .map(([reason, n]) => `${reason.replaceAll('_', ' ')} ${n}`)
    .join(', ');
}

/** The plain-language reading of a backtest, then the numbers behind it. */
function BacktestResultView({result}: {result: BacktestResult}) {
  const ideal = result.runs.find(r => r.latency_s == null);
  const realistic = result.runs.filter(r => r.latency_s != null);
  const main = realistic[0];
  const rows: Row[] = result.runs.map(r => ({...r, id: r.label}));
  const fills = main ? main.fills_observed + main.fills_estimated : 0;
  const open = main?.open_positions ?? 0;
  // A busy wallet's newest trades can cover far less than the requested window.
  const newest = `its newest ${count(result.leader_buys + result.leader_sells)} trades`;
  const period = !result.truncated
    ? `the last ${result.days} days`
    : result.first_event_ts // older results didn't record how far back they reached
      ? `${newest}, covering only the last ${span(result.first_event_ts, result.end_ts)}`
      : newest;
  const diff = main && ideal ? main.total_pnl - ideal.total_pnl : 0;
  return (
    <VStack gap={4}>
      {main && ideal && (
        <Text>
          Copying {main.latency_s} s after each trade would have made <Text weight="semibold">
            {signedUsd(main.total_pnl)}
          </Text>{' '}
          on {usd(main.invested)} invested ({returnPct(main.return_on_invested)} per dollar), after{' '}
          {usd(main.fees, 2)} in fees. Copying at the leader's exact price would have made{' '}
          {signedUsd(ideal.total_pnl)}
          {diff <= 0
            ? `, so the delay and worse prices cost ${usd(-diff, 2)}.`
            : `. The late copy came out ${usd(diff, 2)} ahead, which is noise from a few trades, not an edge.`}
        </Text>
      )}
      <Table<Row> data={rows} columns={columns} idKey="id" density="compact" />
      <VStack gap={1}>
        <Text type="supporting" color="secondary">
          Replayed {period}: {plural(result.leader_buys, 'buy')} ({usd(result.leader_buy_usdc)}),{' '}
          {plural(result.leader_sells, 'sell')} and {plural(result.leader_merges, 'merge')}. Your
          rules copied {count(ideal?.buys_copied)} of the buys.
        </Text>
        {ideal && Object.keys(ideal.skip_reasons).length > 0 && (
          <Text type="supporting" color="secondary">
            Not copied: {reasons(ideal)}.
          </Text>
        )}
        {main && fills > 0 && (
          <Text type="supporting" color="secondary">
            {count(main.fills_observed)} of {count(fills)} copies were priced from real trades after
            the delay; {count(main.fills_estimated)} were estimated because nobody traded that way.
          </Text>
        )}
        {open > 0 && main && (
          <Text type="supporting" color="secondary">
            {plural(open, 'position')} {open === 1 ? 'was' : 'were'} still open and{' '}
            {open === 1 ? 'is' : 'are'} valued at today's mid-price
            ({signedUsd(main.unrealized_pnl)} of the profit is unrealized).
          </Text>
        )}
        {result.notes.map(note => (
          <Text key={note} type="supporting" color="secondary">
            {note}
          </Text>
        ))}
      </VStack>
      <Banner status="info" title="How to read this honestly">
        <List density="compact">
          {result.caveats.map(caveat => (
            <ListItem key={caveat} label={<Text type="supporting">{caveat}</Text>} />
          ))}
        </List>
      </Banner>
    </VStack>
  );
}

/** Backtest panel section: run a backtest for this wallet and show its result. */
export function BacktestSection({wallet}: {wallet: string}) {
  const [state, setState] = useState<BacktestState | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setState(await api.backtest(wallet));
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    }
  }, [wallet]);

  useEffect(() => {
    setState(null);
    void load();
  }, [load]);

  const isRunning = state?.status === 'running';
  useEffect(() => {
    if (!isRunning) {
      return;
    }
    const timer = setInterval(() => void load(), 1500);
    return () => clearInterval(timer);
  }, [isRunning, load]);

  async function start() {
    try {
      setState(await api.startBacktest(wallet));
    } catch (e) {
      setError((e as Error).message);
    }
  }

  const result = state?.result ?? null;
  const asOf = result ? new Date(result.generated_at * 1000).toLocaleString() : null;

  return (
    <VStack gap={4}>
      <HStack hAlign="between" vAlign="center" gap={2}>
        <Heading level={4}>Backtest</Heading>
        {!isRunning && (
          <Button
            label={result ? 'Run again' : 'Backtest last 30 days'}
            variant={result ? 'ghost' : 'secondary'}
            size="sm"
            clickAction={start}
          />
        )}
      </HStack>
      {!result && !isRunning && (
        <Text color="secondary">
          Replays this wallet's real trades from the last 30 days as if you had copied them with
          your current rules, priced from the trades that actually happened afterwards, with fees.
          Takes about a minute.
        </Text>
      )}
      {isRunning && state && (
        <ProgressBar
          label={state.stage ?? 'Starting'}
          value={state.done}
          max={Math.max(state.total, 1)}
          isIndeterminate={!state.total}
          hasValueLabel={state.total > 0}
          formatValueLabel={(v, max) => `${v} / ${max}`}
        />
      )}
      {(error || state?.status === 'error') && (
        <Banner status="error" title="The backtest failed" description={error ?? state?.error ?? undefined} />
      )}
      {result && (
        <>
          <BacktestResultView result={result} />
          <Text type="supporting" color="secondary">
            Run {asOf}.
          </Text>
        </>
      )}
    </VStack>
  );
}
