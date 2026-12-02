/**
 * Layered DAG layout for Template visualization.
 *
 * Each node lands at column = max(parent column) + 1. Within a column nodes
 * stack vertically with even spacing. Edges are straight segments between
 * the right edge of the source rect and the left edge of the target rect.
 *
 * This is intentionally tiny: enough to render a 5-10 node pipeline. If we
 * end up with branchy templates that look cramped, swap in dagre-d3 later.
 */
import type { NodeSpec, Template, TemplateNodeSchema } from './api';

// Pretty names for the registered nodes. The Python kind is the stable id
// (used in the cache hash); this map is only for display. Keep in sync when
// new node kinds land.
const NODE_DISPLAY_NAMES: Record<string, string> = {
  convert_lights: 'Convert',
  calibrate: 'Calibrate',
  seq_resample: 'Draft mode',
  seq_offset: 'Pedestal',
  seq_bg_extract: 'Background',
  seq_register: 'Register',
  seq_stack: 'Stack',
  combine_stacks: 'Combine Nights',
  narrowband_extract: 'Narrowband Extract',
  narrowband_compose: 'Narrowband Compose',
  narrowband_pack: 'Pack Ha · OIII',
  graxpert: 'GraXpert',
  stretch: 'Stretch',
  starnet_extract: 'Extract Stars',
  starnet_replace: 'Synth Stars',
  starnet_recombine: 'Recombine',
  crop: 'Crop',
  deconvolve: 'Deconvolve',
  curves: 'Curves',
  selective_color: 'Selective Color',
  star_stretch: 'Star Stretch',
  save_image: 'Save Image',
  downscale: 'Downscale'
};

// Per-node-id overrides for cases where one kind is instantiated multiple
// times in a template (eg GraXpert lives once for bg-extract, once for
// denoising). Falls back to kind-level naming when there's no entry.
const NODE_ID_DISPLAY_NAMES: Record<string, string> = {
  graxpert_bg: 'BG Extract',
  graxpert_denoise: 'Denoise',
  star_split: 'Extract Stars (linear)',
  curves_finish: 'Curves (finish)'
};

export function nodeDisplayName(kind: string, nodeId?: string): string {
  if (nodeId && NODE_ID_DISPLAY_NAMES[nodeId]) return NODE_ID_DISPLAY_NAMES[nodeId];
  if (NODE_DISPLAY_NAMES[kind]) return NODE_DISPLAY_NAMES[kind];
  // Fallback: snake_case -> Title Case so a freshly added node still looks
  // tidy until we drop it in the map.
  return kind
    .split('_')
    .map((s) => s.charAt(0).toUpperCase() + s.slice(1))
    .join(' ');
}

export interface NodeGroup {
  key: string;
  /** Heading, or null for a template with no per-kind chains. */
  title: string | null;
  nodes: TemplateNodeSchema[];
}

const GROUP_TITLES: Record<string, string> = {
  broadband: 'Broadband nights',
  duo: 'Duo-band nights',
  merge: 'Merge and finish'
};

/**
 * Pipeline steps in sections. A template with chains for different kinds of night (stack_mixed:
 * broadband and duo-band) repeats Convert, Calibrate and the rest once per kind; one flat list of
 * them reads as repeats. Each kind's chain, including the step that joins its nights, gets a
 * heading, and the steps after the two meet get one more. Other templates stay one section.
 */
export function groupNodes(
  nodes: TemplateNodeSchema[],
  copies: Record<string, number> = {}
): NodeGroup[] {
  if (!nodes.some((n) => n.session_kind)) return [{ key: 'all', title: null, nodes }];
  const groupOf: Record<string, string> = {};
  for (const n of nodes) {
    if (n.session_kind) {
      groupOf[n.node_id] = n.session_kind;
      continue;
    }
    // A shared step that joins one kind's nights belongs with them; anything fed by both
    // kinds, or by a step that already is, is after the merge.
    const sources = Object.values(n.inputs ?? {})
      .flat()
      .map((s) => String(s).split('.')[0]);
    const kinds = new Set(sources.map((s) => groupOf[s]));
    groupOf[n.node_id] = kinds.size === 1 && !kinds.has('merge') && !kinds.has(undefined as never)
      ? [...kinds][0]
      : 'merge';
  }
  const groups: NodeGroup[] = [];
  for (const n of nodes) {
    const key = groupOf[n.node_id];
    let g = groups.find((x) => x.key === key);
    if (!g) {
      g = { key, title: GROUP_TITLES[key] ?? key, nodes: [] };
      groups.push(g);
    }
    g.nodes.push(n);
  }
  // "Broadband nights · 6" once the job says how many.
  for (const g of groups) {
    const first = g.nodes.find((n) => n.session_kind && copies[n.node_id]);
    if (first) g.title = `${g.title} · ${copies[first.node_id]}`;
  }
  return groups;
}

