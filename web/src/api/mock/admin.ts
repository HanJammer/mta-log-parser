/**
 * Mock of the 2.8 administration API (settings panel, roles, per-server access; the Exchange Online tenants of 2.9 are in `./tenants.ts`) for `VITE_MOCK=1`.
 * Synthetic values only. Log in as `admin` (administrator) or `postmaster` / `operator` (operators;
 * `postmaster` sees only mx01). State lives in memory and resets on reload.
 */
import type { AccessData, AccessUser, Role, SettingItem, SettingValue } from '../admin';
import { handleTenants } from './tenants';

type Json = (status: number, body: unknown) => Response;

const now = () => new Date().toISOString();

// --- roles and server access ----------------------------------------------------------------------

interface Entry {
  role?: Role;
  /** undefined = no own entry (default access), null = every server */
  servers?: string[] | null;
  last_login?: string | null;
  updated_at?: string | null;
  updated_by?: string | null;
}

const entries = new Map<string, Entry>([
  ['admin', { role: 'admin', last_login: '2026-12-16T08:12:00+00:00' }],
  ['postmaster', { role: 'operator', servers: ['mx01'], last_login: '2026-12-15T16:40:00+00:00', updated_at: '2026-12-10T09:00:00+00:00', updated_by: 'admin' }],
]);
/** Microsoft Entra ID users (2.11), keyed by object ID like the server; `login` = the UPN shown */
const entraEntries = new Map<string, Entry & { login: string }>([
  ['00000000-0000-0000-0000-000000000101', { login: 'admin@example.com', role: 'admin', last_login: '2026-12-16T08:12:00+00:00' }],
  ['00000000-0000-0000-0000-000000000102', { login: 'jdoe@example.com', role: 'operator', servers: ['mx02'], last_login: '2026-12-14T07:55:00+00:00', updated_at: '2026-12-01T10:00:00+00:00', updated_by: 'admin@example.com' }],
  ['00000000-0000-0000-0000-000000000103', { login: 'new.colleague@example.com', servers: null, updated_at: '2026-12-16T12:00:00+00:00', updated_by: 'admin@example.com' }],
]);

/** `mlp.mock.entra=1`: the mock signs in with Microsoft Entra ID (a directory mode like LDAP). */
export function mockEntra(): boolean {
  try {
    return localStorage.getItem('mlp.mock.entra') === '1';
  } catch {
    return false;
  }
}

/** Entra ID entry of a UPN or object ID: [object ID, entry] */
function entraFind(ref: string): [string, Entry & { login: string }] | undefined {
  const r = ref.toLowerCase();
  for (const [oid, e] of entraEntries) if (oid === r || e.login === r) return [oid, e];
  return undefined;
}

const ldapEntries = new Map<string, Entry>([
  ['jdoe', { role: 'operator', servers: ['mx02'], last_login: '2026-12-14T07:55:00+00:00', updated_at: '2026-12-01T10:00:00+00:00', updated_by: 'admin' }],
  ['new.colleague', { servers: null, updated_at: '2026-12-16T12:00:00+00:00', updated_by: 'admin' }],
]);
let adminOnly: string[] = ['mx-archive'];
let defaultAccess: 'all' | 'none' = 'all';

function table(ldap: boolean): Map<string, Entry> {
  if (ldap && mockEntra()) {
    // keyed by UPN for the session helpers below
    return new Map([...entraEntries.values()].map((e) => [e.login, e]));
  }
  return ldap ? ldapEntries : entries;
}

export function mockRole(login: string, ldap: boolean): Role {
  if (ldap) return login === 'admin' || login === 'admin@example.com' ? 'admin' : 'operator';
  return entries.get(login)?.role ?? (login === 'admin' ? 'admin' : 'operator');
}

/** Servers the user may see: null = every server. */
export function mockServers(login: string, ldap: boolean, hosts: string[]): string[] | null {
  if (mockRole(login, ldap) === 'admin') return null;
  const e = table(ldap).get(ldap ? login.toLowerCase() : login);
  const visible = (list: string[]) => list.filter((h) => !adminOnly.includes(h));
  if (e?.servers === undefined) return defaultAccess === 'all' ? visible(hosts) : [];
  return visible(e.servers === null ? hosts : e.servers);
}

