/** Administration API (2.8, admins only) - see docs/DESIGN-v2.md, "Administration". */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { api } from './client';
import { keys as baseKeys } from './hooks';
import type { AuthMode } from './types';

export type Role = 'admin' | 'operator';
export type SettingType = 'str' | 'int' | 'float' | 'bool' | 'list' | 'enum';
export type SettingValue = string | number | boolean | string[] | null;
export type Source = 'default' | 'env' | 'panel';
export type Applies = 'now' | 'import' | 'restart';

export interface SettingItem {
  key: string;
  group: string;
  type: SettingType;
  value: SettingValue;
  default: SettingValue;
  env: SettingValue;
  env_set: boolean;
  source: Source;
  secret: boolean;
  /** secrets only: a value exists (it is never sent) */
  is_set: boolean | null;
  bootstrap: boolean;
  /** read by run.sh / docker compose only */
  shell: boolean;
  applies: Applies;
  description: string;
  choices: string[];
  min: number | null;
  max: number | null;
  optional: boolean;
  restart_pending: boolean;
  updated_at: string | null;
  updated_by: string | null;
  error: string | null;
}

export interface SettingsData {
  groups: string[];
  settings: SettingItem[];
}

export interface SettingsSave {
  values: Record<string, SettingValue>;
  reset: string[];
}

export interface AccessUser {
  login: string;
  /** what the URLs take: the login, the object ID for Microsoft Entra ID users (2.11) */
  key?: string;
  mode: AuthMode;
  role: Role | null;
  /** a local account exists */
  account: boolean;
  /** no own entry: DEFAULT_SERVER_ACCESS applies */
  default: boolean;
  /** null = every server (when not default) */
  servers: string[] | null;
  last_login: string | null;
  updated_at: string | null;
  updated_by: string | null;
}

export interface AccessServer {
  host: string;
  admin_only: boolean;
  /** has documents (false: listed as admin-only before any data arrived) */
  seen: boolean;
}

export interface AccessData {
  auth_mode: AuthMode;
  ldap_groups: boolean | null;
  users: AccessUser[];
  servers: AccessServer[];
  admin_only: string[];
  default_access: 'all' | 'none';
}

export interface LdapCheck {
  ok: boolean;
  lines: string[];
}

export const adminKeys = {
  settings: ['admin', 'settings'] as const,
  access: ['admin', 'access'] as const,
};

export function useAdminSettings() {
  return useQuery({ queryKey: adminKeys.settings, queryFn: () => api.get<SettingsData>('/admin/settings'), retry: false });
}

export function useSaveSettings() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: SettingsSave) => api.put<SettingsData>('/admin/settings', body),
    onSuccess: (data) => {
      qc.setQueryData(adminKeys.settings, data);
      // the session carries display settings (title, page sizes, hidden columns); access may depend on settings
      void qc.invalidateQueries({ queryKey: baseKeys.session });
      void qc.invalidateQueries({ queryKey: adminKeys.access });
    },
  });
}

export function useAdminAccess() {
  return useQuery({ queryKey: adminKeys.access, queryFn: () => api.get<AccessData>('/admin/access'), retry: false });
}

export function useAccessMutations() {
  const qc = useQueryClient();
  const done = () => {
    void qc.invalidateQueries({ queryKey: adminKeys.access });
    void qc.invalidateQueries({ queryKey: baseKeys.users });
  };
  return {
    setServers: useMutation({
      mutationFn: (b: { login: string; servers: string[] | null }) =>
        api.put(`/admin/access/${encodeURIComponent(b.login)}`, { servers: b.servers }),
      onSuccess: done,
    }),
    clearServers: useMutation({
      mutationFn: (login: string) => api.del(`/admin/access/${encodeURIComponent(login)}`),
      onSuccess: done,
    }),
    setRole: useMutation({
      mutationFn: (b: { login: string; role: Role }) => api.put(`/users/${encodeURIComponent(b.login)}`, { role: b.role }),
      onSuccess: done,
    }),
    servers: useMutation({
      mutationFn: (b: { admin_only?: string[]; default_access?: 'all' | 'none' }) => api.put<AccessData>('/admin/servers', b),
      onSuccess: (data) => {
        qc.setQueryData(adminKeys.access, data);
        void qc.invalidateQueries({ queryKey: adminKeys.settings });
      },
    }),
  };
}

export function useLdapCheck() {
  return useMutation({ mutationFn: (login: string) => api.post<LdapCheck>('/admin/ldap-test', { login }) });
}

/** Microsoft Entra ID check (2.11): endpoints, keys, Graph permissions, groups and optionally one user's role. */
export function useEntraCheck() {
  return useMutation({ mutationFn: (upn: string) => api.post<LdapCheck>('/admin/entra-test', { upn }) });
}
