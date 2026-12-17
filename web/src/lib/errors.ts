import type { TFunction } from 'i18next';
import { ApiError } from '../api/client';

/** Error codes of the backend that have their own localized text (`errors.code.<CODE>`). */
const KNOWN = new Set([
  'NETWORK',
  'UNAUTHORIZED',
  'INVALID_CREDENTIALS',
  'TOO_MANY_ATTEMPTS',
  'CSRF_FAILED',
  'INVALID_FILTER',
  'INVALID_DATE',
  'INVALID_ORDER',
  'INVALID_PARAMETER',
  'INVALID_ACCOUNT',
  'LOCAL_AUTH_ONLY',
  'RESULT_TOO_LARGE',
  'TIME_WINDOW_REQUIRED',
  'NOT_FOUND',
  'USER_EXISTS',
  'ALREADY_SET_UP',
  'LAST_ACCOUNT',
  'QUERY_TIMEOUT',
  'DB_UNAVAILABLE',
  'LDAP_ERROR',
  'LDAP_UNREACHABLE',
  'LDAP_BIND_ERROR',
  'LDAP_UNAVAILABLE',
  'LDAP_CONFIG_ERROR',
  'PASSWORD_LOGIN_DISABLED',
  'ENTRA_UNREACHABLE',
]);

/**
 * 2.11 codes the Microsoft Entra ID sign-in puts into `/login?error=` (never free text: the page shows only these),
 * localized under `errors.code.<CODE>` (`NO_ROLE` under `admin.errorCode`).
 */
const SIGN_IN_CODES = new Set([
  'ENTRA_DENIED',
  'ENTRA_ERROR',
  'ENTRA_STATE_INVALID',
  'ENTRA_STATE_EXPIRED',
  'ENTRA_TOKEN_INVALID',
  'ENTRA_WRONG_TENANT',
  'ENTRA_UNREACHABLE',
  'ENTRA_CONFIG_ERROR',
  'ENTRA_BUSY',
  'NO_ROLE',
]);

/** Text for the `error` parameter of the login page; an unknown value gets the generic sign-in error. */
export function signInErrorText(code: string, t: TFunction): string {
  if (code === 'NO_ROLE') return t('errors.code.ENTRA_NO_ROLE');
  return t(`errors.code.${SIGN_IN_CODES.has(code) ? code : 'ENTRA_ERROR'}`);
}

/** 2.8 codes, localized under `admin.errorCode.<CODE>` */
const ADMIN_CODES = new Set(['FORBIDDEN', 'NO_ROLE', 'LAST_ADMIN', 'INVALID_SETTINGS', 'INVALID_BODY']);

/** 2.9 Exchange Online tenants (and the request size limit), localized under `tenants.errorCode.<CODE>` */
const TENANT_CODES = new Set(['INVALID_TENANT', 'TENANT_EXISTS', 'TENANT_HAS_DOCUMENTS', 'TOO_LARGE']);

/** 2.10 API tokens, localized under `api.errorCode.<CODE>` */
const API_CODES = new Set(['INVALID_TOKEN', 'TOKENS_NOT_ALLOWED', 'TOO_MANY_TOKENS']);

/** Codes whose server message names the offending field or rule, so it is worth showing. */
const WITH_DETAIL = new Set(['INVALID_FILTER', 'INVALID_DATE', 'INVALID_PARAMETER', 'INVALID_ACCOUNT', 'INVALID_ORDER']);

/**
 * Human-readable text for an API error in the current language. Validation errors
 * (`INVALID_FILTER`, `INVALID_ACCOUNT`, …) append the server's message because it names the
 * offending field or rule.
 */
export function errorText(err: unknown, t: TFunction): string {
  if (err instanceof ApiError) {
    if (err.code === 'TOO_MANY_ATTEMPTS') {
      return err.retryAfter ? t('errors.code.TOO_MANY_ATTEMPTS_WAIT', { n: Math.ceil(err.retryAfter / 60) }) : t('errors.code.TOO_MANY_ATTEMPTS');
    }
    if (API_CODES.has(err.code)) return t(`api.errorCode.${err.code}`);
    if (TENANT_CODES.has(err.code)) return t(`tenants.errorCode.${err.code}`);
    if (ADMIN_CODES.has(err.code)) return t(`admin.errorCode.${err.code}`) + (err.code === 'INVALID_BODY' && err.message ? ` ${err.message}` : '');
    if (KNOWN.has(err.code)) {
      const base = t(`errors.code.${err.code}`);
      const detail = WITH_DETAIL.has(err.code) && err.message ? ` ${err.message}` : '';
      return base + detail;
    }
    return err.message || err.code;
  }
  return err instanceof Error ? err.message : String(err);
}
