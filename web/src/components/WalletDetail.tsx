import {Button} from '@astryxdesign/core/Button';
import {Heading} from '@astryxdesign/core/Heading';
import {HStack} from '@astryxdesign/core/HStack';
import {Link} from '@astryxdesign/core/Link';
import {List, ListItem} from '@astryxdesign/core/List';
import {MetadataList, MetadataListItem} from '@astryxdesign/core/MetadataList';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Text} from '@astryxdesign/core/Text';
import {VStack} from '@astryxdesign/core/VStack';
import type {FollowState, WalletScore} from '../api';
import {count, displayName, percent, profileUrl, usd} from '../format';
import {BacktestSection} from './BacktestSection';
import {FollowButton} from './FollowButton';
import {VERDICT_MEANING, VerdictLabel} from './Verdict';

interface Props {
  score: WalletScore;
  following: FollowState;
  onFollow: (wallet: string, name: string | null, score: WalletScore | null) => void;
  onUnfollow: (wallet: string, name: string | null) => void;
  onClose: () => void;
}

const PERIOD: Record<string, string> = {day: 'today', week: 'this week', month: 'this month', all: 'all time'};

/** Everything the scanner found about one wallet, and the follow decision. */
export function WalletDetail({score, following, onFollow, onUnfollow, onClose}: Props) {
  const ago = (Date.now() / 1000 - score.scanned_at) / 3600;
  return (
    <VStack gap={6}>
      <VStack gap={2}>
        <HStack hAlign="between" vAlign="center" gap={2}>
          <Heading level={3} maxLines={1}>
            {displayName(score.name, score.wallet)}
          </Heading>
          <Button label="Close" variant="ghost" size="sm" onClick={onClose} />
        </HStack>
        <Text type="code" color="secondary" wordBreak="break-all">
          {score.wallet}
        </Text>
        <Link href={profileUrl(score.wallet)} isExternalLink>
          Polymarket profile
        </Link>
      </VStack>

      <VStack gap={2}>
        <VerdictLabel score={score} />
        <Text color="secondary">{VERDICT_MEANING[score.verdict]}.</Text>
      </VStack>

      <FollowButton
        wallet={score.wallet}
        name={score.name}
        score={score}
        following={following}
        onFollow={onFollow}
        onUnfollow={onUnfollow}
        size="md"
      />

      <BacktestSection wallet={score.wallet} />

      {score.flags.length > 0 && (
        <List header={<Heading level={4}>Why</Heading>} hasDividers>
          {score.flags.map(flag => (
            <ListItem
              key={flag.code}
              align="first-line"
              startContent={
                <StatusDot
                  variant={flag.severity === 'avoid' ? 'error' : flag.severity === 'caution' ? 'warning' : 'neutral'}
                  label={flag.severity === 'info' ? 'for information' : flag.severity}
                />
              }
              label={flag.label}
              description={<Text type="supporting">{flag.detail}</Text>}
            />
          ))}
        </List>
      )}

      <MetadataList title={<Heading level={4}>Track record</Heading>}>
        <MetadataListItem label={`PnL ${PERIOD[score.window] ?? score.window}`}>
          {usd(score.pnl)}
        </MetadataListItem>
        <MetadataListItem label="Trades per day">{count(score.trades_per_day)}</MetadataListItem>
        <MetadataListItem label="Markets (recent trades)">{count(score.sample_markets)}</MetadataListItem>
        <MetadataListItem label="Median trade">{usd(score.median_trade_usd)}</MetadataListItem>
        <MetadataListItem label="Buys both sides">{percent(score.two_sided_share)}</MetadataListItem>
        <MetadataListItem label="Exits within an hour">{percent(score.short_hold_share)}</MetadataListItem>
        <MetadataListItem label="Crypto up/down trades">{percent(score.updown_share)}</MetadataListItem>
        <MetadataListItem label="Sports markets">{percent(score.delayed_share)}</MetadataListItem>
        <MetadataListItem label="Income from rewards">
          {score.rewards_usd ? usd(score.rewards_usd) : '–'}
        </MetadataListItem>
        <MetadataListItem label="Biggest position's share of profit">
          {percent(score.pnl_concentration)}
        </MetadataListItem>
        <MetadataListItem label="Last trade">
          {score.days_since_last_trade == null ? '–' : `${count(score.days_since_last_trade, 1)} days ago`}
        </MetadataListItem>
      </MetadataList>

      <Text type="supporting" color="secondary">
        Based on the last {count(score.sample_trades)} trades, analysed{' '}
        {ago < 1 ? 'within the hour' : `${Math.round(ago)} h ago`}.
      </Text>
    </VStack>
  );
}
