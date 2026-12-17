/**
 * Layered left-to-right layout of the flows graph (a small Sugiyama-style pipeline, no dependencies):
 *
 * 1. cycle breaking: depth-first search from the origins, edges back to a node on the stack are drawn as loops;
 * 2. layering: longest path from the origins, origins in the first column, destinations in the last one;
 *    edges that skip columns get a dummy node in every column they cross;
 * 3. ordering: barycenter sweeps (down by predecessors, up by successors), seeded with the previous order so
 *    a refresh keeps the nodes where they were; a new order wins only with fewer crossings;
 * 4. coordinates: fixed node size, ports spread evenly along the node's sides in the order of the other end.
 *
 * The result depends only on the structure (node and edge ids) and the seed, never on the counts: a refresh with new
 * numbers changes edge widths and colours (animated by CSS), not positions.
 */

export interface LayoutNodeIn {
  id: string;
  /** origin | server | proxy | tenant | destination (anything else sorts with the servers) */
  kind: string;
}

export interface LayoutEdgeIn {
  source: string;
  target: string;
}

export interface LayoutOptions {
  nodeWidth: number;
  nodeHeight: number;
  /** extra height per port beyond the first few (busy nodes grow) */
  portGap: number;
  colGap: number;
  rowGap: number;
}

export const DEFAULT_LAYOUT: LayoutOptions = { nodeWidth: 184, nodeHeight: 64, portGap: 10, colGap: 120, rowGap: 26 };