/** Session field `servers`: null when the user sees everything there is. */
export function sessionServers(login: string, ldap: boolean, hosts: string[]): string[] | null {
  const list = mockServers(login, ldap, hosts);
  return list && list.length === hosts.length ? null : list;
}

export function onMockLogin(login: string, ldap: boolean) {
  if (ldap && mockEntra()) {
    const found = entraFind(login);
    if (found) found[1].last_login = now();
    else entraEntries.set(`00000000-0000-0000-0000-${String(200 + entraEntries.size).padStart(12, '0')}`, { login, role: mockRole(login, true), last_login: now() });
    return;
  }
  const t = table(ldap);
  const key = ldap ? login.toLowerCase() : login;
  t.set(key, { ...t.get(key), role: mockRole(login, ldap), last_login: now() });
}

export function mockUsers(users: string[]) {
  return users.map((login) => ({ login, role: mockRole(login, false) }));
}

export function setMockRole(login: string, role: Role, by: string): string | null {
  if (role !== 'admin' && mockRole(login, false) === 'admin' && [...entries.values()].filter((e) => e.role === 'admin').length <= 1) {
    return 'LAST_ADMIN';
  }
  entries.set(login, { ...entries.get(login), role, updated_at: now(), updated_by: by });
  return null;
}

function accessPayload(users: string[], ldap: boolean, hosts: string[]): AccessData {
  const t = table(ldap);
  const entra = ldap && mockEntra();
  const list: AccessUser[] = [];
  const entry = (login: string, account: boolean): AccessUser => {
    const e = t.get(login);
    return {
      login,
      key: entra ? entraFind(login)?.[0] : login,
      mode: entra ? 'entra' : ldap ? 'ldap' : 'local',
      role: ldap ? (e?.role ?? null) : mockRole(login, false),
      account,
      default: e?.servers === undefined,
      servers: e?.servers ?? null,
      last_login: e?.last_login ?? null,
      updated_at: e?.updated_at ?? null,
      updated_by: e?.updated_by ?? null,
    };
  };
  if (!ldap) for (const u of users) list.push(entry(u, true));
  else for (const login of t.keys()) list.push(entry(login, false));
  const servers = hosts.map((host) => ({ host, admin_only: adminOnly.includes(host), seen: true }));
  for (const host of adminOnly) if (!hosts.includes(host)) servers.push({ host, admin_only: true, seen: false });
  return {
    auth_mode: entra ? 'entra' : ldap ? 'ldap' : 'local',
    ldap_groups: ldap && !entra ? true : null,
    users: list.sort((a, b) => a.login.localeCompare(b.login)),
    servers: servers.sort((a, b) => a.host.localeCompare(b.host)),
    admin_only: adminOnly,
    default_access: defaultAccess,
  };
}

// --- settings ---------------------------------------------------------------------------------------

const GROUPS = ['general', 'access', 'sessions', 'ldap', 'ldap_groups', 'entra', 'import', 'messages', 'parser', 'oauth2_proxy', 'exchange_online', 'dns', 'api', 'bootstrap'];

type Def = Pick<SettingItem, 'key' | 'group' | 'type' | 'default' | 'description'> & Partial<SettingItem>;

