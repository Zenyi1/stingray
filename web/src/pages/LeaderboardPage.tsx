import {useCallback, useEffect, useMemo, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {Heading} from '@astryxdesign/core/Heading';
import {HStack} from '@astryxdesign/core/HStack';
import {Layout, LayoutContent, LayoutPanel} from '@astryxdesign/core/Layout';
import {Link} from '@astryxdesign/core/Link';
import {ProgressBar} from '@astryxdesign/core/ProgressBar';
import {SegmentedControl, SegmentedControlItem} from '@astryxdesign/core/SegmentedControl';
import {Table, pixel, proportional} from '@astryxdesign/core/Table';
import type {TableColumn} from '@astryxdesign/core/Table';
import {Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {VStack} from '@astryxdesign/core/VStack';
import {api, isAddress} from '../api';
import type {FollowState, Leaderboard, LeaderboardRow, Period, WalletScore} from '../api';
import {FollowButton} from '../components/FollowButton';
import {useFollow} from '../components/useFollow';
import {VerdictLabel} from '../components/Verdict';
import {WalletDetail} from '../components/WalletDetail';
import {count, displayName, hasRealName, shortAddress, usd} from '../format';

type Row = LeaderboardRow & {[key: string]: unknown};
type Filter = 'all' | 'ok' | 'copyable';

interface Selected {
  score: WalletScore;
  following: FollowState;
}

export default function LeaderboardPage() {
  const showToast = useToast();
  const [period, setPeriod] = useState<Period>('month');
  const [filter, setFilter] = useState<Filter>('all');
  const [board, setBoard] = useState<Leaderboard | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<Selected | null>(null);
  const [lookup, setLookup] = useState('');
  const [isLookingUp, setIsLookingUp] = useState(false);

  const load = useCallback(async () => {
    try {
      const data = await api.leaderboard(period);
      setBoard(data);
      setError(null);
      // Keep an open panel in step with fresh labels and follow state.
      setSelected(current => {
        const row = current && data.rows.find(r => r.wallet === current.score.wallet);
        return row?.score ? {score: row.score, following: row.following} : current;
      });
    } catch (e) {
      setError((e as Error).message);
    }
  }, [period]);

  useEffect(() => {
    setBoard(null);
    void load();
  }, [load]);

  // Poll while wallets are still being analysed.
  const isBusy = !!board && (board.job.running || board.rows.some(r => !r.score));
  useEffect(() => {
    if (!isBusy) {
      return;
    }
    const timer = setInterval(() => void load(), 3000);
    return () => clearInterval(timer);
  }, [isBusy, load]);

  // After a follow change, reload the table and the open panel (which may show a
  // wallet that isn't on the leaderboard).
  const selectedWallet = selected?.score.wallet;
  const onFollowChanged = useCallback(async () => {
    await load();
    if (selectedWallet) {
      setSelected(await api.wallet(selectedWallet, period, false));
    }
  }, [load, period, selectedWallet]);

  const {follow, unfollow, dialog} = useFollow(() => void onFollowChanged());

  async function analyse() {
    const address = lookup.trim();
    if (!isAddress(address)) {
      showToast({body: 'Enter a full 0x wallet address.', type: 'error'});
      return;
    }
    setIsLookingUp(true);
    try {
      setSelected(await api.wallet(address, period, true));
    } catch (e) {
      showToast({body: `Could not analyse that wallet: ${(e as Error).message}`, type: 'error'});
    } finally {
      setIsLookingUp(false);
    }
  }

  async function rescan() {
    await api.rescan(period);
    void load();
  }

  const rows = useMemo(
    () =>
      (board?.rows ?? []).filter(
        r =>
          filter === 'all' ||
          !r.score ||
          (filter === 'copyable' ? r.score.verdict === 'copyable' : r.score.verdict !== 'avoid'),
      ) as Row[],
    [board, filter],
  );

  const columns: TableColumn<Row>[] = [
    {key: 'rank', header: '#', width: pixel(56), align: 'end', renderCell: r => <Text hasTabularNumbers>{r.rank}</Text>},
    {
      key: 'wallet',
      header: 'Trader',
      width: proportional(2),
      renderCell: r => (
        <VStack gap={0.5}>
          <Link
            onClick={() => r.score && setSelected({score: r.score, following: r.following})}
            isDisabled={!r.score}
            weight="medium">
            {displayName(r.name, r.wallet)}
          </Link>
          {hasRealName(r.name) && (
            <Text type="supporting" color="secondary">
              {shortAddress(r.wallet)}
            </Text>
          )}
        </VStack>
      ),
    },
    {
      key: 'pnl',
      header: 'PnL',
      width: pixel(128),
      align: 'end',
      renderCell: r => <Text hasTabularNumbers>{usd(r.pnl)}</Text>,
    },
    {
      key: 'verdict',
      header: 'Verdict',
      width: proportional(3),
      renderCell: r => (
        <VStack gap={0.5}>
          <VerdictLabel score={r.score} />
          {r.score && r.score.verdict !== 'copyable' && r.score.flags[0] && (
            // The reason behind the label; info-only notes live in the panel.
            <Text type="supporting" color="secondary" maxLines={1}>
              {r.score.flags.find(f => f.severity !== 'info')?.detail}
              {r.score.flags.length > 1 ? ` (+${r.score.flags.length - 1} more)` : ''}
            </Text>
          )}
        </VStack>
      ),
    },
    {
      key: 'trades_per_day',
      header: 'Trades/day',
      width: pixel(104),
      align: 'end',
      renderCell: r => <Text hasTabularNumbers>{count(r.score?.trades_per_day)}</Text>,
    },
    {
      key: 'median',
      header: 'Median trade',
      width: pixel(120),
      align: 'end',
      renderCell: r => <Text hasTabularNumbers>{r.score ? usd(r.score.median_trade_usd) : '–'}</Text>,
    },
    {
      key: 'follow',
      header: 'Follow',
      width: pixel(128),
      align: 'end',
      renderCell: r => (
        <FollowButton
          wallet={r.wallet}
          name={r.name}
          score={r.score}
          following={r.following}
          onFollow={follow}
          onUnfollow={unfollow}
        />
      ),
    },
  ];

  const job = board?.job;
  const counts = (board?.rows ?? []).reduce(
    (acc, r) => (r.score ? {...acc, [r.score.verdict]: acc[r.score.verdict] + 1} : acc),
    {copyable: 0, caution: 0, avoid: 0},
  );

  return (
    <Layout
      height="fill"
      content={
        <LayoutContent role="main" padding={6} label="Leaderboard">
          <VStack gap={6}>
            <VStack gap={4}>
              <HStack hAlign="between" vAlign="center" gap={4} wrap="wrap">
                <VStack gap={1}>
                  <Heading level={2}>Leaderboard</Heading>
                  <Text color="secondary">
                    Top Polymarket traders, labelled by how copyable they are. You can follow anyone.
                  </Text>
                </VStack>
                <HStack gap={2} vAlign="end" wrap="wrap">
                  <TextInput
                    label="Analyse any wallet"
                    isLabelHidden
                    placeholder="Any wallet address (0x…)"
                    startIcon="search"
                    value={lookup}
                    onChange={setLookup}
                    onEnter={() => void analyse()}
                    width={360}
                  />
                  <Button label="Analyse" clickAction={analyse} isLoading={isLookingUp} />
                </HStack>
              </HStack>
              <HStack gap={4} vAlign="center" wrap="wrap">
                <SegmentedControl label="Period" value={period} onChange={v => setPeriod(v as Period)}>
                  <SegmentedControlItem value="day" label="Today" />
                  <SegmentedControlItem value="week" label="Week" />
                  <SegmentedControlItem value="month" label="Month" />
                  <SegmentedControlItem value="all" label="All time" />
                </SegmentedControl>
                <SegmentedControl label="Show" value={filter} onChange={v => setFilter(v as Filter)}>
                  <SegmentedControlItem value="all" label="All" />
                  <SegmentedControlItem value="ok" label="Copyable + caution" />
                  <SegmentedControlItem value="copyable" label="Copyable" />
                </SegmentedControl>
                <Button label="Re-analyse" variant="ghost" clickAction={rescan} isDisabled={job?.running} />
                {job?.running ? (
                  <ProgressBar
                    label={job.total ? `Analysing wallets ${job.done} of ${job.total}` : 'Fetching the leaderboard'}
                    value={job.done}
                    max={Math.max(job.total, 1)}
                    isIndeterminate={!job.total}
                    hasValueLabel={job.total > 0}
                    formatValueLabel={(v, max) => `${v} / ${max}`}
                  />
                ) : (
                  board && (
                    <Text type="supporting" color="secondary">
                      {counts.copyable} copyable · {counts.caution} caution · {counts.avoid} avoid
                    </Text>
                  )
                )}
              </HStack>
            </VStack>

            {error && <Banner status="error" title="Could not load the leaderboard" description={error} />}

            <Table<Row>
              data={rows}
              columns={columns}
              idKey="wallet"
              density="compact"
              hasHover
              emptyState={
                <EmptyState
                  title={board ? 'No wallets match this filter yet' : 'Loading the leaderboard…'}
                  description={board ? 'Analysis is still running, or try a wider filter.' : undefined}
                  isCompact
                />
              }
            />
          </VStack>
          {dialog}
        </LayoutContent>
      }
      end={
        selected && (
          <LayoutPanel width={420} hasDivider padding={6} label="Wallet details">
            <WalletDetail
              score={selected.score}
              following={selected.following}
              onFollow={follow}
              onUnfollow={unfollow}
              onClose={() => setSelected(null)}
            />
          </LayoutPanel>
        )
      }
    />
  );
}
