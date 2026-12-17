import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { CircleAlert, CircleCheck, Download, KeyRound, Pencil, Plus, ShieldCheck, Trash2, Zap } from 'lucide-react';
import { daysLeft, useTenantMutations, useTenants, type Tenant, type TenantsData } from '../../api/tenants';
import { errorText } from '../../lib/errors';
import { formatTime } from '../../lib/format';
import { usePrefs } from '../../lib/prefs';
import { Button, Empty, Spinner } from '../../ui/primitives';
import { Dialog } from '../../ui/overlays';
import { toast } from '../../ui/toast';
import { TenantDialog } from './TenantDialog';
import { TenantCheckDialog } from './TenantCheckDialog';

/** Days before the expiry of a certificate from which the list warns. */
export const EXPIRY_WARN_DAYS = 30;

type Open = { kind: 'edit'; tenant: Tenant | null } | { kind: 'delete'; tenant: Tenant } | { kind: 'test'; tenant: Tenant } | null;

/** Exchange Online tenants: those of the panel and, read-only, those of the legacy tenants file. */
export default function TenantsTab() {
  const { t } = useTranslation();
  const q = useTenants();
  const [open, setOpen] = useState<Open>(null);
  if (q.isPending) {
    return (
      <div className="panel-loading">
        <Spinner size={18} label={t('common.loading')} />
      </div>
    );
  }
  if (q.isError) return <Empty title={t('errors.loadFailed')}>{errorText(q.error, t)}</Empty>;
  const data = q.data;
  const panel = data.tenants.filter((x) => x.source === 'panel');
  const file = data.tenants.filter((x) => x.source === 'file');
  const close = () => setOpen(null);

  return (
    <div className="admin-access">
      <section className="panel admin-panel" aria-labelledby="tenants-title">
        <div className="admin-panel-head">
          <h2 id="tenants-title">{t('tenants.title')}</h2>
          <Button size="sm" variant="primary" icon={<Plus size={14} />} onClick={() => setOpen({ kind: 'edit', tenant: null })}>
            {t('tenants.add')}
          </Button>
        </div>
        <p className="group-intro">{t('tenants.lead')}</p>
        {!data.import_enabled && (
          <p className="note tenants-note" role="status">
            <CircleAlert size={15} aria-hidden="true" />
            {t('tenants.importOff')}
          </p>
        )}
        {panel.length === 0 ? (
          <Empty icon={<KeyRound size={22} />} title={t('tenants.empty')}>
            {t(file.length ? 'tenants.emptyWithFile' : 'tenants.emptyBody')}
          </Empty>
        ) : (
          <TenantTable tenants={panel} onOpen={setOpen} />
        )}
      </section>
      {(file.length > 0 || data.file_error) && <FilePanel data={data} tenants={file} onOpen={setOpen} />}
      {open?.kind === 'edit' && <TenantDialog tenant={open.tenant} onClose={close} />}
      {open?.kind === 'test' && <TenantCheckDialog tenant={open.tenant} onClose={close} />}
      {open?.kind === 'delete' && <DeleteDialog tenant={open.tenant} onClose={close} />}
    </div>
  );
}

function FilePanel({ data, tenants, onOpen }: { data: TenantsData; tenants: Tenant[]; onOpen: (o: Open) => void }) {
  const { t } = useTranslation();
  const { importFile } = useTenantMutations();
  const importable = tenants.filter((x) => !x.overridden).map((x) => x.name);
  const run = (names: string[]) =>
    importFile.mutate(names, {
      onSuccess: () => toast('success', t('tenants.imported', { count: names.length })),
      onError: (err) => toast('error', errorText(err, t), { detail: fieldErrors(err) }),
    });
  return (
    <section className="panel admin-panel" aria-labelledby="tenants-file-title">
      <div className="admin-panel-head">
        <h2 id="tenants-file-title">{t('tenants.fileTitle')}</h2>
        {importable.length > 1 && (
          <Button size="sm" icon={<Download size={14} />} disabled={importFile.isPending} onClick={() => run(importable)}>
            {t('tenants.importAll')}
          </Button>
        )}
      </div>
      <p className="group-intro">{t('tenants.fileLead', { file: data.config_file ?? '' })}</p>
      {data.file_error && (
        <p className="error-text" role="alert">
          {t('tenants.fileError', { error: data.file_error })}
        </p>
      )}
      {tenants.length > 0 && <TenantTable tenants={tenants} onOpen={onOpen} onImport={(n) => run([n])} importing={importFile.isPending} />}
    </section>
  );
}