const DEFS: Def[] = [
  { key: 'MAIL_DOMAIN', group: 'general', type: 'str', default: '', description: 'Domain shown next to the title.' },
  { key: 'DEFAULT_LIMIT', group: 'general', type: 'int', default: 50, min: 1, max: 1000, description: 'Rows per page when the user has not chosen a page size.' },
  { key: 'MAX_LIMIT', group: 'general', type: 'int', default: 1000, min: 10, max: 100000, description: 'Largest page size and export size.' },
  { key: 'GUI_MAX_LOG_PERIOD', group: 'general', type: 'int', default: 0, min: 0, description: 'Longest time window in days a search may cover (0 = no limit).' },
  { key: 'EXCLUDE_GUI_COLUMNS', group: 'general', type: 'list', default: [], description: 'Columns removed from the message table.' },
  { key: 'QUERY_TIMEOUT', group: 'general', type: 'float', default: 30, min: 1, max: 600, description: 'Seconds before a database query is cancelled.' },
  { key: 'ADMIN_ONLY_SERVERS', group: 'access', type: 'list', default: [], description: 'Servers only administrators see.' },
  { key: 'DEFAULT_SERVER_ACCESS', group: 'access', type: 'enum', default: 'all', choices: ['all', 'none'], description: 'Servers of users without their own list.' },
  { key: 'SESSION_LIFETIME_HOURS', group: 'sessions', type: 'int', default: 12, min: 1, max: 720, description: 'Hours a login stays valid.' },
  { key: 'SESSION_COOKIE_SECURE', group: 'sessions', type: 'bool', default: true, description: 'Send the session cookie over HTTPS only.' },
  { key: 'LOGIN_MAX_FAILURES', group: 'sessions', type: 'int', default: 5, min: 1, max: 100, description: 'Failed logins of one login before it is blocked for a while.' },
  { key: 'ROLE_RECHECK_MINUTES', group: 'sessions', type: 'int', default: 15, min: 1, max: 1440, description: 'LDAP and Microsoft Entra ID: how often the group membership of a logged-in user (and of the owner of an API token) is checked again (minutes).' },
  { key: 'AUTH_MODE', group: 'sessions', type: 'enum', default: 'auto', choices: ['auto', 'local', 'ldap', 'entra'], description: 'Login method: auto = LDAP when LDAP_CONNECT is set, else local accounts; local; ldap; entra = Microsoft Entra ID (sign-in with Microsoft). Changing it ends every session. Locked out: run.sh settings set AUTH_MODE=auto.' },
  { key: 'LDAP_CONNECT', group: 'ldap', type: 'str', default: '', description: 'LDAP servers (spaces or commas), tried in this order when one cannot be reached. With AUTH_MODE=auto: empty = local accounts, and changing it switches the login method at once.' },
  { key: 'LDAP_BIND_DN', group: 'ldap', type: 'str', default: '', description: 'Service account for the user search; empty = anonymous.' },
  { key: 'LDAP_BIND_DN_PWD', group: 'ldap', type: 'str', default: null, secret: true, description: 'Password of the service account.' },
  { key: 'LDAP_SEARCHBASE', group: 'ldap', type: 'str', default: '', description: 'Where users are searched.' },
  { key: 'LDAP_TIMEOUT', group: 'ldap', type: 'int', default: 5, min: 1, max: 60, description: 'Seconds per LDAP server before the next one is tried.' },
  { key: 'LDAP_ADMIN_GROUP', group: 'ldap_groups', type: 'str', default: '', description: 'Members of this group are administrators (name or DN).' },
  { key: 'LDAP_OPERATOR_GROUP', group: 'ldap_groups', type: 'str', default: '', description: 'Members of this group are operators (name or DN).' },
  { key: 'LDAP_GROUP_MEMBERSHIP', group: 'ldap_groups', type: 'enum', default: 'memberof', choices: ['memberof', 'nested', 'member'], description: 'How membership is checked: memberOf of the user, nested groups (Active Directory) or a search for the group.' },
  { key: 'LDAP_DEFAULT_ROLE', group: 'ldap_groups', type: 'enum', default: 'none', choices: ['none', 'operator'], description: 'Role of LDAP users in neither group.' },
  { key: 'ENTRA_TENANT_ID', group: 'entra', type: 'str', default: '', description: 'Directory (tenant) ID of your Microsoft Entra ID, a GUID. Only users of this tenant can sign in.' },
  { key: 'ENTRA_CLIENT_ID', group: 'entra', type: 'str', default: '', description: 'Application (client) ID of the app registration, a GUID.' },
  { key: 'ENTRA_CLIENT_SECRET', group: 'entra', type: 'str', default: null, secret: true, description: 'Client secret of the app registration (the secret Value, not its ID).' },
  { key: 'ENTRA_REDIRECT_URI', group: 'entra', type: 'str', default: '', description: 'Redirect URI registered for the app (platform Web), e.g. https://mlp.example.com/api/auth/entra/callback. Empty = built from the request (behind a reverse proxy set it, or TRUSTED_PROXIES).' },
  { key: 'ENTRA_ADMIN_GROUP', group: 'entra', type: 'str', default: '', description: 'Entra ID group whose members are admins (nested groups count): object ID or display name. Required for AUTH_MODE=entra.' },
  { key: 'ENTRA_OPERATOR_GROUP', group: 'entra', type: 'str', default: '', description: 'Entra ID group whose members are operators: object ID or display name.' },
  { key: 'ENTRA_DEFAULT_ROLE', group: 'entra', type: 'enum', default: 'none', choices: ['none', 'operator'], description: 'Role of Entra ID users in none of the groups: none = no access, or operator.' },
  { key: 'MAIL_LOG_FILENAME', group: 'import', type: 'list', default: ['mail.log'], applies: 'import', description: 'Log files read in MAIL_LOG_PATH.' },
  { key: 'HOUSEKEEPING_DAYS', group: 'import', type: 'int', default: null, optional: true, min: 1, applies: 'import', description: 'Days messages are kept; empty = forever.' },
  { key: 'LOG_TIMEZONE', group: 'import', type: 'str', default: 'auto', applies: 'import', description: 'Time zone of log lines without an offset.' },
  { key: 'HIDDEN_RECIPIENTS', group: 'messages', type: 'list', default: [], applies: 'import', description: 'Recipients marked hidden (e.g. an archive copy).' },
  { key: 'DECODE_SRS', group: 'messages', type: 'bool', default: true, applies: 'import', description: 'Show the original sender of SRS-rewritten addresses.' },
  { key: 'PARSER_SUBJECT_REGEX', group: 'parser', type: 'str', default: '', applies: 'import', description: 'Own pattern for the subject (empty = built in).' },
  { key: 'IMPORT_OAUTH2_PROXY', group: 'oauth2_proxy', type: 'bool', default: true, applies: 'import', description: 'Read email-oauth2-proxy lines.' },
  { key: 'IMPORT_EXCHANGE_ONLINE', group: 'exchange_online', type: 'bool', default: true, applies: 'import', description: 'Fetch the message trace of the configured tenants.' },
  { key: 'EXCHANGE_ONLINE_INTERVAL', group: 'exchange_online', type: 'int', default: 300, min: 60, applies: 'import', description: 'Seconds between two message trace fetches.' },
  { key: 'RESOLVE_CLIENT_NAMES', group: 'dns', type: 'bool', default: false, applies: 'import', description: 'Look up PTR names of unknown clients.' },
  { key: 'DNS_TIMEOUT', group: 'dns', type: 'float', default: 2, min: 0.1, max: 30, applies: 'import', description: 'Seconds per DNS query.' },
  { key: 'API_ENABLED', group: 'api', type: 'bool', default: false, description: 'REST API /api/v1 for API tokens (read-only), with its OpenAPI document.' },
  { key: 'MCP_ENABLED', group: 'api', type: 'bool', default: false, description: 'MCP server /mcp for AI agents (read-only tools, API tokens with the mcp scope).' },
  { key: 'API_OPERATORS_MAY_CREATE_TOKENS', group: 'api', type: 'bool', default: true, description: 'Operators may create their own API tokens (admins always may).' },
  { key: 'API_TOKEN_MAX_DAYS', group: 'api', type: 'int', default: 365, min: 0, max: 3650, description: 'Longest lifetime of a new API token (days, 0 = tokens may never expire).' },
  { key: 'API_RATE_LIMIT', group: 'api', type: 'int', default: 120, min: 1, max: 100000, description: 'Requests per minute per API token (counted per worker process).' },
  { key: 'MCP_INCLUDE_LOG_LINES', group: 'api', type: 'bool', default: true, description: 'MCP tools may return raw log lines (off: never; addresses and subjects are still sent).' },
  { key: 'MCP_ALLOWED_ORIGINS', group: 'api', type: 'list', default: [], description: 'Browser origins allowed to call /mcp, e.g. http://localhost:6274 (requests without an Origin header, i.e. not from a browser, are always allowed).' },
  { key: 'RETHINK_HOST', group: 'bootstrap', type: 'str', default: 'localhost', bootstrap: true, description: 'RethinkDB host.' },
  { key: 'RETHINK_DB', group: 'bootstrap', type: 'str', default: 'maildata', bootstrap: true, description: 'RethinkDB database.' },
  { key: 'SECRET_KEY', group: 'bootstrap', type: 'str', default: null, bootstrap: true, secret: true, description: 'Signs sessions and encrypts stored secrets.' },
  { key: 'PATH_PREFIX', group: 'bootstrap', type: 'str', default: '', bootstrap: true, description: 'URL prefix behind a reverse proxy.' },
  { key: 'MAIL_LOG_PATH', group: 'bootstrap', type: 'str', default: '/var/log/mail', bootstrap: true, description: 'Directory of the mail logs.' },
  { key: 'PORT', group: 'bootstrap', type: 'int', default: 8000, bootstrap: true, shell: true, description: 'Port of the web server.' },
];

