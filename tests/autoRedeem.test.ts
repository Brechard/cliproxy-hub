import { beforeAll, describe, expect, test } from 'bun:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import i18n from '@/i18n';
import {
  parseAutoRedeem,
  parseLeadMinutes,
  requestAutoRedeem,
  resetsDueNow,
} from '@/features/autoRedeem/api';
import { AutoRedeemCard } from '@/features/autoRedeem/AutoRedeemCard';
import { AutoRedeemControl } from '@/features/autoRedeem/AutoRedeemControl';
import { CodexQuotaBody } from '@/features/quota/providers/codex/CodexQuotaBody';
import { bindQuotaClasses, QUOTA_CLASS_KEYS } from '@/features/quota/types';
import type { CodexQuotaState } from '@/types';
import { formatInstantShort } from '@/utils/quota';

const raw = {
  enabled: true,
  lead_seconds: 720,
  history: [{ at: 500, auth_index: 'a' }],
  resets: [
    {
      auth_index: 'a',
      id: 'r1',
      mode: 'wait',
      expires_at: 1060,
      next_try_at: 1000,
      tries: 2,
      last_error: 'http_429',
    },
    { auth_index: 'a', id: 'r2', mode: 'never', next_try_at: 1000 },
  ],
};
const signed = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'X-Quota-History': '1' } });

describe('auto-redeem client', () => {
  test('parses resets and drops malformed ones', () => {
    expect(parseAutoRedeem(raw).resets).toEqual([
      {
        authIndex: 'a',
        id: 'r1',
        mode: 'wait',
        expiresAtMs: 1_060_000,
        nextTryAtMs: 1_000_000,
        tries: 2,
        lastError: 'http_429',
      },
    ]);
    expect(() => parseAutoRedeem({})).toThrow();
  });

  test('skips servers that are not the router and sends the change', async () => {
    const calls: [string, RequestInit | undefined][] = [];
    const state = await requestAutoRedeem({
      baseUrls: ['http://proxy', 'http://proxy:8318'],
      managementKey: 'key',
      change: { authIndex: 'a', id: 'r1', mode: 'wait' },
      fetchImpl: (async (url: string, init?: RequestInit) => {
        calls.push([url, init]);
        return calls.length === 1 ? new Response('{}') : signed(raw);
      }) as unknown as typeof fetch,
    });
    expect(state?.enabled).toBe(true);
    expect(calls[1][0]).toBe('http://proxy:8318/v1/quota-history/auto-redeem');
    expect(calls[1][1]?.method).toBe('POST');
    expect(JSON.parse(String(calls[1][1]?.body))).toEqual({
      auth_index: 'a',
      id: 'r1',
      mode: 'wait',
    });
  });

  test('an older router reads as unavailable; a rejected change throws', async () => {
    const options = {
      baseUrls: ['http://proxy'],
      managementKey: 'key',
      fetchImpl: (async () => signed({}, 404)) as unknown as typeof fetch,
    };
    expect(await requestAutoRedeem(options)).toBeNull();
    await expect(
      requestAutoRedeem({ ...options, change: { authIndex: 'a', id: 'x', mode: 'auto' } })
    ).rejects.toThrow();
  });
});

describe('time before expiry', () => {
  test('accepts whole minutes from 1 to 1440', () => {
    expect(['1', ' 15 ', '1440'].map(parseLeadMinutes)).toEqual([1, 15, 1440]);
    expect(['', '0', '1441', '2.5', '-3', '1e2'].map(parseLeadMinutes)).toEqual(
      Array(6).fill(null)
    );
  });

  test('counts resets a longer time would use at once, except waiting ones', () => {
    const [reset] = parseAutoRedeem(raw).resets;
    const auto = { ...reset, mode: 'auto' as const };
    const now = auto.expiresAtMs - 10 * 60_000;
    expect(resetsDueNow([auto, reset], 5, now)).toBe(0);
    expect(resetsDueNow([auto, reset], 10, now)).toBe(1);
  });
});

describe('auto-redeem control', () => {
  beforeAll(async () => {
    await i18n.changeLanguage('en');
  });
  const state = parseAutoRedeem(raw);
  const [reset] = state.resets;
  const plan = {
    state,
    resetFor: () => reset,
    setMode: () => undefined,
    setLead: async () => true,
    saving: false,
  };

  test('the summary lists resets, the time before expiry and the last use', () => {
    const render = (enabled: boolean) =>
      renderToStaticMarkup(
        createElement(AutoRedeemCard, {
          plan: { ...plan, state: { ...state, enabled } },
          nameFor: () => 'Team',
        })
      );
    const html = render(true);
    expect(html).toContain('value="12"');
    expect(html).toContain('Team');
    expect(html).toContain(formatInstantShort(reset.expiresAtMs));
    expect(html).toContain(formatInstantShort(500_000));
    expect(render(false)).not.toContain('<input');
  });

  test('shows the next try, its reason and the hold switch', () => {
    const html = renderToStaticMarkup(createElement(AutoRedeemControl, { reset, plan }));
    expect(html).toContain(formatInstantShort(reset.nextTryAtMs));
    expect(html).toContain('http_429');
    expect(html).toContain('checked');
  });

  test('renders nothing for a reset the router does not know', () => {
    expect(renderToStaticMarkup(createElement(AutoRedeemControl, { reset: undefined, plan }))).toBe(
      ''
    );
  });

  test('sits under its own Codex credit', () => {
    const quota = {
      status: 'success',
      windows: [],
      rateLimitResetCredits: [
        { id: 'r1', status: 'available', grantedAt: '', expiresAt: '2099-01-01T00:00:00Z' },
      ],
    } as unknown as CodexQuotaState;
    const html = renderToStaticMarkup(
      createElement(CodexQuotaBody, {
        quota,
        classes: bindQuotaClasses(
          Object.fromEntries(QUOTA_CLASS_KEYS.map((key) => [key, key])),
          'test'
        ),
        resetControl: (id: string) => createElement('i', null, `control-${id}`),
      })
    );
    expect(html).toContain('control-r1');
  });
});
