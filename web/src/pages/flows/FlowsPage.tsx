import { useCallback, useEffect, useMemo } from 'react';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { RefreshCw, TriangleAlert, Waypoints } from 'lucide-react';
import { useFlows } from '../../api/hooks';
import type { FlowEdge, FlowGraph as Graph, FlowNode } from '../../api/types';
import { toSearchParams, type Filters } from '../../lib/filters';
import { formatTime } from '../../lib/format';
import { usePrefs } from '../../lib/prefs';
import { useListState } from '../../lib/useListState';
import { errorText } from '../../lib/errors';
import { refreshLabel } from '../../shell/SettingsDialog';
import { Button, Empty, Spinner } from '../../ui/primitives';
import { StatusIcon } from '../../ui/StatusBadge';
import { ActiveFilters } from '../messages/ActiveFilters';
import { HostPicker, RangePicker, StatusChips } from '../messages/FilterBar';
import { Panel } from '../stats/StatsPage';
import { FlowGraph } from './FlowGraph';
import { edgeColour, edgeDash, edgeLabel, failShare, filtersFor, nodeTitle } from './flowVisual';

/** Mail flows: log sources as nodes, the mail between them as edges; live with the list's auto-refresh. */
export function FlowsPage() {
  const { t, i18n } = useTranslation();
  const navigate = useNavigate();
  const { state, setFilters } = useListState();
  const { defaultRange, refresh, timeZone } = usePrefs();
  const f = state.filters;
  const q = useFlows(f, refresh);
  const nf = new Intl.NumberFormat(i18n.language);

  useEffect(() => {
    document.title = `${t('nav.flows')} · ${t('app.title')}`;
  }, [t]);

  const open = useCallback(
    (next: Filters | null) => {
      if (!next) return;
      const qs = toSearchParams({ filters: next, page: 1, order: state.order, dir: state.dir }, { defaultRange }).toString();
      navigate({ pathname: '/', search: qs ? `?${qs}` : '' });
    },
    [navigate, state.order, state.dir, defaultRange],
  );
  const g = q.data;
  const nodes = useMemo(() => new Map((g?.nodes ?? []).map((n) => [n.id, n])), [g]);
  const onOpenNode = useCallback((n: FlowNode) => open(filtersFor(f, [n])), [open, f]);
  const onOpenEdge = useCallback((e: FlowEdge) => open(filtersFor(f, [nodes.get(e.source), nodes.get(e.target)])), [open, f, nodes]);
  const sources = (g?.nodes ?? []).filter((n) => n.kind !== 'origin' && n.kind !== 'destination').length;

  return (
    <div className="page-stats page-flows">
      <section className="filterbar" aria-label={t('filters.title')}>
        <div className="filterbar-row">
          <RangePicker filters={f} setFilters={setFilters} />
          <HostPicker filters={f} setFilters={setFilters} />
          <StatusChips filters={f} setFilters={setFilters} />
        </div>
        <ActiveFilters filters={f} setFilters={setFilters} />
      </section>

      <div className="stats">
        <Panel
          title={t('flows.title')}
          className="panel-flows"
          sub={g ? t('flows.summary', { count: g.docs, n: nf.format(g.docs), sources, threads: nf.format(g.threads) }) : t('flows.lead')}
          tools={
            <div className="flows-live">
              <span className="muted-3" aria-live="polite">
                {q.isFetching ? <Spinner size={12} /> : null}{' '}
                {q.dataUpdatedAt ? t('flows.updated', { time: formatTime(new Date(q.dataUpdatedAt).toISOString(), timeZone) }) : null}
              </span>
              <span className="muted-3">{t('flows.autoRefresh', { value: refreshLabel(t, refresh) })}</span>
              <Button variant="ghost" size="sm" icon={<RefreshCw size={13} />} onClick={() => void q.refetch()} disabled={q.isFetching}>
                {t('flows.refresh')}
              </Button>
            </div>
          }
        >
          {g?.capped && (
            <p className="flows-capped" role="status">
              <TriangleAlert size={14} aria-hidden="true" />
              {t('flows.capped', { n: nf.format(g.docs), from: g.range.from ? formatTime(g.range.from, timeZone, false) : '—' })}
            </p>
          )}
          {q.isPending ? (
            <div className="panel-loading">
              <Spinner size={16} label={t('common.loading')} />
            </div>
          ) : q.isError ? (
            <p className="error-text">{errorText(q.error, t)}</p>
          ) : !g || g.nodes.length === 0 ? (
            <Empty icon={<Waypoints size={22} />} title={t('flows.emptyTitle')}>
              {t('flows.emptyBody')}
            </Empty>
          ) : (
            <>
              <FlowGraph graph={g} onOpenNode={onOpenNode} onOpenEdge={onOpenEdge} />
              <Legend />
              <p className="flows-note muted-3">{t('flows.note')}</p>
            </>
          )}
        </Panel>
        {g && g.edges.length > 0 && <FlowTable graph={g} nodes={nodes} onOpenEdge={onOpenEdge} />}
      </div>
    </div>
  );
}

