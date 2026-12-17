/** Types of the JSON API — see docs/DESIGN-v2.md, "HTTP API (JSON)". */

export type StatusCode = 'sent' | 'reject' | 'quarantined' | 'deferred' | 'bounced' | 'multiple' | 'unknown';
export const STATUS_CODES: readonly StatusCode[] = ['sent', 'deferred', 'bounced', 'reject', 'quarantined', 'multiple', 'unknown'];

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
}

export interface Session {
  authenticated: boolean;
  login: string | null;
  auth_mode: 'local' | 'ldap';
  needs_setup: boolean;
  version: string;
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
}