function TenantTable({
  tenants,
  onOpen,
  onImport,
  importing,
}: {
  tenants: Tenant[];
  onOpen: (o: Open) => void;
  onImport?: (name: string) => void;
  importing?: boolean;
}) {
  const { t } = useTranslation();
  return (
    <div className="admin-table-wrap">
      <table className="admin-table tenants-table">
        <thead>
          <tr>
            <th scope="col">{t('tenants.col.name')}</th>
            <th scope="col">{t('tenants.col.tenantId')}</th>
            <th scope="col">{t('tenants.col.auth')}</th>
            <th scope="col">{t('tenants.col.details')}</th>
            <th scope="col">{t('tenants.col.headers')}</th>
            <th scope="col">{t('tenants.col.lastRun')}</th>
            <th scope="col">
              <span className="sr-only">{t('tenants.col.actions')}</span>
            </th>
          </tr>
        </thead>
        <tbody>
          {tenants.map((x) => (
            <TenantRow key={`${x.source}:${x.name}`} tenant={x} onOpen={onOpen} onImport={onImport} importing={importing} />
          ))}
        </tbody>
      </table>
    </div>
  );
}

function TenantRow({ tenant: x, onOpen, onImport, importing }: { tenant: Tenant; onOpen: (o: Open) => void; onImport?: (name: string) => void; importing?: boolean }) {
  const { t } = useTranslation();
  const muted = !x.enabled || x.overridden;
  return (
    <tr className={muted ? 'is-muted' : undefined}>
      <th scope="row">
        <span className="mono tenant-name">{x.name}</span>
        {!x.enabled && <span className="tag tag-quiet">{t('tenants.disabled')}</span>}
        {x.overridden && <span className="tag tag-quiet">{t('tenants.overridden')}</span>}
        {x.error && (
          <span className="tenant-error">
            <CircleAlert size={13} aria-hidden="true" />
            {x.error}
          </span>
        )}
      </th>
      <td className="mono tenant-id" title={`${t('tenants.dialog.clientId')}: ${x.client_id}`}>
        {x.tenant_id}
      </td>
      <td>
        <AuthCell tenant={x} />
      </td>
      <td className="nowrap">{t(`tenants.details.${x.details}`)}</td>
      <td className="nowrap">{x.headers ? t('tenants.headersOn') : <span className="muted-3">{t('tenants.headersOff')}</span>}</td>
      <td>
        <LastRun tenant={x} />
      </td>
      <td className="admin-table-actions">
        <Button size="sm" variant="ghost" icon={<Zap size={14} />} onClick={() => onOpen({ kind: 'test', tenant: x })} aria-label={t('tenants.testFor', { name: x.name })} title={t('tenants.testFor', { name: x.name })}>
          {t('tenants.test')}
        </Button>
        {x.source === 'panel' ? (
          <>
            <Button size="sm" variant="ghost" icon={<Pencil size={14} />} onClick={() => onOpen({ kind: 'edit', tenant: x })} aria-label={t('tenants.editFor', { name: x.name })}>
              {t('tenants.edit')}
            </Button>
            <Button size="sm" variant="ghost" icon={<Trash2 size={14} />} onClick={() => onOpen({ kind: 'delete', tenant: x })} aria-label={t('tenants.deleteFor', { name: x.name })} title={t('tenants.deleteFor', { name: x.name })} />
          </>
        ) : (
          !x.overridden &&
          onImport && (
            <Button size="sm" variant="ghost" icon={<Download size={14} />} disabled={importing} onClick={() => onImport(x.name)} aria-label={t('tenants.importFor', { name: x.name })}>
              {t('tenants.importOne')}
            </Button>
          )
        )}
      </td>
    </tr>
  );
}

