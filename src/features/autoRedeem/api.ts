/**
 * Client for the reset router's automatic use of banked resets (router/auto_redeem.py).
 * The router decides and redeems; the panel only shows the plan and sets when it happens.
 * Same service, addresses and bearer key as the quota history.
 */

import { HISTORY_PATH, HISTORY_SERVICE_HEADER, normalizeServiceUrl } from '../quotaHistory/api';

export const AUTO_REDEEM_PATH = `${HISTORY_PATH}/auto-redeem`;

export const MAX_LEAD_MINUTES = 1440;

/** auto: used at the chosen time before expiry. wait: held until the last minute before expiry. */
export type AutoRedeemMode = 'auto' | 'wait';

export interface AutoRedeemReset {
  authIndex: string;
  id: string;
  mode: AutoRedeemMode;
  expiresAtMs: number;
  nextTryAtMs: number;
  tries: number;
  lastError: string | null;
}

export interface AutoRedeemState {
  enabled: boolean;
  leadMinutes: number;
  lastUsed: { authIndex: string; atMs: number } | null;
  resets: AutoRedeemReset[];
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

const finite = (value: unknown): value is number =>
  typeof value === 'number' && Number.isFinite(value);

/** Validate untrusted JSON; drops malformed resets. */
export function parseAutoRedeem(raw: unknown): AutoRedeemState {
  if (
    !isRecord(raw) ||
    typeof raw.enabled !== 'boolean' ||
    !finite(raw.lead_seconds) ||
    !Array.isArray(raw.resets)
  ) {
    throw new Error('Unexpected auto-redeem response');
  }
  const resets = raw.resets.flatMap((entry): AutoRedeemReset[] => {
    if (
      !isRecord(entry) ||
      typeof entry.auth_index !== 'string' ||
      typeof entry.id !== 'string' ||
      (entry.mode !== 'auto' && entry.mode !== 'wait') ||
      !finite(entry.expires_at) ||
      !finite(entry.next_try_at)
    ) {
      return [];
    }
    return [
      {
        authIndex: entry.auth_index,
        id: entry.id,
        mode: entry.mode,
        expiresAtMs: entry.expires_at * 1000,
        nextTryAtMs: entry.next_try_at * 1000,
        tries: finite(entry.tries) ? entry.tries : 0,
        lastError: typeof entry.last_error === 'string' ? entry.last_error : null,
      },
    ];
  });
  const last: unknown = Array.isArray(raw.history) ? raw.history[raw.history.length - 1] : null;
  return {
    enabled: raw.enabled,
    leadMinutes: Math.round(raw.lead_seconds / 60),
    lastUsed:
      isRecord(last) && typeof last.auth_index === 'string' && finite(last.at)
        ? { authIndex: last.auth_index, atMs: last.at * 1000 }
        : null,
    resets,
  };
}

/** Whole minutes from 1 to 24 hours, or null. */
export function parseLeadMinutes(input: string): number | null {
  const text = input.trim();
  const minutes = /^\d{1,4}$/.test(text) ? Number(text) : 0;
  return minutes >= 1 && minutes <= MAX_LEAD_MINUTES ? minutes : null;
}

/** How many resets a new time would make the router use at once. */
export const resetsDueNow = (
  resets: readonly AutoRedeemReset[],
  leadMinutes: number,
  now: number
): number =>
  resets.filter((reset) => reset.mode === 'auto' && reset.expiresAtMs - leadMinutes * 60_000 <= now)
    .length;

export type AutoRedeemChange =
  { authIndex: string; id: string; mode: AutoRedeemMode } | { leadMinutes: number };

export interface AutoRedeemRequest {
  baseUrls: readonly string[];
  managementKey: string;
  /** Omitted, the current plan is read. */
  change?: AutoRedeemChange;
  signal?: AbortSignal;
  fetchImpl?: typeof fetch;
}

/**
 * Ask each address in order. Returns null when no router offers auto-redeem (unreachable,
 * another server, or an older router), so the panel shows nothing about it.
 */
export async function requestAutoRedeem({
  baseUrls,
  managementKey,
  change,
  signal,
  fetchImpl = fetch,
}: AutoRedeemRequest): Promise<AutoRedeemState | null> {
  if (!managementKey) return null;
  for (const base of new Set(baseUrls.map(normalizeServiceUrl).filter(Boolean))) {
    let response: Response;
    try {
      response = await fetchImpl(`${base}${AUTO_REDEEM_PATH}`, {
        method: change ? 'POST' : 'GET',
        headers: {
          Authorization: `Bearer ${managementKey}`,
          ...(change ? { 'Content-Type': 'application/json' } : {}),
        },
        body: change
          ? JSON.stringify(
              'leadMinutes' in change
                ? { lead_minutes: change.leadMinutes }
                : { auth_index: change.authIndex, id: change.id, mode: change.mode }
            )
          : undefined,
        cache: 'no-store',
        credentials: 'omit',
        signal,
      });
    } catch (error) {
      if (signal?.aborted) throw error;
      continue;
    }
    // Only the router signs its responses; anything else at this path is another server.
    if (response.headers.get(HISTORY_SERVICE_HEADER) !== '1') continue;
    if (response.status === 404 && !change) return null;
    if (!response.ok) throw new Error(`Auto-redeem returned ${response.status}`);
    return parseAutoRedeem(await response.json());
  }
  return null;
}
