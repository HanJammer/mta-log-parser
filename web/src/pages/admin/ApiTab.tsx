import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { BookOpen, KeyRound, Settings2 } from 'lucide-react';
import { useSession } from '../../api/hooks';
import { useAllTokens } from '../../api/tokens';
import { errorText } from '../../lib/errors';
import { Empty, Spinner } from '../../ui/primitives';
import { appUrl, claudeCommand, CopyLine, TokenTable } from '../api/TokenParts';
import '../../styles/api.css';

/** Administration, tab "API & MCP" (2.10): switches, endpoints, how to connect an agent, every token. */
export default function ApiTab() {
  const { t } = useTranslation();
  const api = useSession().data?.config.api ?? { api: false, mcp: false, tokens: false };
  const all = useAllTokens();

  return (
    <div className="admin-access">
      <section className="panel admin-panel" aria-labelledby="api-state-title">
        <div className="admin-panel-head">
          <h2 id="api-state-title">{t('api.admin.title')}</h2>
          <Link to="/admin#group-api" className="btn btn-ghost btn-sm">
            <Settings2 size={14} aria-hidden="true" />
            <span className="btn-label">{t('api.admin.settings')}</span>
          </Link>
        </div>
        <p className="group-intro">{t('api.admin.lead')}</p>
        <dl className="api-switches">
          <Switchboard on={api.api} label={t('api.admin.rest')} url={appUrl('/api/v1')} />
          <Switchboard on={api.mcp} label={t('api.admin.mcp')} url={appUrl('/mcp')} />
        </dl>
        {!api.api && !api.mcp && <p className="note">{t('api.admin.bothOff')}</p>}
        {api.api && (
          <p className="api-links">
            <Link to="/docs/api" className="btn btn-default btn-sm">
              <BookOpen size={14} aria-hidden="true" />
              <span className="btn-label">{t('apiDocs.title')}</span>
            </Link>
            <span className="muted-2">
              {t('api.admin.openapi')} <code className="mono">{appUrl('/api/v1/openapi.json')}</code>
            </span>
          </p>
        )}
      </section>

      {api.mcp && (
        <section className="panel admin-panel" aria-labelledby="api-connect-title">
          <h2 id="api-connect-title">{t('api.connect.title')}</h2>
          <p className="group-intro">{t('api.connect.lead')}</p>
          <h3 className="api-sub">{t('api.connect.claudeTitle')}</h3>
          <CopyLine text={claudeCommand()} label={t('api.connect.claudeTitle')} />
          <h3 className="api-sub">{t('api.connect.otherTitle')}</h3>
          <p className="muted-2">{t('api.connect.otherHint', { url: appUrl('/mcp') })}</p>
          <p className="note">{t('api.connect.privacy')}</p>
        </section>
      )}

      <section className="panel admin-panel" aria-labelledby="api-tokens-title">
        <div className="admin-panel-head">
          <h2 id="api-tokens-title">{t('api.admin.tokensTitle')}</h2>
          {api.tokens && (
            <Link to="/tokens" className="btn btn-ghost btn-sm">
              <KeyRound size={14} aria-hidden="true" />
              <span className="btn-label">{t('api.admin.ownTokens')}</span>
            </Link>
          )}
        </div>
        <p className="group-intro">{t('api.admin.tokensLead')}</p>
        {all.isPending ? (
          <div className="panel-loading">
            <Spinner size={18} label={t('common.loading')} />
          </div>
        ) : all.isError ? (
          <Empty title={t('errors.loadFailed')}>{errorText(all.error, t)}</Empty>
        ) : all.data.tokens.length === 0 ? (
          <Empty icon={<KeyRound size={22} />} title={t('api.tokens.empty')} />
        ) : (
          <TokenTable tokens={all.data.tokens} owners />
        )}
      </section>
    </div>
  );
}

function Switchboard({ on, label, url }: { on: boolean; label: string; url: string }) {
  const { t } = useTranslation();
  return (
    <div className={on ? 'api-switch is-on' : 'api-switch'}>
      <dt>{label}</dt>
      <dd>
        <span className="api-state">{t(on ? 'api.admin.on' : 'api.admin.off')}</span>
        {on && <code className="mono api-url">{url}</code>}
      </dd>
    </div>
  );
}
