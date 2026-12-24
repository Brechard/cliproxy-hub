import { useCallback, useEffect, useRef } from 'react';
import { useQuotaStore } from '@/stores/useQuotaStore';
import { QUOTA_PAGE_SIZE } from '../constants';
import type { QuotaFileEntry } from '../logic';

export const QUOTA_STALE_MS = 5 * 60 * 1000;

/** The last load of every credential. Outlives the page, so coming back soon reuses the cache. */
let lastLoad: { session: number; at: number } | null = null;

export const markQuotaLoaded = (session: number, at = Date.now()) => {
  lastLoad = { session, at };
};

export const isQuotaStale = (session: number, now = Date.now()): boolean =>
  lastLoad?.session !== session || now - lastLoad.at > QUOTA_STALE_MS;

type QuotaStatus = 'idle' | 'loading' | 'success' | 'error';

/** Everything when stale, otherwise only credentials never loaded. Never one already loading. */
export const pickAutoLoadTargets = (
  entries: readonly QuotaFileEntry[],
  statusOf: (entry: QuotaFileEntry) => QuotaStatus | undefined,
  stale: boolean
): QuotaFileEntry[] =>
  entries.filter((entry) => {
    const status = statusOf(entry) ?? 'idle';
    return status !== 'loading' && (stale || status === 'idle');
  });

interface Options {
  /** Every credential, not only the visible tab or page. */
  entries: QuotaFileEntry[];
  /** False while the list loads, disconnected, or another load or reset runs. */
  ready: boolean;
  statusOf: (entry: QuotaFileEntry) => QuotaStatus | undefined;
  loadQuota: (targets: QuotaFileEntry[]) => Promise<void>;
}

/**
 * Loads every credential's quota when the page opens and when the window regains focus, unless
 * they were loaded in the last 5 minutes. No timer: an open, focused page is not reloaded.
 */
export function useQuotaAutoLoad({ entries, ready, statusOf, loadQuota }: Options) {
  const session = useQuotaStore((state) => state.cacheGeneration);
  const latest = useRef({ entries, ready, statusOf, loadQuota, session });
  const mounted = useRef(false);
  const running = useRef(false);

  const run = useCallback(async () => {
    const current = latest.current;
    if (!current.ready || running.current || document.visibilityState !== 'visible') return;
    const stale = isQuotaStale(current.session);
    const targets = pickAutoLoadTargets(current.entries, current.statusOf, stale);
    if (targets.length === 0) return;
    if (stale) markQuotaLoaded(current.session);
    running.current = true;
    try {
      // One page at a time, which keeps the page's cap on concurrent upstream reads.
      for (let start = 0; start < targets.length; start += QUOTA_PAGE_SIZE) {
        if (!mounted.current || latest.current.session !== current.session) return;
        await current.loadQuota(targets.slice(start, start + QUOTA_PAGE_SIZE));
      }
    } finally {
      running.current = false;
    }
  }, []);

  useEffect(() => {
    mounted.current = true;
    latest.current = { entries, ready, statusOf, loadQuota, session };
  });

  useEffect(() => {
    void run();
  }, [entries, ready, run, session]);

  useEffect(() => {
    const onFocus = () => void run();
    window.addEventListener('focus', onFocus);
    document.addEventListener('visibilitychange', onFocus);
    return () => {
      mounted.current = false;
      window.removeEventListener('focus', onFocus);
      document.removeEventListener('visibilitychange', onFocus);
    };
  }, [run]);
}