export interface LayoutNode {
  id: string;
  kind: string;
  col: number;
  row: number;
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface LayoutEdge {
  fromId: string;
  toId: string;
  fromPort: string;
  toPort: string;
  x1: number;
  y1: number;
  x2: number;
  y2: number;
}

export interface Layout {
  nodes: LayoutNode[];
  edges: LayoutEdge[];
  width: number;
  height: number;
}

const NODE_W = 160;
const NODE_H = 64;
const COL_GAP = 60;
const ROW_GAP = 24;
const MARGIN = 24;

export function layoutTemplate(template: Template): Layout {
  // Build adjacency from explicit input edges.
  const byId = new Map<string, NodeSpec>();
  for (const n of template.nodes) byId.set(n.id, n);

  const parents = new Map<string, string[]>();
  for (const n of template.nodes) {
    const ps: string[] = [];
    for (const src of Object.values(n.inputs)) {
      const srcId = src.split('.', 1)[0];
      if (byId.has(srcId)) ps.push(srcId);
    }
    parents.set(n.id, ps);
  }

  // Compute column = longest path from a source. Memoized topo over `parents`.
  const col = new Map<string, number>();
  const visiting = new Set<string>();
  function colOf(id: string): number {
    if (col.has(id)) return col.get(id)!;
    if (visiting.has(id)) return 0; // cycle guard, shouldn't happen
    visiting.add(id);
    const ps = parents.get(id) ?? [];
    const c = ps.length === 0 ? 0 : Math.max(...ps.map(colOf)) + 1;
    visiting.delete(id);
    col.set(id, c);
    return c;
  }
  for (const n of template.nodes) colOf(n.id);

  // Group nodes by column to assign rows.
  const byCol = new Map<number, string[]>();
  for (const n of template.nodes) {
    const c = col.get(n.id)!;
    if (!byCol.has(c)) byCol.set(c, []);
    byCol.get(c)!.push(n.id);
  }
  for (const [, ids] of byCol) ids.sort();

  // Place nodes.
  const nodes: LayoutNode[] = [];
  const placed = new Map<string, LayoutNode>();
  const colCount = Math.max(...Array.from(byCol.keys()), 0) + 1;
  const totalRows = Math.max(...Array.from(byCol.values(), (a) => a.length));
  for (const [c, ids] of byCol) {
    ids.forEach((id, row) => {
      const x = MARGIN + c * (NODE_W + COL_GAP);
      const y = MARGIN + row * (NODE_H + ROW_GAP);
      const node: LayoutNode = {
        id,
        kind: byId.get(id)!.kind,
        col: c,
        row,
        x,
        y,
        width: NODE_W,
        height: NODE_H
      };
      nodes.push(node);
      placed.set(id, node);
    });
  }

  // Edges: one per (target, input_port).
  const edges: LayoutEdge[] = [];
  for (const n of template.nodes) {
    const target = placed.get(n.id);
    if (!target) continue;
    for (const [toPort, src] of Object.entries(n.inputs)) {
      const [fromId, fromPort] = src.split('.', 2);
      const source = placed.get(fromId);
      if (!source) continue;
      edges.push({
        fromId,
        toId: n.id,
        fromPort,
        toPort,
        x1: source.x + source.width,
        y1: source.y + source.height / 2,
        x2: target.x,
        y2: target.y + target.height / 2
      });
    }
  }

  return {
    nodes,
    edges,
    width: MARGIN * 2 + colCount * NODE_W + (colCount - 1) * COL_GAP,
    height: MARGIN * 2 + totalRows * NODE_H + (totalRows - 1) * ROW_GAP
  };
}

/**
 * Togglable nodes: the project page surfaces an OFF/ON switch on each
 * node card whose schema declares an `enabled` boolean. The switch
 * piggybacks on the existing override mechanism (`overrides[nid].enabled`);
 * when a node is OFF its run() pass-through path emits identity outputs
 * so the rest of the DAG stays consistent. Non-togglable nodes (convert,
 * calibrate, register, stack, save) don't expose `enabled` and so don't
 * get a switch.
 */
export function isTogglable(
  schemaProps: Record<string, { type?: string | string[]; default?: unknown }>
): boolean {
  const f = schemaProps['enabled'];
  if (!f) return false;
  // Tolerate both 'boolean' and ['boolean', 'null'] shapes that pydantic
  // emits for Field(default=False) vs Optional[bool].
  const t = f.type;
  if (Array.isArray(t)) return t.includes('boolean');
  return t === 'boolean';
}

/**
 * Walk the per-template ui_depends_on chain to decide whether a node
 * should render in the pipeline view.
 *
 * A node declares a single upstream id whose `enabled` param must be
 * true. That upstream may itself declare its own upstream, so chains
 * collapse transitively (recombine -> replace -> extract).
 *
 * Returns false if any link in the chain has enabled=false. Always
 * returns true when the chain has no entry. Fails open if a chain
 * names a non-existent node so a typo doesn't blank the whole UI.
 */
export function isNodeVisible(
  nodeId: string,
  schemaByNodeId: Record<
    string,
    {
      ui_depends_on?: string | null;
      defaults: Record<string, unknown>;
      template_params: Record<string, unknown>;
    }
  >,
  overridesByNodeId: Record<string, Record<string, unknown>>
): boolean {
  const seen = new Set<string>();
  let cursor: string | null | undefined = schemaByNodeId[nodeId]?.ui_depends_on;
  while (cursor) {
    if (seen.has(cursor)) return true; // cycle guard, shouldn't happen
    seen.add(cursor);
    const upstream = schemaByNodeId[cursor];
    if (!upstream) return true; // typo / unknown ref; fail open
    const merged = { ...upstream.defaults, ...upstream.template_params };
    const ov = overridesByNodeId[cursor] ?? {};
    const v = 'enabled' in ov ? ov.enabled : merged.enabled;
    // Nodes without an `enabled` field implicitly count as on. Otherwise
    // any falsy value hides this whole subchain.
    if (v !== undefined && !v) return false;
    cursor = upstream.ui_depends_on;
  }
  return true;
}
