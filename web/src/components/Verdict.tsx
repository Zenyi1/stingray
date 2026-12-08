import {HStack} from '@astryxdesign/core/HStack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Text} from '@astryxdesign/core/Text';
import type {Verdict, WalletScore} from '../api';

const DOT: Record<Verdict, 'success' | 'warning' | 'error'> = {
  copyable: 'success',
  caution: 'warning',
  avoid: 'error',
};

export const VERDICT_MEANING: Record<Verdict, string> = {
  copyable: 'Its edge should survive a ~2 s copy delay',
  caution: 'Copyable, but the track record is thin or lumpy',
  avoid: 'Its edge comes from speed, spread or rewards: copying likely loses',
};

/** A wallet's verdict: status dot plus its main label. Repeated per row, so no Badge. */
export function VerdictLabel({score}: {score: WalletScore | null}) {
  if (!score) {
    return (
      <HStack gap={2} vAlign="center">
        <StatusDot variant="neutral" label="Not analysed yet" isPulsing />
        <Text color="secondary">Analysing…</Text>
      </HStack>
    );
  }
  return (
    <HStack gap={2} vAlign="center">
      <StatusDot
        variant={DOT[score.verdict]}
        label={score.verdict}
        tooltip={VERDICT_MEANING[score.verdict]}
      />
      <Text weight="medium">{score.label}</Text>
    </HStack>
  );
}
