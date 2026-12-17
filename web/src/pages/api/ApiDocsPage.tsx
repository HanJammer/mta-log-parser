import { useEffect, useId, useMemo, useState, type FormEvent } from 'react';
import { Link } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { KeyRound, Play } from 'lucide-react';
import { api, tryRequest, type TryResult } from '../../api/client';
import { errorText } from '../../lib/errors';
import { Button, Empty, Input, Spinner } from '../../ui/primitives';
import { appUrl, CopyLine } from './TokenParts';
import '../../styles/api.css';

// --- the parts of OpenAPI 3.1 this page reads ----------------------------------------------------------------------

interface Schema {
  $ref?: string;
  type?: string | string[];
  format?: string;
  enum?: unknown[];
  const?: unknown;
  default?: unknown;
  minimum?: number;
  maximum?: number;
  description?: string;
  properties?: Record<string, Schema>;
  required?: string[];
  items?: Schema;
  additionalProperties?: boolean | Schema;
}
interface Param {
  name: string;
  in: 'query' | 'path';
  description?: string;
  required?: boolean;
  schema: Schema;
  example?: unknown;
  'x-mlp-filter'?: boolean;
}
interface Operation {
  operationId: string;
  tags: string[];
  summary: string;
  description?: string;
  parameters: Param[];
  responses: Record<string, { $ref?: string; description?: string; content?: Record<string, { schema: Schema }> }>;
  security?: unknown[];
}
interface Spec {
  info: { title: string; version: string; description?: string };
  servers?: Array<{ url: string }>;
  tags?: Array<{ name: string; description?: string }>;
  paths: Record<string, { get: Operation }>;
  components: { schemas: Record<string, Schema>; responses: Record<string, { description: string }> };
}

interface Endpoint {
  path: string;
  op: Operation;
}

function resolve(spec: Spec, s: Schema | undefined): Schema {
  let cur = s ?? {};
  for (let i = 0; i < 5 && cur.$ref; i++) cur = spec.components.schemas[cur.$ref.split('/').pop() ?? ''] ?? {};
  return cur;
}

function typeLabel(spec: Spec, s: Schema | undefined): string {
  const r = resolve(spec, s);
  const name = s?.$ref?.split('/').pop();
  const base = Array.isArray(r.type) ? r.type.join(' | ') : (r.type ?? (r.properties ? 'object' : 'any'));
  if (base === 'array' && r.items) return `${typeLabel(spec, r.items)}[]`;
  return name ? `${name}` : r.format ? `${base} (${r.format})` : base;
}

