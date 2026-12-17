import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, Copy, Trash2 } from 'lucide-react';
import { PREFIX } from '../../api/client';
import { useTokenMutations, type ApiToken } from '../../api/tokens';
import { copyText } from '../../lib/clipboard';
import { errorText } from '../../lib/errors';
import { formatTime } from '../../lib/format';
import { usePrefs } from '../../lib/prefs';
import { Button } from '../../ui/primitives';
import { Dialog } from '../../ui/overlays';
import { toast } from '../../ui/toast';

/** Absolute URL of a path of this MLP (with PATH_PREFIX). */
export function appUrl(path: string): string {
  return `${window.location.origin}${PREFIX}${path}`;
}

/** The `claude mcp add` command for this server; `token` defaults to a placeholder. */
export function claudeCommand(token = '<token>'): string {
  return `claude mcp add --transport http mlp ${appUrl('/mcp')} --header "Authorization: Bearer ${token}"`;
}

/** Text with a copy button: commands, URLs and the new token. */
export function CopyLine({ text, label, secret }: { text: string; label: string; secret?: boolean }) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    if (await copyText(text)) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    } else toast('error', t('api.copyFailed'));
  };
  return (
    <div className={secret ? 'copy-line is-secret' : 'copy-line'}>
      <code className="copy-text" aria-label={label}>
        {text}
      </code>
      <Button size="sm" variant="ghost" icon={copied ? <Check size={14} /> : <Copy size={14} />} onClick={() => void copy()} aria-label={`${t('api.copy')}: ${label}`}>
        {copied ? t('api.copied') : t('api.copy')}
      </Button>
      <span className="sr-only" aria-live="polite">
        {copied ? t('api.copied') : ''}
      </span>
    </div>
  );
}

function When({ iso, empty }: { iso: string | null; empty: string }) {
  const { timeZone } = usePrefs();
  if (!iso) return <span className="muted-3">{empty}</span>;
  return <time dateTime={iso}>{formatTime(iso, timeZone, false)}</time>;
}

/** Tokens of the user (``owners`` false) or of everyone (admin tab). */
export function TokenTable({ tokens, owners }: { tokens: ApiToken[]; owners?: boolean }) {
  const { t } = useTranslation();
  const [revoking, setRevoking] = useState<ApiToken | null>(null);
  return (
    <div className="admin-table-wrap">
      <table className="admin-table token-table">
        <caption className="sr-only">{t(owners ? 'api.tokens.allCaption' : 'api.tokens.caption')}</caption>
        <thead>
          <tr>
            <th scope="col">{t('api.tokens.col.name')}</th>
            {owners && <th scope="col">{t('api.tokens.col.owner')}</th>}
            <th scope="col">{t('api.tokens.col.scopes')}</th>
            <th scope="col">{t('api.tokens.col.servers')}</th>
            <th scope="col">{t('api.tokens.col.expires')}</th>
            <th scope="col">{t('api.tokens.col.lastUsed')}</th>
            <th scope="col">
              <span className="sr-only">{t('api.tokens.col.actions')}</span>
            </th>
          </tr>
        </thead>
        <tbody>
          {tokens.map((x) => (
            <tr key={x.id} className={x.expired ? 'is-muted' : undefined}>
              <th scope="row">
                <span className="token-name">{x.name}</span>
                <span className="mono token-prefix">{x.prefix}…</span>
              </th>
              {owners && (
                <td>
                  <span className="mono">{x.login}</span>
                  {x.mode === 'ldap' && <span className="tag tag-quiet">LDAP</span>}
                  {x.mode === 'entra' && <span className="tag tag-quiet">Entra ID</span>}
                </td>
              )}
              <td className="nowrap">
                {x.scopes.map((s) => (
                  <span key={s} className={`tag scope-tag scope-${s}`}>
                    {t(`api.scope.${s}`)}
                  </span>
                ))}
              </td>
              <td className="token-servers">{x.servers ? <span className="mono">{x.servers.join(', ')}</span> : <span className="muted-3">{t('api.tokens.allServers')}</span>}</td>
              <td className="nowrap">
                <When iso={x.expires_at} empty={t('api.tokens.never')} />
                {x.expired && <span className="tag tag-expired">{t('api.tokens.expired')}</span>}
              </td>
              <td className="nowrap">
                <When iso={x.last_used_at} empty={t('api.tokens.unused')} />
                {x.last_used_ip && <span className="muted-3 mono token-ip"> {x.last_used_ip}</span>}
              </td>
              <td className="admin-table-actions">
                <Button size="sm" variant="ghost" icon={<Trash2 size={14} />} onClick={() => setRevoking(x)} aria-label={t('api.tokens.revokeFor', { name: x.name })} title={t('api.tokens.revokeFor', { name: x.name })}>
                  {t('api.tokens.revoke')}
                </Button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {revoking && <RevokeDialog token={revoking} owner={owners} onClose={() => setRevoking(null)} />}
    </div>
  );
}

function RevokeDialog({ token, owner, onClose }: { token: ApiToken; owner?: boolean; onClose: () => void }) {
  const { t } = useTranslation();
  const { revoke } = useTokenMutations();
  const run = () =>
    revoke.mutate(token.id, {
      onSuccess: () => {
        toast('success', t('api.tokens.revoked', { name: token.name }));
        onClose();
      },
      onError: (err) => toast('error', errorText(err, t)),
    });
  return (
    <Dialog
      open
      onClose={onClose}
      title={t('api.tokens.revokeTitle')}
      width={460}
      footer={
        <>
          <Button onClick={onClose}>{t('common.cancel')}</Button>
          <Button variant="danger" icon={<Trash2 size={14} />} onClick={run} disabled={revoke.isPending} data-autofocus>
            {t('api.tokens.revoke')}
          </Button>
        </>
      }
    >
      <p>{owner ? t('api.tokens.revokeOther', { name: token.name, login: token.login }) : t('api.tokens.revokeText', { name: token.name })}</p>
    </Dialog>
  );
}