function Legend() {
  const { t } = useTranslation();
  const sample = (share: number, label: string) => (
    <li>
      <svg width="34" height="10" aria-hidden="true">
        <path d="M1,5 H33" style={{ stroke: edgeColour(share), strokeWidth: 4 }} strokeDasharray={edgeDash(share)} />
      </svg>
      <span>{label}</span>
    </li>
  );
  return (
    <ul className="legend legend-inline flows-legend" aria-label={t('flows.legend.title')}>
      <li>
        <svg width="34" height="14" aria-hidden="true">
          <path d="M1,4 H33" style={{ stroke: 'var(--ink-3)', strokeWidth: 1.5 }} />
          <path d="M1,10 H33" style={{ stroke: 'var(--ink-3)', strokeWidth: 6 }} />
        </svg>
        <span>{t('flows.legend.width')}</span>
      </li>
      {sample(0, t('flows.legend.ok'))}
      {sample(0.1, t('flows.legend.some'))}
      {sample(0.3, t('flows.legend.many'))}
      {sample(0.6, t('flows.legend.most'))}
      <li>
        <span className="flows-legend-pill" aria-hidden="true">
          12 %
        </span>
        <span>{t('flows.legend.label')}</span>
      </li>
      <li>
        <span className="flows-legend-stripe" aria-hidden="true" />
        <span>{t('flows.legend.pseudo')}</span>
      </li>
    </ul>
  );
}

/** The same edges as a table: exact numbers, sortable by reading, usable without the graph. */
function FlowTable({ graph, nodes, onOpenEdge }: { graph: Graph; nodes: Map<string, FlowNode>; onOpenEdge: (e: FlowEdge) => void }) {
  const { t, i18n } = useTranslation();
  const nf = new Intl.NumberFormat(i18n.language);
  const pf = new Intl.NumberFormat(i18n.language, { style: 'percent', maximumFractionDigits: 1 });
  const rows = [...graph.edges].sort((a, b) => b.count - a.count);
  const codes = ['sent', 'deferred', 'bounced', 'reject', 'quarantined', 'unknown'].filter((c) => graph.edges.some((e) => e.statuses[c]));
  const name = (id: string) => {
    const n = nodes.get(id);
    return n ? nodeTitle(n, t) : id;
  };
  return (
    <Panel title={t('flows.tableTitle')} className="panel-flows-table">
      <div className="flows-table-scroll">
        <table className="htable">
          <thead>
            <tr>
              <th>{t('flows.from')}</th>
              <th>{t('flows.to')}</th>
              <th className="is-right">{t('flows.messages')}</th>
              <th className="is-right">{t('flows.failed')}</th>
              {codes.map((c) => (
                <th key={c} className="is-right">
                  <span className="th-status">
                    <StatusIcon code={c} size={12} />
                    <span className="hide-md">{t(`status.${c}`)}</span>
                  </span>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((e) => {
              const share = failShare(e.statuses, e.count);
              return (
                <tr key={`${e.source}>${e.target}`}>
                  <td>{name(e.source)}</td>
                  <td>
                    <button type="button" className="linkish" onClick={() => onOpenEdge(e)} title={t('flows.openEdge', { name: edgeLabel(e, nodes, t) })}>
                      {name(e.target)}
                    </button>
                  </td>
                  <td className="is-right strong">{nf.format(e.count)}</td>
                  <td className="is-right">
                    <span className="flows-share" style={{ borderColor: edgeColour(share) }}>
                      {pf.format(share)}
                    </span>
                  </td>
                  {codes.map((c) => (
                    <td key={c} className="is-right">
                      {e.statuses[c] ? nf.format(e.statuses[c]) : ''}
                    </td>
                  ))}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </Panel>
  );
}
