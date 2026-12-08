import {useEffect, useState} from 'react';
import {AppShell} from '@astryxdesign/core/AppShell';
import {HStack} from '@astryxdesign/core/HStack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Text} from '@astryxdesign/core/Text';
import {TopNav, TopNavHeading, TopNavItem} from '@astryxdesign/core/TopNav';
import {api} from './api';
import type {Status} from './api';
import FollowingPage from './pages/FollowingPage';
import LeaderboardPage from './pages/LeaderboardPage';
import ResultsPage from './pages/ResultsPage';

const PAGES = {
  leaderboard: {label: 'Leaderboard', Page: LeaderboardPage},
  following: {label: 'Following', Page: FollowingPage},
  results: {label: 'Results', Page: ResultsPage},
} as const;
type PageKey = keyof typeof PAGES;

function pageFromHash(): PageKey {
  const key = window.location.hash.replace('#/', '');
  return key in PAGES ? (key as PageKey) : 'leaderboard';
}

function BotStatus() {
  const [status, setStatus] = useState<Status | null>(null);
  const [isOffline, setIsOffline] = useState(false);

  useEffect(() => {
    const poll = async () => {
      try {
        setStatus(await api.status());
        setIsOffline(false);
      } catch {
        setIsOffline(true);
      }
    };
    void poll();
    const timer = setInterval(() => void poll(), 15000);
    return () => clearInterval(timer);
  }, []);

  if (isOffline) {
    return (
      <HStack gap={2} vAlign="center">
        <StatusDot variant="error" label="Bot offline" />
        <Text type="supporting" color="secondary">Bot offline</Text>
      </HStack>
    );
  }
  if (!status) {
    return null;
  }
  const watching = status.watching
    ? `Watching ${status.watching} wallet${status.watching === 1 ? '' : 's'}`
    : 'Not following anyone yet';
  const isLive = status.watching > 0 && status.ws_connected;
  return (
    <HStack gap={2} vAlign="center">
      <StatusDot
        variant={isLive ? 'success' : status.watching ? 'warning' : 'neutral'}
        label={isLive ? 'Live' : 'Idle'}
        isPulsing={isLive}
        tooltip={`Polygon block ${status.block}`}
      />
      <Text type="supporting" color="secondary">
        {watching}
        {status.watching > 0 && !status.ws_connected ? ' · reconnecting' : ''}
      </Text>
    </HStack>
  );
}

export default function App() {
  const [page, setPage] = useState<PageKey>(pageFromHash);

  useEffect(() => {
    const onHash = () => setPage(pageFromHash());
    window.addEventListener('hashchange', onHash);
    return () => window.removeEventListener('hashchange', onHash);
  }, []);

  const {Page} = PAGES[page];
  return (
    <AppShell
      topNav={
        <TopNav
          heading={<TopNavHeading heading="stingray" subheading="Paper copy-trading · Polymarket" headingHref="#/leaderboard" />}
          startContent={(Object.keys(PAGES) as PageKey[]).map(key => (
            <TopNavItem key={key} label={PAGES[key].label} href={`#/${key}`} isSelected={key === page} />
          ))}
          endContent={<BotStatus />}
        />
      }>
      <Page />
    </AppShell>
  );
}
