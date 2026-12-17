import { useEffect, useState, type FormEvent } from 'react';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { BookOpen, KeyRound, Plus, ShieldAlert } from 'lucide-react';
import { useFacets, useSession } from '../../api/hooks';
import { useOwnTokens, useTokenMutations, type ApiToken, type OwnTokens, type TokenScope } from '../../api/tokens';
import { ApiError } from '../../api/client';
import { errorText } from '../../lib/errors';
import { Button, Empty, Field, Input, Select, Spinner } from '../../ui/primitives';
import { Dialog } from '../../ui/overlays';
import { claudeCommand, CopyLine, TokenTable } from './TokenParts';
import '../../styles/admin.css';
import '../../styles/api.css';

const DAY_CHOICES = [7, 30, 90, 180, 365];

/** "API tokens" (2.10, user menu): the user's own tokens for the REST API and the MCP server. */
export default function TokensPage() {
  const { t } = useTranslation();
  const q = useOwnTokens();
  const api = useSession().data?.config.api;
  const [creating, setCreating] = useState(false);
  const [created, setCreated] = useState<{ token: string; entry: ApiToken } | null>(null);
  // an administrator may open the page with both switches off (to revoke); creating needs one of them on
  const canCreate = !!q.data?.may_create && (q.data.api_enabled || q.data.mcp_enabled);

  useEffect(() => {
    document.title = `${t('api.tokens.title')} · ${t('app.title')}`;
  }, [t]);

  return (
    <div className="page-tokens">
      <div className="page-head">
        <div>
          <h1>{t('api.tokens.title')}</h1>
          <p className="muted-2">{t('api.tokens.lead')}</p>
        </div>
        <div className="page-head-actions">
          {api?.api && (
            <Link to="/docs/api" className="btn btn-default btn-md">
              <BookOpen size={15} aria-hidden="true" />
              <span className="btn-label">{t('apiDocs.title')}</span>
            </Link>
          )}
          {canCreate && (
            <Button variant="primary" icon={<Plus size={15} />} onClick={() => setCreating(true)}>
              {t('api.tokens.new')}
            </Button>
          )}
        </div>
      </div>
      <p className="note token-privacy">
        <ShieldAlert size={15} aria-hidden="true" />
        <span>{t('api.tokens.privacy')}</span>
      </p>
      <section className="panel" aria-labelledby="own-tokens">
        <h2 id="own-tokens" className="sr-only">
          {t('api.tokens.title')}
        </h2>
        {q.isPending ? (
          <div className="panel-loading">
            <Spinner size={18} label={t('common.loading')} />
          </div>
        ) : q.isError ? (
          <Empty title={t('errors.loadFailed')}>{errorText(q.error, t)}</Empty>
        ) : q.data.tokens.length === 0 ? (
          <Empty icon={<KeyRound size={22} />} title={t('api.tokens.empty')}>
            {canCreate ? t('api.tokens.emptyBody') : q.data.may_create ? null : t('api.tokens.emptyNoCreate')}
          </Empty>
        ) : (
          <TokenTable tokens={q.data.tokens} />
        )}
      </section>
      {creating && q.data && (
        <CreateTokenDialog
          info={q.data}
          onClose={() => setCreating(false)}
          onCreated={(c) => {
            setCreating(false);
            setCreated(c);
          }}
        />
      )}
      {created && <RevealDialog created={created} onClose={() => setCreated(null)} />}
    </div>
  );
}

