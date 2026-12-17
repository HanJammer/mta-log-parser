/**
 * Mock of the Exchange Online tenants API (2.9) for `VITE_MOCK=1`: synthetic tenants only (company-a, tenant-a, a file
 * tenant and one overridden by the panel). Certificates are not parsed: any upload gets made-up metadata.
 * State lives in memory and resets on reload.
 */
import type { Tenant, TenantBody, TenantsData, TenantStatus } from '../tenants';

type Json = (status: number, body: unknown) => Response;

const GUID = '11111111-2222-3333-4444-555555555555';
const APP = '66666666-7777-8888-9999-000000000000';
const day = 86_400_000;
const iso = (offset: number) => new Date(Date.now() + offset).toISOString();
const NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$/;
const GUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const DOMAIN_RE = /^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,253}[A-Za-z0-9])?$/;

const status = (records: number, documents: number, error = ''): TenantStatus => ({
  at: iso(-4 * 60_000),
  done: !error,
  records,
  documents,
  unchanged: records - documents,
  details: error ? 0 : 3,
  headers: 0,
  headers_found: 0,
  header_errors: 0,
  headers_forbidden: 0,
  headers_no_mailbox: 0,
  header_error: '',
  error,
});

const cert = (days: number, cn: string) => ({
  format: 'pfx' as const,
  subject: `CN=${cn}`,
  not_after: iso(days * day),
  x5t_s256: 'q9Xk2v0f3bW1yT8hJm4ZcR7uN5eLpA6sDgQwE0iKoYs',
});

const panel = new Map<string, Tenant>([
  [
    'company-a',
    {
      name: 'company-a', source: 'panel', overridden: false, tenant_id: GUID, client_id: APP, auth: 'certificate',
      enabled: true, details: 'failed', headers: true, secret_set: true, certificate: cert(18, 'mlp-company-a'),
      error: null, status: status(412, 128), updated_at: iso(-3 * day), updated_by: 'admin',
    },
  ],
  [
    'tenant-a',
    {
      name: 'tenant-a', source: 'panel', overridden: false, tenant_id: 'tenant-a.onmicrosoft.com', client_id: APP,
      auth: 'secret', enabled: true, details: 'all', headers: false, secret_set: true, certificate: null, error: null,
      status: status(0, 0, 'sign-in failed (HTTP 401 invalid_client): AADSTS7000222: The provided client secret keys are expired. - the client secret has expired: create a new one'),
      updated_at: iso(-40 * day), updated_by: 'admin',
    },
  ],
]);

const fileTenants: Tenant[] = [
  {
    name: 'tenant-b', source: 'file', overridden: false, tenant_id: GUID, client_id: APP, auth: 'secret', enabled: true,
    details: 'failed', headers: false, secret_set: true, certificate: null, error: null, status: status(37, 12),
    updated_at: null, updated_by: null,
  },
  {
    name: 'tenant-a', source: 'file', overridden: true, tenant_id: GUID, client_id: APP, auth: 'secret', enabled: true,
    details: 'failed', headers: false, secret_set: true, certificate: null, error: null, status: null, updated_at: null,
    updated_by: null,
  },
];

/** Names whose entries "exist" (rename refused). */
const withDocuments = new Set(['company-a', 'tenant-a', 'tenant-b']);

function payload(): TenantsData {
  const names = new Set([...panel.keys()].map((n) => n.toLowerCase()));
  return {
    import_enabled: true,
    config_file: '/app/exchange-online/tenants.toml',
    file_error: null,
    tenants: [
      ...[...panel.values()].sort((a, b) => a.name.localeCompare(b.name)),
      ...fileTenants.map((f) => ({ ...f, overridden: names.has(f.name.toLowerCase()) })),
    ],
  };
}

function validate(b: TenantBody, current: Tenant | null): Record<string, string> {
  const e: Record<string, string> = {};
  const name = b.name ?? current?.name ?? '';
  if (!NAME_RE.test(name)) e.name = '1-63 letters, digits, ".", "_" or "-", starting with a letter or digit';
  const tid = b.tenant_id ?? current?.tenant_id ?? '';
  if (!GUID_RE.test(tid) && !DOMAIN_RE.test(tid)) e.tenant_id = 'the directory (tenant) id: a GUID or a domain';
  if (!GUID_RE.test(b.client_id ?? current?.client_id ?? '')) e.client_id = 'the application (client) id: a GUID';
  const auth = b.auth ?? current?.auth ?? 'secret';
  const keep = current?.auth === auth && current.secret_set;
  if (auth === 'secret' && !b.client_secret && !keep) e.client_secret = 'required (the value of the client secret, not its id)';
  if (auth === 'certificate' && !b.certificate && !keep) e.certificate = 'required: upload the certificate (PEM with the private key, or PFX / PKCS#12)';
  if (b.certificate && atob(b.certificate.data).length < 64) e.certificate = 'cannot load the certificate or its private key (Could not deserialize key data)';
  if (b.certificate_password === 'wrong') e.certificate = 'cannot load the certificate or its private key (Invalid password or PKCS12 data)';
  return e;
}

