import { describe, expect, test } from 'bun:test';
import {
  CATALOG_SYNC_PATH,
  HostCatalogSyncError,
  describeFailure,
  parseHostCatalogSync,
  runHostCatalogSync,
} from '../src/features/catalogSync/api';
import { refreshModelCatalog } from '../src/features/catalogSync/refreshModelCatalog';

const KEY = 'secret-management-key';
const SIGNED = { 'X-Quota-History': '1' };

const okBody = {
  exit_code: 0,
  output: ['OK: proxy uses the local catalog'],
  status: { ok: true, checked_at: '2026-12-21T20:00:00+00:00', changed_providers: ['claude'] },
};

type Reply = { status: number; body?: unknown; headers?: Record<string, string> } | 'down';

function fetchSequence(replies: Reply[]) {
  const urls: string[] = [];
  const impl = (async (url: string, init: RequestInit) => {
    urls.push(url);
    expect(init.method).toBe('POST');
    expect((init.headers as Record<string, string>).Authorization).toBe(`Bearer ${KEY}`);
    const reply = replies[urls.length - 1];
    if (!reply || reply === 'down') throw new TypeError('network');
    return new Response(reply.body === undefined ? '' : JSON.stringify(reply.body), {
      status: reply.status,
      headers: reply.headers,
    });
  }) as unknown as typeof fetch;
  return { impl, urls };
}

describe('parseHostCatalogSync', () => {
  test('ok needs exit 0 and an ok status', () => {
    expect(parseHostCatalogSync(okBody)).toEqual({
      ok: true,
      exitCode: 0,
      checkedAt: '2026-12-21T20:00:00+00:00',
      changedProviders: ['claude'],
      problems: [],
      output: ['OK: proxy uses the local catalog'],
    });
    expect(parseHostCatalogSync({ ...okBody, exit_code: 1 }).ok).toBe(false);
    expect(parseHostCatalogSync({ exit_code: 0, status: null }).ok).toBe(false);
    expect(() => parseHostCatalogSync([])).toThrow(HostCatalogSyncError);
  });

  test('failure reason prefers problems, then the last output line', () => {
    const failed = parseHostCatalogSync({
      exit_code: 1,
      output: ['INFO: x', 'FAIL: last'],
      status: { ok: false, problems: ['proxy misses claude-opus-5-6', 7] },
    });
    expect(describeFailure(failed)).toBe('proxy misses claude-opus-5-6');
    expect(describeFailure({ ...failed, problems: [] })).toBe('FAIL: last');
    expect(describeFailure({ ...failed, problems: [], output: [], exitCode: null })).toBe(
      'catalog sync did not finish'
    );
  });
});

describe('runHostCatalogSync', () => {
  test('skips unreachable and unsigned addresses, then uses the router', async () => {
    const { impl, urls } = fetchSequence([
      'down',
      { status: 200, body: okBody },
      { status: 200, body: okBody, headers: SIGNED },
    ]);
    const result = await runHostCatalogSync({
      baseUrls: ['https://a', 'b:1', 'https://c/'],
      managementKey: KEY,
      fetchImpl: impl,
    });
    expect(urls).toEqual([
      `https://a${CATALOG_SYNC_PATH}`,
      `http://b:1${CATALOG_SYNC_PATH}`,
      `https://c${CATALOG_SYNC_PATH}`,
    ]);
    expect(result?.ok).toBe(true);
  });

  test('returns null without a router, an older router or an installed script', async () => {
    for (const replies of [
      ['down'] as Reply[],
      [{ status: 501 }] as Reply[],
      [{ status: 404, body: { available: false }, headers: SIGNED }] as Reply[],
    ]) {
      const { impl } = fetchSequence(replies);
      expect(
        await runHostCatalogSync({ baseUrls: ['https://a'], managementKey: KEY, fetchImpl: impl })
      ).toBeNull();
    }
  });

  test('a signed rejection or a running sync is an error', async () => {
    for (const [status, message] of [
      [401, 'rejected the management key'],
      [409, 'already running'],
    ] as const) {
      const { impl } = fetchSequence([{ status, body: {}, headers: SIGNED }]);
      const run = runHostCatalogSync({
        baseUrls: ['https://a'],
        managementKey: KEY,
        fetchImpl: impl,
      });
      await expect(run).rejects.toThrow(message);
    }
  });

  test('never sends a request without a key', async () => {
    const { impl, urls } = fetchSequence([]);
    expect(
      await runHostCatalogSync({ baseUrls: ['https://a'], managementKey: '', fetchImpl: impl })
    ).toBeNull();
    expect(urls).toEqual([]);
  });
});

describe('refreshModelCatalog', () => {
  const deps = (hostResult: Awaited<ReturnType<typeof runHostCatalogSync>>) => {
    const calls = { proxy: 0 };
    return {
      calls,
      deps: {
        hostSync: async () => hostResult,
        proxyRefresh: async () => {
          calls.proxy++;
          return { changedProviders: ['codex'] };
        },
        baseUrls: () => ['https://a'],
        managementKey: () => KEY,
      },
    };
  };

  test('uses the host sync when present and skips the proxy refresh', async () => {
    const { calls, deps: d } = deps(parseHostCatalogSync(okBody));
    expect(await refreshModelCatalog(undefined, d)).toEqual({
      changedProviders: ['claude'],
      host: true,
    });
    expect(calls.proxy).toBe(0);
  });

  test('falls back to the proxy refresh without a host sync', async () => {
    const { calls, deps: d } = deps(null);
    expect(await refreshModelCatalog(undefined, d)).toEqual({
      changedProviders: ['codex'],
      host: false,
    });
    expect(calls.proxy).toBe(1);
  });

  test('a failed host check is an error with its reason', async () => {
    const failed = parseHostCatalogSync({
      exit_code: 1,
      status: { ok: false, problems: ['proxy misses claude-opus-5-6'] },
    });
    const { deps: d } = deps(failed);
    await expect(refreshModelCatalog(undefined, d)).rejects.toThrow('claude-opus-5-6');
  });
});