const ENV: Record<string, SettingValue> = {
  MAIL_DOMAIN: 'example.com',
  DEFAULT_LIMIT: 100,
  LDAP_SEARCHBASE: 'ou=people,dc=example,dc=com',
  RETHINK_HOST: 'rethinkdb',
  SECRET_KEY: '(set)',
};

interface Stored {
  value: SettingValue;
  at: string;
  by: string;
}
const panel = new Map<string, Stored>([
  ['LDAP_ADMIN_GROUP', { value: 'mlp_admins', at: '2026-12-12T10:00:00+00:00', by: 'admin' }],
  ['LDAP_OPERATOR_GROUP', { value: 'mlp_operators', at: '2026-12-12T10:00:00+00:00', by: 'admin' }],
  ['LDAP_BIND_DN_PWD', { value: 'secret', at: '2026-12-12T10:00:00+00:00', by: 'admin' }],
  ['API_ENABLED', { value: true, at: '2026-12-16T11:00:00+00:00', by: 'admin' }],
  ['MCP_ENABLED', { value: true, at: '2026-12-16T11:00:00+00:00', by: 'admin' }],
  ['HOUSEKEEPING_DAYS', { value: 90, at: '2026-12-13T09:30:00+00:00', by: 'admin' }],
  ['ADMIN_ONLY_SERVERS', { value: ['mx-archive'], at: '2026-12-11T15:20:00+00:00', by: 'admin' }],
  ['ENTRA_TENANT_ID', { value: '00000000-0000-0000-0000-000000000001', at: '2026-12-17T09:00:00+00:00', by: 'admin' }],
  ['ENTRA_CLIENT_ID', { value: '00000000-0000-0000-0000-000000000002', at: '2026-12-17T09:00:00+00:00', by: 'admin' }],
  ['ENTRA_CLIENT_SECRET', { value: 'secret', at: '2026-12-17T09:00:00+00:00', by: 'admin' }],
  ['ENTRA_ADMIN_GROUP', { value: 'MLP Admins', at: '2026-12-17T09:00:00+00:00', by: 'admin' }],
  ['ENTRA_OPERATOR_GROUP', { value: 'MLP Operators', at: '2026-12-17T09:00:00+00:00', by: 'admin' }],
]);
if (mockEntra()) panel.set('AUTH_MODE', { value: 'entra', at: '2026-12-17T09:05:00+00:00', by: 'admin' });

