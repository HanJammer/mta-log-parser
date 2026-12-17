import { Fragment } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { Hourglass, Lock } from 'lucide-react';
import type { Hop, MailAuth } from '../../api/types';
import { formatDelay, formatTime } from '../../lib/format';
import { usePrefs } from '../../lib/prefs';
import { cx } from '../../ui/primitives';
import { AUTH_METHODS, authTone, resultHint, resultLabel, TONE_ICON, type AuthMethod, type AuthTone } from '../../ui/AuthChip';

/** The time of day of a formatted date and time (the date is in the tooltip: hops rarely cross midnight). */
const clock = (text: string) => text.split(' ')[1] ?? text;

/** A hop this slow (seconds) is marked; ten times as slow, marked as a problem. */
const SLOW_HOP = 60;
const VERY_SLOW_HOP = 600;

function detailOf(auth: MailAuth, m: AuthMethod, t: TFunction): string {
  switch (m) {
    case 'spf':
      return auth.spf_domain ?? '';
    case 'dkim':
      return (auth.dkim_domains ?? []).join(', ');
    case 'dmarc':
      return [auth.dmarc_from, auth.dmarc_action ? t('mailAuth.action', { action: auth.dmarc_action }) : '']
        .filter(Boolean)
        .join(', ');
    case 'compauth':
      return auth.compauth_reason ? t('mailAuth.reason', { reason: auth.compauth_reason }) : '';
  }
}

/** A host name that may break after its dots only (never inside a label). */
function HostName({ name }: { name: string }) {
  const parts = name.split('.');
  return (
    <>
      {parts.map((p, i) => (
        <Fragment key={i}>
          {p}
          {i < parts.length - 1 && (
            <>
              .<wbr />
            </>
          )}
        </Fragment>
      ))}
    </>
  );
}

function sclTone(scl: number): { tone: AuthTone | 'bypass'; level: string } {
  if (scl < 0) return { tone: 'bypass', level: 'bypass' };
  if (scl <= 4) return { tone: 'pass', level: 'clean' };
  if (scl <= 6) return { tone: 'warn', level: 'spam' };
  return { tone: 'fail', level: 'high' };
}

function bclTone(bcl: number): { tone: AuthTone; level: string } {
  if (bcl === 0) return { tone: 'pass', level: 'none' };
  if (bcl <= 3) return { tone: 'pass', level: 'low' };
  if (bcl <= 7) return { tone: 'warn', level: 'mixed' };
  return { tone: 'fail', level: 'high' };
}

function Level({ name, value, tone, level, hint }: { name: string; value: number; tone: string; level: string; hint: string }) {
  return (
    <div className={cx('auth-level', `auth-${tone}`)} title={hint}>
      <span className="auth-level-name">{name}</span>
      <span className="auth-level-value mono">{value}</span>
      <span className="auth-level-text">{level}</span>
    </div>
  );
}

/** SPF / DKIM / DMARC / compauth verdicts, SCL and BCL, and the other values of the anti-spam headers. */
export function AuthSection({ auth }: { auth: MailAuth | null | undefined }) {
  const { t } = useTranslation();
  if (!auth || !Object.keys(auth).length) return null;
  const methods = AUTH_METHODS.filter((m) => m !== 'compauth' || auth.compauth);
  const sigs = auth.dkim_signatures ?? [];
  const extra: Array<[string, string | null | undefined]> = [
    [t('mailAuth.receivedSpf'), auth.received_spf],
    [t('mailAuth.sfv'), auth.sfv],
    [t('mailAuth.cip'), auth.cip],
    [t('mailAuth.ptr'), auth.ptr],
    [t('mailAuth.helo'), auth.helo],
    [t('mailAuth.country'), auth.country],
    [t('mailAuth.direction'), auth.direction],
    [t('mailAuth.authAs'), auth.auth_as],
  ];
  const scl = typeof auth.scl === 'number' ? sclTone(auth.scl) : null;
  const bcl = typeof auth.bcl === 'number' ? bclTone(auth.bcl) : null;
  return (
    <section className="dsection" aria-labelledby="auth-title">
      <h3 id="auth-title" title={auth.source ? t(`mailAuth.source.${auth.source}`, { defaultValue: auth.source }) : undefined}>
        {t('mailAuth.title')}
      </h3>
      <ul className="auth-verdicts">
        {methods.map((m) => {
          const result = auth[m];
          const tone = authTone(result);
          const Icon = TONE_ICON[tone];
          const detail = detailOf(auth, m, t);
          return (
            <li key={m} className={cx('auth-verdict', `auth-${tone}`)} title={resultHint(t, m, result)}>
              <span className="auth-verdict-method">{t(`mailAuth.method.${m}`)}</span>
              <span className="auth-verdict-result">
                <Icon size={15} strokeWidth={2.3} aria-hidden="true" />
                {resultLabel(t, result)}
              </span>
              {detail && <span className="auth-verdict-detail mono">{detail}</span>}
            </li>
          );
        })}
      </ul>
      {(scl || bcl) && (
        <div className="auth-levels">
          {scl && auth.scl !== null && auth.scl !== undefined && (
            <Level name={t('mailAuth.scl')} value={auth.scl} tone={scl.tone} level={t(`mailAuth.sclLevel.${scl.level}`)} hint={t('mailAuth.sclHint')} />
          )}
          {bcl && auth.bcl !== null && auth.bcl !== undefined && (
            <Level name={t('mailAuth.bcl')} value={auth.bcl} tone={bcl.tone} level={t(`mailAuth.bclLevel.${bcl.level}`)} hint={t('mailAuth.bclHint')} />
          )}
        </div>
      )}
      {(sigs.length > 1 || extra.some(([, v]) => v)) && (
        <dl className="kv auth-kv">
          {sigs.length > 1 && (
            <div className="kv-row">
              <dt>{t('mailAuth.signatures')}</dt>
              <dd className="mono">
                {sigs.map((s, i) => (
                  <div key={i}>
                    {s.domain ?? '?'}
                    {s.selector ? ` s=${s.selector}` : ''}: {resultLabel(t, s.result)}
                  </div>
                ))}
              </dd>
            </div>
          )}
          {extra.map(([label, value]) =>
            value ? (
              <div className="kv-row" key={label}>
                <dt>{label}</dt>
                <dd className="mono">{value}</dd>
              </div>
            ) : null,
          )}
        </dl>
      )}
    </section>
  );
}

