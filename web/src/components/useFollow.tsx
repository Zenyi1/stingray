import {useState} from 'react';
import {AlertDialog} from '@astryxdesign/core/AlertDialog';
import {useToast} from '@astryxdesign/core/Toast';
import {api} from '../api';
import type {WalletScore} from '../api';
import {displayName, hasRealName} from '../format';

interface Pending {
  wallet: string;
  name: string | null;
  score: WalletScore;
}

/**
 * Follow / unfollow with a confirmation step for wallets labelled "avoid".
 * Render `dialog` once in the page that uses the hook.
 */
export function useFollow(onChanged: () => void) {
  const showToast = useToast();
  const [pending, setPending] = useState<Pending | null>(null);

  async function doFollow(wallet: string, name: string | null) {
    const label = hasRealName(name) ? name : null;
    try {
      await api.follow(wallet, label);
      showToast({body: `Following ${displayName(name, wallet)}. New trades are copied from now on.`});
      onChanged();
    } catch (error) {
      showToast({body: `Could not follow: ${(error as Error).message}`, type: 'error'});
    }
  }

  function follow(wallet: string, name: string | null, score: WalletScore | null) {
    if (score?.verdict === 'avoid') {
      setPending({wallet, name, score});
      return;
    }
    void doFollow(wallet, name);
  }

  async function unfollow(wallet: string, name: string | null) {
    try {
      const {following} = await api.unfollow(wallet);
      showToast({
        body:
          following === 'exiting'
            ? `Stopped copying ${displayName(name, wallet)}. Its sells are still mirrored until your copied positions close.`
            : `Stopped following ${displayName(name, wallet)}.`,
      });
      onChanged();
    } catch (error) {
      showToast({body: `Could not unfollow: ${(error as Error).message}`, type: 'error'});
    }
  }

  const reasons = pending?.score.flags
    .filter(flag => flag.severity === 'avoid')
    .map(flag => `${flag.label}: ${flag.detail}`)
    .join('. ');

  const dialog = (
    <AlertDialog
      isOpen={pending !== null}
      onOpenChange={isOpen => {
        if (!isOpen) {
          setPending(null);
        }
      }}
      title={`Follow ${pending ? displayName(pending.name, pending.wallet) : ''} anyway?`}
      description={`This wallet is labelled "avoid". ${reasons ?? ''}. Copying it is likely to lose money.`}
      actionLabel="Follow anyway"
      onAction={() => {
        if (pending) {
          void doFollow(pending.wallet, pending.name);
        }
        setPending(null);
      }}
    />
  );

  return {follow, unfollow, dialog};
}