export interface PlacedNode {
  id: string;
  layer: number;
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface PlacedEdge {
  key: string;
  source: string;
  target: string;
  /** an edge against the flow (part of a cycle): drawn as a loop under the graph */
  back: boolean;
  points: Array<[number, number]>;
  /** SVG path */
  d: string;
  /** a point near the middle of the path, for a label */
  mid: [number, number];
}

export interface FlowLayout {
  nodes: Record<string, PlacedNode>;
  edges: PlacedEdge[];
  width: number;
  height: number;
  /** node ids per layer, top to bottom (real nodes only): the seed for the next layout */
  order: string[][];
  /** structure key the layout was made for */
  key: string;
}

export const edgeKey = (e: LayoutEdgeIn) => `${e.source}→${e.target}`;

const RANK: Record<string, number> = { origin: 0, server: 1, proxy: 2, tenant: 3, destination: 4 };
const rankOf = (kind: string) => RANK[kind] ?? 1;

/** Identity of a graph's structure: the layout is recomputed only when it changes. */
export function structureKey(nodes: readonly LayoutNodeIn[], edges: readonly LayoutEdgeIn[]): string {
  const n = nodes.map((x) => `${x.kind}:${x.id}`).sort();
  const e = edges.map(edgeKey).sort();
  return `${n.join('|')}#${e.join('|')}`;
}

/** Smooth path through the points with horizontal tangents (cubic segments). */
export function pathThrough(points: ReadonlyArray<readonly [number, number]>): string {
  if (!points.length) return '';
  const [x0, y0] = points[0];
  let d = `M${r(x0)},${r(y0)}`;
  for (let i = 1; i < points.length; i++) {
    const [ax, ay] = points[i - 1];
    const [bx, by] = points[i];
    const dx = Math.max(24, (bx - ax) / 2);
    d += ` C${r(ax + dx)},${r(ay)} ${r(bx - dx)},${r(by)} ${r(bx)},${r(by)}`;
  }
  return d;
}

function r(v: number): number {
  return Math.round(v * 10) / 10;
}

interface Vertex {
  id: string;
  rank: number;
  layer: number;
  dummy: boolean;
}

/** Crossings between two adjacent layers (edges as index pairs). */
function crossings(pairs: Array<[number, number]>): number {
  let c = 0;
  for (let i = 0; i < pairs.length; i++) {
    for (let j = i + 1; j < pairs.length; j++) {
      const [a1, b1] = pairs[i];
      const [a2, b2] = pairs[j];
      if ((a1 - a2) * (b1 - b2) < 0) c++;
    }
  }
  return c;
}

export function layoutFlows(
  nodesIn: readonly LayoutNodeIn[],
  edgesIn: readonly LayoutEdgeIn[],
  prev?: FlowLayout | null,
  opts: LayoutOptions = DEFAULT_LAYOUT,
): FlowLayout {
  const key = structureKey(nodesIn, edgesIn);
  const byId = new Map<string, Vertex>();
  const sorted = [...nodesIn].sort((a, b) => rankOf(a.kind) - rankOf(b.kind) || a.id.localeCompare(b.id));
  for (const n of sorted) byId.set(n.id, { id: n.id, rank: rankOf(n.kind), layer: 0, dummy: false });
  const edges = edgesIn.filter((e) => byId.has(e.source) && byId.has(e.target) && e.source !== e.target);

  // 1. cycle breaking (depth-first, origins and lower ranks first)
  const out = new Map<string, string[]>();
  for (const e of edges) (out.get(e.source) ?? out.set(e.source, []).get(e.source)!).push(e.target);
  for (const list of out.values()) list.sort((a, b) => byId.get(a)!.rank - byId.get(b)!.rank || a.localeCompare(b));
  const back = new Set<string>();
  const state = new Map<string, 1 | 2>(); // 1 on the stack, 2 done
  for (const start of sorted) {
    if (state.has(start.id)) continue;
    const stack: Array<[string, number]> = [[start.id, 0]];
    state.set(start.id, 1);
    while (stack.length) {
      const top = stack[stack.length - 1];
      const next = (out.get(top[0]) ?? [])[top[1]++];
      if (next === undefined) {
        state.set(top[0], 2);
        stack.pop();
      } else if (state.get(next) === 1) {
        back.add(`${top[0]}→${next}`);
      } else if (!state.has(next)) {
        state.set(next, 1);
        stack.push([next, 0]);
      }
    }
  }
  const forward = edges.filter((e) => !back.has(edgeKey(e)));

  // 2. layering: longest path over the forward edges (Kahn order)
  const indeg = new Map<string, number>();
  const succ = new Map<string, string[]>();
  for (const v of byId.values()) indeg.set(v.id, 0);
  for (const e of forward) {
    indeg.set(e.target, (indeg.get(e.target) ?? 0) + 1);
    (succ.get(e.source) ?? succ.set(e.source, []).get(e.source)!).push(e.target);
  }
  const queue = sorted.filter((v) => !indeg.get(v.id)).map((v) => v.id);
  for (const id of queue) {
    const v = byId.get(id)!;
    if (v.rank !== 0 && v.rank !== 4) v.layer = Math.max(v.layer, 1);
  }
  while (queue.length) {
    const id = queue.shift()!;
    const v = byId.get(id)!;
    for (const t of succ.get(id) ?? []) {
      const w = byId.get(t)!;
      w.layer = Math.max(w.layer, v.layer + 1, w.rank === 0 ? 0 : 1);
      indeg.set(t, indeg.get(t)! - 1);
      if (!indeg.get(t)) queue.push(t);
    }
  }
  let maxReal = 0;
  for (const v of byId.values()) {
    if (v.rank === 0) v.layer = 0;
    else if (v.rank !== 4) maxReal = Math.max(maxReal, v.layer);
  }
  const last = maxReal + 1;
  for (const v of byId.values()) if (v.rank === 4) v.layer = last;

  // segments, with a dummy vertex in every crossed layer
  interface Chain {
    edge: LayoutEdgeIn;
    ids: string[];
  }
  const chains: Chain[] = [];
  for (const e of forward) {
    const a = byId.get(e.source)!;
    const b = byId.get(e.target)!;
    const ids = [a.id];
    for (let l = a.layer + 1; l < b.layer; l++) {
      const id = `\u0000${edgeKey(e)}@${l}`;
      byId.set(id, { id, rank: 9, layer: l, dummy: true });
      ids.push(id);
    }
    ids.push(b.id);
    chains.push({ edge: e, ids });
  }
  const layers: string[][] = Array.from({ length: last + 1 }, () => []);
  for (const v of byId.values()) layers[v.layer].push(v.id);
  const down = new Map<string, string[]>();
  const up = new Map<string, string[]>();
  for (const c of chains) {
    for (let i = 1; i < c.ids.length; i++) {
      (down.get(c.ids[i - 1]) ?? down.set(c.ids[i - 1], []).get(c.ids[i - 1])!).push(c.ids[i]);
      (up.get(c.ids[i]) ?? up.set(c.ids[i], []).get(c.ids[i])!).push(c.ids[i - 1]);
    }
  }

  // 3. ordering: seed = previous order (by previous y), new nodes after them by rank and id
  const seedPos = new Map<string, number>();
  if (prev) for (const [id, p] of Object.entries(prev.nodes)) seedPos.set(id, p.y + p.h / 2);
  const chainOf = new Map<string, Chain>();
  for (const c of chains) for (const id of c.ids.slice(1, -1)) chainOf.set(id, c);
  const seedOf = (id: string): number => {
    const c = chainOf.get(id);
    if (!c) return seedPos.get(id) ?? Number.POSITIVE_INFINITY;
    const a = seedPos.get(c.edge.source);
    const b = seedPos.get(c.edge.target);
    return a !== undefined && b !== undefined ? (a + b) / 2 : Number.POSITIVE_INFINITY;
  };
  for (const layer of layers) {
    layer.sort((a, b) => {
      const sa = seedOf(a);
      const sb = seedOf(b);
      if (sa !== sb) return sa < sb ? -1 : 1;
      const va = byId.get(a)!;
      const vb = byId.get(b)!;
      return va.rank - vb.rank || a.localeCompare(b);
    });
  }
  const total = (ls: string[][]) => {
    let c = 0;
    for (let l = 0; l + 1 < ls.length; l++) {
      const posA = new Map(ls[l].map((id, i) => [id, i]));
      const posB = new Map(ls[l + 1].map((id, i) => [id, i]));
      const pairs: Array<[number, number]> = [];
      for (const id of ls[l]) for (const t of down.get(id) ?? []) if (posB.has(t)) pairs.push([posA.get(id)!, posB.get(t)!]);
      c += crossings(pairs);
    }
    return c;
  };
  let best = layers.map((l) => [...l]);
  let bestC = total(best);
  let cur = layers.map((l) => [...l]);
  for (let it = 0; it < 12 && bestC > 0; it++) {
    const goingDown = it % 2 === 0;
    const range = goingDown ? cur.map((_, i) => i).slice(1) : cur.map((_, i) => i).slice(0, -1).reverse();
    for (const l of range) {
      const ref = new Map(cur[goingDown ? l - 1 : l + 1].map((id, i) => [id, i]));
      const nb = goingDown ? up : down;
      const bary = new Map<string, number>();
      cur[l].forEach((id, i) => {
        const ps = (nb.get(id) ?? []).map((x) => ref.get(x)).filter((x): x is number => x !== undefined);
        bary.set(id, ps.length ? ps.reduce((s, x) => s + x, 0) / ps.length : i);
      });
      cur[l] = [...cur[l]].sort((a, b) => bary.get(a)! - bary.get(b)! || cur[l].indexOf(a) - cur[l].indexOf(b));
    }
    const c = total(cur);
    if (c < bestC) {
      bestC = c;
      best = cur.map((l) => [...l]);
    }
  }

  // 4. coordinates
  const ports = (id: string) => Math.max((down.get(id) ?? []).length, (up.get(id) ?? []).length);
  const heightOf = (id: string) => {
    const v = byId.get(id)!;
    if (v.dummy) return 2;
    return opts.nodeHeight + Math.max(0, ports(id) - 3) * opts.portGap;
  };
  const colHeights = best.map((l) => l.reduce((s, id) => s + heightOf(id) + (byId.get(id)!.dummy ? opts.rowGap / 2 : opts.rowGap), -opts.rowGap));
  const height = Math.max(opts.nodeHeight, ...colHeights);
  const placed: Record<string, PlacedNode> = {};
  const centre = new Map<string, number>();
  best.forEach((ids, l) => {
    let y = (height - colHeights[l]) / 2;
    for (const id of ids) {
      const h = heightOf(id);
      const node: PlacedNode = { id, layer: l, x: l * (opts.nodeWidth + opts.colGap), y, w: opts.nodeWidth, h };
      centre.set(id, y + h / 2);
      placed[id] = node; // dummies too (for routing); left out of the result
      y += h + (byId.get(id)!.dummy ? opts.rowGap / 2 : opts.rowGap);
    }
  });

  // ports: spread along the side, ordered by the other end's height
  const portY = (id: string, side: 'in' | 'out', other: string): number => {
    const p = placed[id];
    if (byId.get(id)!.dummy) return p.y + p.h / 2;
    const list = [...((side === 'out' ? down : up).get(id) ?? [])].sort((a, b) => centre.get(a)! - centre.get(b)! || a.localeCompare(b));
    const i = list.indexOf(other);
    const n = list.length;
    const pad = Math.min(16, p.h / 4);
    return n <= 1 ? p.y + p.h / 2 : p.y + pad + ((p.h - 2 * pad) * i) / (n - 1);
  };

  const placedEdges: PlacedEdge[] = [];
  for (const c of chains) {
    const pts: Array<[number, number]> = [];
    for (let i = 0; i < c.ids.length; i++) {
      const id = c.ids[i];
      const p = placed[id];
      const v = byId.get(id)!;
      if (i === 0) pts.push([p.x + p.w, portY(id, 'out', c.ids[1])]);
      else if (i === c.ids.length - 1) pts.push([p.x, portY(id, 'in', c.ids[i - 1])]);
      else if (v.dummy) pts.push([p.x, p.y + p.h / 2], [p.x + p.w, p.y + p.h / 2]);
    }
    const m = Math.floor((pts.length - 1) / 2);
    const mid: [number, number] = [(pts[m][0] + pts[m + 1][0]) / 2, (pts[m][1] + pts[m + 1][1]) / 2];
    placedEdges.push({ key: edgeKey(c.edge), source: c.edge.source, target: c.edge.target, back: false, points: pts, d: pathThrough(pts), mid });
  }
  let loopY = height + 36;
  for (const e of edges) {
    if (!back.has(edgeKey(e))) continue;
    const a = placed[e.source];
    const b = placed[e.target];
    const sy = a.y + a.h - 8;
    const ty = b.y + b.h - 8;
    const d = `M${r(a.x + a.w)},${r(sy)} C${r(a.x + a.w + 70)},${r(sy)} ${r(a.x + a.w + 70)},${r(loopY)} ${r(a.x + a.w - 20)},${r(loopY)}`
      + ` L${r(b.x + 20)},${r(loopY)} C${r(b.x - 70)},${r(loopY)} ${r(b.x - 70)},${r(ty)} ${r(b.x)},${r(ty)}`;
    placedEdges.push({
      key: edgeKey(e), source: e.source, target: e.target, back: true,
      points: [[a.x + a.w, sy], [b.x, ty]], d, mid: [(a.x + a.w + b.x) / 2, loopY],
    });
    loopY += 18;
  }

  const realNodes: Record<string, PlacedNode> = {};
  for (const [id, p] of Object.entries(placed)) if (!byId.get(id)!.dummy) realNodes[id] = p;
  return {
    nodes: realNodes,
    edges: placedEdges,
    width: last * (opts.nodeWidth + opts.colGap) + opts.nodeWidth,
    height: back.size ? loopY : height,
    order: best.map((l) => l.filter((id) => !byId.get(id)!.dummy)),
    key,
  };
}
