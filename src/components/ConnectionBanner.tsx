import { useState, useEffect } from 'react';
import { Wifi, WifiOff, Loader2, Server, X, LogIn } from 'lucide-react';
import { isConnected, onConnectionChange, probeBackend } from '@/api';
import type { AuthUser } from '@/types';

type BannerProps = {
  user?: AuthUser | null;
  onGoogleLogin?: () => void;
};

export default function ConnectionBanner({ user, onGoogleLogin }: BannerProps) {
  const [connected, setConnectedState] = useState<boolean | null>(isConnected());
  const [checking, setChecking] = useState(false);
  const [dismissed, setDismissed] = useState(false);

  useEffect(() => {
    const unsub = onConnectionChange((c) => setConnectedState(c));
    return unsub;
  }, []);

  if (dismissed) return null;
  if (connected === true && user) return null;

  const handleRetry = async () => {
    setChecking(true);
    await probeBackend();
    setChecking(false);
  };

  if (connected === true && !user) {
    return (
      <div className="flex flex-wrap items-center justify-between gap-3 bg-brand-50 px-4 py-2.5 text-sm ring-1 ring-brand-200">
        <div className="flex items-center gap-2.5">
          <LogIn className="h-4 w-4 text-brand-600" />
          <span className="font-medium text-brand-900">
            Previewing demo data. Sign in with Google to use your own Classroom, Calendar, and Drive notes.
          </span>
        </div>
        <div className="flex items-center gap-2">
          {onGoogleLogin && (
            <button
              onClick={onGoogleLogin}
              className="flex items-center gap-1.5 rounded-lg bg-brand-600 px-3 py-1.5 text-xs font-semibold text-white transition-colors hover:bg-brand-700"
            >
              Sign in with Google
            </button>
          )}
          <button
            onClick={() => setDismissed(true)}
            className="flex h-7 w-7 items-center justify-center rounded-lg text-brand-600 transition-colors hover:bg-brand-100"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="flex items-center justify-between gap-3 bg-amber-50 px-4 py-2.5 text-sm ring-1 ring-amber-200">
      <div className="flex items-center gap-2.5">
        {checking ? (
          <Loader2 className="h-4 w-4 animate-spin text-amber-600" />
        ) : (
          <WifiOff className="h-4 w-4 text-amber-600" />
        )}
        <span className="font-medium text-amber-800">
          {checking
            ? 'Checking backend connection...'
            : 'Demo mode — showing sample data. Connect your FastAPI backend for real data.'}
        </span>
      </div>
      <div className="flex items-center gap-2">
        <button
          onClick={handleRetry}
          disabled={checking}
          className="flex items-center gap-1.5 rounded-lg bg-amber-600 px-3 py-1.5 text-xs font-semibold text-white transition-colors hover:bg-amber-700"
        >
          <Wifi className="h-3.5 w-3.5" />
          Retry connection
        </button>
        <button
          onClick={() => setDismissed(true)}
          className="flex h-7 w-7 items-center justify-center rounded-lg text-amber-600 transition-colors hover:bg-amber-100"
        >
          <X className="h-4 w-4" />
        </button>
      </div>
    </div>
  );
}

export function ConnectionPill({ user }: { user?: AuthUser | null }) {
  const [connected, setConnectedState] = useState<boolean | null>(isConnected());

  useEffect(() => {
    const unsub = onConnectionChange((c) => setConnectedState(c));
    return unsub;
  }, []);

  if (connected === null) {
    return (
      <span className="flex items-center gap-1.5 rounded-full bg-ink-100 px-3 py-1 text-xs font-medium text-ink-500">
        <Loader2 className="h-3 w-3 animate-spin" />
        Checking...
      </span>
    );
  }

  return (
    <span
      className={`flex items-center gap-1.5 rounded-full px-3 py-1 text-xs font-semibold ${
        connected && user
          ? 'bg-mint-100 text-mint-700'
          : 'bg-amber-100 text-amber-700'
      }`}
    >
      {connected && user ? (
        <>
          <Server className="h-3 w-3" />
          Live Account
        </>
      ) : connected ? (
        <>
          <Server className="h-3 w-3" />
          Demo (Sign in)
        </>
      ) : (
        <>
          <WifiOff className="h-3 w-3" />
          Demo Mode
        </>
      )}
    </span>
  );
}
