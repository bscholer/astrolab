/**
 * Display helpers shared across pages. See ui/design.md for the rules
 * these enforce (friendly names, no snake_case, integer percentages, etc.).
 */
import type { JobSummary } from './api';

/**
 * Pretty-print a template id. Templates are stored as snake_case ids
 * (`calibrate_register_stack`); the UI shows them with bullets and
 * Title Case, matching design.md "no snake_case in the UI".
 *
 * Add overrides here as new templates ship.
 */
const TEMPLATE_DISPLAY_NAMES: Record<string, string> = {
  calibrate_register_stack: 'Calibrate · Register · Stack',
  stack_per_night: 'Stack Each Night · Combine',
  stack_per_night_duo: 'Duo-Band: Split Ha · OIII, Stack Each Night',
  stack_per_night_duo_starless: 'Duo-Band: Stack Each Night, Starless Finish',
  hoo_dwarf3_dualband: 'HOO Recombine',
  hoo_recombine: 'HOO Recombine',
  hso_recombine: 'HSO Recombine'
};

export function templateDisplayName(id: string): string {
  if (TEMPLATE_DISPLAY_NAMES[id]) return TEMPLATE_DISPLAY_NAMES[id];
  // Fallback: split on underscores, title-case, join with bullets so it
  // at least reads like a phrase rather than a slug.
  return id
    .split('_')
    .filter(Boolean)
    .map((p) => p.charAt(0).toUpperCase() + p.slice(1))
    .join(' · ');
}

/** Short recipe names for tight spots like the project cards. */
const TEMPLATE_SHORT_NAMES: Record<string, string> = {
  calibrate_register_stack: 'Single stack',
  calibrate_register_stack_narrowband: 'Single stack, narrowband',
  stack_per_night: 'Stacked per night',
  stack_per_night_duo: 'Duo-band, per night',
  stack_per_night_duo_starless: 'Duo-band, starless finish',
  stack_mixed: 'Broadband + duo-band',
  hoo_dwarf3_dualband: 'HOO',
  hoo_recombine: 'HOO',
  hso_recombine: 'HSO'
};

export function templateShortName(id: string): string {
  return TEMPLATE_SHORT_NAMES[id] ?? templateDisplayName(id);
}

/**
 * A capture span in a few characters: "Nov 12", "Nov 12–14",
 * "Nov 28 – Dec 3". Adds the year when the span is not in this year.
 */
export function formatDateSpan(start: string | null, end: string | null): string {
  const s = start ? new Date(`${start.slice(0, 10)}T12:00:00`) : null;
  const e = end ? new Date(`${end.slice(0, 10)}T12:00:00`) : null;
  const a = s ?? e;
  const b = e ?? s;
  if (!a || !b) return '';
  const thisYear = new Date().getFullYear();
  const yr = b.getFullYear() !== thisYear ? `, ${b.getFullYear()}` : '';
  const mon = (d: Date) => d.toLocaleDateString(undefined, { month: 'short' });
  if (a.toDateString() === b.toDateString()) return `${mon(a)} ${a.getDate()}${yr}`;
  if (a.getMonth() === b.getMonth() && a.getFullYear() === b.getFullYear())
    return `${mon(a)} ${a.getDate()}–${b.getDate()}${yr}`;
  return `${mon(a)} ${a.getDate()} – ${mon(b)} ${b.getDate()}${yr}`;
}

/**
 * Failure percentage for a frame count. Whole percent only — design.md
 * forbids decimals here. A returned string of '' means "don't render
 * anything" (zero frames).
 */
/** Share of frames the scope registered and kept, as "72% kept". */
export function formatKeptPct(failed: number, total: number): string {
  if (!total) return '';
  return `${Math.round(((total - failed) / total) * 100)}% kept`;
}

export function formatFailPct(failed: number, total: number): string {
  if (!total) return '';
  const pct = Math.round((failed / total) * 100);
  return `${pct}% failed`;
}

/**
 * Filter badge classification. Each rule maps a set of keyword tests to a
 * CSS modifier class. Rules are checked top-to-bottom; first match wins.
 * Add new filter families here — the class name is the only thing that
 * needs to change when a new badge variant ships.
 */
