import { CircleAlert, CircleCheck, CircleMinus, CircleX, type LucideIcon } from 'lucide-react';
import type { TFunction } from 'i18next';
import type { MailAuth } from '../api/types';
import { cx } from './primitives';
import '../styles/auth.css';

/** How a result reads: each tone has its own glyph (never colour alone) and borrows a status palette. */
export type AuthTone = 'pass' | 'warn' | 'fail' | 'none';

const TONE_OF: Record<string, AuthTone> = {
  pass: 'pass',
  bestguesspass: 'pass',
  fail: 'fail',
  hardfail: 'fail',
  permerror: 'fail',
  softfail: 'warn',
  neutral: 'warn',
  temperror: 'warn',
  policy: 'warn',
};

export const TONE_ICON: Record<AuthTone, LucideIcon> = {
  pass: CircleCheck,
  warn: CircleAlert,
  fail: CircleX,
  none: CircleMinus,
};

export function authTone(result: string | null | undefined): AuthTone {
  return TONE_OF[(result || '').toLowerCase()] ?? 'none';
}

export const AUTH_METHODS = ['spf', 'dkim', 'dmarc', 'compauth'] as const;
export type AuthMethod = (typeof AUTH_METHODS)[number];

/** "pass" / "soft fail" / ... in the UI language; an unknown result as written. */
export function resultLabel(t: TFunction, result: string | null | undefined): string {
  if (!result) return t('mailAuth.notChecked');
  return t(`mailAuth.result.${result.toLowerCase()}`, { defaultValue: result });
}

/** Tooltip of a method's result: what the method checks, then what the result means. */
export function resultHint(t: TFunction, method: AuthMethod, result: string | null | undefined): string {
  const what = t(`mailAuth.methodHint.${method}`);
  if (!result) return `${what}\n${t('mailAuth.notCheckedHint')}`;
  const r = result.toLowerCase();
  return `${what}\n${t(`mailAuth.resultHint.${r}`, { defaultValue: t('mailAuth.resultHint.other', { result }) })}`;
}

/**
 * The SPF, DKIM and DMARC results of a message as three compact chips (list column). Nothing when the message has no
 * authentication results.
 */
export function AuthChips({ auth, t }: { auth: MailAuth | null | undefined; t: TFunction }) {
  if (!auth || !(auth.spf || auth.dkim || auth.dmarc)) return null;
  const methods: AuthMethod[] = ['spf', 'dkim', 'dmarc'];
  return (
    <span className="auth-chips">
      {methods.map((m) => {
        const result = auth[m];
        const tone = authTone(result);
        const Icon = TONE_ICON[tone];
        return (
          <span key={m} className={cx('auth-chip', `auth-${tone}`)} title={resultHint(t, m, result)}>
            <Icon size={12} strokeWidth={2.4} aria-hidden="true" />
            <span>{t(`mailAuth.method.${m}`)}</span>
            <span className="sr-only">{resultLabel(t, result)}</span>
          </span>
        );
      })}
    </span>
  );
}

/** Export text of the list column: `spf=pass dkim=pass dmarc=fail`. */
export function authExport(auth: MailAuth | null | undefined): string {
  if (!auth) return '';
  return (['spf', 'dkim', 'dmarc'] as const)
    .filter((m) => auth[m])
    .map((m) => `${m}=${auth[m]}`)
    .join(' ');
}
