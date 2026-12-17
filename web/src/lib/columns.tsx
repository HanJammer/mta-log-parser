import type { ReactNode } from 'react';
import type { TFunction } from 'i18next';
import { Lock, LockOpen } from 'lucide-react';
import type { Email, Recipient, Relay } from '../api/types';
import { StatusBadge, StatusIcon, statusKey } from '../ui/StatusBadge';
import { AuthChips, authExport } from '../ui/AuthChip';
import type { Op, TextField } from './filters';
import {
  clientKey,
  formatDelay,
  formatRelay,
  formatSize,
  formatTime,
  isMultiple,
  recipientsOf,
  relayKey,
  relaysOf,
  wallClockDate,
} from './format';
import type { TimeZonePref } from './prefs';

export interface CellCtx {
  tz: TimeZonePref;
  t: TFunction;
  addFilter: (field: TextField, value: string, op: Op) => void;
  /** show all values of multi-value cells (recipients, relays) instead of the first one and +N */
  expand?: boolean;
}

export interface ColumnDef {
  id: string;
  width: number;
  /** API `order` field; absent = not sortable */
  sort?: string;
  /** API field used by the column filter input */
  filter?: TextField;
  align?: 'right';
  mono?: boolean;
  render: (e: Email, ctx: CellCtx) => ReactNode;
  exportValue: (e: Email, tz: TimeZonePref) => string | number | Date | null;
}

/** A cell value that adds itself as a filter on click (Alt+click: exclude). */
function V({
  ctx,
  field,
  value,
  children,
  className,
  op = 'eq',
}: {
  ctx: CellCtx;
  field: TextField;
  value: string | null | undefined;
  children?: ReactNode;
  className?: string;
  op?: Op;
}) {
  if (!value) return null;
  return (
    <span
      className={className ? `cv ${className}` : 'cv'}
      title={ctx.t('table.clickToFilter', { value })}
      onClick={(ev) => {
        ev.stopPropagation();
        ctx.addFilter(field, value, ev.altKey ? 'not' : op);
      }}
    >
      {children ?? value}
    </span>
  );
}

function More({ n, title }: { n: number; title: string }) {
  if (n <= 0) return null;
  return (
    <span className="more" title={title}>
      +{n}
    </span>
  );
}

/** A multi-value cell: every value on its own line (ctx.expand), else the first one and a +N chip. */
function Multi<T>({ ctx, items, render, title }: { ctx: CellCtx; items: T[]; render: (x: T) => ReactNode; title: string }) {
  if (!items.length) return null;
  if (ctx.expand && items.length > 1) {
    return (
      <span className="cell-stack">
        {items.map((x, i) => (
          <span key={i} className="cell-line">
            {render(x)}
          </span>
        ))}
      </span>
    );
  }
  return (
    <span className="cell-split">
      {render(items[0])}
      <More n={items.length - 1} title={title} />
    </span>
  );
}

/** Worst first, like the message status (bounced > reject = quarantined > deferred > unknown > sent). */
const RCPT_RANK: Record<string, number> = { bounced: 5, reject: 4, quarantined: 4, deferred: 3, unknown: 2, sent: 1 };

/**
 * Recipients whose deliveries ended differently (one of 22 still unknown, one quarantined): each gets its status icon
 * and the worst ones come first, so the cell shows which recipient makes the status of the message.
 */
function withStatuses(rs: Recipient[]): { list: Recipient[]; mixed: boolean } {
  const codes = new Set(rs.map((r) => (r.status?.code ? statusKey(r.status.code) : '')));
  if (rs.length < 2 || codes.has('') || codes.size < 2) return { list: rs, mixed: false };
  const rank = (r: Recipient) => RCPT_RANK[statusKey(r.status?.code)] ?? 2;
  return { list: [...rs].sort((a, b) => rank(b) - rank(a)), mixed: true };
}

function RcptStatus({ r, ctx }: { r: Recipient; ctx: CellCtx }) {
  const k = statusKey(r.status?.code);
  return (
    <span className="rcpt-st" title={`${ctx.t(`status.${k}`)}${r.status?.message ? `\n${r.status.message}` : ''}`}>
      <StatusIcon code={k} size={12} />
    </span>
  );
}

function RelayText({ r }: { r: Relay }) {
  const port = r.port !== undefined && r.port !== null && r.port !== '' ? `:${r.port}` : '';
  return (
    <>
      <span className="rl-host">{r.host || (r.ip ? '' : '—')}</span>
      {r.ip && <span className="rl-addr mono"> [{r.ip}]{port}</span>}
    </>
  );
}

