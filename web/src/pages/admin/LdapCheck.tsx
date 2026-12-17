import { useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { CircleCheck, CircleX, PlugZap } from 'lucide-react';
import { useLdapCheck } from '../../api/admin';
import { errorText } from '../../lib/errors';
import { Button, Input } from '../../ui/primitives';

/** Looks up a login in LDAP with the saved settings (no password): user entry, groups and the resulting role. */
export function LdapCheck() {
  const { t } = useTranslation();
  const check = useLdapCheck();
  const [login, setLogin] = useState('');
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (login.trim()) check.mutate(login.trim());
  };
  return (
    <div className="ldap-check">
      <h3 id="ldap-check-title">{t('admin.ldapCheck.title')}</h3>
      <p className="group-intro">{t('admin.ldapCheck.lead')}</p>
      <form className="ldap-check-form" onSubmit={submit} aria-labelledby="ldap-check-title">
        <Input value={login} onChange={(e) => setLogin(e.target.value)} placeholder={t('admin.ldapCheck.login')} aria-label={t('admin.ldapCheck.login')} autoComplete="off" spellCheck={false} />
        <Button type="submit" icon={<PlugZap size={15} />} disabled={check.isPending || !login.trim()}>
          {check.isPending ? t('admin.ldapCheck.running') : t('admin.ldapCheck.run')}
        </Button>
      </form>
      <div aria-live="polite">
        {check.isError && <p className="error-text">{errorText(check.error, t)}</p>}
        {check.data && (
          <div className={check.data.ok ? 'ldap-result is-ok' : 'ldap-result is-fail'}>
            <p className="ldap-result-head">
              {check.data.ok ? <CircleCheck size={15} aria-hidden="true" /> : <CircleX size={15} aria-hidden="true" />}
              {check.data.ok ? t('admin.ldapCheck.ok') : t('admin.ldapCheck.failed')}
            </p>
            <pre className="mono">{check.data.lines.join('\n')}</pre>
          </div>
        )}
      </div>
    </div>
  );
}
