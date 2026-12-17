import { useEffect, useLayoutEffect } from 'react';
import { NavLink, Navigate, Route, Routes } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { useSession } from '../../api/hooks';
import { SettingsTab } from './SettingsTab';
import { AccessTab } from './AccessTab';
import { draftCount, draftStore, useDraft } from './draft';
import '../../styles/admin.css';

/** Administration (admins only, loaded on demand): settings panel and users & server access. */
export default function AdminPage() {
  const { t } = useTranslation();
  const login = useSession().data?.login ?? null;
  // unsaved changes (maybe a typed secret) never carry over to another login in this tab
  useLayoutEffect(() => draftStore.claim(login), [login]);
  const pending = draftCount(useDraft());

  useEffect(() => {
    document.title = `${t('admin.title')} · ${t('app.title')}`;
  }, [t]);

  return (
    <div className="page-admin">
      <div className="page-head">
        <div>
          <h1>{t('admin.title')}</h1>
          <p className="muted-2">{t('admin.lead')}</p>
        </div>
      </div>
      <nav className="admin-tabs" aria-label={t('admin.tabs')}>
        <NavLink to="/admin" end className="admin-tab">
          {t('admin.tab.settings')}
          {pending > 0 && (
            <span className="count" title={t('admin.settings.pending', { count: pending })}>
              {pending}
            </span>
          )}
        </NavLink>
        <NavLink to="/admin/access" className="admin-tab">
          {t('admin.tab.access')}
        </NavLink>
      </nav>
      <Routes>
        <Route index element={<SettingsTab />} />
        <Route path="access" element={<AccessTab />} />
        <Route path="*" element={<Navigate to="/admin" replace />} />
      </Routes>
    </div>
  );
}
