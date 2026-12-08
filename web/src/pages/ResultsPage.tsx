// Results: started from the Astryx `dashboard` template (headline tiles, then
// supporting tables); its frame, gaps and padding are kept.

import {useCallback, useEffect, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Divider} from '@astryxdesign/core/Divider';
import {Grid} from '@astryxdesign/core/Grid';
import {Heading} from '@astryxdesign/core/Heading';
import {HStack} from '@astryxdesign/core/HStack';
import {Icon} from '@astryxdesign/core/Icon';
import {Layout, LayoutContent} from '@astryxdesign/core/Layout';
import {Link} from '@astryxdesign/core/Link';
import {MetadataList, MetadataListItem} from '@astryxdesign/core/MetadataList';
import {Table, pixel, proportional} from '@astryxdesign/core/Table';
import type {TableColumn} from '@astryxdesign/core/Table';
import {Text} from '@astryxdesign/core/Text';
import {VStack} from '@astryxdesign/core/VStack';
import {ArrowDownIcon, ArrowPathIcon as RefreshIcon, ArrowUpIcon} from '@heroicons/react/24/outline';
import {api} from '../api';
import type {BookSummary, OpenPosition, Report} from '../api';
import {cents, count, seconds, shortAddress, signedUsd, usd} from '../format';

type PositionRow = OpenPosition & {id: string; [key: string]: unknown};
type SkipRow = {id: string; reason: string; paper: number; shadow: number; [key: string]: unknown};

// ============= CARD COMPONENTS =============

function MetricCard({label, value, change, note}: {label: string; value: string; change?: number; note: string}) {
  return (
    <Card>
      <VStack gap={2}>
        <Heading level={4} accessibilityLevel={3}>
          {label}
        </Heading>
        <HStack gap={2} vAlign="center">
          <Heading level={2} accessibilityLevel={4}>
            {value}
          </Heading>
          {change != null && Math.abs(change) > 0.005 && (
            <Icon icon={change > 0 ? ArrowUpIcon : ArrowDownIcon} size="xsm" color={change > 0 ? 'success' : 'error'} />
          )}
        </HStack>
        <Text type="supporting" color="secondary">
          {note}
        </Text>
      </VStack>
    </Card>
  );
}

function BookCard({title, note, book}: {title: string; note: string; book: BookSummary}) {
  return (
    <Card>
      <VStack gap={4}>
        <VStack gap={1}>
          <Heading level={4} accessibilityLevel={3}>
            {title}
          </Heading>
          <Text type="supporting" color="secondary">
            {note}
          </Text>
        </VStack>
        <MetadataList>
          <MetadataListItem label="Equity">{usd(book.equity, 2)}</MetadataListItem>
          <MetadataListItem label="Cash">{usd(book.cash, 2)}</MetadataListItem>
          <MetadataListItem label="Open positions">{usd(book.position_value, 2)}</MetadataListItem>
          <MetadataListItem label="Realized">{signedUsd(book.realized)}</MetadataListItem>
          <MetadataListItem label="Unrealized">{signedUsd(book.unrealized)}</MetadataListItem>
          <MetadataListItem label="Fees paid">{usd(book.fees, 2)}</MetadataListItem>
        </MetadataList>
      </VStack>
    </Card>
  );
}

// ============= TABLE COMPONENTS =============

function TableCard<T extends {id: string}>({
  title,
  data,
  columns,
  empty,
}: {
  title: string;
  data: T[];
  columns: TableColumn<T>[];
  empty: string;
}) {
  return (
    <Card>
      <HStack hAlign="between" vAlign="center" paddingBlockEnd={6}>
        <Heading level={4} accessibilityLevel={3}>
          {title}
        </Heading>
      </HStack>
      <Table<T>
        data={data}
        columns={columns}
        idKey="id"
        density="compact"
        dividers="rows"
        hasHover
        emptyState={<Text color="secondary">{empty}</Text>}
      />
    </Card>
  );
}

const skipColumns: TableColumn<SkipRow>[] = [
  {key: 'reason', header: 'Reason', width: proportional(1)},
  {key: 'paper', header: 'Paper', width: pixel(96), align: 'end'},
  {key: 'shadow', header: 'Shadow', width: pixel(96), align: 'end'},
];

const positionColumns: TableColumn<PositionRow>[] = [
  {
    key: 'title',
    header: 'Market',
    width: proportional(3),
    renderCell: p => (
      <VStack gap={0.5}>
        {p.slug ? (
          <Link href={`https://polymarket.com/market/${p.slug}`} isExternalLink>
            {p.title ?? p.slug}
          </Link>
        ) : (
          <Text>{p.title ?? 'Unknown market'}</Text>
        )}
        <Text type="supporting" color="secondary">
          {p.outcome ?? ''} · copied from {shortAddress(p.leader)}
        </Text>
      </VStack>
    ),
  },
  {key: 'shares', header: 'Shares', width: pixel(96), align: 'end', renderCell: p => count(p.shares, 2)},
  {key: 'avg_price', header: 'Avg price', width: pixel(96), align: 'end', renderCell: p => p.avg_price.toFixed(3)},
  {key: 'mark', header: 'Mark', width: pixel(96), align: 'end', renderCell: p => (p.mark == null ? '–' : p.mark.toFixed(3))},
  {key: 'unrealized', header: 'Unrealized', width: pixel(112), align: 'end', renderCell: p => signedUsd(p.unrealized)},
];

