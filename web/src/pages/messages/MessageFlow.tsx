/**
 * "Message flow" of the drawer: every entry of the mail (same Message-ID) in all log sources - the open one plus
 * GET /api/related - as a route (client -> each source -> recipients) and a compact table of the same steps.
 * Hovering a step highlights it in both and in the message list behind the drawer; clicking opens it.
 */
import { useEffect, useMemo, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Inbox, Laptop } from 'lucide-react';
import { useRelated } from '../../api/hooks';
import type { Email } from '../../api/types';
import { formatClient, formatDelay, formatRelay, formatTime, recipientsOf } from '../../lib/format';
import { usePrefs } from '../../lib/prefs';
import { cx, Spinner } from '../../ui/primitives';
import { StatusBadge, StatusIcon, statusKey } from '../../ui/StatusBadge';

const RCPT_SHOWN = 3;

interface Step {
  e: Email;
  /** seconds since the previous step (null for the first) */
  gap: number | null;
  current: boolean;
}

const ms = (iso?: string | null) => (iso ? Date.parse(iso) : NaN);

/** Oldest first, ties by id: the order of the thread on the server. */
function byTime(a: Email, b: Email): number {
  const d = (ms(a.timestamp) || 0) - (ms(b.timestamp) || 0);
  return d || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0);
}

/** Seconds with one decimal under a minute (hops are often sub-second), then formatDelay's units. */
function gapText(sec: number): string {
  if (sec < 60) return `${Math.round(sec * 10) / 10}s`;
  return formatDelay(Math.round(sec));
}

function source(e: Email): string {
  return [e.host, e.service].filter(Boolean).join(' ') || e.id;
}

/** Delivery time of an entry: the last recipient attempt (or last_attempt) after its reception. */
function deliverySeconds(e: Email): number | null {
  const times = (e.recipients ?? []).map((r) => ms(r.timestamp)).filter((x) => !Number.isNaN(x));
  const end = times.length ? Math.max(...times) : ms(e.last_attempt);
  const start = ms(e.timestamp);
  if (Number.isNaN(end) || Number.isNaN(start) || end <= start) return null;
  return (end - start) / 1000;
}

