import {
  Plug,
  CheckCircle2,
  XCircle,
  Calendar,
  FileText,
  MessageSquare,
  Database,
  Cloud,
  ShieldCheck,
  Link2,
  Loader2,
} from 'lucide-react';
import { useEffect, useState } from 'react';
import { disconnectIntegration } from '@/api';
import type { AuthUser, DashboardData, Integration } from '@/types';

type Props = {
  data: DashboardData;
  user?: AuthUser | null;
  onGoogleLogin?: () => void;
  onRefresh?: () => void;
};

const providerIcons: Record<string, typeof Plug> = {
  google_classroom: FileText,
  microsoft_teams: MessageSquare,
  google_calendar: Calendar,
  google_drive: Cloud,
  notion: Database,
  slack: MessageSquare,
};

const providerColors: Record<string, string> = {
  google_classroom: 'bg-brand-100 text-brand-600',
  microsoft_teams: 'bg-brand-100 text-brand-600',
  google_calendar: 'bg-coral-100 text-coral-600',
  google_drive: 'bg-amber-100 text-amber-600',
  notion: 'bg-ink-100 text-ink-600',
  slack: 'bg-mint-100 text-mint-600',
};

export default function Integrations({ data, user, onGoogleLogin, onRefresh }: Props) {
  const [integrations, setIntegrations] = useState<Integration[]>(data.integrations);
  const [connecting, setConnecting] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);

  useEffect(() => {
    setIntegrations(data.integrations);
  }, [data.integrations]);

  const toggle = async (integration: Integration) => {
    const { provider, connected } = integration;
    setStatusMessage(null);

    if (provider.startsWith('google')) {
      if (!connected) {
        onGoogleLogin?.();
        return;
      }
      setConnecting(provider);
      try {
        await disconnectIntegration(provider);
        setIntegrations((prev) =>
          prev.map((i) => (i.provider.startsWith('google') ? { ...i, connected: false } : i))
        );
        onRefresh?.();
        setStatusMessage('Google services disconnected. Click Connect anytime to link a Google account.');
      } catch (err) {
        setStatusMessage(err instanceof Error ? err.message : 'Failed to disconnect Google.');
      } finally {
        setConnecting(null);
      }
      return;
    }

    setStatusMessage(`${integration.label} integration is coming soon.`);
  };

  const connectedCount = integrations.filter((i) => i.connected).length;

  return (
    <div className="space-y-6">
      {/* Summary */}
      <div className="rounded-2xl bg-ink-900 p-5">
        <div className="flex items-center justify-between">
          <div>
            <h3 className="font-display text-base font-bold text-white">Connected Services</h3>
            <p className="text-sm text-ink-400">
              {connectedCount} of {integrations.length} services connected
              {user ? ` · Signed in as ${user.email}` : ' · Sign in with Google to connect your account'}
            </p>
          </div>
          <div className="flex h-12 w-12 items-center justify-center rounded-xl bg-brand-500/15">
            <Plug className="h-6 w-6 text-brand-400" />
          </div>
        </div>
      </div>

      {statusMessage && (
        <div className="rounded-xl bg-brand-50 px-4 py-3 text-sm text-brand-800 ring-1 ring-brand-200">
          {statusMessage}
        </div>
      )}

      {/* Integration cards */}
      <div className="grid gap-4 sm:grid-cols-2">
        {integrations.map((integration) => {
          const Icon = providerIcons[integration.provider] || Plug;
          const color = providerColors[integration.provider] || 'bg-ink-100 text-ink-600';
          const isConnecting = connecting === integration.provider;
          const isGoogle = integration.provider.startsWith('google');

          return (
            <div key={integration.provider} className="card p-5">
              <div className="flex items-start justify-between">
                <div className="flex items-center gap-3">
                  <div className={`flex h-12 w-12 items-center justify-center rounded-xl ${color}`}>
                    <Icon className="h-6 w-6" />
                  </div>
                  <div>
                    <h4 className="font-semibold text-ink-900">{integration.label}</h4>
                    {integration.connected ? (
                      <div className="flex items-center gap-1 text-xs text-mint-600">
                        <CheckCircle2 className="h-3.5 w-3.5" />
                        Connected
                        {integration.lastSync && (
                          <span className="text-ink-400">
                            {' · '}Synced {new Date(integration.lastSync).toLocaleDateString('en-US', { month: 'short', day: 'numeric' })}
                          </span>
                        )}
                      </div>
                    ) : (
                      <div className="flex items-center gap-1 text-xs text-ink-400">
                        <XCircle className="h-3.5 w-3.5" />
                        Not connected
                      </div>
                    )}
                  </div>
                </div>
              </div>

              {integration.scopes.length > 0 && (
                <div className="mt-3 flex flex-wrap gap-1.5">
                  {integration.scopes.map((scope) => (
                    <span key={scope} className="rounded-md bg-ink-100 px-2 py-0.5 text-xs text-ink-500">
                      {scope}
                    </span>
                  ))}
                </div>
              )}

              <button
                onClick={() => void toggle(integration)}
                disabled={isConnecting || (!isGoogle && !integration.connected)}
                className={`mt-4 flex w-full items-center justify-center gap-2 rounded-xl py-2.5 text-sm font-semibold transition-all ${
                  integration.connected
                    ? 'bg-ink-100 text-ink-600 hover:bg-coral-50 hover:text-coral-600'
                    : isGoogle
                    ? 'bg-brand-500 text-white hover:bg-brand-600'
                    : 'bg-ink-100 text-ink-400 cursor-not-allowed'
                } disabled:opacity-60`}
              >
                {isConnecting ? (
                  <><Loader2 className="h-4 w-4 animate-spin" /> Updating...</>
                ) : integration.connected ? (
                  <>Disconnect</>
                ) : isGoogle ? (
                  <><Link2 className="h-4 w-4" /> Connect with Google</>
                ) : (
                  <>Coming Soon</>
                )}
              </button>
            </div>
          );
        })}
      </div>

      {/* Unified Google OAuth note */}
      <div className="card p-5">
        <div className="flex items-start gap-3">
          <ShieldCheck className="mt-0.5 h-5 w-5 shrink-0 text-brand-500" />
          <div>
            <h4 className="text-sm font-semibold text-ink-900">Per-Account Google Workspace Sync</h4>
            <p className="mt-1 text-sm text-ink-600">
              Whichever Google account you sign in with on AutoMate AI is automatically used for your
              Google Classroom coursework, Google Calendar events, and Google Drive notes. Each user&apos;s
              data and tokens are isolated to their own account.
            </p>
          </div>
        </div>
      </div>
    </div>
  );
}