/** Current value of a setting (panel, then environment, then default). */
export function mockSetting(key: string): SettingValue {
  const stored = panel.get(key);
  if (stored) return stored.value;
  if (key in ENV) return ENV[key];
  return DEFS.find((d) => d.key === key)?.default ?? null;
}

function describe(): { groups: string[]; settings: SettingItem[] } {
  const settings = DEFS.map((d): SettingItem => {
    const stored = panel.get(d.key);
    const envSet = d.key in ENV;
    const source = stored && !d.bootstrap ? 'panel' : envSet ? 'env' : 'default';
    const value = source === 'panel' ? stored!.value : envSet ? ENV[d.key] : d.default;
    return {
      choices: [],
      min: null,
      max: null,
      optional: false,
      secret: false,
      bootstrap: false,
      shell: false,
      applies: 'now',
      ...d,
      value: d.secret ? null : value,
      default: d.secret ? null : d.default,
      env: d.secret || !envSet || d.bootstrap ? null : ENV[d.key],
      env_set: envSet,
      source,
      is_set: d.secret ? value !== null && value !== '' : null,
      restart_pending: false,
      updated_at: source === 'panel' ? stored!.at : null,
      updated_by: source === 'panel' ? stored!.by : null,
      error: null,
    };
  });
  return { groups: GROUPS, settings };
}

