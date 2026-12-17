import { useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { Copy, FileKey } from 'lucide-react';
import { ApiError } from '../../api/client';
import {
  MAX_CERTIFICATE,
  MAX_KEY,
  fileToBase64,
  useTenantMutations,
  type Tenant,
  type TenantAuth,
  type TenantBody,
  type TenantDetails,
  type Upload,
} from '../../api/tenants';
import { copyText } from '../../lib/clipboard';
import { errorText } from '../../lib/errors';
import { formatTime } from '../../lib/format';
import { usePrefs } from '../../lib/prefs';
import { Button, Field, Input, Segmented, Select, Switch } from '../../ui/primitives';
import { Dialog } from '../../ui/overlays';
import { toast } from '../../ui/toast';

const NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$/;
const GUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const DOMAIN_RE = /^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,253}[A-Za-z0-9])?$/;

type Errors = Record<string, string>;

/** Add (`tenant: null`) or change a tenant of the panel. Secrets are write-only: empty fields keep the stored ones. */
export function TenantDialog({ tenant, onClose }: { tenant: Tenant | null; onClose: () => void }) {
  const { t } = useTranslation();
  const { create, update } = useTenantMutations();
  const [name, setName] = useState(tenant?.name ?? '');
  const [tenantId, setTenantId] = useState(tenant?.tenant_id ?? '');
  const [clientId, setClientId] = useState(tenant?.client_id ?? '');
  const [auth, setAuth] = useState<TenantAuth>(tenant?.auth ?? 'secret');
  const [secret, setSecret] = useState('');
  const [cert, setCert] = useState<Upload | null>(null);
  const [key, setKey] = useState<Upload | null>(null);
  const [password, setPassword] = useState('');
  const [enabled, setEnabled] = useState(tenant?.enabled ?? true);
  const [details, setDetails] = useState<TenantDetails>(tenant?.details ?? 'failed');
  const [headers, setHeaders] = useState(tenant?.headers ?? false);
  const [local, setLocal] = useState<Errors>({});
  const [touched, setTouched] = useState(false);
  const mutation = tenant ? update : create;
  const keepsSecret = !!tenant && tenant.auth === auth && tenant.secret_set && !tenant.error;
  const apiErr = mutation.error instanceof ApiError ? mutation.error : null;
  // a taken name or a refused rename belongs to the name field
  const nameConflict = apiErr && (apiErr.code === 'TENANT_EXISTS' || apiErr.code === 'TENANT_HAS_DOCUMENTS');
  const server: Errors = nameConflict ? { name: errorText(apiErr, t) } : (apiErr?.details?.errors as Errors) || {};

  const checks: Errors = {};
  if (!NAME_RE.test(name.trim())) checks.name = t('tenants.dialog.nameRule');
  if (!GUID_RE.test(tenantId.trim()) && !DOMAIN_RE.test(tenantId.trim())) checks.tenant_id = t('tenants.dialog.tenantIdRule');
  if (!GUID_RE.test(clientId.trim())) checks.client_id = t('tenants.dialog.clientIdRule');
  if (auth === 'secret' && !secret && !keepsSecret) checks.client_secret = t('tenants.dialog.secretRequired');
  if (auth === 'certificate' && !cert && !keepsSecret) checks.certificate = t('tenants.dialog.certificateRequired');
  const shown = (f: string) => local[f] ?? (touched ? checks[f] : undefined) ?? server[f];

  const pick = async (file: File | undefined, field: 'certificate' | 'private_key') => {
    const limit = field === 'certificate' ? MAX_CERTIFICATE : MAX_KEY;
    const set = field === 'certificate' ? setCert : setKey;
    setLocal(({ [field]: _drop, ...rest }) => rest);
    if (!file) return set(null);
    if (file.size > limit) {
      set(null);
      setLocal((e) => ({ ...e, [field]: t('tenants.dialog.tooLarge', { kib: limit / 1024 }) }));
      return;
    }
    set({ data: await fileToBase64(file), filename: file.name });
  };

  const submit = (e: FormEvent) => {
    e.preventDefault();
    setTouched(true);
    if (Object.keys(checks).length || Object.keys(local).length) {
      // to the first field to fix (screen readers announce its error with it)
      requestAnimationFrame(() => document.querySelector<HTMLElement>('#tenant-form [aria-invalid="true"]')?.focus());
      return;
    }
    const body: TenantBody = { name: name.trim(), tenant_id: tenantId.trim(), client_id: clientId.trim(), auth, enabled, details, headers };
    if (auth === 'secret' && secret) body.client_secret = secret;
    if (auth === 'certificate') {
      if (cert) body.certificate = cert;
      if (key) body.private_key = key;
      if (password) body.certificate_password = password;
    }
    const done = (saved: Tenant) => {
      toast('success', t(tenant ? 'tenants.saved' : 'tenants.added', { name: saved.name }));
      onClose();
    };
    if (tenant) update.mutate({ name: tenant.name, body }, { onSuccess: done });
    else create.mutate(body, { onSuccess: done });
  };
  const renaming = !!tenant && name.trim() !== tenant.name;
  const generic = mutation.error && !nameConflict && apiErr?.code !== 'INVALID_TENANT';

  return (
    <Dialog
      open
      onClose={onClose}
      width={600}
      title={tenant ? t('tenants.dialog.editTitle', { name: tenant.name }) : t('tenants.dialog.addTitle')}
      footer={
        <>
          <Button onClick={onClose}>{t('common.cancel')}</Button>
          <Button variant="primary" type="submit" form="tenant-form" disabled={mutation.isPending}>
            {tenant ? t('tenants.dialog.save') : t('tenants.dialog.create')}
          </Button>
        </>
      }
    >
      <form id="tenant-form" className="form-stack tenant-form" onSubmit={submit} noValidate>
        <Field label={t('tenants.dialog.name')} error={shown('name')} hint={renaming ? t('tenants.dialog.renameHint') : t('tenants.dialog.nameHint')}>
          <Input value={name} onChange={(e) => setName(e.target.value)} className="mono" autoComplete="off" spellCheck={false} data-autofocus aria-invalid={!!shown('name') || undefined} />
        </Field>
        <div className="tenant-ids">
          <Field label={t('tenants.dialog.tenantId')} error={shown('tenant_id')} hint={t('tenants.dialog.tenantIdHint')}>
            <Input value={tenantId} onChange={(e) => setTenantId(e.target.value)} className="mono" autoComplete="off" spellCheck={false} placeholder="11111111-2222-3333-4444-555555555555" aria-invalid={!!shown('tenant_id') || undefined} />
          </Field>
          <Field label={t('tenants.dialog.clientId')} error={shown('client_id')} hint={t('tenants.dialog.clientIdHint')}>
            <Input value={clientId} onChange={(e) => setClientId(e.target.value)} className="mono" autoComplete="off" spellCheck={false} aria-invalid={!!shown('client_id') || undefined} />
          </Field>
        </div>

        <fieldset className="tenant-credential">
          <legend>{t('tenants.dialog.auth')}</legend>
          <Segmented<TenantAuth>
            label={t('tenants.dialog.auth')}
            value={auth}
            onChange={setAuth}
            options={[
              { value: 'secret', label: t('tenants.auth.secret') },
              { value: 'certificate', label: t('tenants.auth.certificate') },
            ]}
          />
          {auth === 'secret' ? (
            <Field label={t('tenants.dialog.secret')} error={shown('client_secret')} hint={keepsSecret ? t('tenants.dialog.secretKeep') : t('tenants.dialog.secretHint')}>
              <Input type="password" value={secret} onChange={(e) => setSecret(e.target.value)} autoComplete="new-password" spellCheck={false} placeholder={keepsSecret ? t('tenants.dialog.secretSet') : undefined} aria-invalid={!!shown('client_secret') || undefined} />
            </Field>
          ) : (
            <>
              {keepsSecret && tenant?.certificate && <CertificateCard tenant={tenant} />}
              <Field label={keepsSecret ? t('tenants.dialog.certificateReplace') : t('tenants.dialog.certificate')} error={shown('certificate')} hint={cert ? cert.filename : t('tenants.dialog.certificateHint', { kib: MAX_CERTIFICATE / 1024 })}>
                <input type="file" className="file-input" accept=".pem,.crt,.cer,.pfx,.p12" onChange={(e) => void pick(e.target.files?.[0], 'certificate')} aria-invalid={!!shown('certificate') || undefined} />
              </Field>
              <Field label={t('tenants.dialog.keyFile')} error={shown('private_key')} hint={key ? key.filename : t('tenants.dialog.keyHint')}>
                <input type="file" className="file-input" accept=".pem,.key" onChange={(e) => void pick(e.target.files?.[0], 'private_key')} />
              </Field>
              <Field label={t('tenants.dialog.password')} error={shown('certificate_password')} hint={keepsSecret && !cert ? t('tenants.dialog.passwordKeep') : t('tenants.dialog.passwordHint')}>
                <Input type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="new-password" spellCheck={false} />
              </Field>
            </>
          )}
        </fieldset>

        <div className="tenant-options">
          <Switch checked={enabled} onChange={setEnabled} label={t('tenants.dialog.enabled')} hint={t('tenants.dialog.enabledHint')} />
          <Switch checked={headers} onChange={setHeaders} label={t('tenants.dialog.headers')} hint={t('tenants.dialog.headersHint')} />
          <Field label={t('tenants.dialog.details')} hint={t(`tenants.dialog.detailsHint.${details}`)}>
            <Select value={details} onChange={(e) => setDetails(e.target.value as TenantDetails)}>
              {(['failed', 'all', 'none'] as const).map((d) => (
                <option key={d} value={d}>
                  {t(`tenants.details.${d}`)}
                </option>
              ))}
            </Select>
          </Field>
        </div>
        <div aria-live="polite">
          {generic && <p className="error-text">{errorText(mutation.error, t)}</p>}
          {server.body && <p className="error-text">{server.body}</p>}
        </div>
      </form>
    </Dialog>
  );
}

function CertificateCard({ tenant }: { tenant: Tenant }) {
  const { t } = useTranslation();
  const { timeZone } = usePrefs();
  const cert = tenant.certificate!;
  const copy = async () => {
    const ok = await copyText(cert.x5t_s256);
    toast(ok ? 'success' : 'error', t(ok ? 'tenants.dialog.copied' : 'tenants.dialog.copyFailed'));
  };
  return (
    <div className="cert-card">
      <FileKey size={18} aria-hidden="true" />
      <dl>
        <dt>{t('tenants.dialog.subject')}</dt>
        <dd className="mono">{cert.subject}</dd>
        <dt>{t('tenants.dialog.validUntil')}</dt>
        <dd>{formatTime(cert.not_after, timeZone, false)}</dd>
        <dt>{t('tenants.dialog.thumbprint')}</dt>
        <dd className="cert-thumb">
          <span className="mono">{cert.x5t_s256}</span>
          <Button size="sm" variant="ghost" icon={<Copy size={13} />} onClick={() => void copy()} aria-label={t('tenants.dialog.copyThumbprint')} title={t('tenants.dialog.copyThumbprint')} />
        </dd>
      </dl>
    </div>
  );
}
