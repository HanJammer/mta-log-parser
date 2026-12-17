import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type FocusEvent,
  type KeyboardEvent,
  type MouseEvent,
  type PointerEvent as ReactPointerEvent,
  type ReactElement,
} from 'react';
import { useTranslation } from 'react-i18next';
import { Cloud, Globe, Inbox, KeyRound, Maximize2, Minus, Plus, Send, Server, UserRound, type LucideIcon } from 'lucide-react';
import type { FlowEdge, FlowGraph as Graph, FlowNode } from '../../api/types';
import { layoutFlows, type FlowLayout, type PlacedEdge } from '../../lib/flowLayout';
import { Button } from '../../ui/primitives';
import { StatusIcon } from '../../ui/StatusBadge';
import {
  LABEL_SHARE,
  SERIES,
  edgeColour,
  edgeDash,
  edgeLabel,
  edgeWidth,
  failShare,
  isPseudo,
  nodeSubtitle,
  nodeTitle,
  series,
  statusSummary,
} from './flowVisual';

const PAD = 28;
const MIN_ZOOM = 0.4;
const MAX_ZOOM = 3;

const ICONS: Record<string, LucideIcon> = {
  server: Server,
  proxy: KeyRound,
  tenant: Cloud,
  'in:clients': UserRound,
  'in:other': Globe,
  'out:local': Inbox,
  'out:remote': Send,
};

type Target = { type: 'node' | 'edge'; id: string };
interface Tip {
  target: Target;
  x: number;
  y: number;
  below: boolean;
}