function validate(d: Def, v: SettingValue): string | null {
  if (v === null || v === '') {
    if (d.optional || d.secret) return null;
    if (d.type === 'int' || d.type === 'float') return 'A number is required.';
  }
  switch (d.type) {
    case 'int':
    case 'float': {
      const n = Number(v);
      if (!Number.isFinite(n) || (d.type === 'int' && !Number.isInteger(n))) return d.type === 'int' ? 'Expected a whole number.' : 'Expected a number.';
      if (d.min != null && n < d.min) return `Must be at least ${d.min}.`;
      if (d.max != null && n > d.max) return `Must be at most ${d.max}.`;
      return null;
    }
    case 'bool':
      return typeof v === 'boolean' ? null : 'Expected true or false.';
    case 'enum':
      return d.choices?.includes(String(v)) ? null : `One of: ${d.choices?.join(', ')}.`;
    case 'list':
      return Array.isArray(v) ? null : 'Expected a list.';
    default:
      if (typeof v !== 'string') return 'Expected text.';
      if (d.key === 'MAIL_DOMAIN' && /\s/.test(v)) return 'A domain has no spaces.';
      if (d.key === 'LDAP_CONNECT' && v.split(/[\s,]+/).some((u) => u && !/^ldaps?:\/\/\S+$/.test(u))) return 'Every server must start with ldap:// or ldaps://.';
      if ((d.key === 'ENTRA_TENANT_ID' || d.key === 'ENTRA_CLIENT_ID') && v && !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(v.trim())) {
        return "must be a GUID such as 00000000-0000-0000-0000-000000000001 (find it on the app registration's Overview)";
      }
      if (d.key.startsWith('PARSER_') && v) {
        try {
          new RegExp(v);
        } catch {
          return 'Not a valid regular expression.';
        }
      }
      return null;
  }
}

function save(values: Record<string, SettingValue>, reset: string[], by: string): Record<string, string> | null {
  const errors: Record<string, string> = {};
  const byKey = new Map(DEFS.map((d) => [d.key, d]));
  for (const [key, v] of Object.entries(values)) {
    const d = byKey.get(key);
    if (!d) errors[key] = 'Unknown setting.';
    else if (d.bootstrap) errors[key] = 'Set in the environment (.env) only.';
    else {
      const e = validate(d, v);
      if (e) errors[key] = e;
    }
  }
  for (const key of reset) if (!byKey.has(key) || byKey.get(key)!.bootstrap) errors[key] = 'Cannot be reset here.';
  if (Object.keys(errors).length) return errors;
  for (const [key, v] of Object.entries(values)) {
    const d = byKey.get(key)!;
    if (d.secret && (v === null || v === '')) panel.delete(key);
    else panel.set(key, { value: d.type === 'int' || d.type === 'float' ? (v === null || v === '' ? null : Number(v)) : v, at: now(), by });
    if (key === 'ADMIN_ONLY_SERVERS') adminOnly = (v as string[]) ?? [];
    if (key === 'DEFAULT_SERVER_ACCESS') defaultAccess = v as 'all' | 'none';
  }
  for (const key of reset) {
    panel.delete(key);
    if (key === 'ADMIN_ONLY_SERVERS') adminOnly = [];
    if (key === 'DEFAULT_SERVER_ACCESS') defaultAccess = 'all';
  }
  return null;
}

