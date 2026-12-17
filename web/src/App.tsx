import { lazy, Suspense, useEffect, type ReactNode } from 'react';
import { MutationCache, QueryCache, QueryClient, QueryClientProvider, useQueryClient } from '@tanstack/react-query';
import { BrowserRouter, Navigate, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { ApiError, onUnauthorized, PREFIX } from './api/client';
import { keys, useSession } from './api/hooks';
import type { Session } from './api/types';
import { AppShell } from './shell/AppShell';
import { LoginPage, SetupPage } from './pages/auth/AuthPages';
import { MessagesPage } from './pages/messages/MessagesPage';
import { StatsPage } from './pages/stats/StatsPage';
import { FlowsPage } from './pages/flows/FlowsPage';
import { AccountsPage } from './pages/accounts/AccountsPage';
import { Toaster } from './ui/toast';
import { Splash } from './shell/Splash';

// The administration area is loaded only when an admin opens it.
const AdminPage = lazy(() => import('./pages/admin/AdminPage'));
// API tokens and the API documentation (2.10): rarely opened, own chunks
const TokensPage = lazy(() => import('./pages/api/TokensPage'));
const ApiDocsPage = lazy(() => import('./pages/api/ApiDocsPage'));

/** A 403 FORBIDDEN means the role changed (e.g. LDAP groups): reload the session so the UI follows. */
function onForbidden(err: unknown) {
  if (err instanceof ApiError && err.code === 'FORBIDDEN') void queryClient.invalidateQueries({ queryKey: keys.session });
}

const queryClient: QueryClient = new QueryClient({
  defaultOptions: { queries: { refetchOnWindowFocus: false } },
  queryCache: new QueryCache({ onError: onForbidden }),
  mutationCache: new MutationCache({ onError: onForbidden }),
});

/** On a 401 from any data call: mark the session as gone and go to the login screen. */
function UnauthorizedHandler() {
  const qc = useQueryClient();
  const navigate = useNavigate();
  const location = useLocation();
  useEffect(() => {
    onUnauthorized(() => {
      qc.setQueryData<Session | undefined>(keys.session, (s) => (s ? { ...s, authenticated: false, login: null } : s));
      void qc.invalidateQueries({ queryKey: keys.session });
      if (!location.pathname.startsWith('/login')) {
        navigate(`/login?next=${encodeURIComponent(location.pathname + location.search)}`, { replace: true });
      }
    });
    return () => onUnauthorized(null);
  }, [qc, navigate, location]);
  return null;
}

/** Sends the visitor to setup or login when the session requires it. */
function Protected({ children }: { children: ReactNode }) {
  const session = useSession();
  const location = useLocation();
  if (session.isPending) return <Splash />;
  if (session.isError) return <Splash error={session.error} onRetry={() => void session.refetch()} />;
  const s = session.data;
  if (s.needs_setup) return <Navigate to="/setup" replace />;
  if (!s.authenticated) {
    const next = location.pathname + location.search;
    return <Navigate to={next === '/' ? '/login' : `/login?next=${encodeURIComponent(next)}`} replace />;
  }
  return <>{children}</>;
}

/** Administrators only; others go back to the messages. */
function AdminOnly({ children }: { children: ReactNode }) {
  const session = useSession().data;
  if (session?.role !== 'admin') return <Navigate to="/" replace />;
  return (
    <Suspense fallback={<Splash />}>
      {children}
    </Suspense>
  );
}

/** Shown only while the session allows it (API switches, role); otherwise back to the messages. */
function When({ allowed, children }: { allowed: (s: Session) => boolean; children: ReactNode }) {
  const session = useSession().data;
  if (!session || !allowed(session)) return <Navigate to="/" replace />;
  return <Suspense fallback={<Splash />}>{children}</Suspense>;
}

function ToasterHost() {
  const { t } = useTranslation();
  return <Toaster closeLabel={t('common.close')} />;
}

export function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <BrowserRouter basename={PREFIX || '/'}>
        <UnauthorizedHandler />
        <Routes>
          <Route path="/login" element={<LoginPage />} />
          <Route path="/setup" element={<SetupPage />} />
          <Route
            element={
              <Protected>
                <AppShell />
              </Protected>
            }
          >
            <Route index element={<MessagesPage />} />
            <Route path="stats" element={<StatsPage />} />
            <Route path="flows" element={<FlowsPage />} />
            <Route path="accounts" element={<AccountsPage />} />
            <Route
              path="tokens"
              element={
                <When allowed={(s) => !!s.config.api?.tokens || s.role === 'admin'}>
                  <TokensPage />
                </When>
              }
            />
            <Route
              path="docs/api"
              element={
                <When allowed={(s) => !!s.config.api?.api}>
                  <ApiDocsPage />
                </When>
              }
            />
            <Route
              path="admin/*"
              element={
                <AdminOnly>
                  <AdminPage />
                </AdminOnly>
              }
            />
            <Route path="*" element={<Navigate to="/" replace />} />
          </Route>
        </Routes>
        <ToasterHost />
      </BrowserRouter>
    </QueryClientProvider>
  );
}
