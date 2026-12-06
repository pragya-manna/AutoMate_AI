import { useState, useEffect, useCallback } from 'react';
import {
  fetchDashboard,
  fetchDocuments,
  fetchAssignments,
  fetchMemory,
  fetchIntegrations,
  isConnected,
  onConnectionChange,
  probeBackend,
  mockDashboardData,
} from '@/api';

// Generic hook: tries real API, falls back to mock data
function useApiData<T>(
  fetcher: () => Promise<T>,
  mockData: T,
  deps: unknown[] = [],
  enabled: boolean = true
): { data: T; loading: boolean; error: string | null; usingMock: boolean; refetch: () => void } {
  const [data, setData] = useState<T>(mockData);
  const [loading, setLoading] = useState(enabled);
  const [error, setError] = useState<string | null>(null);
  const [usingMock, setUsingMock] = useState(true);

  const load = useCallback(async () => {
    if (!enabled) {
      setData(mockData);
      setUsingMock(true);
      setLoading(false);
      return;
    }
    setLoading(true);
    setError(null);
    try {
      const result = await fetcher();
      setData(result);
      setUsingMock(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load data');
      setData(mockData);
      setUsingMock(true);
    } finally {
      setLoading(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, enabled]);

  useEffect(() => {
    load();
  }, [load]);

  // Listen for connection changes and refetch when backend comes online
  useEffect(() => {
    const unsub = onConnectionChange((connected) => {
      if (connected && enabled) load();
    });
    return unsub;
  }, [load, enabled]);

  return { data, loading, error, usingMock, refetch: load };
}

export function useDashboard(userId?: string | null) {
  return useApiData(fetchDashboard, mockDashboardData, [userId ?? 'anon'], Boolean(userId));
}

export function useDocuments(userId?: string | null) {
  return useApiData(fetchDocuments, mockDashboardData.documents, [userId ?? 'anon'], Boolean(userId));
}

export function useAssignments(userId?: string | null) {
  return useApiData(fetchAssignments, mockDashboardData.assignments, [userId ?? 'anon'], Boolean(userId));
}

export function useMemory(userId?: string | null) {
  return useApiData(fetchMemory, mockDashboardData.memory, [userId ?? 'anon'], Boolean(userId));
}

export function useIntegrations(userId?: string | null) {
  return useApiData(fetchIntegrations, mockDashboardData.integrations, [userId ?? 'anon'], Boolean(userId));
}

export function useConnectionStatus() {
  const [connected, setConnectedState] = useState(isConnected());
  const [checked, setChecked] = useState(false);

  useEffect(() => {
    probeBackend().then(() => setChecked(true));
    const unsub = onConnectionChange((c) => setConnectedState(c));
    return unsub;
  }, []);

  return { connected, checked };
}
