/**
 * Mock of the 2.10 API tokens and the REST API document for `VITE_MOCK=1` (the v1 endpoints themselves are answered
 * in `./handler.ts` with the same synthetic messages as the UI). Tokens live in memory and reset on reload; unlike
 * the server, the mock keeps the token value to recognise it (the server stores only a SHA-256 hash).
 */
import type { ApiToken, TokenScope } from '../tokens';
import { mockEntra, mockRole, mockServers, mockSetting } from './admin';

type Json = (status: number, body: unknown) => Response;

interface MockToken extends ApiToken {
  value: string;
}

const tokens: MockToken[] = [
  {
    id: '3f9c2a7b10d4e865',
    value: 'mlp_mockAdminToken000000000000000000000000000',
    name: 'Claude Code (laptop)',
    prefix: 'mlp_mockAd',
    mode: 'local',
    login: 'admin',
    scopes: ['mcp'],
    servers: null,
    created_at: '2026-12-10T09:12:00+00:00',
    created_by: 'admin',
    expires_at: '2027-03-10T09:12:00+00:00',
    last_used_at: '2026-12-16T14:03:00+00:00',
    last_used_ip: '192.0.2.10',
    expired: false,
  },
  {
    id: '8a41c0e2f7b39d15',
    value: 'mlp_mockPostmasterToken000000000000000000000',
    name: 'Grafana',
    prefix: 'mlp_mockPo',
    mode: 'local',
    login: 'postmaster',
    scopes: ['api'],
    servers: ['mx01'],
    created_at: '2026-09-01T08:00:00+00:00',
    created_by: 'postmaster',
    expires_at: '2026-12-01T08:00:00+00:00',
    last_used_at: '2026-11-30T23:59:00+00:00',
    last_used_ip: '192.0.2.44',
    expired: true,
  },
];

