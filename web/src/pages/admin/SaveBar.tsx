import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ApiError } from '../../api/client';
import { useSaveSettings, type SettingItem, type SettingValue } from '../../api/admin';
import { errorText } from '../../lib/errors';
import { Button } from '../../ui/primitives';
import { Dialog } from '../../ui/overlays';
import { toast } from '../../ui/toast';
import { draftCount, draftStore, fromInput, useDraft, type Draft } from './draft';

/** Values to send: only the keys the admin touched, so nothing else turns into a panel value. */
function payload(draft: Draft, byKey: Map<string, SettingItem>) {
  const values: Record<string, SettingValue> = {};
  for (const [key, input] of Object.entries(draft.values)) {
    const item = byKey.get(key);
    if (item) values[key] = fromInput(item, input);
  }
  return { values, reset: [...draft.reset] };
}

type LoginMode = 'local' | 'ldap' | 'entra';

/** Value of a setting now (`after` false) or after the save. */
function valueOf(key: string, body: ReturnType<typeof payload>, byKey: Map<string, SettingItem>, after: boolean): SettingValue | undefined {
  const item = byKey.get(key);
  if (!item) return undefined;
  if (after && key in body.values) return body.values[key];
  if (after && body.reset.includes(key)) return item.env_set ? item.env : item.default;
  return item.value;
}

/** The login method of AUTH_MODE (2.11); `auto` = LDAP when LDAP_CONNECT is set, else local accounts. */
function loginMode(authMode: SettingValue | undefined, ldapConnect: SettingValue | undefined): LoginMode {
  const m = String(authMode ?? 'auto').toLowerCase();
  if (m === 'local' || m === 'ldap' || m === 'entra') return m;
  return String(ldapConnect ?? '').trim() ? 'ldap' : 'local';
}

/** Does the save switch the login method (AUTH_MODE, or LDAP_CONNECT empty <-> set with AUTH_MODE=auto)? */
function switchesLogin(body: ReturnType<typeof payload>, byKey: Map<string, SettingItem>): LoginMode | null {
  if (!byKey.has('LDAP_CONNECT') && !byKey.has('AUTH_MODE')) return null;
  const mode = (after: boolean) => loginMode(valueOf('AUTH_MODE', body, byKey, after), valueOf('LDAP_CONNECT', body, byKey, after));
  const before = mode(false);
  const after = mode(true);
  return before === after ? null : after;
}

const SWITCH_TEXT: Record<LoginMode, string> = {
  ldap: 'admin.settings.switchToLdap',
  local: 'admin.settings.switchToLocal',
  entra: 'admin.settings.switchToEntra',
};

export function SaveBar({ settings }: { settings: SettingItem[] }) {
  const { t } = useTranslation();
  const draft = useDraft();
  const save = useSaveSettings();
  const [confirm, setConfirm] = useState<LoginMode | null>(null);
  const count = draftCount(draft);
  const errorCount = Object.keys(draft.errors).length;
  if (count === 0 && errorCount === 0) return null;

  const byKey = new Map(settings.map((s) => [s.key, s]));
  const run = () => {
    setConfirm(null);
    save.mutate(payload(draft, byKey), {
      onSuccess: () => {
        draftStore.clear();
        toast('success', t('admin.settings.saved', { count }));
      },
      onError: (err) => {
        const errors = err instanceof ApiError ? (err.details?.errors as Record<string, string> | undefined) : undefined;
        if (errors) {
          draftStore.setErrors(errors);
          const first = settings.find((s) => s.key in errors);
          if (first) document.getElementById(`setting-${first.key}`)?.focus();
        }
      },
    });
  };
  const submit = () => {
    const sw = switchesLogin(payload(draft, byKey), byKey);
    if (sw) setConfirm(sw);
    else run();
  };

  return (
    <div className="savebar" role="region" aria-label={t('admin.settings.unsavedRegion')}>
      <p className="savebar-text" aria-live="polite">
        {count > 0 && t('admin.settings.pending', { count })}
        {errorCount > 0 && <span className="savebar-errors">{t('admin.settings.invalid', { count: errorCount })}</span>}
        {save.isError && !(save.error instanceof ApiError && save.error.code === 'INVALID_SETTINGS') && (
          <span className="savebar-errors">{errorText(save.error, t)}</span>
        )}
      </p>
      <Button variant="ghost" onClick={() => draftStore.clear()} disabled={save.isPending}>
        {t('admin.settings.discard')}
      </Button>
      <Button variant="primary" onClick={submit} disabled={save.isPending || count === 0}>
        {t('admin.settings.save')}
      </Button>
      {confirm && (
        <Dialog
          open
          onClose={() => setConfirm(null)}
          title={t('admin.settings.switchTitle')}
          footer={
            <>
              <Button onClick={() => setConfirm(null)} data-autofocus>
                {t('common.cancel')}
              </Button>
              <Button variant="primary" onClick={run}>
                {t('admin.settings.switchConfirm')}
              </Button>
            </>
          }
        >
          <p>{t(SWITCH_TEXT[confirm])}</p>
        </Dialog>
      )}
    </div>
  );
}