function CreateTokenDialog({ info, onClose, onCreated }: { info: OwnTokens; onClose: () => void; onCreated: (c: { token: string; entry: ApiToken }) => void }) {
  const { t } = useTranslation();
  const session = useSession().data;
  const facets = useFacets();
  const { create } = useTokenMutations();
  const max = info.max_days;
  const choices = max > 0 ? [...DAY_CHOICES.filter((d) => d < max), max] : DAY_CHOICES;
  const [name, setName] = useState('');
  const [days, setDays] = useState<string>(String(choices.includes(90) ? 90 : choices[choices.length - 1]));
  const [scopes, setScopes] = useState<TokenScope[]>(info.mcp_enabled ? ['mcp'] : ['api']);
  const [limit, setLimit] = useState(false);
  const [servers, setServers] = useState<string[]>([]);
  const [touched, setTouched] = useState(false);
  // the servers the user may see: the session's list, or every host of the data
  const hosts = (session?.servers ?? facets.data?.hosts ?? []).filter(Boolean);
  const nameErr = !name.trim() ? t('api.tokens.nameRequired') : null;
  const scopeErr = scopes.length === 0 ? t('api.tokens.scopeRequired') : null;
  const serverErr = limit && servers.length === 0 ? t('api.tokens.serversRequired') : null;
  const fieldErrors = create.error instanceof ApiError ? ((create.error.details?.errors ?? {}) as Record<string, string>) : {};

  const toggle = (s: TokenScope, on: boolean) => setScopes(on ? [...scopes, s].sort() : scopes.filter((x) => x !== s));
  const submit = (e: FormEvent) => {
    e.preventDefault();
    setTouched(true);
    if (nameErr || scopeErr || serverErr) return;
    create.mutate(
      { name: name.trim(), scopes, expires_days: days === 'never' ? null : Number(days), servers: limit ? servers : null },
      { onSuccess: onCreated },
    );
  };

  return (
    <Dialog
      open
      onClose={onClose}
      title={t('api.tokens.newTitle')}
      width={520}
      footer={
        <>
          <Button onClick={onClose}>{t('common.cancel')}</Button>
          <Button variant="primary" type="submit" form="new-token" disabled={create.isPending}>
            {t('api.tokens.create')}
          </Button>
        </>
      }
    >
      <form id="new-token" className="form-stack" onSubmit={submit} noValidate>
        <Field label={t('api.tokens.name')} hint={t('api.tokens.nameHint')} error={(touched && nameErr) || fieldErrors.name}>
          <Input value={name} onChange={(e) => setName(e.target.value)} maxLength={64} autoComplete="off" data-autofocus />
        </Field>
        <Field label={t('api.tokens.expiry')} error={fieldErrors.expires_days}>
          <Select value={days} onChange={(e) => setDays(e.target.value)}>
            {choices.map((d) => (
              <option key={d} value={String(d)}>
                {t('api.tokens.days', { count: d })}
              </option>
            ))}
            {max === 0 && <option value="never">{t('api.tokens.never')}</option>}
          </Select>
        </Field>
        <fieldset className="choice-group">
          <legend>{t('api.tokens.scopes')}</legend>
          {(['mcp', 'api'] as const).map((s) => (
            <label key={s} className="choice">
              <input type="checkbox" checked={scopes.includes(s)} onChange={(e) => toggle(s, e.target.checked)} />
              <span>
                <span className="choice-label">{t(`api.scope.${s}`)}</span>
                <span className="choice-hint">
                  {t(`api.scopeHint.${s}`)}
                  {!(s === 'api' ? info.api_enabled : info.mcp_enabled) && ` ${t('api.tokens.switchedOff')}`}
                </span>
              </span>
            </label>
          ))}
          {touched && scopeErr && <span className="field-error">{scopeErr}</span>}
          {fieldErrors.scopes && <span className="field-error">{fieldErrors.scopes}</span>}
        </fieldset>
        <fieldset className="choice-group">
          <legend>{t('api.tokens.servers')}</legend>
          <label className="choice">
            <input type="radio" name="token-servers" checked={!limit} onChange={() => setLimit(false)} />
            <span>
              <span className="choice-label">{t('api.tokens.allMine')}</span>
              <span className="choice-hint">{t('api.tokens.allMineHint')}</span>
            </span>
          </label>
          <label className="choice">
            <input type="radio" name="token-servers" checked={limit} onChange={() => setLimit(true)} />
            <span className="choice-label">{t('api.tokens.onlyThese')}</span>
          </label>
          {limit && (
            <div className="server-choices">
              {hosts.length === 0 && <p className="muted-3">{t('admin.access.noServers')}</p>}
              {hosts.map((h) => (
                <label key={h} className="check-row">
                  <input type="checkbox" checked={servers.includes(h)} onChange={(e) => setServers(e.target.checked ? [...servers, h] : servers.filter((x) => x !== h))} />
                  <span className="mono">{h}</span>
                </label>
              ))}
              {touched && serverErr && <span className="field-error">{serverErr}</span>}
            </div>
          )}
          {fieldErrors.servers && <span className="field-error">{fieldErrors.servers}</span>}
        </fieldset>
        {create.error && !Object.keys(fieldErrors).length && <p className="error-text">{errorText(create.error, t)}</p>}
      </form>
    </Dialog>
  );
}

/** The new token, shown once. */
function RevealDialog({ created, onClose }: { created: { token: string; entry: ApiToken }; onClose: () => void }) {
  const { t } = useTranslation();
  return (
    <Dialog
      open
      onClose={onClose}
      title={t('api.tokens.createdTitle', { name: created.entry.name })}
      width={640}
      className="token-reveal"
      footer={
        <Button variant="primary" onClick={onClose} data-autofocus>
          {t('api.tokens.storedIt')}
        </Button>
      }
    >
      <div className="token-envelope">
        <p className="token-once" role="alert">
          {t('api.tokens.onlyOnce')}
        </p>
        <CopyLine text={created.token} label={t('api.tokens.value')} secret />
      </div>
      {created.entry.scopes.includes('mcp') && (
        <div className="token-howto">
          <h3>{t('api.connect.claudeTitle')}</h3>
          <p className="muted-2">{t('api.connect.claudeHint')}</p>
          <CopyLine text={claudeCommand(created.token)} label={t('api.connect.claudeTitle')} secret />
        </div>
      )}
    </Dialog>
  );
}
