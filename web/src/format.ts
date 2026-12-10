// Number and identity formatting shared by every page.

export function usd(value: number | null | undefined, digits = 0): string {
  if (value == null || Number.isNaN(value)) {
    return '–';
  }
  const abs = Math.abs(value).toLocaleString(undefined, {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
  return `${value < 0 ? '-' : ''}$${abs}`;
}

export function signedUsd(value: number | null | undefined): string {
  if (value == null) {
    return '–';
  }
  return `${value > 0.005 ? '+' : ''}${usd(value, 2)}`;
}

export function count(value: number | null | undefined, digits = 0): string {
  return value == null ? '–' : value.toLocaleString(undefined, {maximumFractionDigits: digits});
}

export function percent(value: number | null | undefined): string {
  return value == null ? '–' : `${Math.round(value * 100)}%`;
}

/** Signed percent with one decimal, for returns where 4.5% vs 5.2% matters. */
export function returnPct(value: number | null | undefined): string {
  if (value == null) {
    return '–';
  }
  const pct = value * 100;
  return `${pct > 0.05 ? '+' : ''}${pct.toFixed(1)}%`;
}

export function plural(n: number, word: string): string {
  return `${n.toLocaleString()} ${word}${n === 1 ? '' : 's'}`;
}

/** "3 days", "14 hours": the span between two unix times. */
export function span(fromTs: number, toTs: number): string {
  const hours = Math.max(0, toTs - fromTs) / 3600;
  return hours >= 48 ? plural(Math.round(hours / 24), 'day') : plural(Math.max(1, Math.round(hours)), 'hour');
}

export function seconds(value: number | null | undefined): string {
  return value == null ? '–' : `${value.toFixed(1)} s`;
}

export function cents(value: number | null | undefined): string {
  return value == null ? '–' : `${value.toFixed(2)}¢`;
}

export function shortAddress(address: string): string {
  return `${address.slice(0, 6)}…${address.slice(-4)}`;
}

/** Polymarket names that are just the wallet address (sometimes with a suffix) aren't names. */
export function hasRealName(name: string | null | undefined): name is string {
  return !!name && !/^0x[0-9a-f]{40}/i.test(name);
}

export function displayName(name: string | null | undefined, address: string): string {
  return hasRealName(name) ? name : shortAddress(address);
}

export function profileUrl(address: string): string {
  return `https://polymarket.com/profile/${address}`;
}
