import { describe, expect, test } from 'bun:test';
import {
  isQuotaStale,
  markQuotaLoaded,
  pickAutoLoadTargets,
  QUOTA_STALE_MS,
} from '@/features/quota/hooks/useQuotaAutoLoad';
import type { QuotaFileEntry } from '@/features/quota/logic';

const entry = (name: string): QuotaFileEntry => ({ type: 'codex', file: { name } });

describe('quota auto-load', () => {
  test('is stale only after more than five minutes, or in a new session', () => {
    markQuotaLoaded(1, 1000);
    expect(isQuotaStale(1, 1000 + QUOTA_STALE_MS)).toBe(false);
    expect(isQuotaStale(1, 1001 + QUOTA_STALE_MS)).toBe(true);
    expect(isQuotaStale(2, 1000)).toBe(true);
  });

  test('loads everything when stale, else only what was never loaded', () => {
    const entries = ['new', 'done', 'failed', 'busy'].map(entry);
    const statusOf = ({ file }: QuotaFileEntry) =>
      (({ done: 'success', failed: 'error', busy: 'loading' }) as const)[file.name];
    const names = (stale: boolean) =>
      pickAutoLoadTargets(entries, statusOf, stale).map(({ file }) => file.name);
    expect(names(true)).toEqual(['new', 'done', 'failed']);
    expect(names(false)).toEqual(['new']);
  });
});
