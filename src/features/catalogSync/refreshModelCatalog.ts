import { modelsApi } from '@/services/api';
import { useAuthStore } from '@/stores';
import { serviceUrlCandidates } from '../quotaHistory/api';
import { readServiceUrlOverride } from '../quotaHistory/storage';
import {
  HostCatalogSyncError,
  describeFailure,
  runHostCatalogSync,
  type RunHostCatalogSyncOptions,
} from './api';

export interface ModelCatalogRefresh {
  changedProviders: string[];
  /** True when the host script downloaded, reloaded and verified the catalogs. */
  host: boolean;
}

export interface RefreshModelCatalogDeps {
  hostSync: (
    options: Omit<RunHostCatalogSyncOptions, 'fetchImpl'>
  ) => ReturnType<typeof runHostCatalogSync>;
  proxyRefresh: (isCurrent?: () => boolean) => Promise<{ changedProviders: string[] }>;
  baseUrls: () => string[];
  managementKey: () => string;
}

const defaultDeps: RefreshModelCatalogDeps = {
  hostSync: runHostCatalogSync,
  proxyRefresh: (isCurrent) => modelsApi.refreshCatalog(isCurrent),
  baseUrls: () => {
    const override = readServiceUrlOverride();
    if (override) return [override];
    return serviceUrlCandidates(useAuthStore.getState().apiBase, window.location);
  },
  managementKey: () => useAuthStore.getState().managementKey,
};

/**
 * Download, reload and verify the model catalogs. The host sync runs first because the
 * proxy's own refresh only re-reads local catalog files; without a host sync the proxy's
 * refresh is the whole job (it downloads when its catalogs are remote URLs).
 */
export async function refreshModelCatalog(
  isCurrent?: () => boolean,
  deps: RefreshModelCatalogDeps = defaultDeps
): Promise<ModelCatalogRefresh> {
  const result = await deps.hostSync({
    baseUrls: deps.baseUrls(),
    managementKey: deps.managementKey(),
  });
  if (!result) return { ...(await deps.proxyRefresh(isCurrent)), host: false };
  if (!result.ok) throw new HostCatalogSyncError(describeFailure(result));
  return { changedProviders: result.changedProviders, host: true };
}