/** The delivery path from the Received headers, with each hop's delay drawn to scale so a slow hop stands out. */
export function HopsSection({ hops }: { hops: Hop[] | null | undefined }) {
  const { t } = useTranslation();
  const { timeZone } = usePrefs();
  if (!hops?.length) return null;
  const longest = Math.max(1, ...hops.map((h) => h.delay ?? 0));
  const times = hops.map((h) => (h.time ? Date.parse(h.time) : NaN)).filter((x) => !Number.isNaN(x));
  const total = times.length > 1 ? Math.max(0, Math.round((Math.max(...times) - Math.min(...times)) / 1000)) : null;
  return (
    <section className="dsection" aria-labelledby="hops-title">
      <h3 id="hops-title" title={t('mailAuth.hopsHint')}>
        {t('mailAuth.hops')} <span className="count">{hops.length}</span>
        {total !== null && <span className="hops-total">{t('mailAuth.total', { delay: formatDelay(total) || '0s' })}</span>}
      </h3>
      <div className="rtable-wrap">
        <table className="rtable hops">
          <thead>
            <tr>
              <th className="is-right">{t('mailAuth.hop')}</th>
              <th>{t('mailAuth.from')}</th>
              <th>{t('mailAuth.by')}</th>
              <th>{t('mailAuth.type')}</th>
              <th>{t('mailAuth.time')}</th>
              <th title={t('mailAuth.delayHint')}>{t('mailAuth.delay')}</th>
            </tr>
          </thead>
          <tbody>
            {hops.map((h) => {
              const d = h.delay ?? null;
              const slow = d !== null && d >= VERY_SLOW_HOP ? 'fail' : d !== null && d >= SLOW_HOP ? 'warn' : '';
              return (
                <tr key={h.hop} className={slow ? `is-slow auth-${slow}` : undefined}>
                  <td className="is-right mono small">{h.hop}</td>
                  <td className="mono small hops-host">
                    {h.from ? <HostName name={h.from} /> : <span className="muted-3">-</span>}
                    {h.from_ip && h.from_ip !== h.from && <div className="muted-3">{h.from_ip}</div>}
                  </td>
                  <td className="mono small hops-host">{h.by ? <HostName name={h.by} /> : <span className="muted-3">-</span>}</td>
                  <td className="small">
                    {h.with}
                    {h.tls && (
                      <span className="hops-tls" title={h.tls}>
                        <Lock size={11} aria-hidden="true" /> {h.tls.replace('_', '.')}
                      </span>
                    )}
                  </td>
                  <td className="mono small nowrap" title={h.time ? formatTime(h.time, timeZone) : undefined}>
                    {h.time ? clock(formatTime(h.time, timeZone)) : <span className="muted-3">{t('mailAuth.noTime')}</span>}
                  </td>
                  <td className="hops-delay" title={d !== null ? `${d} s` : undefined}>
                    <span className="hops-delay-text small">
                      {slow && <Hourglass size={12} aria-hidden="true" />}
                      {d !== null ? formatDelay(d) : ''}
                      {slow && <span className="sr-only">{t('mailAuth.slow')}</span>}
                    </span>
                    {d !== null && (
                      <span className="hops-bar" aria-hidden="true">
                        <span style={{ width: `${Math.max(d > 0 ? 4 : 0, (d / longest) * 100)}%` }} />
                      </span>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </section>
  );
}
