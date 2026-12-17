import { useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { CircleCheck, CircleX, PlugZap } from 'lucide-react';
import { useEntraCheck } from '../../api/admin';
import { errorText } from '../../lib/errors';
import { Button, Input } from '../../ui/primitives';

/**
 * Microsoft Entra ID check (2.11) with the saved settings: OpenID endpoints and signing keys, the Graph sign-in and
 * permissions, the two groups and, for a user principal name, that user's role. Never shows a secret or a token.
 */
export function EntraCheck() {
  const { t } = useTranslation();
  const check = useEntraCheck();
  const [upn, setUpn] = useState('');
  const submit = (e: FormEvent) => {
    e.preventDefault();
    check.mutate(upn.trim());
  };
  return (
    <div className="ldap-check">
      <h3 id="entra-check-title">{t('admin.entraCheck.title')}</h3>
      <p className="group-intro">{t('admin.entraCheck.lead')}</p>
      <form className="ldap-check-form" onSubmit={submit} aria-labelledby="entra-check-title">
        <Input value={upn} onChange={(e) => setUpn(e.target.value)} placeholder={t('admin.entraCheck.upn')} aria-label={t('admin.entraCheck.upn')} autoComplete="off" spellCheck={false} />
        <Button type="submit" icon={<PlugZap size={15} />} disabled={check.isPending}>
          {check.isPending ? t('admin.entraCheck.running') : t('admin.entraCheck.run')}
        </Button>
      </form>
      <div aria-live="polite">
        {check.isError && <p className="error-text">{errorText(check.error, t)}</p>}
        {check.data && (
          <div className={check.data.ok ? 'ldap-result is-ok' : 'ldap-result is-fail'}>
            <p className="ldap-result-head">
              {check.data.ok ? <CircleCheck size={15} aria-hidden="true" /> : <CircleX size={15} aria-hidden="true" />}
              {check.data.ok ? t('admin.entraCheck.ok') : t('admin.entraCheck.failed')}
            </p>
            <pre className="mono">{check.data.lines.join('\n')}</pre>
          </div>
        )}
      </div>
    </div>
  );
}