const FILTER_RULES: { test: (k: string) => boolean; cls: string }[] = [
  {
    // Narrowband: Ha, OIII, SII, Duo-Band, any "narrow" suffix
    test: (k) =>
      k === 'ha' || k.includes('oiii') || k.includes('sii') ||
      k.includes('duo') || k.includes('narrow'),
    cls: 'filter-narrowband',
  },
  {
    // Broadband: Astro, UV/IR cut, L, Lum, RGB, "broad" suffix
    test: (k) =>
      k.includes('astro') || k.includes('uv/ir') || k === 'l' ||
      k.includes('lum') || k.includes('rgb') || k.includes('broad'),
    cls: 'filter-broadband',
  },
];

/** CSS class string for a filter badge. Always includes `filter-badge`; adds
 *  a variant modifier when the filter name matches a known family. */
export function filterBadgeClass(f: string | null | undefined): string {
  if (!f) return 'filter-badge';
  const k = f.toLowerCase();
  const rule = FILTER_RULES.find((r) => r.test(k));
  return rule ? `filter-badge ${rule.cls}` : 'filter-badge';
}

/**
 * CSS class hint for the failure pill. Pairs with .fail-pct in page
 * styles: zero gets a quiet good-color treatment, normal gets warn,
 * a quarter or more gets the loud bad treatment.
 */


export function shortAgo(iso: string): string {
  const t = new Date(iso).getTime();
  const sec = (Date.now() - t) / 1000;
  if (sec < 60) return 'just now';
  if (sec < 3600) return `${Math.floor(sec / 60)}m ago`;
  if (sec < 86_400) return `${Math.floor(sec / 3600)}h ago`;
  if (sec < 7 * 86_400) return `${Math.floor(sec / 86_400)}d ago`;
  return new Date(iso).toLocaleDateString(undefined, {
    month: 'short',
    day: 'numeric'
  });
}

export function formatDuration(start: string | null, end: string | null): string {
  if (!start) return '';
  const t0 = new Date(start).getTime();
  const t1 = end ? new Date(end).getTime() : Date.now();
  const sec = (t1 - t0) / 1000;
  if (sec < 1) return '<1s';
  if (sec < 60) return `${sec.toFixed(1)}s`;
  return `${Math.floor(sec / 60)}m ${Math.floor(sec % 60)}s`;
}

export function formatExposure(j: Pick<JobSummary, 'capture'>): string {
  const c = j.capture;
  if (!c) return '';
  const parts = [`${c.frame_count.toLocaleString()} × ${c.exptime ?? '?'}s`];
  if (c.gain !== null) parts.push(`gain ${c.gain}`);
  if (c.filter) parts.push(c.filter);
  return parts.join(' · ');
}

/**
 * Render integration time. Astrophotographers think in hours and
 * minutes for anything stack-worthy, so we lead with hours when we have
 * them. Falls back to minutes for short sessions, seconds for tiny test
 * captures, and an em-dash placeholder when we have nothing.
 */
export function formatIntegrationTime(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return '—';
  if (seconds < 1) return '—';
  if (seconds < 60) return `${Math.round(seconds)}s`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m`;
  const h = Math.floor(seconds / 3600);
  const m = Math.round((seconds % 3600) / 60);
  return m === 0 ? `${h}h` : `${h}h ${m}m`;
}

/**
 * Render bytes as a human-readable string. Uses binary units (KiB, MiB,
 * etc.) since these are storage numbers; we trade off the GB-vs-GiB
 * confusion for consistency with what `du -h` and `df -h` show on the
 * Linux box.
 */
export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  let i = 0;
  let n = bytes;
  while (n >= 1024 && i < units.length - 1) {
    n /= 1024;
    i++;
  }
  // <10 of a unit: one decimal; otherwise round to integer for compact display.
  return `${n < 10 && i > 0 ? n.toFixed(1) : Math.round(n)} ${units[i]}`;
}

/**
 * The name to show for a project: the user's own once they have named it,
 * else the catalog's common name (Heart Nebula), else the stored name.
 */
export function projectTitle(p: {
  name: string;
  named?: boolean;
  display?: { name: string } | null;
}): string {
  return p.named ? p.name : (p.display?.name ?? p.name);
}
