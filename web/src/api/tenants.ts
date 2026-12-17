/** Exchange Online tenants of the administration panel (2.9, admins only) - see docs/DESIGN-v2.md. */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { api } from './client';

export type TenantAuth = 'secret' | 'certificate';
export type TenantDetails = 'failed' | 'all' | 'none';

export interface CertificateInfo {
  format: 'pem' | 'pfx';
  subject: string;
  /** ISO 8601 */
  not_after: string;
  /** base64url SHA-256 of the certificate, as Entra shows it */
  x5t_s256: string;
}

export interface TenantStatus {
  at: string | null;
  done: boolean;
  records: number;
  documents: number;
  unchanged: number;
  details: number;
  headers: number;
  headers_found: number;
  header_errors: number;
  headers_forbidden?: number;
  headers_no_mailbox?: number;
  /** first header error of the run, with a hint (English, from the server) */
  header_error?: string;
  error: string;
}

export interface Tenant {
  name: string;
  source: 'panel' | 'file';
  /** a file tenant whose name is also in the panel (the panel wins) */
  overridden: boolean;
  tenant_id: string;
  client_id: string;
  auth: TenantAuth;
  enabled: boolean;
  details: TenantDetails;
  headers: boolean;
  /** a secret or certificate is stored (never sent) */
  secret_set: boolean;
  certificate: CertificateInfo | null;
  /** the tenant cannot be used (e.g. a secret that cannot be decrypted) */
  error: string | null;
  status: TenantStatus | null;
  updated_at: string | null;
  updated_by: string | null;
}

export interface TenantsData {
  import_enabled: boolean;
  config_file: string | null;
  file_error: string | null;
  tenants: Tenant[];
}

export interface Upload {
  data: string;
  filename?: string;
}

/** Create / change body: omitted secrets are kept. */
export interface TenantBody {
  name?: string;
  tenant_id?: string;
  client_id?: string;
  auth?: TenantAuth;
  enabled?: boolean;
  details?: TenantDetails;
  headers?: boolean;
  client_secret?: string;
  certificate?: Upload;
  private_key?: Upload;
  certificate_password?: string;
}

export interface TenantCheck {
  ok: boolean;
  lines: string[];
}

/** Upload limits of the server (bytes). */
export const MAX_CERTIFICATE = 32 * 1024;
export const MAX_KEY = 8 * 1024;

export const tenantKeys = { all: ['admin', 'exchange-online'] as const };

const path = (name: string) => `/admin/exchange-online/tenants/${encodeURIComponent(name)}`;

export function useTenants() {
  return useQuery({
    queryKey: tenantKeys.all,
    queryFn: () => api.get<TenantsData>('/admin/exchange-online'),
    retry: false,
    // the last import result changes with every run (minutes apart); only while the tab is visible
    refetchInterval: 60_000,
  });
}

export function useTenantMutations() {
  const qc = useQueryClient();
  const done = () => void qc.invalidateQueries({ queryKey: tenantKeys.all });
  return {
    create: useMutation({ mutationFn: (b: TenantBody) => api.post<Tenant>('/admin/exchange-online/tenants', b), onSuccess: done }),
    update: useMutation({ mutationFn: (v: { name: string; body: TenantBody }) => api.put<Tenant>(path(v.name), v.body), onSuccess: done }),
    remove: useMutation({ mutationFn: (name: string) => api.del(path(name)), onSuccess: done }),
    importFile: useMutation({
      mutationFn: (names: string[]) => api.post<TenantsData>('/admin/exchange-online/import', { names }),
      onSuccess: (data) => qc.setQueryData(tenantKeys.all, data),
    }),
  };
}

export function useTenantCheck() {
  return useMutation({ mutationFn: (name: string) => api.post<TenantCheck>(`${path(name)}/test`, {}) });
}

/** Base64 of a file's bytes (uploads go as JSON: the CSRF guard accepts JSON only). */
export async function fileToBase64(file: Blob): Promise<string> {
  const bytes = new Uint8Array(await file.arrayBuffer());
  let bin = '';
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(bin);
}

/** Days until `iso` (negative = past). */
export function daysLeft(iso: string, now = Date.now()): number {
  return Math.floor((new Date(iso).getTime() - now) / 86_400_000);
}
