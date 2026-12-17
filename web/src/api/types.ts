/** Types of the JSON API — see docs/DESIGN-v2.md, "HTTP API (JSON)". */

export type StatusCode = 'sent' | 'reject' | 'quarantined' | 'deferred' | 'bounced' | 'multiple' | 'unknown';
export const STATUS_CODES: readonly StatusCode[] = ['sent', 'deferred', 'bounced', 'reject', 'quarantined', 'multiple', 'unknown'];

/** Login method (2.11: `entra` = Microsoft Entra ID) */
export type AuthMode = 'local' | 'ldap' | 'entra';

export interface Status {
  code: StatusCode | string;
  message?: string | null;
}

export interface Relay {
  host?: string | null;
  ip?: string | null;
  port?: number | string | null;
}

export interface Client {
  host?: string | null;
  ip?: string | null;
  /** PTR name looked up by the importer for an "unknown" client (RESOLVE_CLIENT_NAMES); not confirmed by Postfix */
  name?: string | null;
}

export interface Recipient {
  to: string;
  orig_to?: string | null;
  status?: Status | null;
  relay?: Relay | null;
  dsn?: string | null;
  delay?: number | null;
  delays?: string | null;
  timestamp?: string | null;
  /** matches HIDDEN_RECIPIENTS (e.g. an archive copy added to every message) */
  hidden?: boolean | null;
}

export interface LogLine {
  timestamp: string;
  queue_id?: string | null;
  message: string;
}

/** A DKIM signature checked by the receiving server */
export interface DkimSignature {
  result: string;
  domain?: string | null;
  selector?: string | null;
}

/**
 * Authentication and spam verdicts from the message headers (Exchange Online tenants with `headers = true`); only the
 * keys found. Results in lower case as written (`pass`, `fail`, `softfail`, `none`, ...).
 */
export interface MailAuth {
  /** `authentication-results` (added by the receiving organisation) or `arc-authentication-results` (fallback) */
  source?: string | null;
  spf?: string | null;
  spf_domain?: string | null;
  /** pass when any signature passes, else the first result */
  dkim?: string | null;
  dkim_domains?: string[] | null;
  dkim_signatures?: DkimSignature[] | null;
  dmarc?: string | null;
  dmarc_action?: string | null;
  dmarc_from?: string | null;
  compauth?: string | null;
  compauth_reason?: string | null;
  received_spf?: string | null;
  /** spam confidence level, -1..9 */
  scl?: number | null;
  /** bulk complaint level, 0..9 */
  bcl?: number | null;
  sfv?: string | null;
  cip?: string | null;
  country?: string | null;
  ptr?: string | null;
  helo?: string | null;
  direction?: string | null;
  auth_as?: string | null;
}

/** One hop of the delivery path (a Received header), in delivery order */
export interface Hop {
  hop: number;
  from?: string | null;
  from_ip?: string | null;
  by?: string | null;
  with?: string | null;
  tls?: string | null;
  time?: string | null;
  /** seconds since the previous hop with a time; null for the first one or without a time */
  delay?: number | null;
}

