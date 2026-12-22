/**
 * In-browser fake backend for `VITE_MOCK=1`. Implements the DESIGN-v2.md contract closely enough to
 * develop and screenshot the UI without Quart/RethinkDB.
 *
 * Toggles (localStorage, then reload): `mlp.mock.setup=1` (no accounts yet), `mlp.mock.ldap=1`, `mlp.mock.entra=1`
 * (Microsoft Entra ID sign-in, 2.11: the Microsoft button signs in as `admin@example.com`),
 * `mlp.mock.processing=1` (parser running banner), `mlp.mock.slow=1` (2 s latency).
 * Roles (2.8): log in as `admin` (administrator) or `postmaster` / any other login (operator);
 * `postmaster` sees only mx01. The admin API is mocked in `./admin.ts`.
 */
import type { Query } from '../client';
import type { Email } from '../types';
import { version as appVersion } from '../../../package.json';
import { assignThreads, byTimeThenId, mockEmails } from './data';
import { handleAdmin, mockEntra, mockRole, mockServers, mockUsers, onMockLogin, sessionServers, setMockRole } from './admin';
import { handleTokens, mockSpec, sessionApi, switches, tokenPrincipal } from './apiv1';

const ls = {
  get: (k: string) => {
    try {
      return localStorage.getItem(k);
    } catch {
      return null;
    }
  },
  set: (k: string, v: string | null) => {
    try {
      if (v === null) localStorage.removeItem(k);
      else localStorage.setItem(k, v);
    } catch {
      /* ignore */
    }
  },
};

/**
 * Screenshot helper: `#mock=login,dark,processing,colored,filters` in the URL presets the fake
 * session and preferences (handy for headless browsers with a fresh profile).
 */
function applyMockHash() {
  const m = /mock=([^&]+)/.exec(window.location.hash);
  if (!m) return;
  const tokens = decodeURIComponent(m[1]).split(',');
  const prefs = JSON.parse(ls.get('mlp.prefs') ?? '{}') as Record<string, unknown>;
  for (const tok of tokens) {
    const [k, v] = tok.split(':');
    if (k === 'login') ls.set('mlp.mock.auth', v || 'admin');
    if (k === 'setup') ls.set('mlp.mock.setup', '1');
    if (k === 'ldap') ls.set('mlp.mock.ldap', '1');
    if (k === 'entra') ls.set('mlp.mock.entra', '1');
    if (k === 'processing') ls.set('mlp.mock.processing', '1');
    if (k === 'dbfail') ls.set('mlp.mock.dbfail', '1'); // lists answer 504 while set (remove the key to recover)
    if (k === 'lang') ls.set('mlp.lang', v);
    if (k === 'dark' || k === 'light') prefs.theme = k;
    if (k === 'colored') prefs.coloredRows = true;
    if (k === 'comfortable') prefs.density = 'comfortable';
    if (k === 'filters') prefs.showFilterRow = true;
    if (k === 'cols') prefs.columns = v.split('+');
  }
  ls.set('mlp.prefs', JSON.stringify(prefs));
  if (prefs.theme) ls.set('mlp.theme', String(prefs.theme));
  // reload without the hash so prefs, theme and language are picked up from the start
  window.location.replace(window.location.pathname + window.location.search);
}
applyMockHash();

let users: string[] = ls.get('mlp.mock.setup') === '1' ? [] : ['admin', 'postmaster'];

