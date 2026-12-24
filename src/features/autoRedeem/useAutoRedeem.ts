import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useAuthStore, useNotificationStore, useQuotaStore } from '@/stores';
import { serviceUrlCandidates } from '../quotaHistory/api';
import { readServiceUrlOverride } from '../quotaHistory/storage';
import {
  requestAutoRedeem,
  type AutoRedeemMode,
  type AutoRedeemReset,
  type AutoRedeemState,
} from './api';

const REFRESH_INTERVAL_MS = 60 * 1000;

export interface AutoRedeemPlan {
  resetFor: (authIndex: string | null, id: string) => AutoRedeemReset | undefined;
  setMode: (reset: AutoRedeemReset, mode: AutoRedeemMode) => void;
  saving: boolean;
}

/**
 * The router's plan for banked resets, reloaded every minute while the tab is visible.
 * Null when the router does not offer it or it is switched off there.
 */
export function useAutoRedeem(): AutoRedeemPlan | null {
  const { t } = useTranslation();
  const connected = useAuthStore((state) => state.connectionStatus === 'connected');
  const apiBase = useAuthStore((state) => state.apiBase);
  const managementKey = useAuthStore((state) => state.managementKey);
  const generation = useQuotaStore((state) => state.cacheGeneration);
  const showNotification = useNotificationStore((state) => state.showNotification);
  const [result, setResult] = useState<{ scope: string; state: AutoRedeemState | null }>();
  const [saving, setSaving] = useState(false);
  // Numbers every request, so a slow read cannot overwrite a newer change.
  const requestRef = useRef(0);
  const scope = `${generation}|${apiBase}`;

  const send = useCallback(
    async (change?: { authIndex: string; id: string; mode: AutoRedeemMode }) => {
      const requestId = ++requestRef.current;
      const override = readServiceUrlOverride();
      const state = await requestAutoRedeem({
        baseUrls: override ? [override] : serviceUrlCandidates(apiBase, window.location),
        managementKey,
        change,
      });
      if (change && !state) throw new Error('Auto-redeem unavailable');
      if (requestId === requestRef.current) setResult({ scope, state });
    },
    [apiBase, managementKey, scope]
  );

  useEffect(() => {
    if (!connected) return;
    const load = () => {
      // A failed read keeps the last plan; the next one is a minute away.
      if (document.visibilityState === 'visible') void send().catch(() => undefined);
    };
    load();
    const timer = window.setInterval(load, REFRESH_INTERVAL_MS);
    document.addEventListener('visibilitychange', load);
    return () => {
      requestRef.current += 1;
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', load);
    };
  }, [connected, send]);

  const setMode = useCallback(
    (reset: AutoRedeemReset, mode: AutoRedeemMode) => {
      setSaving(true);
      send({ authIndex: reset.authIndex, id: reset.id, mode })
        .catch(() => showNotification(t('auto_redeem.save_failed'), 'error'))
        .finally(() => setSaving(false));
    },
    [send, showNotification, t]
  );

  const state = connected && result?.scope === scope ? result.state : null;
  if (!state?.enabled) return null;
  return {
    resetFor: (authIndex, id) =>
      state.resets.find((reset) => reset.authIndex === authIndex && reset.id === id),
    setMode,
    saving,
  };
}
