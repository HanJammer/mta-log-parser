import { useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import { CircleCheck, CircleX, RotateCw } from 'lucide-react';
import { useTenantCheck, type Tenant } from '../../api/tenants';
import { errorText } from '../../lib/errors';
import { Button, Spinner } from '../../ui/primitives';
import { Dialog } from '../../ui/overlays';

/** Runs the `exotest` check of one tenant (sign-in, the last hour's counts, headers) and shows its steps. */
export function TenantCheckDialog({ tenant, onClose }: { tenant: Tenant; onClose: () => void }) {
  const { t } = useTranslation();
  const check = useTenantCheck();
  const { mutate } = check;
  useEffect(() => mutate(tenant.name), [mutate, tenant.name]);
  return (
    <Dialog
      open
      onClose={onClose}
      width={640}
      title={t('tenants.check.title', { name: tenant.name })}
      footer={
        <>
          <Button icon={<RotateCw size={14} />} onClick={() => mutate(tenant.name)} disabled={check.isPending}>
            {t('tenants.check.again')}
          </Button>
          <Button variant="primary" onClick={onClose} data-autofocus>
            {t('common.close')}
          </Button>
        </>
      }
    >
      <p className="group-intro">{t('tenants.check.lead')}</p>
      <div aria-live="polite" aria-busy={check.isPending}>
        {check.isPending && (
          <p className="tenant-check-running">
            <Spinner size={16} />
            {t('tenants.check.running')}
          </p>
        )}
        {check.isError && <p className="error-text">{errorText(check.error, t)}</p>}
        {check.data && !check.isPending && (
          <div className={check.data.ok ? 'ldap-result is-ok' : 'ldap-result is-fail'}>
            <p className="ldap-result-head">
              {check.data.ok ? <CircleCheck size={15} aria-hidden="true" /> : <CircleX size={15} aria-hidden="true" />}
              {check.data.ok ? t('tenants.check.ok') : t('tenants.check.failed')}
            </p>
            <pre className="mono">{check.data.lines.join('\n')}</pre>
          </div>
        )}
      </div>
    </Dialog>
  );
}