function json(status: number, body: unknown): Response {
  return new Response(status === 204 ? null : JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}
const err = (status: number, code: string, message: string) => json(status, { error: true, error_code: code, message });

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

function relayStr(e: { host?: string | null; ip?: string | null; port?: number | string | null } | null | undefined) {
  if (!e) return '';
  return e.ip ? `${e.host ?? ''}[${e.ip}]${e.port ? `:${e.port}` : ''}` : (e.host ?? '');
}

function fieldValues(e: Email, field: string): string[] {
  switch (field) {
    case 'mail_to':
      return [e.mail_to ?? '', ...Object.keys(e.mail_to_alias ?? {}), ...Object.values(e.mail_to_alias ?? {}), ...(e.recipients ?? []).map((r) => r.to)];
    case 'status.code':
      return [e.status?.code ?? ''];
    case 'status.message':
      return [e.status?.message ?? ''];
    case 'relay':
      return [relayStr(e.relay), ...(e.recipients ?? []).map((r) => relayStr(r.relay))];
    case 'relay.host':
      return [e.relay?.host ?? ''];
    case 'relay.ip':
      return [e.relay?.ip ?? ''];
    case 'client':
      return [e.client ? (e.client.ip ? `${e.client.host}[${e.client.ip}]` : (e.client.host ?? '')) : ''];
    case 'client.host':
      return [e.client?.host ?? ''];
    case 'client.ip':
      return [e.client?.ip ?? ''];
    case 'dkim.domain':
      return [e.dkim?.domain ?? ''];
    case 'multiple':
      return [String(e.multiple === true || (e.recipients?.length ?? 0) > 1 || e.status?.code === 'multiple')];
    case 'log_lines':
      return (e.lines ?? []).map((l) => l.message);
    default: {
      const v = (e as unknown as Record<string, unknown>)[field];
      return [v === null || v === undefined ? '' : String(v)];
    }
  }
}

const ALLOWED = new Set([
  'id', 'queue_id', 'host', 'mail_from', 'mail_to', 'subject', 'message_id', 'status.code', 'status.message',
  'relay', 'relay.host', 'relay.ip', 'client', 'client.host', 'client.ip', 'sasl_username', 'sasl_method',
  'service', 'dsn', 'dkim.domain', 'size', 'log_lines', 'multiple',
]);
const CONTROL = new Set(['unique', 'page', 'limit', 'order', 'order_dir', 'statuses', 'top_senders', 'top_recipients', 'top_relays', 'by_host', 'timeline', 'bucket', 'tz']);

function applyFilters(list: Email[], q: Query): Email[] | Response {
  let out = list;
  const unique = String(q.unique ?? '').toLowerCase();
  if (unique && !['0', '1', 'true', 'false'].includes(unique)) return err(400, 'INVALID_FILTER', "unique accepts only '1', '0', 'true' or 'false'.");
  // one entry per mail: the first of its thread (not computed yet counts as first)
  if (unique === '1' || unique === 'true') out = out.filter((e) => e.thread_first !== false);
  for (const [key, raw] of Object.entries(q)) {
    if (raw === undefined || raw === null || raw === '' || CONTROL.has(key)) continue;
    const value = String(raw);
    if (key === 'timestamp__gt' || key === 'timestamp__lt') {
      const t = new Date(value).getTime();
      out = out.filter((e) => {
        const et = new Date(e.timestamp ?? 0).getTime();
        return key.endsWith('gt') ? et > t : et < t;
      });
      continue;
    }
    const m = /^(.+?)(?:__(not|eq))?$/.exec(key === 'multiple' ? 'multiple__eq' : key)!;
    const field = m[1];
    const op = m[2] ?? 'contains';
    if (!ALLOWED.has(field)) return err(400, 'INVALID_FILTER', `Unknown filter '${field}'.`);
    if (op === 'eq' && (field === 'status.code' || field === 'host')) {
      const set = new Set(value.split(',').map((s) => s.trim().toLowerCase()));
      out = out.filter((e) => fieldValues(e, field).some((v) => set.has(v.toLowerCase())));
      continue;
    }
    const needle = value.toLowerCase();
    out = out.filter((e) => {
      const vals = fieldValues(e, field).map((v) => v.toLowerCase());
      if (op === 'eq') return vals.some((v) => v === needle);
      const hit = vals.some((v) => v.includes(needle));
      return op === 'not' ? !hit : hit;
    });
  }
  return out;
}

function stripLines(e: Email): Email {
  // like the API: the list has neither lines nor hops
  const { lines: _lines, hops: _hops, ...rest } = e;
  void _lines;
  void _hops;
  return rest;
}

function topBy(list: Email[], key: (e: Email) => string[], exclude: string[] = []): Array<[string, number]> {
  const counts = new Map<string, number>();
  for (const e of list) for (const k of key(e)) if (k && !exclude.includes(k)) counts.set(k, (counts.get(k) ?? 0) + 1);
  return [...counts.entries()].sort((a, b) => b[1] - a[1]).slice(0, 10);
}

const MAIN = ['sent', 'deferred', 'bounced', 'reject'] as const;

const PROXY_LINE = /^(?:Accepting new connection |--> |<-- |\[ |(?:SMTP|IMAP|POP) \(|Caught exception|Please visit the following URL)/;
const KIND_RANK: Record<string, number> = { server: 0, proxy: 1, tenant: 2 };
const REFUSALS = new Set(['reject', 'quarantined']);
const CLIENT_SERVICES = new Set(['submission', 'submissions', 'smtps', 'pickup', 'sendmail']);

/** GET /api/flows over the mock documents: the rules of mlp/flows.py (DESIGN-v2.md, "Flows"), without the caps. */
function flows(list: Email[]) {
  const proxyName = (s: string) => s.replace(/\/(imap|pop)$/, '');
  const proxies = new Set(
    list.filter((e) => e.service !== 'exchange-online' && (PROXY_LINE.test(e.lines?.[0]?.message ?? '') || (e.service ?? '').startsWith('oauth2-proxy'))).map((e) => `${e.host}|${proxyName(e.service ?? '')}`),
  );
  type N = { id: string; kind: string; host: string; service: string; count: number; statuses: Record<string, number>; services: Record<string, number> };
  const nodes = new Map<string, N>();
  const edges = new Map<string, { source: string; target: string; count: number; statuses: Record<string, number> }>();
  const bump = (o: Record<string, number>, k: string, n = 1) => (o[k] = (o[k] ?? 0) + n);
  const nodeOf = (e: Email): [string, string, string] => {
    const host = e.host ?? '';
    const svc = e.service ?? '';
    if (svc === 'exchange-online') return [`tenant:${host}`, 'tenant', svc];
    if (proxies.has(`${host}|${proxyName(svc)}`)) return [`proxy:${host}/${proxyName(svc)}`, 'proxy', proxyName(svc)];
    return [`server:${host}`, 'server', ''];
  };
  const edge = (a: string, b: string, code: string) => {
    const k = `${a}>${b}`;
    const x = edges.get(k) ?? { source: a, target: b, count: 0, statuses: {} };
    x.count += 1;
    bump(x.statuses, code || 'unknown');
    edges.set(k, x);
  };
  const dest = (e: Email) => {
    const host = e.relay?.host ?? '';
    const ip = e.relay?.ip ?? '';
    const port = String(e.relay?.port ?? '');
    if (port === '24' || /^(private\/|public\/|\/|unix:)/.test(ip) || host === 'local' || host === 'virtual') return 'out:local';
    if (host && host !== 'none' && !ip && !host.includes('.') && !host.includes(':')) return 'out:local';
    return 'out:remote';
  };
  const threads = new Map<string, Array<{ e: Email; nid: string; rank: number }>>();
  const singles: Array<Array<{ e: Email; nid: string; rank: number }>> = [];
  for (const e of list) {
    const [nid, kind, service] = nodeOf(e);
    const n = nodes.get(nid) ?? { id: nid, kind, host: e.host ?? '', service, count: 0, statuses: {}, services: {} };
    n.count += 1;
    bump(n.statuses, e.status?.code || 'unknown');
    if (e.service) bump(n.services, e.service);
    nodes.set(nid, n);
    const hop = { e, nid, rank: KIND_RANK[kind] };
    const key = (e.message_id ?? '').replace(/^</, '').replace(/>$/, '').toLowerCase();
    if (key) threads.set(key, [...(threads.get(key) ?? []), hop]);
    else singles.push([hop]);
  }
  let multi = 0;
  for (const docs of [...threads.values(), ...singles]) {
    docs.sort((a, b) => (a.e.timestamp ?? '').localeCompare(b.e.timestamp ?? '') || a.rank - b.rank || a.e.id.localeCompare(b.e.id));
    const hops: Array<{ nid: string; first: Email; last: Email }> = [];
    for (const d of docs) {
      const h = hops[hops.length - 1];
      if (h && h.nid === d.nid) h.last = d.e;
      else hops.push({ nid: d.nid, first: d.e, last: d.e });
    }
    if (hops.length > 1) multi += 1;
    const code = (e: Email) => e.status?.code ?? 'unknown';
    const first = hops[0].first;
    edge(first.sasl_username || CLIENT_SERVICES.has(first.service ?? '') ? 'in:clients' : 'in:other', hops[0].nid, REFUSALS.has(code(first)) ? code(first) : 'sent');
    for (let i = 1; i < hops.length; i++) edge(hops[i - 1].nid, hops[i].nid, REFUSALS.has(code(hops[i].first)) ? code(hops[i].first) : code(hops[i - 1].last));
    const last = hops[hops.length - 1].last;
    if (!REFUSALS.has(code(last))) edge(hops[hops.length - 1].nid, dest(last), code(last));
  }
  for (const x of edges.values()) {
    for (const end of [x.source, x.target]) {
      if (!/^(in|out):/.test(end)) continue;
      const n = nodes.get(end) ?? { id: end, kind: end.startsWith('in:') ? 'origin' : 'destination', host: '', service: '', count: 0, statuses: {}, services: {} };
      n.count += x.count;
      for (const [k, v] of Object.entries(x.statuses)) bump(n.statuses, k, v);
      nodes.set(end, n);
    }
  }
  const times = list.map((e) => e.timestamp ?? '').filter(Boolean).sort();
  return {
    error: false,
    capped: false,
    docs: list.length,
    threads: multi,
    range: { from: times[0] ?? null, to: new Date().toISOString().replace('Z', '+00:00') },
    nodes: [...nodes.values()].sort((a, b) => a.id.localeCompare(b.id)),
    edges: [...edges.values()].sort((a, b) => a.source.localeCompare(b.source) || a.target.localeCompare(b.target)),
  };
}
/** by_host / timeline rows of GET /api/stats (also wrapped by the v1 mock) */
function statsRows(filtered: Email[], q: Query): unknown[] {
  if (q.by_host) {
    const hosts = new Map<string, { count: number; sent: number; deferred: number; bounced: number; reject: number } & Record<string, number>>();
    for (const e of filtered) {
      const h = hosts.get(e.host ?? '') ?? { count: 0, sent: 0, deferred: 0, bounced: 0, reject: 0 };
      h.count += 1;
      const c = e.status?.code === 'quarantined' ? 'reject' : e.status?.code ?? '';
      if ((MAIN as readonly string[]).includes(c)) h[c] += 1;
      hosts.set(e.host ?? '', h);
    }
    return [...hosts.entries()].map(([host, v]) => ({ host, ...v })).sort((a, b) => b.count - a.count);
  }
  if (q.timeline) {
    const bucketMs = q.bucket === 'day' ? 24 * 3600e3 : 3600e3;
    const buckets = new Map<number, Record<string, number>>();
    for (const e of filtered) {
      const t = new Date(e.timestamp ?? 0).getTime();
      const k = Math.floor(t / bucketMs) * bucketMs;
      const v = buckets.get(k) ?? { sent: 0, deferred: 0, bounced: 0, reject: 0, other: 0 };
      const c = e.status?.code === 'quarantined' ? 'reject' : e.status?.code ?? '';
      if ((MAIN as readonly string[]).includes(c)) v[c] += 1;
      else v.other += 1;
      buckets.set(k, v);
    }
    return [...buckets.entries()].sort((a, b) => a[0] - b[0]).map(([k, v]) => ({ t: new Date(k).toISOString().replace('Z', '+00:00'), ...v }));
  }
  return [];
}

const SORT_FIELDS = ['id', 'queue_id', 'host', 'timestamp', 'first_attempt', 'last_attempt', 'mail_from', 'mail_to', 'subject', 'size', 'service'];

/** GET /api/v1/... (2.10) with a bearer token: the same synthetic messages, shaped like mlp/api_v1.py. */
function handleV1(method: string, path: string, q: Query, headers: Record<string, string> | undefined, allHosts: string[]): Response {
  if (!switches().api) return err(404, 'NOT_FOUND', 'Unknown API endpoint.');
  if (method !== 'GET') return err(405, 'METHOD_NOT_ALLOWED', 'The REST API is read-only.');
  if (path === '/v1/openapi.json') return json(200, mockSpec());
  const who = tokenPrincipal(json, headers, allHosts);
  if (who instanceof Response) return who;
  let list = mockEmails();
  if (who.servers !== null) {
    list = list.filter((e) => who.servers!.includes(e.host ?? '')).map((e) => ({ ...e }));
    assignThreads(list);
  }
  const hasDate = Object.keys(q).some((k) => /^(timestamp|first_attempt|last_attempt)__(gt|lt)$/.test(k) && q[k]);
  const window = { field: 'timestamp', from: hasDate ? (q.timestamp__gt ?? null) : new Date(Date.now() - 4320 * 60e3).toISOString(), to: q.timestamp__lt ?? null, defaulted: !hasDate };
  const ignore = new Set(['group_by', 'min_count', 'limit', 'page', 'order', 'order_dir', 'bucket', 'tz', 'statuses']);
  const filtered = () => applyFilters(list, Object.fromEntries(Object.entries({ ...(hasDate ? {} : { timestamp__gt: window.from }), ...q }).filter(([k]) => !ignore.has(k))));
  const lim = (d: number) => Math.min(Math.max(Number(q.limit ?? d) || d, 1), 100);
  if (path === '/v1/me') return json(200, { login: who.login, auth_mode: who.token.mode, role: who.role, servers: who.servers, token: who.token });
  if (path === '/v1/servers') {
    const hosts = new Map<string, Set<string>>();
    for (const e of list) hosts.set(e.host ?? '', (hosts.get(e.host ?? '') ?? new Set()).add(e.service ?? ''));
    return json(200, { items: [...hosts.entries()].sort().map(([host, s]) => ({ host, services: [...s].filter(Boolean).sort() })) });
  }
  if (path === '/v1/facets') {
    return json(200, {
      hosts: [...new Set(list.map((e) => e.host ?? ''))].filter(Boolean).sort(),
      statuses: [...new Set(list.map((e) => e.status?.code ?? ''))].sort(),
      services: [...new Set(list.map((e) => e.service ?? ''))].filter(Boolean).sort(),
    });
  }
  const msg = /^\/v1\/messages\/([^/]+)(\/thread)?$/.exec(path);
  if (msg) {
    const id = decodeURIComponent(msg[1]);
    const e = list.find((x) => x.id === id);
    if (!e) return err(404, 'NOT_FOUND', `Message ${id} not found`);
    if (!msg[2]) return json(200, e);
    const key = (m?: string | null) => (m ?? '').replace(/^<|>$/g, '').toLowerCase();
    const items = key(e.message_id) ? list.filter((x) => key(x.message_id) === key(e.message_id)).sort(byTimeThenId) : [e];
    return json(200, { items: items.slice(0, 50).map(stripLines), total: items.length });
  }
  const f = filtered();
  if (f instanceof Response) return f;
  if (path === '/v1/messages') {
    const limit = Math.min(Number(q.limit ?? 50) || 50, 1000);
    const page = Math.max(1, Number(q.page ?? 1) || 1);
    const sorted = [...f].sort((a, b) => String(b.last_attempt ?? '').localeCompare(String(a.last_attempt ?? '')));
    return json(200, { items: sorted.slice((page - 1) * limit, page * limit).map(stripLines), page, limit, total: sorted.length, total_pages: Math.max(1, Math.ceil(sorted.length / limit)), window });
  }
  if (path === '/v1/stats/summary') {
    const by: Record<string, number> = {};
    for (const e of f) by[e.status?.code ?? 'unknown'] = (by[e.status?.code ?? 'unknown'] ?? 0) + 1;
    return json(200, { total: f.length, by_status: by, window });
  }
  const top = (key: (e: Email) => string[], exclude: string[] = []) =>
    json(200, { items: topBy(f, key, exclude).slice(0, lim(10)).map(([value, count]) => ({ value, count })), window });
  if (path === '/v1/stats/top-senders') return top((e) => [e.mail_from ?? ''], ['noreply@example.com']);
  if (path === '/v1/stats/top-recipients') return top((e) => (e.recipients?.length ? e.recipients.map((r) => r.to) : [e.mail_to ?? '']));
  if (path === '/v1/stats/top-relays') return top((e) => [relayStr(e.relay)]);
  if (path === '/v1/stats/by-host' || path === '/v1/stats/timeline') {
    // the UI's /stats answers, wrapped like v1
    const sub = path.endsWith('by-host') ? { by_host: 1 } : { timeline: 1, bucket: q.bucket ?? 'hour' };
    return json(200, { items: statsRows(f, sub), window });
  }
  if (path === '/v1/stats/delivery-problems') {
    const statuses = String(q.statuses ?? 'deferred,bounced').split(',');
    const groups = new Map<string, { key: string; count: number; statuses: Record<string, number>; example_id: string }>();
    for (const e of f) {
      const code = e.status?.code ?? 'unknown';
      if (!statuses.includes(code)) continue;
      const by = String(q.group_by ?? 'relay');
      const k = by === 'host' ? (e.host ?? '') : by === 'dsn' ? (e.dsn ?? '') : by === 'status_message' ? (e.status?.message ?? '').slice(0, 200) : by === 'recipient_domain' ? (e.mail_to ?? '').split('@')[1] ?? '' : by === 'sender_domain' ? (e.mail_from ?? '').split('@')[1] ?? '' : relayStr(e.relay);
      const g = groups.get(k) ?? { key: k, count: 0, statuses: {}, example_id: e.id ?? '' };
      g.count += 1;
      g.statuses[code] = (g.statuses[code] ?? 0) + 1;
      groups.set(k, g);
    }
    return json(200, { items: [...groups.values()].sort((a, b) => b.count - a.count).slice(0, lim(20)), window });
  }
  if (path === '/v1/stats/campaigns') {
    const min = Math.max(1, Number(q.min_count ?? 5) || 5);
    const groups = new Map<string, { sender: string; subject: string; client_ip: string; count: number; recipients: number; statuses: Record<string, number>; first: string; last: string; example_id: string }>();
    for (const e of f) {
      const k = [e.mail_from, e.subject, e.client?.ip].join('|');
      const t = e.timestamp ?? '';
      const g = groups.get(k) ?? { sender: e.mail_from ?? '', subject: e.subject ?? '', client_ip: e.client?.ip ?? '', count: 0, recipients: 0, statuses: {}, first: t, last: t, example_id: e.id ?? '' };
      g.count += 1;
      g.recipients += Math.max(1, e.recipients?.length ?? 0);
      g.statuses[e.status?.code ?? 'unknown'] = (g.statuses[e.status?.code ?? 'unknown'] ?? 0) + 1;
      if (t < g.first) g.first = t;
      if (t > g.last) g.last = t;
      groups.set(k, g);
    }
    return json(200, { items: [...groups.values()].filter((g) => g.count >= min).sort((a, b) => b.count - a.count).slice(0, lim(20)), window });
  }
  if (path === '/v1/flows') {
    const { error: _error, ...rest } = flows(f);
    void _error;
    return json(200, { ...rest, window });
  }
  return err(404, 'NOT_FOUND', 'Unknown API endpoint.');
}

export async function handle(method: string, path: string, query: Query | undefined, body: unknown, headers?: Record<string, string>): Promise<Response> {
  await sleep(ls.get('mlp.mock.slow') === '1' ? 2000 : 120 + Math.random() * 180);
  const q = query ?? {};
  const b = (body ?? {}) as Record<string, string>;
  const authed = ls.get('mlp.mock.auth');
  const entra = mockEntra();
  // a directory decides the roles (LDAP or Microsoft Entra ID)
  const ldap = ls.get('mlp.mock.ldap') === '1' || entra;

  const allHosts = [...new Set(mockEmails().map((e) => e.host ?? ''))].filter(Boolean).sort();
  // the REST API: bearer tokens only, never the session
  if (path.startsWith('/v1/')) return handleV1(method, path, q, headers, allHosts);
  if (path === '/session' && method === 'GET') {
    const base = {
      authenticated: !!authed,
      login: authed,
      auth_mode: entra ? 'entra' : ldap ? 'ldap' : 'local',
      needs_setup: users.length === 0 && !ldap,
      version: appVersion,
      role: authed ? mockRole(authed, ldap) : null,
      servers: authed ? sessionServers(authed, ldap, allHosts) : null,
    };
    if (!authed) return json(200, { ...base, config: { mail_domain: 'example.com' } });
    return json(200, {
      ...base,
      config: {
        mta: 'postfix',
        mail_domain: 'example.com',
        default_limit: 50,
        max_limit: 1000,
        housekeeping_days: 30,
        datetime_format: 'YYYY-MM-DD HH:mm:ss',
        gui_max_log_period: 0,
        exclude_from_top_senders: ['noreply@example.com'],
        exclude_from_top_recipients: [],
        api: sessionApi(authed, ldap),
      },
    });
  }
  if (path === '/auth/entra/start' && method === 'POST') {
    // mock only: the real endpoint is a GET navigation that redirects to Microsoft and back
    if (!entra) return err(404, 'NOT_FOUND', 'Unknown API endpoint.');
    ls.set('mlp.mock.auth', 'admin@example.com');
    onMockLogin('admin@example.com', true);
    return json(200, { login: 'admin@example.com' });
  }
  if (path === '/login' && method === 'POST') {
    if (entra) return err(400, 'PASSWORD_LOGIN_DISABLED', 'Sign in with Microsoft.');
    if (!b.login || !b.password || b.password === 'wrong') return err(401, 'INVALID_CREDENTIALS', 'Wrong login or password');
    ls.set('mlp.mock.auth', b.login);
    onMockLogin(b.login, ldap);
    return json(200, { login: b.login, role: mockRole(b.login, ldap) });
  }
  if (path === '/setup' && method === 'POST') {
    if (users.length) return err(409, 'ALREADY_SET_UP', 'An account already exists.');
    users = [b.login];
    setMockRole(b.login, 'admin', b.login);
    ls.set('mlp.mock.setup', null);
    ls.set('mlp.mock.auth', b.login);
    return json(201, { login: b.login, role: 'admin' });
  }
  if (path === '/logout') {
    ls.set('mlp.mock.auth', null);
    return json(204, null);
  }
  if (!authed) return err(401, 'UNAUTHORIZED', 'Log in first');

  if (path === '/process_check') return json(200, { processing: ls.get('mlp.mock.processing') === '1' });

  const isAdmin = mockRole(authed, ldap) === 'admin';
  const forbidden = () => err(403, 'FORBIDDEN', 'Administrators only.');
  const tok = handleTokens(json, method, path, (body ?? {}) as Record<string, unknown>, { login: authed, ldap, hosts: allHosts });
  if (tok) return tok;
  const admin = handleAdmin(json, method, path, (body ?? {}) as Record<string, unknown>, { login: authed, ldap, users, hosts: allHosts });
  if (admin) return admin;

  if (path === '/users') {
    if (ldap) return err(400, 'LOCAL_AUTH_ONLY', 'Accounts are managed in the directory (LDAP or Microsoft Entra ID).');
    if (!isAdmin) return forbidden();
    if (method === 'GET') return json(200, mockUsers(users));
    if (users.includes(b.login)) return err(409, 'USER_EXISTS', 'An account with this login already exists.');
    users = [...users, b.login];
    const role = b.role === 'admin' ? 'admin' : 'operator';
    setMockRole(b.login, role, authed);
    return json(201, { login: b.login, role });
  }
  const um = /^\/users\/(.+)$/.exec(path);
  if (um) {
    const login = decodeURIComponent(um[1]);
    if (!isAdmin && (login !== authed || method !== 'PUT' || b.role)) return forbidden();
    if (!users.includes(login)) return err(404, 'NOT_FOUND', 'No such account');
    if (method === 'PUT') {
      if (b.role === 'admin' || b.role === 'operator') {
        const e = setMockRole(login, b.role, authed);
        if (e) return err(409, e, 'The last administrator cannot lose the role.');
      }
      return json(200, { login, role: mockRole(login, false) });
    }
    if (method === 'DELETE') {
      if (users.length === 1) return err(409, 'LAST_ACCOUNT', 'The last account cannot be deleted');
      if (mockRole(login, false) === 'admin' && mockUsers(users).filter((u) => u.role === 'admin').length <= 1) {
        return err(409, 'LAST_ADMIN', 'The last administrator cannot be deleted.');
      }
      users = users.filter((u) => u !== login);
      return json(204, null);
    }
  }

  if (ls.get('mlp.mock.dbfail') === '1' && (path === '/facets' || path === '/emails')) {
    return err(504, 'QUERY_TIMEOUT', 'The query took too long. Narrow the time window or the filters.');
  }

  // per-server access: an operator sees only the servers of their list
  const visible = mockServers(authed, ldap, allHosts);
  let all = mockEmails();
  if (visible !== null) {
    // threads count only the entries this user may see (like the server does for restricted users)
    all = all.filter((e) => visible.includes(e.host ?? '')).map((e) => ({ ...e }));
    assignThreads(all);
  }
  if (path === '/facets') {
    return json(200, {
      hosts: [...new Set(all.map((e) => e.host ?? ''))].filter(Boolean).sort(),
      statuses: [...new Set(all.map((e) => e.status?.code ?? ''))].sort(),
      services: [...new Set(all.map((e) => e.service ?? ''))].filter(Boolean).sort(),
    });
  }
  const rel = /^\/related\/(.+)$/.exec(path);
  if (rel) {
    const id = decodeURIComponent(rel[1]);
    const e = all.find((x) => x.id === id);
    if (!e) return err(404, 'NOT_FOUND', `Message ${id} not found`);
    const key = (m?: string | null) => (m ?? '').replace(/^<|>$/g, '').toLowerCase();
    const k = key(e.message_id);
    const others = k ? all.filter((x) => x.id !== id && key(x.message_id) === k).sort(byTimeThenId) : [];
    return json(200, { error: false, result: others.slice(0, 50).map(stripLines), total: others.length });
  }
  const em = /^\/emails\/(.+)$/.exec(path);
  if (em) {
    const id = decodeURIComponent(em[1]);
    const e = all.find((x) => x.id === id);
    return e ? json(200, e) : err(404, 'NOT_FOUND', `Message ${id} not found`);
  }
  if (path === '/emails') {
    if (q.log_lines && !q.timestamp__gt && !q.timestamp__lt) return err(400, 'TIME_WINDOW_REQUIRED', 'The log_lines search needs a time window.');
    if (q.order && !SORT_FIELDS.includes(String(q.order))) return err(400, 'INVALID_ORDER', `Cannot order by '${q.order}'.`);
    const filtered = applyFilters(all, q);
    if (filtered instanceof Response) return filtered;
    const order = String(q.order ?? 'last_attempt');
    const dir = q.order_dir === 'asc' ? 1 : -1;
    const sorted = [...filtered].sort((a, b) => {
      const av = (a as unknown as Record<string, unknown>)[order];
      const bv = (b as unknown as Record<string, unknown>)[order];
      if (typeof av === 'number' && typeof bv === 'number') return (av - bv) * dir;
      return String(av ?? '').localeCompare(String(bv ?? '')) * dir;
    });
    const limit = Math.min(Number(q.limit ?? 50) || 50, 1000);
    const page = Math.max(1, Number(q.page ?? 1) || 1);
    const total_pages = Math.max(1, Math.ceil(sorted.length / limit));
    const result = sorted.slice((page - 1) * limit, page * limit).map(stripLines);
    return json(200, { error: false, result, count: sorted.length, remaining: Math.max(0, sorted.length - page * limit), page, total_pages });
  }
  if (path === '/flows') {
    const filtered = applyFilters(all, q);
    return filtered instanceof Response ? filtered : json(200, flows(filtered));
  }
  if (path === '/stats') {
    if (q.statuses) {
      const code = String(q.statuses);
      return json(200, { [code]: all.filter((e) => e.status?.code === code).length });
    }
    const filtered = applyFilters(all, q);
    if (filtered instanceof Response) return filtered;
    if (q.top_senders) return json(200, topBy(filtered, (e) => [e.mail_from ?? ''], ['noreply@example.com']).map(([mail_from, count]) => ({ mail_from, count })));
    if (q.top_recipients)
      return json(200, topBy(filtered, (e) => (e.recipients?.length ? e.recipients.map((r) => r.to) : [e.mail_to ?? ''])).map(([mail_to, count]) => ({ mail_to, count })));
    if (q.top_relays) return json(200, topBy(filtered, (e) => [relayStr(e.relay)]).map(([relay, count]) => ({ relay, count })));
    if (q.by_host || q.timeline) return json(200, statsRows(filtered, q));
    return err(400, 'BAD_REQUEST', 'Unknown stats query');
  }
  return err(404, 'NOT_FOUND', `No mock for ${method} ${path}`);
}