export interface Email {
  id: string;
  queue_id?: string | null;
  /** queue id of the reception a milter discarded before injecting the message again (merged into this one) */
  handoff_queue_id?: string | null;
  host?: string | null;
  timestamp?: string | null;
  first_attempt?: string | null;
  last_attempt?: string | null;
  mail_from?: string | null;
  /** the SRS-rewritten envelope sender when mail_from was decoded from it */
  srs_from?: string | null;
  mail_to?: string | null;
  mail_to_alias?: Record<string, string> | null;
  recipients?: Recipient[] | null;
  subject?: string | null;
  size?: number | string | null;
  message_id?: string | null;
  status?: Status | null;
  /** more than one distinct recipient (new documents; legacy ones use status `multiple`) */
  multiple?: boolean | null;
  /** representative relay: worst failed delivery, else the last network hand-off */
  relay?: Relay | null;
  client?: Client | null;
  sasl_method?: string | null;
  sasl_username?: string | null;
  service?: string | null;
  dsn?: string | null;
  delay?: number | null;
  nrcpt?: number | null;
  dkim?: { domain?: string | null; selector?: string | null } | null;
  tls?: boolean | null;
  /** from the message headers (Exchange Online tenants with headers on) */
  auth?: MailAuth | null;
  /** delivery path from the Received headers; not in the list answer */
  hops?: Hop[] | null;
  /** entries of this mail (same Message-ID) in all sources; 1 without a Message-ID; absent = not computed yet */
  thread_size?: number | null;
  /** this entry opens its thread (the earliest); absent = not computed yet (counts as first) */
  thread_first?: boolean | null;
  lines?: LogLine[];
}

/** Another entry of the same mail (same Message-ID): another server, proxy or Exchange Online tenant (without lines) */
export type RelatedEmail = Email;

/** GET /api/related/<id>: the other entries of the thread, oldest first (at most 50 of `total`) */
export interface RelatedList {
  error: boolean;
  result: RelatedEmail[];
  total?: number;
}

export interface EmailList {
  error: boolean;
  result: Email[];
  count: number;
  remaining: number;
  page: number;
  total_pages: number;
}

export interface SessionConfig {
  mta?: string;
  mail_domain?: string;
  default_limit?: number;
  max_limit?: number;
  housekeeping_days?: number;
  datetime_format?: string;
  gui_max_log_period?: number;
  exclude_from_top_senders?: string[];
  exclude_from_top_recipients?: string[];
  /** EXCLUDE_GUI_COLUMNS: column ids the admin removed from the UI */
  exclude_columns?: string[];
  /** 2.10: REST API / MCP switches; `tokens` = the user may manage API tokens */
  api?: { api: boolean; mcp: boolean; tokens: boolean };
}

export interface Session {
  authenticated: boolean;
  login: string | null;
  auth_mode: AuthMode;
  needs_setup: boolean;
  version: string;
  /** 2.8: null when not logged in */
  role?: 'admin' | 'operator' | null;
  /** 2.8: servers the user may see, null = all of them */
  servers?: string[] | null;
  config: SessionConfig;
}

export interface Facets {
  hosts: string[];
  statuses: string[];
  services: string[];
}

export interface TopSender {
  mail_from: string;
  count: number;
}
export interface TopRecipient {
  mail_to: string;
  count: number;
}
export interface TopRelay {
  relay: string;
  count: number;
}
export interface HostStats {
  host: string;
  count: number;
  sent: number;
  deferred: number;
  bounced: number;
  reject: number;
}
export interface TimelinePoint {
  t: string;
  sent: number;
  deferred: number;
  bounced: number;
  reject: number;
  other: number;
}

export interface User {
  login: string;
  /** 2.8 */
  role?: 'admin' | 'operator';
}

/** GET /api/flows (DESIGN-v2.md, "Flows"): log sources and the mail between them */
export type FlowNodeKind = 'server' | 'proxy' | 'tenant' | 'origin' | 'destination';
export interface FlowNode {
  /** `server:<host>`, `proxy:<host>/<name>`, `tenant:<host>`, `in:clients`, `in:other`, `out:local`, `out:remote` */
  id: string;
  kind: FlowNodeKind;
  host: string;
  service: string;
  count: number;
  statuses: Record<string, number>;
  services: Record<string, number>;
}
export interface FlowEdge {
  source: string;
  target: string;
  /** threads (messages) along this edge */
  count: number;
  statuses: Record<string, number>;
}
export interface FlowGraph {
  error: boolean;
  /** the time window was shortened or the document limit reached */
  capped: boolean;
  docs: number;
  threads: number;
  range: { from: string | null; to: string };
  nodes: FlowNode[];
  edges: FlowEdge[];
}
