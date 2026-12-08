import {Button} from '@astryxdesign/core/Button';
import type {FollowState, WalletScore} from '../api';

interface Props {
  wallet: string;
  name: string | null;
  score: WalletScore | null;
  following: FollowState | 'stopped';
  onFollow: (wallet: string, name: string | null, score: WalletScore | null) => void;
  onUnfollow: (wallet: string, name: string | null) => void;
  size?: 'sm' | 'md';
}

export function FollowButton({wallet, name, score, following, onFollow, onUnfollow, size = 'sm'}: Props) {
  if (following === 'following') {
    return <Button label="Unfollow" variant="secondary" size={size} onClick={() => onUnfollow(wallet, name)} />;
  }
  return (
    <Button
      label={following === 'exiting' ? 'Follow again' : 'Follow'}
      variant={score?.verdict === 'copyable' ? 'primary' : 'secondary'}
      size={size}
      onClick={() => onFollow(wallet, name, score)}
    />
  );
}
