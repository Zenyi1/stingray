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