const time = (field: 'timestamp' | 'first_attempt' | 'last_attempt', id: string): ColumnDef => ({
  id,
  width: 168,
  sort: field,
  mono: true,
  render: (e, c) => <span className="nowrap">{formatTime(e[field], c.tz)}</span>,
  exportValue: (e, tz) => wallClockDate(e[field], tz),
});

const text = (id: string, field: TextField, get: (e: Email) => string | null | undefined, width: number, opts: Partial<ColumnDef> = {}): ColumnDef => ({
  id,
  width,
  filter: field,
  render: (e, c) => <V ctx={c} field={field} value={get(e)} />,
  exportValue: (e) => get(e) ?? '',
  ...opts,
});

export const COLUMNS: ColumnDef[] = [
  time('timestamp', 'time'),
  text('host', 'host', (e) => e.host, 84, { sort: 'host', mono: true }),
  text('queue_id', 'queue_id', (e) => e.queue_id ?? e.id, 144, { sort: 'queue_id', mono: true }),
  {
    id: 'from',
    width: 212,
    sort: 'mail_from',
    filter: 'mail_from',
    render: (e, c) =>
      !e.mail_from && e.sasl_username ? (
        // no envelope sender (e.g. a failed SASL login): show who tried to log in
        <span className="cell-split muted-2">
          <V ctx={c} field="sasl_username" value={e.sasl_username} />
          <span className="tag-srs" title={c.t('table.saslNoSender')}>
            SASL
          </span>
        </span>
      ) : (
      <span className="cell-split">
        <V ctx={c} field="mail_from" value={e.mail_from} />
        {e.srs_from && (
          <span className="tag-srs" title={c.t('table.srsFrom', { value: e.srs_from })}>
            SRS
          </span>
        )}
      </span>
      ),
    exportValue: (e) => e.mail_from ?? '',
  },
  {
    id: 'to',
    width: 204,
    sort: 'mail_to',
    filter: 'mail_to',
    render: (e, c) => {
      const { list: rs, mixed } = withStatuses(recipientsOf(e));
      if (!rs.length) return null;
      if (rs.length > 1) {
        const title = mixed ? rs.map((r) => `${r.to} - ${c.t(`status.${statusKey(r.status?.code)}`)}`).join('\n') : rs.map((r) => r.to).join('\n');
        return (
          <Multi
            ctx={c}
            items={rs}
            render={(r) => (
              <>
                {mixed && <RcptStatus r={r} ctx={c} />}
                <V ctx={c} field="mail_to" value={r.to} />
              </>
            )}
            title={title}
          />
        );
      }
      return (
        <span className="cell-split">
          <V ctx={c} field="mail_to" value={rs[0].to} />
          {isMultiple(e) ? (
            <span className="more" title={c.t('table.multipleRecipients')}>
              +
            </span>
          ) : null}
        </span>
      );
    },
    exportValue: (e) => recipientsOf(e).map((r) => r.to).join(', '),
  },
  {
    id: 'subject',
    width: 220,
    sort: 'subject',
    filter: 'subject',
    render: (e, c) =>
      e.subject ? (
        <V ctx={c} field="subject" value={e.subject} />
      ) : statusKey(e.status?.code) === 'reject' && e.status?.message ? (
        // rejected before any header was seen (NOQUEUE reject, failed SASL login): show why instead
        <span className="muted-3" title={e.status.message}>
          {e.status.message}
        </span>
      ) : null,
    exportValue: (e) => e.subject ?? '',
  },
  {
    id: 'status',
    width: 108,
    filter: 'status.message',
    render: (e, c) => (
      <span
        className="cv cv-badge"
        title={`${c.t(`status.${statusKey(e.status?.code)}`)}${e.status?.message ? `\n${e.status.message}` : ''}`}
        onClick={(ev) => {
          ev.stopPropagation();
          c.addFilter('status.code', statusKey(e.status?.code), 'eq');
        }}
      >
        <StatusBadge code={e.status?.code} compact title="" />
      </span>
    ),
    exportValue: (e) => e.status?.code ?? '',
  },
  {
    id: 'status_message',
    width: 280,
    filter: 'status.message',
    render: (e) => <span className="muted-2">{e.status?.message ?? ''}</span>,
    exportValue: (e) => e.status?.message ?? '',
  },
  {
    id: 'relay',
    width: 250,
    filter: 'relay',
    render: (e, c) => {
      const rs = relaysOf(e, c.expand);
      return (
        <Multi
          ctx={c}
          items={rs}
          render={(r) => (
            <V ctx={c} field="relay" value={relayKey(r)}>
              <RelayText r={r} />
            </V>
          )}
          title={rs.map(formatRelay).join('\n')}
        />
      );
    },
    exportValue: (e) => relaysOf(e).map(formatRelay).join(', '),
  },
  {
    id: 'client',
    width: 196,
    filter: 'client',
    render: (e, c) =>
      e.client?.name ? (
        // name looked up by the importer (reverse DNS) for a client Postfix logged as "unknown"
        <span className="cell-split">
          <V ctx={c} field="client" value={e.client.name}>
            <RelayText r={{ host: e.client.name, ip: e.client.ip }} />
          </V>
          <span className="tag-srs" title={c.t('table.clientDns', { host: e.client.host || 'unknown' })}>
            DNS
          </span>
        </span>
      ) : e.client && (e.client.host || e.client.ip) ? (
        <V ctx={c} field="client" value={clientKey(e.client)}>
          <RelayText r={e.client} />
        </V>
      ) : null,
    exportValue: (e) =>
      e.client
        ? `${e.client.host ?? ''}${e.client.ip ? ` [${e.client.ip}]` : ''}${e.client.name ? ` (DNS: ${e.client.name})` : ''}`
        : '',
  },
  text('sasl', 'sasl_username', (e) => e.sasl_username, 180),
  {
    id: 'size',
    width: 76,
    sort: 'size',
    filter: 'size',
    align: 'right',
    render: (e) => formatSize(e.size),
    exportValue: (e) => (e.size === null || e.size === undefined || e.size === '' ? null : Number(e.size)),
  },
  text('dsn', 'dsn', (e) => e.dsn, 70, { mono: true }),
  {
    id: 'delay',
    width: 76,
    align: 'right',
    render: (e) => <span title={e.delay !== null && e.delay !== undefined ? `${e.delay} s` : undefined}>{formatDelay(e.delay)}</span>,
    exportValue: (e) => e.delay ?? null,
  },
  text('message_id', 'message_id', (e) => e.message_id, 260, { mono: true }),
  text('service', 'service', (e) => e.service, 100, { sort: 'service', mono: true }),
  {
    id: 'nrcpt',
    width: 64,
    align: 'right',
    render: (e) => e.nrcpt ?? '',
    exportValue: (e) => e.nrcpt ?? null,
  },
  {
    id: 'dkim',
    width: 150,
    filter: 'dkim.domain',
    render: (e, c) =>
      e.dkim?.domain ? (
        <>
          <V ctx={c} field="dkim.domain" value={e.dkim.domain} />
          {e.dkim.selector && <span className="muted-3 mono"> s={e.dkim.selector}</span>}
        </>
      ) : null,
    exportValue: (e) => (e.dkim?.domain ? `${e.dkim.domain}${e.dkim.selector ? ` (s=${e.dkim.selector})` : ''}` : ''),
  },
  {
    id: 'tls',
    width: 60,
    render: (e, c) =>
      e.tls === true ? (
        <span className="tls tls-on" title={c.t('detail.tlsYes')}>
          <Lock size={13} aria-hidden="true" /> TLS
        </span>
      ) : e.tls === false ? (
        <span className="tls tls-off" title={c.t('detail.tlsNo')}>
          <LockOpen size={13} aria-hidden="true" /> —
        </span>
      ) : null,
    exportValue: (e) => (e.tls === true ? 'TLS' : e.tls === false ? 'no' : ''),
  },
  {
    // SPF / DKIM / DMARC from the message headers (Exchange Online tenants with headers on)
    id: 'mail_auth',
    width: 168,
    render: (e, c) => <AuthChips auth={e.auth} t={c.t} />,
    exportValue: (e) => authExport(e.auth),
  },
  time('first_attempt', 'first_attempt'),
  time('last_attempt', 'last_attempt'),
];

export const COLUMN_MAP: Record<string, ColumnDef> = Object.fromEntries(COLUMNS.map((c) => [c.id, c]));
export const ALL_COLUMN_IDS = COLUMNS.map((c) => c.id);

/** Visible columns from prefs, dropping unknown ids. */
export function visibleColumns(ids: string[], excluded: readonly string[] = []): ColumnDef[] {
  const out = ids.filter((id) => !excluded.includes(id)).map((id) => COLUMN_MAP[id]).filter(Boolean);
  return out.length ? out : [COLUMN_MAP.time];
}