function clip(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max - 1)}…` : text;
}

/** Edges reachable from a node downstream and upstream (forward edges only, so loops do not take over). */
function pathEdges(layout: FlowLayout, target: Target): Set<string> {
  const keep = new Set<string>();
  const fwd = layout.edges.filter((e) => !e.back);
  const walk = (start: string, dir: 'down' | 'up') => {
    const seen = new Set([start]);
    const queue = [start];
    while (queue.length) {
      const id = queue.shift()!;
      for (const e of fwd) {
        const from = dir === 'down' ? e.source : e.target;
        const to = dir === 'down' ? e.target : e.source;
        if (from !== id) continue;
        keep.add(e.key);
        if (!seen.has(to)) {
          seen.add(to);
          queue.push(to);
        }
      }
    }
  };
  if (target.type === 'node') {
    walk(target.id, 'down');
    walk(target.id, 'up');
    for (const e of layout.edges) if (e.back && (e.source === target.id || e.target === target.id)) keep.add(e.key);
  } else {
    const e = layout.edges.find((x) => x.key === target.id);
    if (e) {
      keep.add(e.key);
      if (!e.back) {
        walk(e.target, 'down');
        walk(e.source, 'up');
      }
    }
  }
  return keep;
}

export interface FlowGraphProps {
  graph: Graph;
  onOpenNode: (n: FlowNode) => void;
  onOpenEdge: (e: FlowEdge) => void;
}

/** The interactive graph: layered SVG, hover/focus highlight with a tooltip, click to open the messages, zoom/pan. */
export function FlowGraph({ graph, onOpenNode, onOpenEdge }: FlowGraphProps) {
  const { t, i18n } = useTranslation();
  const nf = useMemo(() => new Intl.NumberFormat(i18n.language), [i18n.language]);
  const pf = useMemo(() => new Intl.NumberFormat(i18n.language, { style: 'percent', maximumFractionDigits: 0 }), [i18n.language]);
  const compact = useMemo(() => new Intl.NumberFormat(i18n.language, { notation: 'compact', maximumFractionDigits: 1 }), [i18n.language]);

  // layout: recomputed only when the structure changes, seeded with the previous one (no jumping nodes)
  const prevLayout = useRef<FlowLayout | null>(null);
  const layout = useMemo(() => {
    const next = layoutFlows(graph.nodes, graph.edges, prevLayout.current);
    return prevLayout.current && prevLayout.current.key === next.key ? prevLayout.current : next;
  }, [graph.nodes, graph.edges]);
  useEffect(() => {
    prevLayout.current = layout;
  }, [layout]);

  const stripeId = `flow-stripe-${useId().replace(/[^a-zA-Z0-9_-]/g, '')}`;
  const nodes = useMemo(() => new Map(graph.nodes.map((n) => [n.id, n])), [graph.nodes]);
  const edges = useMemo(() => new Map(graph.edges.map((e) => [`${e.source}→${e.target}`, e])), [graph.edges]);
  const maxCount = useMemo(() => Math.max(1, ...graph.edges.map((e) => e.count)), [graph.edges]);

  const [tip, setTip] = useState<Tip | null>(null);
  const [pinned, setPinned] = useState<Target | null>(null);
  const active = tip?.target ?? pinned;
  const lit = useMemo(() => (active ? pathEdges(layout, active) : null), [layout, active]);
  const litNodes = useMemo(() => {
    if (!lit || !active) return null;
    const s = new Set<string>(active.type === 'node' ? [active.id] : []);
    for (const e of layout.edges) if (lit.has(e.key)) s.add(e.source).add(e.target);
    return s;
  }, [lit, active, layout]);

  // zoom and pan (in the SVG's own units)
  const svgRef = useRef<SVGSVGElement>(null);
  const wrapRef = useRef<HTMLDivElement>(null);
  const [view, setView] = useState({ k: 1, x: 0, y: 0 });
  const vbW = layout.width + 2 * PAD;
  const vbH = layout.height + 2 * PAD;
  const toSvg = useCallback((clientX: number, clientY: number): [number, number] => {
    const svg = svgRef.current;
    const m = svg?.getScreenCTM();
    if (!svg || !m) return [0, 0];
    const p = new DOMPoint(clientX, clientY).matrixTransform(m.inverse());
    return [p.x, p.y];
  }, []);
  const zoomAt = useCallback((factor: number, at?: [number, number]) => {
    setView((v) => {
      const k = Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, v.k * factor));
      const [px, py] = at ?? [vbW / 2 - PAD, vbH / 2 - PAD];
      return { k, x: px - ((px - v.x) * k) / v.k, y: py - ((py - v.y) * k) / v.k };
    });
  }, [vbW, vbH]);
  useEffect(() => {
    const svg = svgRef.current;
    if (!svg) return;
    const onWheel = (ev: WheelEvent) => {
      if (!ev.ctrlKey && !ev.metaKey) return; // plain wheel scrolls the page
      ev.preventDefault();
      zoomAt(ev.deltaY < 0 ? 1.15 : 1 / 1.15, toSvg(ev.clientX, ev.clientY));
    };
    svg.addEventListener('wheel', onWheel, { passive: false });
    return () => svg.removeEventListener('wheel', onWheel);
  }, [zoomAt, toSvg]);
  const drag = useRef<{ id: number; from: [number, number]; view: typeof view } | null>(null);
  const onPanStart = (ev: ReactPointerEvent<SVGRectElement>) => {
    if (ev.button !== 0) return;
    ev.currentTarget.setPointerCapture(ev.pointerId);
    drag.current = { id: ev.pointerId, from: toSvg(ev.clientX, ev.clientY), view };
    setPinned(null);
  };
  const onPanMove = (ev: ReactPointerEvent<SVGRectElement>) => {
    const d = drag.current;
    if (!d || d.id !== ev.pointerId) return;
    const [x, y] = toSvg(ev.clientX, ev.clientY);
    setView({ ...d.view, x: d.view.x + x - d.from[0], y: d.view.y + y - d.from[1] });
  };
  const onPanEnd = () => {
    drag.current = null;
  };
  const onCanvasKey = (ev: KeyboardEvent<HTMLDivElement>) => {
    const step = 40;
    const keys: Record<string, () => void> = {
      '+': () => zoomAt(1.2),
      '=': () => zoomAt(1.2),
      '-': () => zoomAt(1 / 1.2),
      '0': () => setView({ k: 1, x: 0, y: 0 }),
      Escape: () => {
        setPinned(null);
        setTip(null);
      },
    };
    if (ev.target === ev.currentTarget || ev.target === svgRef.current) {
      Object.assign(keys, {
        ArrowLeft: () => setView((v) => ({ ...v, x: v.x + step })),
        ArrowRight: () => setView((v) => ({ ...v, x: v.x - step })),
        ArrowUp: () => setView((v) => ({ ...v, y: v.y + step })),
        ArrowDown: () => setView((v) => ({ ...v, y: v.y - step })),
      });
    }
    const fn = keys[ev.key];
    if (fn) {
      ev.preventDefault();
      fn();
    }
  };

  const showTip = (target: Target, el: Element) => {
    const wrap = wrapRef.current?.getBoundingClientRect();
    const box = el.getBoundingClientRect();
    if (!wrap) return;
    const below = box.top - wrap.top < 150;
    setTip({ target, x: box.left + box.width / 2 - wrap.left, y: below ? box.bottom - wrap.top : box.top - wrap.top, below });
  };
  const hideTip = () => setTip(null);
  const activate = (ev: KeyboardEvent, fn: () => void) => {
    if (ev.key === 'Enter' || ev.key === ' ') {
      ev.preventDefault();
      fn();
    }
  };

  const nodeAria = (n: FlowNode) =>
    t('flows.nodeAria', {
      name: nodeTitle(n, t),
      kind: nodeSubtitle(n, t),
      count: n.count,
      n: nf.format(n.count),
      list: statusSummary(n.statuses, t, nf),
    });
  const edgeAria = (e: FlowEdge) =>
    t('flows.edgeAria', {
      name: edgeLabel(e, nodes, t),
      count: e.count,
      n: nf.format(e.count),
      list: statusSummary(e.statuses, t, nf),
      failed: pf.format(failShare(e.statuses, e.count)),
    });

  const renderEdge = (pe: PlacedEdge): ReactElement | null => {
    const e = edges.get(pe.key);
    if (!e) return null;
    const share = failShare(e.statuses, e.count);
    const dim = lit ? !lit.has(pe.key) : false;
    const width = edgeWidth(e.count, maxCount);
    return (
      <g
        key={pe.key}
        className={`flow-edge${dim ? ' is-dim' : ''}${pe.back ? ' is-back' : ''}${lit && !dim ? ' is-lit' : ''}`}
        tabIndex={0}
        role="link"
        aria-label={`${edgeAria(e)} ${t('flows.openHint')}`}
        onMouseEnter={(ev) => showTip({ type: 'edge', id: pe.key }, ev.currentTarget)}
        onMouseLeave={hideTip}
        onFocus={(ev) => showTip({ type: 'edge', id: pe.key }, ev.currentTarget)}
        onBlur={hideTip}
        onClick={() => onOpenEdge(e)}
        onKeyDown={(ev) => activate(ev, () => onOpenEdge(e))}
      >
        <path d={pe.d} className="flow-edge-halo" style={{ strokeWidth: width + 6 }} />
        <path
          d={pe.d}
          className="flow-edge-line"
          style={{ strokeWidth: width, stroke: edgeColour(share) }}
          strokeDasharray={edgeDash(share)}
        />
        <path d={pe.d} className="flow-edge-hit" style={{ strokeWidth: Math.max(14, width + 8) }} />
      </g>
    );
  };

  // percentage labels of edges with failures; busier edges first, a label that would cover another one is left out
  const labels = useMemo(() => {
    const out: Array<{ key: string; x: number; y: number; text: string }> = [];
    const cand = layout.edges
      .map((pe) => ({ pe, e: edges.get(pe.key) }))
      .filter((x): x is { pe: PlacedEdge; e: FlowEdge } => !!x.e && failShare(x.e.statuses, x.e.count) >= LABEL_SHARE)
      .sort((a, b) => b.e.count - a.e.count);
    for (const { pe, e } of cand) {
      const [x, y] = pe.mid;
      if (out.some((o) => Math.abs(o.x - x) < 50 && Math.abs(o.y - y) < 24)) continue;
      out.push({ key: pe.key, x, y, text: pf.format(failShare(e.statuses, e.count)) });
    }
    return out;
  }, [layout, edges, pf]);

  const renderNode = (n: FlowNode): ReactElement | null => {
    const p = layout.nodes[n.id];
    if (!p) return null;
    const pseudo = isPseudo(n);
    const Icon = ICONS[pseudo ? n.id : n.kind] ?? Server;
    const dim = litNodes ? !litNodes.has(n.id) : false;
    const s = series(n.statuses);
    const total = Math.max(1, n.count);
    const barW = p.w - 24;
    let acc = 0;
    const handlers = {
      onMouseEnter: (ev: MouseEvent<SVGGElement>) => showTip({ type: 'node', id: n.id }, ev.currentTarget),
      onMouseLeave: hideTip,
      onFocus: (ev: FocusEvent<SVGGElement>) => showTip({ type: 'node', id: n.id }, ev.currentTarget),
      onBlur: hideTip,
    };
    return (
      <g
        key={n.id}
        className={`flow-node kind-${n.kind}${dim ? ' is-dim' : ''}${active?.type === 'node' && active.id === n.id ? ' is-active' : ''}`}
        transform={`translate(${p.x},${p.y})`}
        tabIndex={0}
        role={pseudo ? 'button' : 'link'}
        aria-label={nodeAria(n) + (pseudo ? ` ${t('flows.pinHint')}` : ` ${t('flows.openHint')}`)}
        aria-pressed={pseudo ? pinned?.id === n.id : undefined}
        {...handlers}
        onClick={() => (pseudo ? setPinned((x) => (x?.id === n.id ? null : { type: 'node', id: n.id })) : onOpenNode(n))}
        onKeyDown={(ev) => activate(ev, () => (pseudo ? setPinned((x) => (x?.id === n.id ? null : { type: 'node', id: n.id })) : onOpenNode(n)))}
      >
        <rect className="flow-node-box" width={p.w} height={p.h} rx={pseudo ? 3 : 7} />
        {pseudo && <rect className="flow-node-stripe" x={0} y={0} width={p.w} height={5} style={{ fill: `url(#${stripeId})` }} />}
        <Icon x={12} y={pseudo ? 15 : 12} width={16} height={16} className="flow-node-icon" aria-hidden="true" />
        <text x={34} y={pseudo ? 28 : 25} className={pseudo ? 'flow-node-title' : 'flow-node-title mono'}>
          {clip(nodeTitle(n, t), 17)}
        </text>
        <text x={12} y={pseudo ? 46 : 43} className="flow-node-sub">
          {clip(nodeSubtitle(n, t), 26)}
        </text>
        <text x={p.w - 12} y={pseudo ? 28 : 25} textAnchor="end" className="flow-node-count">
          {compact.format(n.count)}
        </text>
        {!pseudo && (
          <g transform={`translate(12,${p.h - 13})`} aria-hidden="true">
            <rect className="flow-node-track" width={barW} height={5} rx={2.5} />
            {SERIES.map((k) => {
              const w = (s[k] / total) * barW;
              const x = acc;
              acc += w;
              return w > 0 ? <rect key={k} className={`flow-node-seg seg-${k}`} style={{ x, width: w }} height={5} /> : null;
            })}
          </g>
        )}
      </g>
    );
  };

  const tipNode = tip?.target.type === 'node' ? nodes.get(tip.target.id) : undefined;
  const tipEdge = tip?.target.type === 'edge' ? edges.get(tip.target.id) : undefined;
  const tipStatuses = tipNode?.statuses ?? tipEdge?.statuses ?? {};
  const tipCount = tipNode?.count ?? tipEdge?.count ?? 0;

  return (
    <div className="flowgraph" ref={wrapRef}>
      <div className="flowgraph-tools">
        <span className="flowgraph-hint muted-3">{t('flows.zoomHint')}</span>
        <Button variant="ghost" size="sm" icon={<Minus size={14} />} onClick={() => zoomAt(1 / 1.25)} aria-label={t('flows.zoomOut')} title={t('flows.zoomOut')} />
        <span className="flowgraph-zoom" aria-live="polite">
          {pf.format(view.k)}
        </span>
        <Button variant="ghost" size="sm" icon={<Plus size={14} />} onClick={() => zoomAt(1.25)} aria-label={t('flows.zoomIn')} title={t('flows.zoomIn')} />
        <Button variant="ghost" size="sm" icon={<Maximize2 size={14} />} onClick={() => setView({ k: 1, x: 0, y: 0 })} aria-label={t('flows.fit')} title={t('flows.fit')} />
      </div>
      {/* the canvas is focusable for zoom/pan keys; nodes and edges are focusable inside it */}
      {/* eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex */}
      <div className="flowgraph-canvas" tabIndex={0} onKeyDown={onCanvasKey} aria-label={t('flows.canvasAria')} role="group">
        <svg
          ref={svgRef}
          viewBox={`${-PAD} ${-PAD} ${vbW} ${vbH}`}
          style={{ aspectRatio: `${vbW} / ${vbH}`, minWidth: Math.round(vbW * 0.72) }}
          className="flowgraph-svg"
          preserveAspectRatio="xMidYMid meet"
        >
          <defs>
            {/* the air-mail stripe marks mail entering and leaving the logged systems */}
            <pattern id={stripeId} width="15" height="15" patternUnits="userSpaceOnUse" patternTransform="rotate(-45)">
              <rect width="5" height="15" style={{ fill: 'var(--airmail-red)' }} />
              <rect x="7.5" width="5" height="15" style={{ fill: 'var(--airmail-blue)' }} />
            </pattern>
          </defs>
          <rect
            className="flowgraph-bg"
            x={-PAD}
            y={-PAD}
            width={vbW}
            height={vbH}
            onPointerDown={onPanStart}
            onPointerMove={onPanMove}
            onPointerUp={onPanEnd}
            onPointerCancel={onPanEnd}
          />
          <g transform={`translate(${view.x},${view.y}) scale(${view.k})`}>
            <g className="flow-edges">{layout.edges.map(renderEdge)}</g>
            <g className="flow-labels" aria-hidden="true">
              {labels.map((l) => (
                <g key={l.key} className={`flow-edge-label${lit && !lit.has(l.key) ? ' is-dim' : ''}`} transform={`translate(${l.x},${l.y})`}>
                  <rect x={-22} y={-10} width={44} height={20} rx={10} />
                  <text y={4} textAnchor="middle">
                    {l.text}
                  </text>
                </g>
              ))}
            </g>
            <g className="flow-nodes">{graph.nodes.map(renderNode)}</g>
          </g>
        </svg>
      </div>
      {tip && (tipNode || tipEdge) && (
        <div className={`chart-tip flow-tip${tip.below ? ' is-below' : ''}`} style={{ left: tip.x, top: tip.y }} aria-hidden="true">
          <div className="chart-tip-title">{tipNode ? nodeTitle(tipNode, t) : edgeLabel(tipEdge!, nodes, t)}</div>
          <div className="flow-tip-sub muted-3">
            {tipNode
              ? nodeSubtitle(tipNode, t)
              : t('flows.failedShare', { pct: pf.format(failShare(tipEdge!.statuses, tipEdge!.count)) })}
          </div>
          {Object.entries(tipStatuses)
            .sort((a, b) => b[1] - a[1])
            .map(([k, v]) => (
              <div key={k} className="chart-tip-row">
                <StatusIcon code={k} size={12} />
                <span>{t(`status.${k}`, { defaultValue: k })}</span>
                <span className="chart-tip-val">{nf.format(v)}</span>
              </div>
            ))}
          {tipNode && Object.keys(tipNode.services).length > 1 && (
            <div className="flow-tip-services muted-3">
              {Object.entries(tipNode.services)
                .sort((a, b) => b[1] - a[1])
                .map(([k, v]) => `${k} ${nf.format(v)}`)
                .join(', ')}
            </div>
          )}
          <div className="chart-tip-row chart-tip-total">
            <span>{tipNode && !isPseudo(tipNode) ? t('flows.entries') : t('flows.messages')}</span>
            <span className="chart-tip-val">{nf.format(tipCount)}</span>
          </div>
          {((tipNode && !isPseudo(tipNode)) || tipEdge) && <div className="flow-tip-hint muted-3">{t('flows.clickHint')}</div>}
        </div>
      )}
    </div>
  );
}