function apply(b: TenantBody, current: Tenant | null, by: string): Tenant {
  const auth = b.auth ?? current?.auth ?? 'secret';
  const certificate = auth === 'certificate' ? (b.certificate ? cert(365, b.name ?? 'mlp') : current?.certificate ?? null) : null;
  return {
    name: b.name ?? current!.name,
    source: 'panel',
    overridden: false,
    tenant_id: b.tenant_id ?? current!.tenant_id,
    client_id: b.client_id ?? current!.client_id,
    auth,
    enabled: b.enabled ?? current?.enabled ?? true,
    details: b.details ?? current?.details ?? 'failed',
    headers: b.headers ?? current?.headers ?? false,
    secret_set: true,
    certificate,
    error: null,
    status: current?.status ?? null,
    updated_at: new Date().toISOString(),
    updated_by: by,
  };
}

const findPanel = (name: string) => [...panel.keys()].find((k) => k.toLowerCase() === name.toLowerCase());

/** Handles `/admin/exchange-online*`; null for other paths. */
export function handleTenants(json: Json, method: string, path: string, body: Record<string, unknown>, login: string): Response | Promise<Response> | null {
  if (!path.startsWith('/admin/exchange-online')) return null;
  const err = (status: number, code: string, message: string, extra: object = {}) => json(status, { error: true, error_code: code, message, ...extra });
  if (path === '/admin/exchange-online' && method === 'GET') return json(200, payload());
  if (path === '/admin/exchange-online/import' && method === 'POST') {
    const names = (body.names ?? []) as string[];
    const errors: Record<string, string> = {};
    for (const n of names) {
      const f = fileTenants.find((x) => x.name === n);
      if (!f) errors[n] = 'not in the tenants file';
      else if (findPanel(n)) errors[n] = 'already in the panel';
    }
    if (Object.keys(errors).length) return err(400, 'INVALID_TENANT', 'Some values are not valid.', { errors });
    for (const n of names) {
      const f = fileTenants.find((x) => x.name === n)!;
      panel.set(n, { ...f, source: 'panel', overridden: false, updated_at: new Date().toISOString(), updated_by: login });
    }
    return json(200, payload());
  }
  if (path === '/admin/exchange-online/tenants' && method === 'POST') {
    const b = body as TenantBody;
    const errors = validate(b, null);
    if (Object.keys(errors).length) return err(400, 'INVALID_TENANT', 'Some values are not valid.', { errors });
    if (findPanel(b.name!)) return err(409, 'TENANT_EXISTS', `A tenant named "${b.name}" exists already.`);
    const t = apply(b, null, login);
    panel.set(t.name, t);
    return json(201, t);
  }
  const m = /^\/admin\/exchange-online\/tenants\/([^/]+)(\/test)?$/.exec(path);
  if (!m) return err(404, 'NOT_FOUND', `No mock for ${method} ${path}`);
  const name = decodeURIComponent(m[1]);
  if (m[2] && method === 'POST') {
    const t = panel.get(findPanel(name) ?? '') ?? fileTenants.find((x) => x.name === name);
    if (!t) return err(404, 'NOT_FOUND', 'No such tenant.');
    const ok = !t.status?.error;
    const lines = [
      `--- ${t.name} (tenant ${t.tenant_id}, app ${t.client_id}, ${t.auth}, ${t.source}${t.enabled ? '' : ', disabled'})`,
      ...(t.certificate ? [`certificate: valid until ${t.certificate.not_after.slice(0, 10)}, x5t#S256 ${t.certificate.x5t_s256}`] : []),
      ...(ok
        ? [
            'sign-in: OK',
            'message trace, last hour: 14 record(s), 11 trace id(s), 9 message(s)',
            ...(t.headers ? ['headers: OK, 23 header(s) of <msg-1@example.com> from user@example.com, 3 hop(s), spf pass, dkim pass, dmarc pass, compauth pass, scl 1'] : []),
          ]
        : [`ERROR: ${t.status?.error}`]),
    ];
    // the real check takes a few seconds
    return new Promise<Response>((resolve) => setTimeout(() => resolve(json(200, { ok, lines })), 900));
  }
  const key = findPanel(name);
  if (!key) return err(404, 'NOT_FOUND', 'No such tenant in the panel.');
  if (method === 'DELETE') {
    panel.delete(key);
    return json(204, null);
  }
  const current = panel.get(key)!;
  const b = body as TenantBody;
  const errors = validate(b, current);
  if (Object.keys(errors).length) return err(400, 'INVALID_TENANT', 'Some values are not valid.', { errors });
  if (b.name && b.name !== current.name) {
    const other = findPanel(b.name);
    if (other && other !== key) return err(409, 'TENANT_EXISTS', `A tenant named "${b.name}" exists already.`);
    if (withDocuments.has(current.name)) return err(409, 'TENANT_HAS_DOCUMENTS', `"${current.name}" has documents and cannot be renamed.`);
  }
  const t = apply(b, current, login);
  panel.delete(key);
  panel.set(t.name, t);
  return json(200, t);
}