// --- routing ----------------------------------------------------------------------------------------

/** Handles `/admin/*`; null for other paths. `login` is the logged-in user. */
export function handleAdmin(
  json: Json,
  method: string,
  path: string,
  body: Record<string, unknown>,
  ctx: { login: string; ldap: boolean; users: string[]; hosts: string[] },
): Response | Promise<Response> | null {
  if (!path.startsWith('/admin/')) return null;
  const err = (status: number, code: string, message: string, extra: object = {}) => json(status, { error: true, error_code: code, message, ...extra });
  if (mockRole(ctx.login, ctx.ldap) !== 'admin') return err(403, 'FORBIDDEN', 'Administrators only.');
  const tenants = handleTenants(json, method, path, body, ctx.login);
  if (tenants) return tenants;

  if (path === '/admin/settings') {
    if (method === 'GET') return json(200, describe());
    const errors = save((body.values ?? {}) as Record<string, SettingValue>, (body.reset ?? []) as string[], ctx.login);
    return errors ? err(400, 'INVALID_SETTINGS', 'Some values are not valid.', { errors }) : json(200, describe());
  }
  if (path === '/admin/access' && method === 'GET') return json(200, accessPayload(ctx.users, ctx.ldap, ctx.hosts));
  const am = /^\/admin\/access\/(.+)$/.exec(path);
  if (am) {
    const login = decodeURIComponent(am[1]);
    if (ctx.ldap && mockEntra()) {
      if (!/^[A-Za-z0-9'._!#^~@-]{1,256}$/.test(login)) return err(400, 'INVALID_ACCOUNT', 'Invalid login.');
      // a UPN is looked up in Entra ID (the mock knows every @example.com address)
      let found = entraFind(login);
      if (!found && method === 'DELETE') return json(204, null);
      if (!found && !/@example\.com$/i.test(login)) return err(404, 'NOT_FOUND', 'Microsoft Entra ID has no such user.');
      if (!found) {
        const oid = `00000000-0000-0000-0000-${String(300 + entraEntries.size).padStart(12, '0')}`;
        entraEntries.set(oid, { login: login.toLowerCase() });
        found = [oid, entraEntries.get(oid)!];
      }
      const [oid, e] = found;
      if (method === 'DELETE') {
        if (!e.last_login) entraEntries.delete(oid);
        else entraEntries.set(oid, { ...e, servers: undefined, updated_at: now(), updated_by: ctx.login });
        return json(204, null);
      }
      const servers = body.servers as string[] | null;
      entraEntries.set(oid, { ...e, servers, updated_at: now(), updated_by: ctx.login });
      return json(200, { login: e.login, key: oid, servers });
    }
    if (!/^[\w.@-]{3,64}$/.test(login)) return err(400, 'INVALID_ACCOUNT', 'Invalid login.');
    if (!ctx.ldap && !ctx.users.includes(login)) return err(404, 'NOT_FOUND', 'No such account.');
    const t = table(ctx.ldap);
    const key = ctx.ldap ? login.toLowerCase() : login;
    if (method === 'DELETE') {
      const e = t.get(key);
      if (ctx.ldap && e && !e.last_login) t.delete(key);
      else if (e) t.set(key, { ...e, servers: undefined, updated_at: now(), updated_by: ctx.login });
      return json(204, null);
    }
    const servers = body.servers as string[] | null;
    t.set(key, { ...t.get(key), servers, updated_at: now(), updated_by: ctx.login });
    return json(200, { login, servers });
  }
  if (path === '/admin/servers' && method === 'PUT') {
    const values: Record<string, SettingValue> = {};
    if ('admin_only' in body) values.ADMIN_ONLY_SERVERS = body.admin_only as string[];
    if ('default_access' in body) values.DEFAULT_SERVER_ACCESS = body.default_access as string;
    const errors = save(values, [], ctx.login);
    return errors ? err(400, 'INVALID_SETTINGS', 'Some values are not valid.', { errors }) : json(200, accessPayload(ctx.users, ctx.ldap, ctx.hosts));
  }
  if (path === '/admin/entra-test' && method === 'POST') {
    const upn = String(body.upn ?? '').trim().toLowerCase();
    if (upn && !/^[A-Za-z0-9'._!#^~@-]{1,256}$/.test(upn)) return err(400, 'INVALID_ACCOUNT', 'Enter a user principal name such as jdoe@example.com.');
    const found = upn ? entraFind(upn) : undefined;
    const base = 'https://login.microsoftonline.com/00000000-0000-0000-0000-000000000001';
    const lines = [
      `AUTH_MODE: ${mockSetting('AUTH_MODE')}`,
      'Tenant (ENTRA_TENANT_ID): 00000000-0000-0000-0000-000000000001',
      'Application (ENTRA_CLIENT_ID): 00000000-0000-0000-0000-000000000002',
      'Client secret (ENTRA_CLIENT_SECRET): set',
      'Redirect URI (ENTRA_REDIRECT_URI): -- derived from each request --',
      'Groups: admin MLP Admins, operator MLP Operators, default role none',
      '',
      'https://login.microsoftonline.com',
      '  ok    discovery document',
      `  ok    issuer ${base}/v2.0`,
      `  ok    authorization_endpoint ${base}/oauth2/v2.0/authorize`,
      `  ok    token_endpoint ${base}/oauth2/v2.0/token`,
      `  ok    jwks_uri ${base}/discovery/v2.0/keys`,
      '  ok    signing keys: 3',
      '',
      'https://graph.microsoft.com',
      '  ok    sign-in with the client secret (client credentials)',
      "  ok    group 'MLP Admins' = 00000000-0000-0000-0000-0000000000a1 (MLP Admins)",
      "  ok    group 'MLP Operators' = 00000000-0000-0000-0000-0000000000a2 (MLP Operators)",
    ];
    if (upn && !found) lines.push(`  FAIL  user '${upn}' not found in the tenant`);
    if (found) {
      const role = found[1].role ?? mockRole(found[1].login, true);
      lines.push(`  ok    user ${found[1].login} (object ID ${found[0]}), account enabled`, `  ok    member of the ${role} group (nested groups count)`, `  ok    role: ${role}`);
    }
    return json(200, { ok: !upn || !!found, lines });
  }
  if (path === '/admin/ldap-test' && method === 'POST') {
    const login = String(body.login ?? '');
    if (!/^[\w.@-]{3,64}$/.test(login)) return err(400, 'INVALID_ACCOUNT', 'Login must be 3-64 characters: letters, digits, ".", "_", "@" or "-".');
    const found = login !== 'nobody';
    const role = login === 'admin' ? 'admin' : 'operator';
    return json(200, {
      ok: found,
      lines: [
        'LDAP_CONNECT: ldaps://ldap1.example.com, ldaps://ldap2.example.com',
        'ldaps://ldap1.example.com: connected, service bind OK',
        found ? `user ${login}: uid=${login},ou=people,dc=example,dc=com` : `user ${login}: not found under ou=people,dc=example,dc=com`,
        ...(found
          ? [
              'admin group mlp_admins: cn=mlp_admins,ou=groups,dc=example,dc=com',
              'operator group mlp_operators: cn=mlp_operators,ou=groups,dc=example,dc=com',
              role === 'admin' ? 'member of the admin group' : 'member of the operator group',
              `role: ${role}`,
            ]
          : []),
      ],
    });
  }
  return err(404, 'NOT_FOUND', `No mock for ${method} ${path}`);
}
