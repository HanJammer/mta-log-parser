import { memo } from 'react';
import { useTranslation } from 'react-i18next';
import { RotateCcw, Undo2 } from 'lucide-react';
import type { SettingItem } from '../../api/admin';
import { formatTime } from '../../lib/format';
import { usePrefs } from '../../lib/prefs';
import { cx, Input, Select } from '../../ui/primitives';
import { draftStore, formatValue, toInput, type DraftValue } from './draft';

interface Props {
  item: SettingItem;
  /** unsaved input, undefined = unchanged */
  draft: DraftValue | undefined;
  resetPending: boolean;
  error: string | undefined;
}

/** One setting: name, description, the input for its type, where the value comes from and when it applies. */
export const SettingField = memo(function SettingField({ item, draft, resetPending, error }: Props) {
  const { t } = useTranslation();
  const id = `setting-${item.key}`;
  const descId = `${id}-desc`;
  const errId = `${id}-err`;
  const dirty = draft !== undefined || resetPending;
  const value = draft ?? toInput(item);
  const describedBy = [descId, error ? errId : null].filter(Boolean).join(' ');

  const change = (next: DraftValue) => {
    const unchanged = item.secret ? next === '' : next === toInput(item);
    draftStore.setValue(item.key, unchanged ? null : next);
  };

  return (
    <div className={cx('setting', dirty && 'is-dirty', error && 'is-invalid')} id={`row-${item.key}`}>
      <div className="setting-text">
        {item.type === 'bool' && !item.bootstrap ? (
          <span className="setting-key mono" id={`${id}-label`}>
            {item.key}
          </span>
        ) : (
          <label className="setting-key mono" htmlFor={id}>
            {item.key}
          </label>
        )}
        <p className="setting-desc" id={descId}>
          {t(`admin.desc.${item.key}`, { defaultValue: item.description })}
        </p>
      </div>
      <div className="setting-control">
        {item.bootstrap ? (
          <ReadOnlyValue item={item} id={id} describedBy={describedBy} />
        ) : (
          <Control item={item} id={id} value={value} disabled={resetPending} describedBy={describedBy} invalid={!!error} onChange={change} />
        )}
        {error && (
          <p className="field-error" id={errId}>
            {error}
          </p>
        )}
        <SettingMeta item={item} hasDraft={draft !== undefined} resetPending={resetPending} />
      </div>
    </div>
  );
});

function Control({
  item,
  id,
  value,
  disabled,
  describedBy,
  invalid,
  onChange,
}: {
  item: SettingItem;
  id: string;
  value: DraftValue;
  disabled: boolean;
  describedBy: string;
  invalid: boolean;
  onChange: (v: DraftValue) => void;
}) {
  const { t } = useTranslation();
  const common = { id, disabled, 'aria-describedby': describedBy, 'aria-invalid': invalid || undefined };
  switch (item.type) {
    case 'bool':
      return (
        <label className="switch setting-switch">
          <input type="checkbox" role="switch" checked={value === true} onChange={(e) => onChange(e.target.checked)} aria-labelledby={`${id}-label`} {...common} />
          <span className="switch-track" aria-hidden="true">
            <span className="switch-thumb" />
          </span>
          <span className="switch-text">{value === true ? t('admin.settings.on') : t('admin.settings.off')}</span>
        </label>
      );
    case 'enum':
      return (
        <Select value={String(value)} onChange={(e) => onChange(e.target.value)} {...common}>
          {item.choices.map((c) => (
            <option key={c} value={c}>
              {t(`admin.choice.${item.key}.${c}`, { defaultValue: c })}
            </option>
          ))}
        </Select>
      );
    case 'list': {
      const lines = String(value).split('\n').length;
      return (
        <textarea
          className="input admin-textarea mono"
          rows={Math.min(Math.max(lines, 2), 8)}
          value={String(value)}
          onChange={(e) => onChange(e.target.value)}
          spellCheck={false}
          {...common}
        />
      );
    }
    default: {
      const numeric = item.type === 'int' || item.type === 'float';
      const placeholder = item.secret
        ? item.is_set
          ? t('admin.settings.secretSet')
          : t('admin.settings.secretUnset')
        : numeric && item.optional
          ? t('admin.settings.emptyOff')
          : undefined;
      return (
        <Input
          type={item.secret ? 'password' : 'text'}
          inputMode={numeric ? (item.type === 'int' ? 'numeric' : 'decimal') : undefined}
          autoComplete={item.secret ? 'new-password' : 'off'}
          spellCheck={false}
          className={cx(!item.secret && 'mono', numeric && 'setting-number')}
          value={String(value)}
          placeholder={placeholder}
          onChange={(e) => onChange(e.target.value)}
          {...common}
        />
      );
    }
  }
}

function ReadOnlyValue({ item, id, describedBy }: { item: SettingItem; id: string; describedBy: string }) {
  const { t } = useTranslation();
  const text = item.secret
    ? item.is_set
      ? t('admin.settings.secretIsSet')
      : t('admin.settings.notSet')
    : formatValue(item.value, t('admin.settings.notSet'), t('admin.settings.on'), t('admin.settings.off'));
  return (
    <output id={id} className="setting-readonly mono" aria-describedby={describedBy}>
      {text}
    </output>
  );
}

function SettingMeta({ item, hasDraft, resetPending }: { item: SettingItem; hasDraft: boolean; resetPending: boolean }) {
  const { t } = useTranslation();
  const { timeZone } = usePrefs();
  const fmt = (v: SettingItem['value']) => (item.secret ? '' : formatValue(v, t('admin.settings.empty'), t('admin.settings.on'), t('admin.settings.off')));
  const fallback = item.env_set ? t('admin.settings.resetToEnv', { value: fmt(item.env) }) : t('admin.settings.resetToDefault', { value: fmt(item.default) });
  return (
    <div className="setting-meta">
      <span className={`source source-${item.source}`}>{t(`admin.source.${item.bootstrap ? (item.shell ? 'shell' : 'bootstrap') : item.source}`)}</span>
      {item.source === 'panel' && item.updated_by && (
        <span className="muted-3">{t('admin.settings.changedBy', { who: item.updated_by, when: formatTime(item.updated_at, timeZone, false) })}</span>
      )}
      {!item.bootstrap && item.applies !== 'now' && <span className="applies">{t(`admin.applies.${item.applies}`)}</span>}
      {item.restart_pending && <span className="applies is-warn">{t('admin.applies.restartPending')}</span>}
      {hasDraft && (
        <>
          <span className="unsaved">{t('admin.settings.unsaved')}</span>
          <button type="button" className="linkish setting-reset" onClick={() => draftStore.setValue(item.key, null)}>
            <Undo2 size={13} aria-hidden="true" />
            {t('admin.settings.undo')}
          </button>
        </>
      )}
      {resetPending && <span className="unsaved">{t('admin.settings.willReset')}</span>}
      {item.source === 'panel' && !resetPending && !hasDraft && (
        <button type="button" className="linkish setting-reset" onClick={() => draftStore.setReset(item.key, true)}>
          <RotateCcw size={13} aria-hidden="true" />
          {item.secret ? t('admin.settings.removeSecret') : fallback}
        </button>
      )}
      {resetPending && (
        <button type="button" className="linkish setting-reset" onClick={() => draftStore.setReset(item.key, false)}>
          <Undo2 size={13} aria-hidden="true" />
          {t('admin.settings.keep')}
        </button>
      )}
    </div>
  );
}