// ============= MAIN COMPONENT =============

export default function ResultsPage() {
  const [report, setReport] = useState<Report | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setReport(await api.report());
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

  const paper = report?.books.paper;
  const shadow = report?.books.shadow;
  const cost = paper && shadow ? paper.pnl - shadow.pnl : undefined;
  const skips: SkipRow[] = (report?.skips ?? []).map(s => ({
    id: s.reason ?? 'unknown',
    reason: (s.reason ?? 'unknown').replaceAll('_', ' '),
    paper: s.paper,
    shadow: s.shadow,
  }));
  const positions: PositionRow[] = (report?.open_positions ?? []).map((p, i) => ({...p, id: `${i}`}));

  return (
    <Layout
      height="fill"
      content={
        <LayoutContent role="main" padding={6} label="Results">
          <VStack gap={6}>
            <HStack hAlign="between" vAlign="center">
              <Heading level={2}>Results</Heading>
              <Button label="Reload" variant="secondary" size="md" icon={<Icon icon={RefreshIcon} size="sm" />} clickAction={load} />
            </HStack>

            {error && <Banner status="error" title="Could not load results" description={error} />}

            {/* Headline tiles */}
            <Grid columns={{minWidth: 240, max: 4, repeat: 'fit'}} gap={4}>
              <MetricCard
                label="Paper PnL"
                value={signedUsd(paper?.pnl)}
                change={paper?.pnl}
                note="Realistic copy: latency, live order book, slippage cap, fees"
              />
              <MetricCard
                label="Shadow PnL"
                value={signedUsd(shadow?.pnl)}
                change={shadow?.pnl}
                note="Ideal copy: filled instantly at the leader's price"
              />
              <MetricCard
                label="Cost of copying"
                value={signedUsd(cost)}
                change={cost}
                note="Paper minus shadow. Near zero means the edge survives copying"
              />
              <MetricCard
                label="Copy speed"
                value={seconds(report?.fill_lag_s.p50)}
                note={`Median from leader's trade on-chain to our paper fill (${count(report?.fill_lag_s.n)} fills)`}
              />
            </Grid>

            <Divider />

            {/* Books */}
            <Heading level={3} accessibilityLevel={2}>
              Paper vs shadow
            </Heading>
            <Grid columns={{minWidth: 320, max: 2, repeat: 'fit'}} gap={4}>
              {paper && <BookCard title="Paper" note="What copying would really have done" book={paper} />}
              {shadow && <BookCard title="Shadow" note="The best a copier could possibly do" book={shadow} />}
            </Grid>

            <Divider />

            {/* Execution */}
            <Heading level={3} accessibilityLevel={2}>
              Execution
            </Heading>
            <Grid columns={{minWidth: 320, max: 2, repeat: 'fit'}} gap={4}>
              <Card>
                <VStack gap={4}>
                  <Heading level={4} accessibilityLevel={3}>
                    Speed and slippage
                  </Heading>
                  <MetadataList>
                    <MetadataListItem label="Trade on-chain → seen (median)">{seconds(report?.detect_lag_s.p50)}</MetadataListItem>
                    <MetadataListItem label="Trade on-chain → seen (90th pct)">{seconds(report?.detect_lag_s.p90)}</MetadataListItem>
                    <MetadataListItem label="Trade on-chain → paper fill (median)">{seconds(report?.fill_lag_s.p50)}</MetadataListItem>
                    <MetadataListItem label="Buy slippage vs leader (mean)">{cents(report?.buy_slippage_cents.mean)}</MetadataListItem>
                    <MetadataListItem label="Sell slippage vs leader (mean)">{cents(report?.sell_slippage_cents.mean)}</MetadataListItem>
                    <MetadataListItem label="Copied buys / sells">
                      {`${count(report?.buy_slippage_cents.n)} / ${count(report?.sell_slippage_cents.n)}`}
                    </MetadataListItem>
                    {!!report?.detect_lag_s.recovered && (
                      <MetadataListItem label="Recovered after restarts">{count(report.detect_lag_s.recovered)}</MetadataListItem>
                    )}
                  </MetadataList>
                </VStack>
              </Card>
              <TableCard title="Skipped copies" data={skips} columns={skipColumns} empty="Nothing skipped yet." />
            </Grid>

            <Divider />

            <TableCard
              title="Open paper positions"
              data={positions}
              columns={positionColumns}
              empty="No open positions."
            />
          </VStack>
        </LayoutContent>
      }
    />
  );
}