export function MessageFlow({ e, onOpen }: { e: Email; onOpen?: (id: string) => void }) {
  const { t } = useTranslation();
  const { timeZone } = usePrefs();
  const q = useRelated(e.id, !!e.message_id);
  const [hot, setHot] = useState<string | null>(null);

  const steps: Step[] = useMemo(() => {
    const { lines: _lines, ...self } = e;
    void _lines;
    const all = [self as Email, ...(q.data?.rows ?? [])].sort(byTime);
    return all.map((x, i) => {
      const prev = i > 0 ? ms(all[i - 1].timestamp) : NaN;
      const now = ms(x.timestamp);
      const gap = Number.isNaN(prev) || Number.isNaN(now) ? null : Math.max(0, (now - prev) / 1000);
      return { e: x, gap: i > 0 ? gap : null, current: x.id === e.id };
    });
  }, [e, q.data]);

  // the hovered step is also marked in the message list behind the drawer, if it is on the current page
  useEffect(() => {
    if (!hot) return;
    const rows = document.querySelectorAll<HTMLElement>(`tr.grid-row[data-id="${CSS.escape(hot)}"]`);
    rows.forEach((r) => r.classList.add('is-flow-hot'));
    return () => rows.forEach((r) => r.classList.remove('is-flow-hot'));
  }, [hot]);
  useEffect(() => setHot(null), [e.id]);

  const first = steps[0].e;
  const last = steps[steps.length - 1].e;
  const rcpts = recipientsOf(last);
  const relay = formatRelay(last.relay);
  const delivered = deliverySeconds(last);
  const total = (q.data?.total ?? 0) + 1;
  const loading = !!e.message_id && q.isPending;

  const open = (id: string) => {
    if (id !== e.id) onOpen?.(id);
  };
  const hover = (id: string | null) => () => setHot(id);
  const time = (iso?: string | null) => (iso ? formatTime(iso, timeZone) : '');

  return (
    <section className="dsection flow" aria-labelledby="flow-title">
      <h3 id="flow-title" title={t('flow.hint')}>
        {t('flow.title')} <span className="count">{steps.length}</span>
        {loading && (
          <span className="flow-wait">
            <Spinner size={12} />
            <span className="sr-only">{t('flow.loading')}</span>
          </span>
        )}
      </h3>

      <div className="flow-wrap">
        <ol className="flow-route" aria-label={t('flow.route')}>
          <li className="flow-end">
            <span className="flow-end-icon" aria-hidden="true">
              <Laptop size={15} />
            </span>
            <span className="flow-end-body">
              <span className="flow-label">{t('flow.client')}</span>
              <span className="flow-main mono">{first.client?.name || formatClient(first.client) || t('flow.noClient')}</span>
              {first.sasl_username && <span className="flow-sub">{t('flow.login', { user: first.sasl_username })}</span>}
            </span>
          </li>
          {steps.map((s, i) => {
            const k = statusKey(s.e.status?.code);
            const label = t('flow.stepLabel', { n: i + 1, source: source(s.e), time: time(s.e.timestamp), status: t(`status.${k}`) });
            return (
              <li key={s.e.id} className="flow-hop">
                <Link text={s.gap !== null ? t('flow.gap', { delay: gapText(s.gap) }) : undefined} />
                <button
                  type="button"
                  className={cx('flow-stop', `st-${k}`, s.current && 'is-current', hot === s.e.id && 'is-hot')}
                  aria-label={s.current ? `${label} (${t('flow.here')})` : label}
                  aria-current={s.current ? 'step' : undefined}
                  title={s.current ? t('flow.here') : t('flow.open')}
                  onClick={() => open(s.e.id)}
                  onMouseEnter={hover(s.e.id)}
                  onMouseLeave={hover(null)}
                  onFocus={hover(s.e.id)}
                  onBlur={hover(null)}
                >
                  <span className="flow-stop-mark" aria-hidden="true">
                    <StatusIcon code={k} size={15} />
                  </span>
                  <span className="flow-stop-body">
                    <span className="flow-main mono">{s.e.host || '—'}</span>
                    <span className="flow-sub mono">{s.e.service}</span>
                    <span className="flow-time mono">{time(s.e.timestamp)}</span>
                  </span>
                  {s.current && <span className="flow-here">{t('flow.here')}</span>}
                </button>
              </li>
            );
          })}
          <li className="flow-hop">
            <Link text={delivered !== null ? t(last.status?.code === 'sent' ? 'flow.delivered' : 'flow.lastAttempt', { delay: gapText(delivered) }) : undefined} final />
            <span className="flow-end">
              <span className="flow-end-icon" aria-hidden="true">
                <Inbox size={15} />
              </span>
              <span className="flow-end-body">
                <span className="flow-label">{t('flow.recipients')}</span>
                {rcpts.length === 0 && <span className="flow-sub">{t('flow.noRecipients')}</span>}
                {rcpts.slice(0, RCPT_SHOWN).map((r, i) => (
                  <span key={`${r.to}-${i}`} className="flow-rcpt" title={r.status?.message ?? undefined}>
                    <StatusIcon code={r.status?.code ?? last.status?.code ?? 'unknown'} size={13} />
                    <span className="flow-rcpt-to">{r.to}</span>
                  </span>
                ))}
                {rcpts.length > RCPT_SHOWN && <span className="flow-sub">+{rcpts.length - RCPT_SHOWN}</span>}
                {relay && <span className="flow-sub mono">{t('flow.relay', { relay })}</span>}
              </span>
            </span>
          </li>
        </ol>
      </div>

      {steps.length > 1 && (
        <div className="rtable-wrap">
          <table className="rtable flow-table">
            <thead>
              <tr>
                <th className="is-right">{t('flow.step')}</th>
                <th>{t('col.time')}</th>
                <th className="is-right">{t('flow.since')}</th>
                <th>{t('flow.source')}</th>
                <th>{t('col.queue_id')}</th>
                <th>{t('col.status')}</th>
                <th>{t('col.relay')}</th>
              </tr>
            </thead>
            <tbody>
              {steps.map((s, i) => (
                <tr
                  key={s.e.id}
                  className={cx(!s.current && onOpen && 'is-link', s.current && 'is-current', hot === s.e.id && 'is-hot')}
                  tabIndex={!s.current && onOpen ? 0 : undefined}
                  aria-current={s.current ? 'step' : undefined}
                  title={s.current ? t('flow.here') : t('flow.open')}
                  onClick={() => open(s.e.id)}
                  onKeyDown={(ev) => {
                    if (ev.key === 'Enter' || ev.key === ' ') {
                      ev.preventDefault();
                      open(s.e.id);
                    }
                  }}
                  onMouseEnter={hover(s.e.id)}
                  onMouseLeave={hover(null)}
                  onFocus={hover(s.e.id)}
                  onBlur={hover(null)}
                >
                  <td className="is-right small">{i + 1}</td>
                  <td className="mono small">{time(s.e.timestamp)}</td>
                  <td className="is-right mono small">{s.gap !== null ? `+${gapText(s.gap)}` : ''}</td>
                  <td className="mono small">
                    {source(s.e)}
                    {s.current && <span className="flow-tag">{t('flow.here')}</span>}
                  </td>
                  <td className="mono small">{s.e.queue_id}</td>
                  <td title={s.e.status?.message ?? undefined}>
                    <StatusBadge code={s.e.status?.code} compact title={s.e.status?.message ?? undefined} />
                  </td>
                  <td className="mono small">{formatRelay(s.e.relay)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {total > steps.length && <p className="muted-3 small">{t('flow.truncated', { shown: steps.length, total })}</p>}
    </section>
  );
}

/** The leg between two stops: the air-mail stripe, with the time it took above it. */
function Link({ text, final }: { text?: ReactNode; final?: boolean }) {
  return (
    <span className={cx('flow-link', final && 'is-final')} aria-hidden={text ? undefined : true}>
      {text && <span className="flow-link-text">{text}</span>}
      <span className="flow-link-line" aria-hidden="true" />
    </span>
  );
}
