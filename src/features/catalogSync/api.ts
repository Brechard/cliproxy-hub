/**
 * Client for the host catalog sync served by the reset router (router/catalog_sync.py).
 *
 * Where the proxy reads its model catalogs from local files, its own POST /models/refresh only
 * re-reads them; a host script downloads them. The router runs that script on request under
 * the quota history prefix, so the same addresses and the same bearer key apply. Not the
 * Management API, so it bypasses apiClient; the key is never stored, logged or surfaced.
 */

import { HISTORY_PATH, HISTORY_SERVICE_HEADER, normalizeServiceUrl } from '../quotaHistory/api';

export const CATALOG_SYNC_PATH = `${HISTORY_PATH}/catalog-sync`;

export interface HostCatalogSyncResult {
  ok: boolean;
  exitCode: number | null;
  checkedAt: string | null;
  changedProviders: string[];
  problems: string[];
  /** Last output lines of the script, for the failure message. */
  output: string[];
}

export class HostCatalogSyncError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'HostCatalogSyncError';
  }
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

const strings = (value: unknown): string[] =>
  Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [];

/** Validate the router's POST body; a run counts as ok only with exit 0 and an ok status file. */
export function parseHostCatalogSync(raw: unknown): HostCatalogSyncResult {
  if (!isRecord(raw)) throw new HostCatalogSyncError('Unexpected catalog sync response');
  const exitCode =
    typeof raw.exit_code === 'number' && Number.isInteger(raw.exit_code) ? raw.exit_code : null;
  const status = isRecord(raw.status) ? raw.status : {};
  return {
    ok: exitCode === 0 && status.ok === true,
    exitCode,
    checkedAt: typeof status.checked_at === 'string' ? status.checked_at : null,
    changedProviders: strings(status.changed_providers),
    problems: strings(status.problems),
    output: strings(raw.output),
  };
}

/** Short reason for a failed run: the status file's problems, else the script's last line. */
export function describeFailure(result: HostCatalogSyncResult): string {
  if (result.problems.length) return result.problems.join('; ');
  const last = result.output[result.output.length - 1];
  if (last) return last;
  return result.exitCode === null ? 'catalog sync did not finish' : `exit code ${result.exitCode}`;
}

export interface RunHostCatalogSyncOptions {
  baseUrls: readonly string[];
  managementKey: string;
  signal?: AbortSignal;
  fetchImpl?: typeof fetch;
}

/**
 * Ask each address in order. Returns null when no router offers the sync (unreachable, another
 * server, an older router, or no script installed), so the caller falls back to the proxy's
 * refresh. Throws when the router refused (bad key, a run already in progress).
 */
export async function runHostCatalogSync({
  baseUrls,
  managementKey,
  signal,
  fetchImpl = fetch,
}: RunHostCatalogSyncOptions): Promise<HostCatalogSyncResult | null> {
  const list = [...new Set(baseUrls.map(normalizeServiceUrl).filter(Boolean))];
  if (!managementKey) return null;
  for (const base of list) {
    let response: Response;
    try {
      response = await fetchImpl(`${base}${CATALOG_SYNC_PATH}`, {
        method: 'POST',
        headers: { Authorization: `Bearer ${managementKey}` },
        cache: 'no-store',
        credentials: 'omit',
        signal,
      });
    } catch (error) {
      if (signal?.aborted) throw error;
      continue;
    }
    // Only the router signs its responses; anything else at this path is not the sync.
    if (response.headers.get(HISTORY_SERVICE_HEADER) !== '1') continue;
    if (response.status === 404) return null;
    if (response.status === 401 || response.status === 403) {
      throw new HostCatalogSyncError('Catalog sync rejected the management key');
    }
    if (response.status === 409) {
      throw new HostCatalogSyncError('A catalog sync is already running');
    }
    if (!response.ok) throw new HostCatalogSyncError(`Catalog sync returned ${response.status}`);
    let body: unknown;
    try {
      body = await response.json();
    } catch {
      throw new HostCatalogSyncError('Unexpected catalog sync response');
    }
    return parseHostCatalogSync(body);
  }
  return null;
}