const nowIso = () => new Date().toISOString().replace(/\.\d+Z$/, '+00:00');
const pub = ({ value: _value, ...rest }: MockToken): ApiToken => {
  void _value;
  return { ...rest, expired: !!rest.expires_at && new Date(rest.expires_at).getTime() < Date.now() };
};
const hex = (n: number) => Array.from(crypto.getRandomValues(new Uint8Array(n)), (b) => b.toString(16).padStart(2, '0')).join('');
const urlsafe = (n: number) =>
  btoa(String.fromCharCode(...crypto.getRandomValues(new Uint8Array(n))))
    .replace(/\+/g, '-')
    .replace(/\//g, '_')
    .replace(/=+$/, '');

export function switches(): { api: boolean; mcp: boolean } {
  return { api: mockSetting('API_ENABLED') === true, mcp: mockSetting('MCP_ENABLED') === true };
}

function mayManage(role: string): boolean {
  return role === 'admin' || mockSetting('API_OPERATORS_MAY_CREATE_TOKENS') !== false;
}

/** `config.api` of the session */
export function sessionApi(login: string, ldap: boolean) {
  const s = switches();
  return { ...s, tokens: (s.api || s.mcp) && mayManage(mockRole(login, ldap)) };
}

export function handleTokens(
  json: Json,
  method: string,
  path: string,
  body: Record<string, unknown>,
  ctx: { login: string; ldap: boolean; hosts: string[] },
): Response | null {
  const err = (status: number, code: string, message: string, extra: object = {}) => json(status, { error: true, error_code: code, message, ...extra });
  const role = mockRole(ctx.login, ctx.ldap);
  const mode = ctx.ldap ? (mockEntra() ? 'entra' : 'ldap') : 'local';
  const s = switches();
  const own = () => tokens.filter((x) => x.login === ctx.login && x.mode === mode).map(pub);
  if (path === '/admin/tokens' && method === 'GET') {
    return role === 'admin' ? json(200, { tokens: tokens.map(pub) }) : err(403, 'FORBIDDEN', 'Administrators only.');
  }
  if (path === '/tokens' && method === 'GET') {
    if (!s.api && !s.mcp && role !== 'admin') return err(404, 'NOT_FOUND', 'Unknown API endpoint.');
    const max = Number(mockSetting('API_TOKEN_MAX_DAYS') ?? 365);
    return json(200, { tokens: own(), may_create: mayManage(role), max_days: max, api_enabled: s.api, mcp_enabled: s.mcp });
  }
  if (path === '/tokens' && method === 'POST') {
    if (!s.api && !s.mcp) return err(404, 'NOT_FOUND', 'Unknown API endpoint.');
    if (!mayManage(role)) return err(403, 'TOKENS_NOT_ALLOWED', 'Operators may not create API tokens here.');
    const errors: Record<string, string> = {};
    const name = String(body.name ?? '').trim();
    if (!name || name.length > 64) errors.name = 'A name of 1-64 characters is required.';
    const scopes = (Array.isArray(body.scopes) ? body.scopes : []) as TokenScope[];
    if (!scopes.length || scopes.some((x) => x !== 'api' && x !== 'mcp')) errors.scopes = "Scopes: 'api', 'mcp' or both.";
    const max = Number(mockSetting('API_TOKEN_MAX_DAYS') ?? 365);
    const days = body.expires_days === null || body.expires_days === undefined ? null : Number(body.expires_days);
    if (days === null ? max > 0 : !Number.isInteger(days) || days < 1 || (max > 0 && days > max)) errors.expires_days = max > 0 ? `1-${max} days.` : 'A positive number of days, or none.';
    const servers = (body.servers ?? null) as string[] | null;
    const visible = mockServers(ctx.login, ctx.ldap, ctx.hosts) ?? ctx.hosts;
    if (servers !== null && (!servers.length || servers.some((h) => !visible.includes(h)))) errors.servers = 'Only servers you may see.';
    if (Object.keys(errors).length) return err(400, 'INVALID_TOKEN', 'Some values are not valid.', { errors });
    if (own().length >= 50) return err(409, 'TOO_MANY_TOKENS', 'At most 50 tokens per account.');
    const value = 'mlp_' + urlsafe(32);
    const t: MockToken = {
      id: hex(8),
      value,
      name,
      prefix: value.slice(0, 10),
      mode,
      login: ctx.login,
      scopes: [...new Set(scopes)].sort(),
      servers: servers ? [...servers].sort() : null,
      created_at: nowIso(),
      created_by: ctx.login,
      expires_at: days === null ? null : new Date(Date.now() + days * 86400e3).toISOString().replace(/\.\d+Z$/, '+00:00'),
      last_used_at: null,
      last_used_ip: null,
      expired: false,
    };
    tokens.push(t);
    return json(201, { token: value, entry: pub(t) });
  }
  const m = /^\/tokens\/([0-9a-f]+)$/.exec(path);
  if (m && method === 'DELETE') {
    const i = tokens.findIndex((x) => x.id === m[1] && ((x.login === ctx.login && x.mode === mode) || role === 'admin'));
    if (i < 0) return err(404, 'NOT_FOUND', 'No such token.');
    tokens.splice(i, 1);
    return json(204, null);
  }
  return null;
}

/** The bearer token of a v1 request: the owner's current servers narrowed by the token, or an error response. */
export function tokenPrincipal(
  json: Json,
  headers: Record<string, string> | undefined,
  hosts: string[],
): { token: ApiToken; login: string; role: string; servers: string[] | null } | Response {
  const err = (status: number, code: string, message: string) => json(status, { error: true, error_code: code, message });
  const auth = headers?.Authorization ?? headers?.authorization ?? '';
  const m = /^Bearer\s+(\S+)$/.exec(auth);
  if (!m) return err(401, 'UNAUTHORIZED', 'An API token is required: Authorization: Bearer mlp_…');
  const t = tokens.find((x) => x.value === m[1]);
  if (!t || (t.expires_at && new Date(t.expires_at).getTime() < Date.now())) return err(401, 'INVALID_TOKEN', 'The token is invalid, expired or revoked.');
  if (!t.scopes.includes('api')) return err(403, 'INSUFFICIENT_SCOPE', "The token lacks the 'api' scope.");
  t.last_used_at = nowIso();
  t.last_used_ip = '192.0.2.1';
  const ldap = t.mode === 'ldap' || t.mode === 'entra';
  const mine = mockServers(t.login, ldap, hosts);
  const servers = t.servers ? t.servers.filter((h) => (mine ?? hosts).includes(h)) : mine;
  return { token: pub(t), login: t.login, role: mockRole(t.login, ldap), servers };
}

// --- OpenAPI document (same shape as mlp/api_v1.py, shorter texts) ----------------------------------------------------

const TEXT_FIELDS = [
  'id', 'queue_id', 'host', 'mail_from', 'mail_to', 'subject', 'message_id', 'status.code', 'status.message', 'relay',
  'relay.host', 'relay.ip', 'client', 'client.host', 'client.ip', 'sasl_username', 'sasl_method', 'service', 'dsn',
  'dkim.domain', 'size', 'log_lines',
];
const DATE_FIELDS = ['timestamp', 'first_attempt', 'last_attempt'];
const ref = (name: string) => ({ $ref: `#/components/schemas/${name}` });
const int = (extra: object = {}) => ({ type: 'integer', ...extra });
const str = (extra: object = {}) => ({ type: 'string', ...extra });
const arr = (items: object) => ({ type: 'array', items });
const obj = (properties: Record<string, object>) => ({ type: 'object', properties });
const counts = { type: 'object', additionalProperties: { type: 'integer' } };

function filterParams() {
  const out: object[] = [];
  for (const f of DATE_FIELDS) {
    out.push({ name: `${f}__gt`, in: 'query', description: `${f} at or after this time (ISO 8601). Without any date filter the last GUI_MAX_LOG_PERIOD minutes apply.`, required: false, schema: str({ format: 'date-time' }), 'x-mlp-filter': true });
    out.push({ name: `${f}__lt`, in: 'query', description: `${f} at or before this time (ISO 8601).`, required: false, schema: str({ format: 'date-time' }), 'x-mlp-filter': true });
  }
  for (const f of TEXT_FIELDS) {
    for (const [op, help] of [['', 'contains (case-insensitive)'], ['not', 'does not contain'], ['eq', 'exact match (case-insensitive)']]) {
      out.push({ name: op ? `${f}__${op}` : f, in: 'query', description: `${f}: ${help}.`, required: false, schema: str(), 'x-mlp-filter': true });
    }
  }
  out.push({ name: 'multiple', in: 'query', description: 'More than one recipient.', required: false, schema: { type: 'boolean' }, 'x-mlp-filter': true });
  out.push({ name: 'unique', in: 'query', description: 'One entry per mail (the first entry of each thread).', required: false, schema: { type: 'boolean' }, 'x-mlp-filter': true });
  return out;
}

export function mockSpec(): object {
  const window = ref('Window');
  const errors = Object.fromEntries(
    [
      ['400', 'BadRequest'],
      ['401', 'Unauthorized'],
      ['403', 'Forbidden'],
      ['429', 'RateLimited'],
      ['504', 'Timeout'],
    ].map(([c, n]) => [c, { $ref: `#/components/responses/${n}` }]),
  );
  const limit = (d: number) => ({ name: 'limit', in: 'query', description: 'Entries at most.', required: false, schema: int({ minimum: 1, maximum: 100, default: d }) });
  const idParam = { name: 'id', in: 'path', description: 'Entry id (host:queue_id).', required: true, schema: str() };
  type E = [string, string, string, string, string, object, object[], boolean?, boolean?];
  const E: E[] = [
    ['/openapi.json', 'openapi', 'meta', 'This OpenAPI document', 'The OpenAPI 3.1 description of the REST API. No token is needed.', { type: 'object' }, [], false, false],
    ['/me', 'me', 'meta', 'Who the token belongs to', 'The owner of the token, the role and the servers it may read now (re-evaluated on every request).', ref('Me'), []],
    ['/servers', 'servers', 'meta', 'Visible servers', 'Servers (log sources: mail servers, proxies, tenants) the token may read, with their services.', obj({ items: arr(obj({ host: str(), services: arr(str()) })) }), []],
    ['/facets', 'facets', 'meta', 'Filter values', 'Hosts, status codes and services for filters.', obj({ hosts: arr(str()), statuses: arr(str()), services: arr(str()) }), []],
    ['/messages', 'listMessages', 'messages', 'Search messages', 'Messages matching the filters, without log lines, one page at a time.', obj({ items: arr(ref('Message')), page: int(), limit: int(), total: int(), total_pages: int(), window }), [
      { name: 'page', in: 'query', description: 'Page number.', required: false, schema: int({ minimum: 1, default: 1 }) },
      { name: 'limit', in: 'query', description: 'Entries per page (up to MAX_LIMIT).', required: false, schema: int({ minimum: 1 }) },
      { name: 'order', in: 'query', description: 'Sort field.', required: false, schema: str({ enum: ['id', 'queue_id', 'host', 'timestamp', 'first_attempt', 'last_attempt', 'mail_from', 'mail_to', 'subject', 'size', 'service'], default: 'last_attempt' }) },
      { name: 'order_dir', in: 'query', description: 'Sort direction.', required: false, schema: str({ enum: ['asc', 'desc'], default: 'desc' }) },
    ], true],
    ['/messages/{id}', 'getMessage', 'messages', 'One message', 'The whole document of one entry, with its log lines.', ref('Message'), [idParam]],
    ['/messages/{id}/thread', 'getThread', 'messages', 'The route of a mail', 'Every entry of the same mail (same Message-ID) the token may see, ordered by time.', obj({ items: arr(ref('Message')), total: int() }), [idParam]],
    ['/stats/summary', 'statsSummary', 'stats', 'Counts by status', 'Number of entries per status code.', obj({ total: int(), by_status: counts, window }), [], true],
    ['/stats/timeline', 'statsTimeline', 'stats', 'Timeline', 'Entries per hour or day and status.', obj({ items: arr(obj({ t: str({ format: 'date-time' }), sent: int(), deferred: int(), bounced: int(), reject: int(), other: int() })), window }), [
      { name: 'bucket', in: 'query', description: 'Bucket size.', required: false, schema: str({ enum: ['hour', 'day'], default: 'hour' }) },
      { name: 'tz', in: 'query', description: 'UTC offset of the buckets.', required: false, schema: str({ default: '+00:00' }) },
    ], true],
    ['/stats/top-senders', 'statsTopSenders', 'stats', 'Top senders', 'Senders with the most entries (EXCLUDE_FROM_TOP_SENDERS left out).', obj({ items: arr(ref('Count')), window }), [limit(10)], true],
    ['/stats/top-recipients', 'statsTopRecipients', 'stats', 'Top recipients', 'Recipients with the most entries.', obj({ items: arr(ref('Count')), window }), [limit(10)], true],
    ['/stats/top-relays', 'statsTopRelays', 'stats', 'Top relays', 'Next hops (host[ip]:port) with the most entries.', obj({ items: arr(ref('Count')), window }), [limit(10)], true],
    ['/stats/by-host', 'statsByHost', 'stats', 'Per server', 'Entries per server and status.', obj({ items: arr(obj({ host: str(), count: int(), sent: int(), deferred: int(), bounced: int(), reject: int() })), window }), [], true],
    ['/stats/delivery-problems', 'statsDeliveryProblems', 'stats', 'Delivery problems', 'Failed or delayed deliveries (per recipient) grouped by relay, DSN, status text, domain or server.', obj({ items: arr(obj({ key: str(), count: int(), statuses: counts, example_id: str() })), window }), [
      { name: 'group_by', in: 'query', description: 'Grouping.', required: false, schema: str({ enum: ['relay', 'dsn', 'status_message', 'recipient_domain', 'sender_domain', 'host'], default: 'relay' }) },
      { name: 'statuses', in: 'query', description: 'Comma-separated status codes.', required: false, schema: str({ default: 'deferred,bounced' }) },
      limit(20),
    ], true],
    ['/stats/campaigns', 'statsCampaigns', 'stats', 'Possible campaigns', 'Messages grouped by sender, subject and client IP with counts: candidates for a spam or phishing campaign.', obj({ items: arr(obj({ sender: str(), subject: str(), client_ip: str(), count: int(), recipients: int(), statuses: counts, first: str({ format: 'date-time' }), last: str({ format: 'date-time' }), example_id: str() })), window }), [
      { name: 'group_by', in: 'query', description: 'Comma-separated: sender, sender_domain, subject, client_ip.', required: false, schema: str({ default: 'sender,subject,client_ip' }) },
      { name: 'min_count', in: 'query', description: 'Smallest group reported.', required: false, schema: int({ minimum: 1, default: 5 }) },
      limit(20),
    ], true],
    ['/flows', 'flows', 'flows', 'Mail flows', 'Log sources as nodes and the mail between them as edges.', obj({ nodes: arr({ type: 'object' }), edges: arr({ type: 'object' }), capped: { type: 'boolean' }, docs: int(), window }), [], true],
  ];
  const paths: Record<string, object> = {};
  for (const [path, operationId, tag, summary, description, schema, params, filters, auth = true] of E) {
    paths[`/api/v1${path}`] = {
      get: {
        operationId,
        tags: [tag],
        summary,
        description,
        parameters: [...params, ...(filters ? filterParams() : [])],
        responses: {
          '200': { description: 'OK', content: { 'application/json': { schema } } },
          ...(auth ? errors : {}),
          ...(path.includes('{id}') ? { '404': { $ref: '#/components/responses/NotFound' } } : {}),
        },
        ...(auth ? {} : { security: [] }),
      },
    };
  }
  const resp = (description: string) => ({ description, content: { 'application/json': { schema: ref('Error') } } });
  return {
    openapi: '3.1.0',
    info: { title: 'MTA Log Parser REST API', version: '2.10 (mock)', description: 'Read-only access to parsed mail logs and statistics.' },
    servers: [{ url: '/' }],
    tags: [
      { name: 'meta', description: 'The token, servers and filter values' },
      { name: 'messages', description: 'Search and read messages' },
      { name: 'stats', description: 'Statistics and analyses' },
      { name: 'flows', description: 'Mail between log sources' },
    ],
    security: [{ bearer: [] }],
    paths,
    components: {
      securitySchemes: { bearer: { type: 'http', scheme: 'bearer', bearerFormat: 'mlp_…' } },
      schemas: {
        Error: { type: 'object', required: ['error', 'error_code', 'message'], properties: { error: { type: 'boolean', const: true }, error_code: str(), message: str() } },
        Message: {
          type: 'object',
          description: 'One entry: a message as one log source saw it.',
          properties: {
            id: str({ description: 'host:queue_id' }),
            host: str({ description: 'Log source' }),
            queue_id: str(),
            timestamp: str({ format: 'date-time' }),
            mail_from: str(),
            mail_to: str({ description: 'First recipient' }),
            subject: str(),
            message_id: str(),
            status: { type: 'object', description: 'Worst recipient delivery', properties: { code: str({ enum: ['sent', 'deferred', 'bounced', 'reject', 'quarantined', 'multiple', 'unknown'] }), message: str() } },
            recipients: arr(obj({ to: str(), status: { type: 'object' }, relay: { type: 'object' }, dsn: str() })),
            lines: { type: 'array', description: 'Raw log lines (single message only)', items: obj({ timestamp: str({ format: 'date-time' }), message: str() }) },
          },
        },
        Window: { type: 'object', description: 'The time window that applied.', properties: { field: str(), from: { type: ['string', 'null'], format: 'date-time' }, to: { type: ['string', 'null'], format: 'date-time' }, defaulted: { type: 'boolean', description: 'No date filter was given.' } } },
        Count: obj({ value: str(), count: int() }),
        Me: obj({ login: str(), auth_mode: str({ enum: ['local', 'ldap', 'entra'] }), role: str({ enum: ['admin', 'operator'] }), servers: { type: ['array', 'null'], items: str(), description: 'null = every server' }, token: { type: 'object' } }),
      },
      responses: {
        BadRequest: resp('Invalid filter or parameter (INVALID_FILTER, INVALID_DATE, INVALID_ORDER, INVALID_PARAMETER).'),
        Unauthorized: resp('No token, or the token is invalid, expired or revoked (UNAUTHORIZED, INVALID_TOKEN).'),
        Forbidden: resp('The token lacks the api scope (INSUFFICIENT_SCOPE).'),
        NotFound: resp('No such message, or not visible to the token (NOT_FOUND).'),
        RateLimited: resp('Too many requests for this token (RATE_LIMITED, Retry-After).'),
        Timeout: resp('The query took too long (QUERY_TIMEOUT).'),
      },
    },
  };
}
