import { useDeferredValue, useEffect, useMemo, useState } from 'react';
import { useLocation } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { Search } from 'lucide-react';
import { useAdminSettings, type SettingItem } from '../../api/admin';
import { errorText } from '../../lib/errors';
import { cx, Empty, Input, Spinner } from '../../ui/primitives';
import { useDraft, type Draft } from './draft';
import { SettingField } from './SettingField';
import { LdapCheck } from './LdapCheck';
import { EntraCheck } from './EntraCheck';
import { SaveBar } from './SaveBar';

function matches(item: SettingItem, needle: string, translated: string): boolean {
  if (!needle) return true;
  return item.key.toLowerCase().includes(needle) || item.description.toLowerCase().includes(needle) || translated.toLowerCase().includes(needle);
}

function groupDirty(items: SettingItem[], draft: Draft): boolean {
  return items.some((i) => i.key in draft.values || draft.reset.includes(i.key) || i.key in draft.errors);
}

export function SettingsTab() {
  const { t } = useTranslation();
  const settings = useAdminSettings();
  const draft = useDraft();
  const [query, setQuery] = useState('');
  const needle = useDeferredValue(query.trim().toLowerCase());
  const { hash } = useLocation();
  const loaded = !!settings.data;
  // /admin#group-api (link from the "API & MCP" tab): open at that group once the settings are there
  useEffect(() => {
    if (!loaded || !hash.startsWith('#group-')) return;
    const el = document.getElementById(hash.slice(1));
    el?.scrollIntoView({ block: 'start' });
    el?.focus({ preventScroll: true });
  }, [loaded, hash]);

  const groups = useMemo(() => {
    const data = settings.data;
    if (!data) return [];
    return data.groups
      .map((g) => ({
        id: g,
        items: data.settings.filter((s) => s.group === g && matches(s, needle, t(`admin.desc.${s.key}`, { defaultValue: '' }))),
      }))
      .filter((g) => g.items.length > 0);
  }, [settings.data, needle, t]);

  if (settings.isPending) {
    return (
      <div className="panel-loading">
        <Spinner size={18} label={t('common.loading')} />
      </div>
    );
  }
  if (settings.isError) return <Empty title={t('errors.loadFailed')}>{errorText(settings.error, t)}</Empty>;

  const jump = (id: string) => {
    const el = document.getElementById(`group-${id}`);
    el?.scrollIntoView({ block: 'start', behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
    el?.focus({ preventScroll: true });
  };

  return (
    <div className="admin-settings">
      <nav className="admin-rail" aria-label={t('admin.settings.groups')}>
        <ul>
          {groups.map((g) => (
            <li key={g.id}>
              <button type="button" className={cx('rail-item', groupDirty(g.items, draft) && 'is-dirty')} onClick={() => jump(g.id)}>
                <span>{t(`admin.group.${g.id}`)}</span>
                <span className="count">{g.items.length}</span>
              </button>
            </li>
          ))}
        </ul>
      </nav>
      <div className="admin-settings-main">
        <div className="admin-search">
          <Input
            type="search"
            icon={<Search size={15} />}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder={t('admin.settings.search')}
            aria-label={t('admin.settings.search')}
          />
        </div>
        {groups.length === 0 && <Empty title={t('admin.settings.noMatch')}>{t('admin.settings.noMatchHint')}</Empty>}
        {groups.map((g) => (
          <section key={g.id} className="setting-group" aria-labelledby={`group-${g.id}`}>
            <h2 id={`group-${g.id}`} tabIndex={-1}>
              {t(`admin.group.${g.id}`)}
            </h2>
            {t(`admin.groupIntro.${g.id}`, { defaultValue: '' }) && <p className="group-intro">{t(`admin.groupIntro.${g.id}`)}</p>}
            <div className="setting-list">
              {g.items.map((item) => (
                <SettingField
                  key={item.key}
                  item={item}
                  draft={draft.values[item.key]}
                  resetPending={draft.reset.includes(item.key)}
                  error={draft.errors[item.key] ?? item.error ?? undefined}
                />
              ))}
            </div>
            {g.id === 'ldap_groups' && <LdapCheck />}
            {g.id === 'entra' && <EntraCheck />}
          </section>
        ))}
        <SaveBar settings={settings.data.settings} />
      </div>
    </div>
  );
}