function AuthCell({ tenant: x }: { tenant: Tenant }) {
  const { t } = useTranslation();
  const { timeZone } = usePrefs();
  if (x.auth === 'secret') return <span className="nowrap">{t('tenants.auth.secret')}</span>;
  const cert = x.certificate;
  if (!cert) return <span className="nowrap">{t('tenants.auth.certificate')}</span>;
  const days = daysLeft(cert.not_after);
  const date = formatTime(cert.not_after, timeZone, false).slice(0, 10);
  const level = days < 0 ? 'is-expired' : days < EXPIRY_WARN_DAYS ? 'is-soon' : '';
  return (
    <span className="tenant-auth">
      <span className="nowrap">{t('tenants.auth.certificate')}</span>
      <span className={`cert-expiry ${level}`} title={cert.subject}>
        {level ? <CircleAlert size={13} aria-hidden="true" /> : <ShieldCheck size={13} aria-hidden="true" />}
        {days < 0 ? t('tenants.expired', { date }) : t('tenants.expires', { date })}
        {days >= 0 && days < EXPIRY_WARN_DAYS && <strong>{t('tenants.expiresIn', { count: days })}</strong>}
      </span>
    </span>
  );
}

function LastRun({ tenant: x }: { tenant: Tenant }) {
  const { t } = useTranslation();
  const { timeZone } = usePrefs();
  const s = x.status;
  if (!s) return <span className="muted-3">{x.enabled && !x.overridden ? t('tenants.never') : '-'}</span>;
  const counts = t('tenants.runCounts', { records: s.records, documents: s.documents });
  return (
    <span className="tenant-run">
      <span className="nowrap muted-2">{formatTime(s.at, timeZone, false)}</span>
      {s.error ? (
        <span className="tenant-run-error" title={s.error}>
          <CircleAlert size={13} aria-hidden="true" />
          <span>{s.error}</span>
        </span>
      ) : (
        <span className="tenant-run-ok">
          <CircleCheck size={13} aria-hidden="true" />
          <span>
            {counts}
            {!s.done && <span className="muted-3"> {t('tenants.runPartial')}</span>}
            {s.header_errors > 0 && (
              <span
                className="warn-text"
                title={t('tenants.headerErrorsHint', {
                  noMailbox: s.headers_no_mailbox ?? 0,
                  forbidden: s.headers_forbidden ?? 0,
                  error: s.header_error || '-',
                })}
              >
                {' '}
                {t('tenants.headerErrors', { count: s.header_errors })}
              </span>
            )}
          </span>
        </span>
      )}
    </span>
  );
}

function DeleteDialog({ tenant, onClose }: { tenant: Tenant; onClose: () => void }) {
  const { t } = useTranslation();
  const { remove } = useTenantMutations();
  const confirm = () =>
    remove.mutate(tenant.name, {
      onSuccess: () => {
        toast('success', t('tenants.deleted', { name: tenant.name }));
        onClose();
      },
    });
  return (
    <Dialog
      open
      onClose={onClose}
      title={t('tenants.deleteTitle', { name: tenant.name })}
      footer={
        <>
          <Button onClick={onClose} data-autofocus>
            {t('common.cancel')}
          </Button>
          <Button variant="danger" icon={<Trash2 size={14} />} onClick={confirm} disabled={remove.isPending}>
            {t('tenants.delete')}
          </Button>
        </>
      }
    >
      <p>{t('tenants.deleteBody')}</p>
      {remove.isError && <p className="error-text">{errorText(remove.error, t)}</p>}
    </Dialog>
  );
}

/** `field: message` lines of an INVALID_TENANT answer. */
export function fieldErrors(err: unknown): string | undefined {
  const errors = (err as { details?: { errors?: Record<string, string> } })?.details?.errors;
  return errors ? Object.entries(errors).map(([k, v]) => `${k}: ${v}`).join('\n') : undefined;
}