/** API documentation (2.10): rendered from /api/v1/openapi.json, with "try it" that keeps the token in memory. */
export default function ApiDocsPage() {
  const { t } = useTranslation();
  const q = useQuery({ queryKey: ['openapi'], queryFn: () => api.get<Spec>('/v1/openapi.json'), staleTime: Infinity, retry: false });
  // the token lives in this component only: never in localStorage, gone when the page is left
  const [token, setToken] = useState('');

  useEffect(() => {
    document.title = `${t('apiDocs.title')} · ${t('app.title')}`;
  }, [t]);

  const groups = useMemo(() => {
    const spec = q.data;
    if (!spec) return [];
    const byTag = new Map<string, Endpoint[]>();
    for (const [path, item] of Object.entries(spec.paths)) {
      const tag = item.get.tags[0] ?? 'other';
      byTag.set(tag, [...(byTag.get(tag) ?? []), { path, op: item.get }]);
    }
    const order = (spec.tags ?? []).map((x) => x.name);
    return [...byTag.entries()].sort((a, b) => order.indexOf(a[0]) - order.indexOf(b[0]));
  }, [q.data]);

  if (q.isPending) {
    return (
      <div className="page-apidocs">
        <div className="panel-loading">
          <Spinner size={18} label={t('common.loading')} />
        </div>
      </div>
    );
  }
  if (q.isError) {
    return (
      <div className="page-apidocs">
        <Empty title={t('errors.loadFailed')}>{errorText(q.error, t)}</Empty>
      </div>
    );
  }
  const spec = q.data;

  return (
    <div className="page-apidocs">
      <div className="page-head">
        <div>
          <h1>{t('apiDocs.title')}</h1>
          <p className="muted-2">{t('apiDocs.lead')}</p>
        </div>
        <Link to="/tokens" className="btn btn-default btn-md">
          <KeyRound size={15} aria-hidden="true" />
          <span className="btn-label">{t('api.tokens.title')}</span>
        </Link>
      </div>
      <div className="apidocs">
        <nav className="apidocs-rail" aria-label={t('apiDocs.endpoints')}>
          {groups.map(([tag, eps]) => (
            <div key={tag} className="apidocs-rail-group">
              <h2 className="apidocs-rail-tag">{t(`apiDocs.tag.${tag}`, { defaultValue: tag })}</h2>
              <ul>
                {eps.map((e) => (
                  <li key={e.path}>
                    <a href={`#op-${e.op.operationId}`} className="apidocs-rail-link">
                      <span className="mono">{e.path.replace(/^\/api\/v1/, '')}</span>
                    </a>
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </nav>
        <div className="apidocs-main">
          <section className="panel apidocs-intro" aria-labelledby="apidocs-basics">
            <h2 id="apidocs-basics">{t('apiDocs.basics')}</h2>
            <p>{t('apiDocs.auth')}</p>
            <p>{t('apiDocs.filters')}</p>
            <CopyLine text={appUrl('/api/v1/openapi.json')} label="openapi.json" />
            <div className="apidocs-token">
              <label htmlFor="apidocs-token" className="field-label">
                {t('apiDocs.token')}
              </label>
              <Input
                id="apidocs-token"
                type="password"
                value={token}
                onChange={(e) => setToken(e.target.value.trim())}
                autoComplete="off"
                spellCheck={false}
                placeholder="mlp_…"
                className="mono"
                aria-describedby="apidocs-token-hint"
              />
              <span id="apidocs-token-hint" className="field-hint">
                {t('apiDocs.tokenHint')}
              </span>
            </div>
          </section>
          {groups.map(([tag, eps]) => (
            <section key={tag} className="apidocs-group" aria-labelledby={`tag-${tag}`}>
              <h2 id={`tag-${tag}`} className="apidocs-tag">
                {t(`apiDocs.tag.${tag}`, { defaultValue: tag })}
              </h2>
              {eps.map((e) => (
                <EndpointView key={e.path} spec={spec} endpoint={e} token={token} />
              ))}
            </section>
          ))}
        </div>
      </div>
    </div>
  );
}

function EndpointView({ spec, endpoint, token }: { spec: Spec; endpoint: Endpoint; token: string }) {
  const { t } = useTranslation();
  const { op, path } = endpoint;
  const params = op.parameters.filter((p) => !p['x-mlp-filter']);
  const filters = op.parameters.filter((p) => p['x-mlp-filter']);
  const ok = op.responses['200']?.content?.['application/json']?.schema;
  const errors = Object.entries(op.responses).filter(([code]) => code !== '200');
  return (
    <article className="panel apidocs-op" id={`op-${op.operationId}`} aria-labelledby={`h-${op.operationId}`}>
      <header className="apidocs-op-head">
        <span className="apidocs-method">GET</span>
        <code className="apidocs-path">{path}</code>
      </header>
      <h3 id={`h-${op.operationId}`} className="apidocs-summary">
        {op.summary}
      </h3>
      {op.description && <p className="apidocs-desc">{op.description}</p>}
      {op.security && op.security.length === 0 && <p className="tag tag-quiet apidocs-public">{t('apiDocs.noToken')}</p>}
      {params.length > 0 && (
        <>
          <h4>{t('apiDocs.parameters')}</h4>
          <ParamTable spec={spec} params={params} />
        </>
      )}
      {filters.length > 0 && (
        <details className="apidocs-filters">
          <summary>{t('apiDocs.filterParams', { count: filters.length })}</summary>
          <ParamTable spec={spec} params={filters} />
        </details>
      )}
      <h4>{t('apiDocs.response')}</h4>
      {ok && <SchemaView spec={spec} schema={ok} />}
      {errors.length > 0 && (
        <p className="apidocs-errors muted-2">
          {t('apiDocs.errors')}{' '}
          {errors.map(([code, r]) => (
            <span key={code} className="apidocs-error" title={spec.components.responses[r.$ref?.split('/').pop() ?? '']?.description ?? r.description}>
              {code}
            </span>
          ))}
        </p>
      )}
      <TryIt path={path} params={params} hasFilters={filters.length > 0} token={token} needsToken={!(op.security && op.security.length === 0)} />
    </article>
  );
}

function ParamTable({ spec, params }: { spec: Spec; params: Param[] }) {
  const { t } = useTranslation();
  return (
    <div className="admin-table-wrap">
      <table className="admin-table apidocs-params">
        <thead>
          <tr>
            <th scope="col">{t('apiDocs.col.name')}</th>
            <th scope="col">{t('apiDocs.col.type')}</th>
            <th scope="col">{t('apiDocs.col.description')}</th>
          </tr>
        </thead>
        <tbody>
          {params.map((p) => (
            <tr key={p.name}>
              <th scope="row" className="mono">
                {p.name}
                {p.in === 'path' && <span className="tag tag-quiet">{t('apiDocs.inPath')}</span>}
              </th>
              <td className="mono apidocs-type">
                {typeLabel(spec, p.schema)}
                {p.schema.enum && <span className="apidocs-enum">{p.schema.enum.map(String).join(' | ')}</span>}
                {p.schema.default !== undefined && <span className="apidocs-default">= {String(p.schema.default)}</span>}
              </td>
              <td>{p.description}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** A response schema as a nested list of fields ($refs resolved, a few levels deep). */
function SchemaView({ spec, schema, depth = 0 }: { spec: Spec; schema: Schema; depth?: number }) {
  const r = resolve(spec, schema);
  const target = r.type === 'array' && r.items ? resolve(spec, r.items) : r;
  const props = target.properties;
  if (!props || depth > 3) {
    return <code className="mono apidocs-type">{typeLabel(spec, schema)}</code>;
  }
  return (
    <ul className="apidocs-schema">
      {Object.entries(props).map(([name, s]) => {
        const sub = resolve(spec, s);
        const inner = sub.type === 'array' && sub.items ? resolve(spec, sub.items) : sub;
        return (
          <li key={name}>
            <span className="mono apidocs-field">{name}</span> <span className="mono apidocs-type">{typeLabel(spec, s)}</span>
            {sub.enum && <span className="mono apidocs-enum"> {sub.enum.map(String).join(' | ')}</span>}
            {(s.description ?? sub.description) && <span className="apidocs-field-desc"> {s.description ?? sub.description}</span>}
            {inner.properties && depth < 3 && <SchemaView spec={spec} schema={s} depth={depth + 1} />}
          </li>
        );
      })}
    </ul>
  );
}

function TryIt({ path, params, hasFilters, token, needsToken }: { path: string; params: Param[]; hasFilters: boolean; token: string; needsToken: boolean }) {
  const { t } = useTranslation();
  const id = useId();
  const [values, setValues] = useState<Record<string, string>>(() =>
    Object.fromEntries(params.map((p) => [p.name, p.in === 'path' ? '' : p.example !== undefined ? String(p.example) : ''])),
  );
  const [extra, setExtra] = useState(hasFilters ? 'timestamp__gt=' + new Date(Date.now() - 24 * 3600e3).toISOString().slice(0, 19) + 'Z' : '');
  const [result, setResult] = useState<TryResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const build = () => {
    let p = path.replace(/^\/api/, '');
    const query: Record<string, string> = {};
    for (const param of params) {
      const v = (values[param.name] ?? '').trim();
      if (param.in === 'path') p = p.replace(`{${param.name}}`, encodeURIComponent(v));
      else if (v) query[param.name] = v;
    }
    for (const [k, v] of new URLSearchParams(extra.trim())) if (k) query[k] = v;
    return { p, query };
  };
  const { p, query } = build();
  const qs = new URLSearchParams(query).toString();
  const url = appUrl('/api' + p) + (qs ? `?${qs}` : '');
  const curl = `curl -H "Authorization: Bearer $MLP_TOKEN" '${url}'`;
  const missingPath = params.some((x) => x.in === 'path' && !(values[x.name] ?? '').trim());

  const send = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      setResult(await tryRequest(p, query, needsToken ? token : ''));
    } catch (err) {
      setResult(null);
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  let body = result?.body ?? '';
  try {
    body = JSON.stringify(JSON.parse(body), null, 2);
  } catch {
    /* not JSON: shown as it is */
  }
  const cut = body.length > 100_000;

  return (
    <details className="apidocs-try">
      <summary>{t('apiDocs.tryIt')}</summary>
      <form onSubmit={(e) => void send(e)} className="apidocs-try-form">
        {params.map((param) => (
          <label key={param.name} className="apidocs-try-field">
            <span className="mono">{param.name}</span>
            <Input value={values[param.name] ?? ''} onChange={(e) => setValues({ ...values, [param.name]: e.target.value })} className="mono" spellCheck={false} required={param.in === 'path'} />
          </label>
        ))}
        {hasFilters && (
          <label className="apidocs-try-field apidocs-try-extra">
            <span>{t('apiDocs.extraQuery')}</span>
            <Input value={extra} onChange={(e) => setExtra(e.target.value)} className="mono" spellCheck={false} placeholder="mail_to=example.org&status.code__eq=deferred" aria-describedby={`${id}-hint`} />
            <span id={`${id}-hint`} className="field-hint">
              {t('apiDocs.extraHint')}
            </span>
          </label>
        )}
        <div className="apidocs-try-actions">
          <Button type="submit" variant="primary" size="sm" icon={busy ? <Spinner size={13} /> : <Play size={14} />} disabled={busy || missingPath || (needsToken && !token)}>
            {t('apiDocs.send')}
          </Button>
          {needsToken && !token && <span className="muted-2">{t('apiDocs.needToken')}</span>}
        </div>
        <CopyLine text={curl} label="curl" />
      </form>
      {error && (
        <p className="error-text" role="alert">
          {error}
        </p>
      )}
      {result && (
        <div className="apidocs-result" aria-live="polite">
          <p className={`apidocs-status ${result.status < 300 ? 'is-ok' : 'is-err'}`}>
            <strong>{result.status}</strong> {result.statusText} <span className="muted-2">· {result.ms} ms</span>
          </p>
          <pre className="apidocs-body" tabIndex={0} aria-label={t('apiDocs.response')}>
            {cut ? body.slice(0, 100_000) + '\n…' : body}
          </pre>
        </div>
      )}
    </details>
  );
}
