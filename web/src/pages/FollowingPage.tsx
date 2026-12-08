import {useCallback, useEffect, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {Heading} from '@astryxdesign/core/Heading';
import {Layout, LayoutContent} from '@astryxdesign/core/Layout';
import {Link} from '@astryxdesign/core/Link';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {HStack} from '@astryxdesign/core/HStack';
import {Table, pixel, proportional} from '@astryxdesign/core/Table';
import type {TableColumn} from '@astryxdesign/core/Table';
import {Text} from '@astryxdesign/core/Text';
import {VStack} from '@astryxdesign/core/VStack';
import {api} from '../api';
import type {FollowingRow} from '../api';
import {FollowButton} from '../components/FollowButton';
import {useFollow} from '../components/useFollow';
import {VerdictLabel} from '../components/Verdict';
import {count, displayName, hasRealName, profileUrl, shortAddress, signedUsd} from '../format';

type Row = FollowingRow & {[key: string]: unknown};

const STATUS = {
  following: {dot: 'success', text: 'Copying'},
  exiting: {dot: 'warning', text: 'Exiting only'},
  stopped: {dot: 'neutral', text: 'Stopped'},
} as const;

export default function FollowingPage() {
  const [rows, setRows] = useState<Row[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setRows((await api.following()).rows as Row[]);
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    }
  }, []);

  useEffect(() => {
    void load();
    const timer = setInterval(() => void load(), 15000);
    return () => clearInterval(timer);
  }, [load]);

  const {follow, unfollow, dialog} = useFollow(() => void load());

  const money = (value: number) => <Text hasTabularNumbers>{signedUsd(value)}</Text>;

  const columns: TableColumn<Row>[] = [
    {
      key: 'address',
      header: 'Trader',
      width: proportional(2),
      renderCell: r => (
        <VStack gap={0.5}>
          <Link href={profileUrl(r.address)} isExternalLink weight="medium">
            {displayName(r.label ?? r.score?.name, r.address)}
          </Link>
          {hasRealName(r.label ?? r.score?.name) && (
            <Text type="supporting" color="secondary">
              {shortAddress(r.address)}
            </Text>
          )}
        </VStack>
      ),
    },
    {
      key: 'status',
      header: 'Status',
      width: pixel(136),
      renderCell: r => (
        <HStack gap={2} vAlign="center">
          <StatusDot variant={STATUS[r.status].dot} label={STATUS[r.status].text} />
          <Text>{STATUS[r.status].text}</Text>
        </HStack>
      ),
    },
    {key: 'verdict', header: 'Verdict', width: proportional(2), renderCell: r => <VerdictLabel score={r.score} />},
    {key: 'trades', header: 'Leader trades', width: pixel(120), align: 'end', renderCell: r => count(r.trades)},
    {key: 'copied', header: 'Copied', width: pixel(88), align: 'end', renderCell: r => count(r.copied)},
    {key: 'open_positions', header: 'Open', width: pixel(72), align: 'end', renderCell: r => count(r.open_positions)},
    {key: 'paper_pnl', header: 'Paper PnL', width: pixel(112), align: 'end', renderCell: r => money(r.paper_pnl)},
    {key: 'shadow_pnl', header: 'Shadow PnL', width: pixel(112), align: 'end', renderCell: r => money(r.shadow_pnl)},
    {
      key: 'cost',
      header: 'Cost of copying',
      width: pixel(136),
      align: 'end',
      renderCell: r => money(r.paper_pnl - r.shadow_pnl),
    },
    {
      key: 'follow',
      header: 'Follow',
      width: pixel(136),
      align: 'end',
      renderCell: r => (
        <FollowButton
          wallet={r.address}
          name={r.label}
          score={r.score}
          following={r.status}
          onFollow={follow}
          onUnfollow={unfollow}
        />
      ),
    },
  ];

  return (
    <Layout
      height="fill"
      content={
        <LayoutContent role="main" padding={6} label="Following">
          <VStack gap={6}>
            <VStack gap={1}>
              <Heading level={2}>Following</Heading>
              <Text color="secondary">
                Paper results per wallet. Shadow fills at the leader's own price; paper is the realistic
                copy. Unfollowing stops new copies, but sells are still mirrored until your copied positions
                close.
              </Text>
            </VStack>
            {error && <Banner status="error" title="Could not load followed wallets" description={error} />}
            <Table<Row>
              data={rows ?? []}
              columns={columns}
              idKey="address"
              density="compact"
              hasHover
              emptyState={
                <EmptyState
                  title={rows ? 'Not following anyone yet' : 'Loading…'}
                  description={rows ? 'Pick wallets on the Leaderboard tab.' : undefined}
                  isCompact
                />
              }
            />
          </VStack>
          {dialog}
        </LayoutContent>
      }
    />
  );
}
