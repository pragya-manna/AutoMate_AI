import { useState, useEffect, useCallback } from 'react';
import Landing from '@/components/Landing';
import DashboardLayout from '@/components/DashboardLayout';
import Overview from '@/components/pages/Overview';
import Documents from '@/components/pages/Documents';
import Agent from '@/components/pages/Agent';
import Assignments from '@/components/pages/Assignments';
import Memory from '@/components/pages/Memory';
import Integrations from '@/components/pages/Integrations';
import Settings from '@/components/pages/Settings';
import {
  clearAuthToken,
  consumeAuthRedirectFromHash,
  fetchCurrentUser,
  getAuthToken,
  getGoogleLoginUrl,
  logoutUser,
  mockDashboardData,
  probeBackend,
} from '@/api';
import { useDashboard } from '@/hooks';
import type { AuthUser, View, DashboardPage } from '@/types';

function App() {
  const [view, setView] = useState<View>('landing');
  const [page, setPage] = useState<DashboardPage>('overview');
  const [user, setUser] = useState<AuthUser | null>(null);
  const [authLoading, setAuthLoading] = useState<boolean>(() => Boolean(getAuthToken()));
  const [authError, setAuthError] = useState<string | null>(null);

  const loadAuth = useCallback(async () => {
    const token = getAuthToken();
    if (!token) {
      setUser(null);
      setAuthLoading(false);
      return;
    }
    setAuthLoading(true);
    try {
      const me = await fetchCurrentUser();
      setUser(me);
      setView('app');
      setAuthError(null);
    } catch {
      clearAuthToken();
      setUser(null);
    } finally {
      setAuthLoading(false);
    }
  }, []);

  useEffect(() => {
    const { token, error } = consumeAuthRedirectFromHash();
    if (error) {
      setAuthError(`Google sign-in failed (${error}). Please try again.`);
    }
    probeBackend();
    if (token || getAuthToken()) {
      void loadAuth();
    } else {
      setAuthLoading(false);
    }
  }, [loadAuth]);

  const handleGoogleLogin = () => {
    setAuthError(null);
    window.location.href = getGoogleLoginUrl();
  };

  const handleLogout = async () => {
    await logoutUser();
    setUser(null);
    setView('landing');
    setPage('overview');
  };

  const { data: realData, usingMock, refetch } = useDashboard(user?.id);
  const data = view === 'app' && user && !usingMock ? realData : mockDashboardData;

  if (view === 'landing') {
    return (
      <Landing
        user={user}
        authLoading={authLoading}
        authError={authError}
        onGoogleLogin={handleGoogleLogin}
        onLaunch={() => setView('app')}
      />
    );
  }

  return (
    <DashboardLayout
      page={page}
      setPage={setPage}
      onExit={() => setView('landing')}
      user={user}
      onGoogleLogin={handleGoogleLogin}
      onLogout={handleLogout}
      data={data}
    >
      {page === 'overview' && <Overview data={data} setPage={setPage} user={user} />}
      {page === 'documents' && (
        <Documents data={data} user={user} onRefresh={refetch} onGoogleLogin={handleGoogleLogin} />
      )}
      {page === 'agent' && <Agent data={data} user={user} onRefresh={refetch} />}
      {page === 'assignments' && <Assignments data={data} user={user} onRefresh={refetch} />}
      {page === 'memory' && <Memory data={data} user={user} />}
      {page === 'integrations' && (
        <Integrations
          data={data}
          user={user}
          onGoogleLogin={handleGoogleLogin}
          onRefresh={refetch}
        />
      )}
      {page === 'settings' && <Settings />}
    </DashboardLayout>
  );
}

export default App;
