import { useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { useAccessMutations, type AccessData, type AccessUser } from '../../api/admin';
import { errorText } from '../../lib/errors';
import { Button, Field, Input } from '../../ui/primitives';
import { Dialog } from '../../ui/overlays';
import { toast } from '../../ui/toast';
import { validateLogin } from '../auth/validation';

type Mode = 'default' | 'all' | 'list';

const HOST_RE = /^[A-Za-z0-9][A-Za-z0-9._-]*$/;

/** UPN characters Microsoft Entra ID allows (or an object ID) */
const UPN_RE = /^[A-Za-z0-9'._!#^~@-]{1,256}$/;

/** Server access of one user; `user: null` adds an LDAP login or (2.11) an Entra ID user before the first login. */
export function UserAccessDialog({ user, data, onClose }: { user: AccessUser | null; data: AccessData; onClose: () => void }) {
  const { t } = useTranslation();
  const { setServers, clearServers } = useAccessMutations();
  const [login, setLogin] = useState(user?.login ?? '');
  const [mode, setMode] = useState<Mode>(!user || user.default ? (user ? 'default' : 'list') : user.servers === null ? 'all' : 'list');
  const [chosen, setChosen] = useState<string[]>(user?.servers ?? []);
  const [extra, setExtra] = useState('');
  const [touched, setTouched] = useState(false);
  const known = data.servers.map((s) => s.host);
  const hosts = [...known, ...chosen.filter((h) => !known.includes(h))];
  const entra = data.auth_mode === 'entra';
  const loginErr = user ? null : entra ? (UPN_RE.test(login.trim()) ? null : t('admin.access.entraBadUpn')) : validateLogin(login, t);
  const extraErr = extra.trim() && !HOST_RE.test(extra.trim()) ? t('admin.access.badServer') : null;
  const pending = setServers.isPending || clearServers.isPending;
  const error = setServers.error ?? clearServers.error;

  const addExtra = () => {
    const h = extra.trim();
    if (!h || extraErr) return;
    if (!chosen.includes(h)) setChosen([...chosen, h]);
    setExtra('');
  };
  const submit = (e: FormEvent) => {
    e.preventDefault();
    setTouched(true);
    if (loginErr) return;
    // the URL takes the key (the object ID of an Entra ID user); the toast shows the login
    const key = user ? (user.key ?? user.login) : login.trim();
    const shown = user?.login ?? login.trim();
    const done = () => {
      toast('success', t('admin.access.saved', { login: shown }));
      onClose();
    };
    if (mode === 'default') clearServers.mutate(key, { onSuccess: done });
    else setServers.mutate({ login: key, servers: mode === 'all' ? null : chosen }, { onSuccess: done });
  };
  const admin = user?.role === 'admin';

  return (
    <Dialog
      open
      onClose={onClose}
      title={user ? t('admin.access.dialogTitle', { login: user.login }) : t(entra ? 'admin.access.addEntra' : 'admin.access.addLdap')}
      footer={
        <>
          <Button onClick={onClose}>{t('common.cancel')}</Button>
          <Button variant="primary" type="submit" form="user-access" disabled={pending}>
            {t('admin.access.save')}
          </Button>
        </>
      }
    >
      <form id="user-access" className="form-stack" onSubmit={submit} noValidate>
        {!user && (
          <Field label={t('auth.login')} error={touched ? loginErr : null} hint={t(entra ? 'admin.access.entraLoginHint' : 'admin.access.ldapLoginHint')}>
            <Input value={login} onChange={(e) => setLogin(e.target.value)} autoComplete="off" spellCheck={false} data-autofocus />
          </Field>
        )}
        {admin && <p className="note">{t('admin.access.adminNote')}</p>}
        <fieldset className="choice-group">
          <legend>{t('admin.access.servers')}</legend>
          {user && (
            <Choice name="mode" value="default" current={mode} onChange={setMode} label={t('admin.access.modeDefault')} hint={t(data.default_access === 'all' ? 'admin.access.byDefaultAll' : 'admin.access.byDefaultNone')} />
          )}
          <Choice name="mode" value="all" current={mode} onChange={setMode} label={t('admin.access.modeAll')} hint={t('admin.access.modeAllHint')} />
          <Choice name="mode" value="list" current={mode} onChange={setMode} label={t('admin.access.modeList')} />
          {mode === 'list' && (
            <div className="server-choices">
              {hosts.length === 0 && <p className="muted-3">{t('admin.access.noServers')}</p>}
              {hosts.map((h) => {
                const adminOnly = data.admin_only.includes(h);
                return (
                  <label key={h} className="check-row">
                    <input type="checkbox" checked={chosen.includes(h)} onChange={(e) => setChosen(e.target.checked ? [...chosen, h] : chosen.filter((x) => x !== h))} />
                    <span className="mono">{h}</span>
                    {adminOnly && <span className="tag tag-quiet">{t('admin.access.adminOnly')}</span>}
                  </label>
                );
              })}
              <div className="server-extra">
                <Input
                  value={extra}
                  onChange={(e) => setExtra(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') {
                      e.preventDefault();
                      addExtra();
                    }
                  }}
                  placeholder={t('admin.access.otherServer')}
                  aria-label={t('admin.access.otherServer')}
                  aria-invalid={!!extraErr || undefined}
                  className="mono"
                  spellCheck={false}
                />
                <Button size="sm" onClick={addExtra} disabled={!extra.trim() || !!extraErr}>
                  {t('admin.access.add')}
                </Button>
              </div>
              {extraErr && <span className="field-error">{extraErr}</span>}
              {chosen.length === 0 && <p className="warn-text">{t('admin.access.emptyList')}</p>}
            </div>
          )}
        </fieldset>
        {error && <p className="error-text">{errorText(error, t)}</p>}
      </form>
    </Dialog>
  );
}

function Choice({ name, value, current, onChange, label, hint }: { name: string; value: Mode; current: Mode; onChange: (m: Mode) => void; label: string; hint?: string }) {
  return (
    <label className="choice">
      <input type="radio" name={name} value={value} checked={current === value} onChange={() => onChange(value)} />
      <span>
        <span className="choice-label">{label}</span>
        {hint && <span className="choice-hint">{hint}</span>}
      </span>
    </label>
  );
}
