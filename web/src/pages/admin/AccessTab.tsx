import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { Pencil, UserPlus } from 'lucide-react';
import { useAccessMutations, useAdminAccess, type AccessData, type AccessUser, type Role } from '../../api/admin';
import { useSession } from '../../api/hooks';
import { errorText } from '../../lib/errors';
import { formatTime } from '../../lib/format';
import { usePrefs } from '../../lib/prefs';
import { Button, Empty, Segmented, Select, Spinner } from '../../ui/primitives';
import { toast } from '../../ui/toast';
import { UserAccessDialog } from './UserAccessDialog';

export function AccessTab() {
  const { t } = useTranslation();
  const access = useAdminAccess();
  if (access.isPending) {
    return (
      <div className="panel-loading">
        <Spinner size={18} label={t('common.loading')} />
      </div>
    );
  }
  if (access.isError) return <Empty title={t('errors.loadFailed')}>{errorText(access.error, t)}</Empty>;
  return (
    <div className="admin-access">
      <ServersPanel data={access.data} />
      <UsersPanel data={access.data} />
    </div>
  );
}

function ServersPanel({ data }: { data: AccessData }) {
  const { t } = useTranslation();
  const { servers } = useAccessMutations();
  const fail = (err: unknown) => toast('error', errorText(err, t));
  const toggle = (host: string, on: boolean) => {
    const next = on ? [...data.admin_only, host] : data.admin_only.filter((h) => h !== host);
    servers.mutate({ admin_only: next }, { onError: fail });
  };
  return (
    <section className="panel admin-panel" aria-labelledby="servers-title">
      <h2 id="servers-title">{t('admin.access.serversTitle')}</h2>
      <p className="group-intro">{t('admin.access.serversLead')}</p>
      <div className="access-default">
        <span>{t('admin.access.defaultLabel')}</span>
        <Segmented<'all' | 'none'>
          label={t('admin.access.defaultLabel')}
          value={data.default_access}
          onChange={(v) => servers.mutate({ default_access: v }, { onError: fail })}
          options={[
            { value: 'all', label: t('admin.access.defaultAll') },
            { value: 'none', label: t('admin.access.defaultNone') },
          ]}
        />
      </div>
      {data.servers.length === 0 ? (
        <p className="muted-3">{t('admin.access.noServers')}</p>
      ) : (
        <ul className="server-list">
          {data.servers.map((s) => (
            <li key={s.host} className="server-row">
              <span className="mono server-host">{s.host}</span>
              {!s.seen && <span className="tag tag-quiet">{t('admin.access.noData')}</span>}
              <label className="switch">
                <input type="checkbox" role="switch" checked={s.admin_only} disabled={servers.isPending} onChange={(e) => toggle(s.host, e.target.checked)} />
                <span className="switch-track" aria-hidden="true">
                  <span className="switch-thumb" />
                </span>
                <span className="switch-text">
                  <span>{t('admin.access.adminOnly')}</span>
                  <span className="sr-only">: {s.host}</span>
                </span>
              </label>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

type Editing = { user: AccessUser | null } | null;

function UsersPanel({ data }: { data: AccessData }) {
  const { t } = useTranslation();
  const [editing, setEditing] = useState<Editing>(null);
  const ldap = data.auth_mode === 'ldap';
  const entra = data.auth_mode === 'entra';
  const directory = ldap || entra;
  return (
    <section className="panel admin-panel" aria-labelledby="users-title">
      <div className="admin-panel-head">
        <h2 id="users-title">{t('admin.access.usersTitle')}</h2>
        {directory && (
          <Button size="sm" icon={<UserPlus size={14} />} onClick={() => setEditing({ user: null })}>
            {t(entra ? 'admin.access.addEntra' : 'admin.access.addLdap')}
          </Button>
        )}
      </div>
      <p className="group-intro">
        {entra ? t('admin.access.entraLead') : ldap ? (data.ldap_groups ? t('admin.access.ldapLead') : t('admin.access.ldapNoGroups')) : t('admin.access.localLead')}
      </p>
      {data.users.length === 0 ? (
        <Empty title={t('admin.access.noUsers')}>{entra ? t('admin.access.noUsersEntra') : ldap ? t('admin.access.noUsersLdap') : null}</Empty>
      ) : (
        <div className="admin-table-wrap">
          <table className="admin-table">
            <thead>
              <tr>
                <th scope="col">{t('auth.login')}</th>
                <th scope="col">{t('admin.users.role')}</th>
                <th scope="col">{t('admin.access.servers')}</th>
                <th scope="col">{t('admin.access.lastLogin')}</th>
                <th scope="col">
                  <span className="sr-only">{t('admin.access.actions')}</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {data.users.map((u) => (
                <UserRow key={u.key ?? u.login} user={u} data={data} onEdit={() => setEditing({ user: u })} />
              ))}
            </tbody>
          </table>
        </div>
      )}
      {editing && <UserAccessDialog user={editing.user} data={data} onClose={() => setEditing(null)} />}
    </section>
  );
}

function UserRow({ user, data, onEdit }: { user: AccessUser; data: AccessData; onEdit: () => void }) {
  const { t } = useTranslation();
  const { timeZone } = usePrefs();
  const me = useSession().data?.login;
  const { setRole } = useAccessMutations();
  const changeRole = (role: Role) =>
    setRole.mutate(
      { login: user.login, role },
      {
        onSuccess: () => toast('success', t('admin.access.roleChanged', { login: user.login, role: t(`admin.role.${role}`) })),
        onError: (err) => toast('error', errorText(err, t)),
      },
    );
  return (
    <tr>
      <th scope="row" className="mono">
        {user.login}
        {user.login === me && <span className="tag">{t('accounts.you')}</span>}
      </th>
      <td>
        {user.mode === 'local' ? (
          <Select value={user.role ?? 'operator'} onChange={(e) => changeRole(e.target.value as Role)} disabled={setRole.isPending} aria-label={t('admin.access.roleOf', { login: user.login })}>
            <option value="admin">{t('admin.role.admin')}</option>
            <option value="operator">{t('admin.role.operator')}</option>
          </Select>
        ) : user.role ? (
          <span className={`role-tag role-${user.role}`} title={t('admin.access.roleFromGroups')}>
            {t(`admin.role.${user.role}`)}
          </span>
        ) : (
          <span className="muted-3">{t('admin.access.roleUnknown')}</span>
        )}
      </td>
      <td>{serversText(user, data, t)}</td>
      <td className="nowrap muted-2">{user.last_login ? formatTime(user.last_login, timeZone, false) : t('admin.access.never')}</td>
      <td className="admin-table-actions">
        <Button size="sm" variant="ghost" icon={<Pencil size={14} />} onClick={onEdit} aria-label={t('admin.access.editFor', { login: user.login })}>
          {t('admin.access.edit')}
        </Button>
      </td>
    </tr>
  );
}

function serversText(user: AccessUser, data: AccessData, t: TFunction): string {
  if (user.role === 'admin') return t('admin.access.allAdmin');
  if (user.default) return t(data.default_access === 'all' ? 'admin.access.byDefaultAll' : 'admin.access.byDefaultNone');
  if (user.servers === null) return t('admin.access.all');
  return user.servers.length ? user.servers.join(', ') : t('admin.access.none');
}
