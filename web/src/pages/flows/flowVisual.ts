/** Visual encoding and texts of the flows graph (shared by the graph, its tooltip, the legend and the table). */
import type { TFunction } from 'i18next';
import type { FlowEdge, FlowNode } from '../../api/types';
import { withTextFilter, type Filters } from '../../lib/filters';

/** Statuses that count as "not delivered" for the colour and dash of an edge. */
export const FAILURES = ['deferred', 'bounced', 'reject', 'quarantined'] as const;
export const SERIES = ['sent', 'deferred', 'bounced', 'reject', 'other'] as const;
export type Series = (typeof SERIES)[number];

export function failShare(statuses: Record<string, number>, count: number): number {
  if (!count) return 0;
  return FAILURES.reduce((s, k) => s + (statuses[k] ?? 0), 0) / count;
}

/** sent / deferred / bounced / reject (+ quarantined) / other, as in the statistics page */
export function series(statuses: Record<string, number>): Record<Series, number> {
  const out: Record<Series, number> = { sent: 0, deferred: 0, bounced: 0, reject: 0, other: 0 };
  for (const [k, n] of Object.entries(statuses)) {
    if (k === 'quarantined') out.reject += n;
    else if (k === 'sent' || k === 'deferred' || k === 'bounced' || k === 'reject') out[k] += n;
    else out.other += n;
  }
  return out;
}

/**
 * Edge colour on a three-stop scale of the status marks: sent (green) to deferred (amber) at a quarter of the messages
 * not delivered, to bounced (vermilion) when all of them failed. The square root makes small shares visible (5 % is
 * already warmer). Uses the theme tokens, so it follows light/dark.
 */
export function edgeColour(share: number): string {
  if (share <= 0) return 'var(--st-sent-mark)';
  const t = Math.min(1, Math.sqrt(share));
  if (t <= 0.5) return `color-mix(in oklch, var(--st-deferred-mark) ${Math.round(t * 200)}%, var(--st-sent-mark))`;
  return `color-mix(in oklch, var(--st-bounced-mark) ${Math.round((t - 0.5) * 200)}%, var(--st-deferred-mark))`;
}

/** Second, colour-independent channel: dashes for edges with many failures. */
export function edgeDash(share: number): string | undefined {
  if (share >= 0.5) return '3 4';
  if (share >= 0.25) return '12 5';
  return undefined;
}

/** Edges with at least this share not delivered get a percentage label */
export const LABEL_SHARE = 0.05;

export function edgeWidth(count: number, max: number): number {
  return 1.5 + 18 * Math.sqrt(count / Math.max(1, max));
}

export function nodeTitle(n: FlowNode, t: TFunction): string {
  if (n.kind === 'origin' || n.kind === 'destination') return t(`flows.pseudo.${n.id.replace(':', '_')}`);
  if (n.kind === 'proxy') return n.service || n.host;
  return n.host || t('flows.noHost');
}

export function nodeSubtitle(n: FlowNode, t: TFunction): string {
  if (n.kind === 'origin' || n.kind === 'destination') return t(`flows.pseudo.${n.id.replace(':', '_')}_sub`);
  if (n.kind === 'proxy') return t('flows.kind.proxyOn', { host: n.host });
  return t(`flows.kind.${n.kind}`);
}

export function isPseudo(n: FlowNode | undefined): boolean {
  return !n || n.kind === 'origin' || n.kind === 'destination';
}

/** "12 sent, 3 bounced" (statuses with a count, most frequent first) */
export function statusSummary(statuses: Record<string, number>, t: TFunction, nf: Intl.NumberFormat): string {
  return Object.entries(statuses)
    .filter(([, n]) => n > 0)
    .sort((a, b) => b[1] - a[1])
    .map(([k, n]) => `${nf.format(n)} ${t(`status.${k}`, { defaultValue: k }).toLowerCase()}`)
    .join(', ');
}

/**
 * Message list filters for a node or an edge: its servers / tenants (`host__eq`) and, for a proxy, its name
 * (`service` contains, so the proxy's IMAP/POP entries are included). An edge cannot be expressed exactly ("went
 * from A to B"): it shows the messages of both ends. Returns null for a pseudo-node.
 */
export function filtersFor(base: Filters, ends: Array<FlowNode | undefined>): Filters | null {
  const real = ends.filter((n): n is FlowNode => !isPseudo(n));
  if (!real.length) return null;
  let f: Filters = { ...base, hosts: [...new Set(real.map((n) => n.host))] };
  f = { ...f, text: f.text.filter((x) => x.field !== 'service' && x.field !== 'host') };
  if (real.length === 1 && real[0].kind === 'proxy' && real[0].service) {
    f = withTextFilter(f, { field: 'service', op: 'contains', value: real[0].service });
  }
  return f;
}

export function edgeLabel(e: FlowEdge, nodes: Map<string, FlowNode>, t: TFunction): string {
  const a = nodes.get(e.source);
  const b = nodes.get(e.target);
  return t('flows.edgeName', { from: a ? nodeTitle(a, t) : e.source, to: b ? nodeTitle(b, t) : e.target });
}
