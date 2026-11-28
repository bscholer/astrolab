<!--
  VersionList: the project's versions, newest first, one per row.

  A row says what changed (the whole label, wrapped), when, and how the
  render scored. Restore makes a version the current one. Compare puts that
  version on the editor picture's Before side: the same compare as the
  editor's own, not a second one.
-->
<script lang="ts">
  import { shortAgo } from '$lib/format';
  import type { Project, ProjectHistoryEntry, HistoryQualitySummary } from '$lib/api';

  type Props = {
    project: Project;
    /** The version on the picture's Before side, if one is picked. */
    comparing: number | null;
    onRevert: (seq: number) => void;
    onCompare: (seq: number) => void;
  };

  let { project, comparing, onRevert, onCompare }: Props = $props();

  const newestFirst = $derived([...project.history].sort((a, b) => b.seq - a.seq));

  // Active popover: anchored to the dot row's viewport rect, fixed so the
  // panel's scrolling can't crop it.
  type DotPop = {
    seq: number;
    rect: DOMRect;
    q: HistoryQualitySummary | null;
  };
  let activeDotPop = $state<DotPop | null>(null);
  function openDotPop(e: MouseEvent | FocusEvent, h: ProjectHistoryEntry) {
    const target = e.currentTarget as HTMLElement | null;
    if (!target) return;
    activeDotPop = {
      seq: h.seq,
      rect: target.getBoundingClientRect(),
      q: h.quality_summary ?? null,
    };
  }
  function closeDotPop() {
    activeDotPop = null;
  }

  function fmtIntegration(s: number): string {
    return s >= 3600 ? (s / 3600).toFixed(1) + 'h' : (s / 60).toFixed(0) + 'm';
  }
  function fmtSmall(n: number | null | undefined): string {
    // Decimal with trimmed trailing zeros. Pipeline values live in [0, 1]
    // (normalized) and tend to be very small; scientific notation reads
    // poorly to most users, so stretch the precision to 6 decimals and
    // strip the noise.
    if (n === null || n === undefined || !Number.isFinite(n)) return '—';
    if (n === 0) return '0';
    return n.toFixed(6).replace(/\.?0+$/, '');
  }
  function fmtFwhm(n: number | null): string {
    if (n === null) return '—';
    return n.toFixed(2) + ' px';
  }

  // Compute per-metric medians from entries that have quality_summary.
  const qualityMedians = $derived.by(() => {
    const noises: number[] = [];
    const sharpnesses: number[] = [];
    const integrations: number[] = [];
    for (const h of project.history) {
      const q = h.quality_summary;
      if (!q) continue;
      noises.push(q.noise);
      sharpnesses.push(q.sharpness);
      if (q.integration_s !== null) integrations.push(q.integration_s);
    }
    function median(arr: number[]): number | null {
      if (arr.length === 0) return null;
      const sorted = [...arr].sort((a, b) => a - b);
      const mid = Math.floor(sorted.length / 2);
      return sorted.length % 2 === 0
        ? (sorted[mid - 1] + sorted[mid]) / 2
        : sorted[mid];
    }
    return {
      noise: median(noises),
      sharpness: median(sharpnesses),
      integration: median(integrations),
      noiseCount: noises.length,
      sharpnessCount: sharpnesses.length,
      integrationCount: integrations.length,
    };
  });

  type DotColor = 'good' | 'warn' | 'bad' | 'none';

  function noiseDotColor(q: HistoryQualitySummary, m: number | null, count: number): DotColor {
    if (m === null || count < 2) return 'none';
    // Lower noise is better.
    if (q.noise <= m * 0.9) return 'good';
    if (q.noise <= m * 1.1) return 'warn';
    return 'bad';
  }
  function sharpnessDotColor(q: HistoryQualitySummary, m: number | null, count: number): DotColor {
    if (m === null || count < 2) return 'none';
    // Higher sharpness is better.
    if (q.sharpness >= m * 1.1) return 'good';
    if (q.sharpness >= m * 0.9) return 'warn';
    return 'bad';
  }
  function integrationDotColor(q: HistoryQualitySummary, m: number | null, count: number): DotColor {
    if (q.integration_s === null || m === null || count < 2) return 'none';
    // Higher integration is better.
    if (q.integration_s >= m * 1.1) return 'good';
    if (q.integration_s >= m * 0.9) return 'warn';
    return 'bad';
  }

</script>

<section class="history" aria-label="Version history">
  <h2 class="section-h">
    History <span class="muted small">({project.history.length})</span>
  </h2>
  <ol class="versions-list">
    {#each newestFirst as h (h.seq)}
      {@const q = h.quality_summary ?? null}
      {@const meds = qualityMedians}
      {@const iColor = q ? integrationDotColor(q, meds.integration, meds.integrationCount) : 'none'}
      {@const nColor = q ? noiseDotColor(q, meds.noise, meds.noiseCount) : 'none'}
      {@const sColor = q ? sharpnessDotColor(q, meds.sharpness, meds.sharpnessCount) : 'none'}
      {@const current = h.seq === project.current_seq}
      <li class="row" class:current class:comparing={comparing === h.seq} class:failed={h.failed}>
        <div class="main">
          <div class="meta">
            <span class="seq">v{h.seq + 1}</span>
            {#if current}<span class="badge">Current</span>{/if}
            {#if h.failed}<span class="badge bad">Failed</span>{/if}
            <span class="when muted small">{shortAgo(h.created_at)}</span>
            <span
              class="dot-row"
              aria-label="Quality summary"
              onmouseenter={(e) => openDotPop(e, h)}
              onmouseleave={closeDotPop}
              onfocusin={(e) => openDotPop(e, h)}
              onfocusout={closeDotPop}
              tabindex="0"
              role="button"
            >
              <span class="qdot qdot-{iColor}"></span>
              <span class="qdot qdot-{nColor}"></span>
              <span class="qdot qdot-{sColor}"></span>
            </span>
          </div>
          <p class="label" title={h.label ?? ''}>{h.label || 'Edited'}</p>
        </div>
        <div class="acts">
          <button
            type="button"
            class="chip"
            class:on={comparing === h.seq}
            aria-pressed={comparing === h.seq}
            title={comparing === h.seq
              ? 'Stop comparing with this version'
              : `Show v${h.seq + 1} as the Before side of the picture`}
            onclick={() => onCompare(h.seq)}
          >{comparing === h.seq ? 'Comparing' : 'Compare'}</button>
          {#if !current}
            <button type="button" class="chip" onclick={() => onRevert(h.seq)}>Restore</button>
          {/if}
        </div>
      </li>
    {/each}
  </ol>

  {#if activeDotPop}
    <!-- Fixed to the dot row's viewport rect so the panel's scrolling can't crop it. -->
    <div
      class="dot-popover"
      role="tooltip"
      style:top="{activeDotPop.rect.bottom + 8}px"
      style:left="{Math.max(8, activeDotPop.rect.left - 4)}px"
    >
      {#if activeDotPop.q}
        {@const qp = activeDotPop.q}
        <div class="dp-row">
          <span class="dp-label">Integration</span>
          <span class="dp-val">{qp.integration_s !== null ? fmtIntegration(qp.integration_s) : '—'}</span>
        </div>
        <div class="dp-def">Total useful exposure across sessions; longer = more depth</div>
        <div class="dp-row">
          <span class="dp-label">Noise</span>
          <span class="dp-val">{fmtSmall(qp.noise)}</span>
        </div>
        <div class="dp-def">Background standard deviation; lower = cleaner</div>
        <div class="dp-row">
          <span class="dp-label">Sharpness</span>
          <span class="dp-val">{fmtSmall(qp.sharpness)}{qp.fwhm_px !== null ? ' · ' + fmtFwhm(qp.fwhm_px) : ''}</span>
        </div>
        <div class="dp-def">Laplacian variance + Siril findstar FWHM; higher = sharper</div>
      {:else}
        <div class="dp-def">No quality data for this version</div>
      {/if}
    </div>
  {/if}
</section>

<style>
  .section-h {
    margin: 0.6rem 0 0.2rem;
    font-size: 1rem;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    color: var(--fg-mute, #888);
  }
  .muted { color: var(--fg-mute, #888); }
  .small { font-size: 0.85em; }

  .versions-list {
    list-style: none;
    padding: 0;
    margin: 0.4rem 0 0;
    display: flex;
    flex-direction: column;
    gap: 0.45rem;
  }
  .row {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 0.75rem;
    padding: 0.6rem 0.7rem;
    border-radius: 10px;
    border: 1px solid rgba(233, 241, 255, 0.08);
    background: rgba(255, 255, 255, 0.02);
  }
  .row.current {
    border-color: var(--accent, #5eead4);
    background: rgba(94, 234, 212, 0.08);
  }
  .row.comparing {
    box-shadow: inset 3px 0 0 var(--accent, #5eead4);
  }
  /* Matches the failed-node outline in PipelineRow, so a failed version
     reads as the same kind of error in both panes. */
  .row.failed {
    border-color: rgba(236, 72, 153, 0.55);
  }
  .main {
    min-width: 0;
    flex: 1;
  }
  .meta {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    flex-wrap: wrap;
  }
  .seq {
    font-family: var(--font-mono, monospace);
    font-size: 0.8rem;
    font-weight: 600;
  }
  .badge {
    font-size: 0.68rem;
    letter-spacing: 0.06em;
    text-transform: uppercase;
    padding: 0.05rem 0.45rem;
    border-radius: 999px;
    border: 1px solid var(--accent, #5eead4);
    color: var(--accent, #5eead4);
  }
  .badge.bad {
    border-color: var(--bad, #ec4899);
    color: var(--bad, #ec4899);
  }
  .label {
    margin: 0.3rem 0 0;
    font-size: 0.85rem;
    line-height: 1.35;
    overflow-wrap: anywhere;
    display: -webkit-box;
    -webkit-line-clamp: 3;
    line-clamp: 3;
    -webkit-box-orient: vertical;
    overflow: hidden;
  }
  .acts {
    display: flex;
    flex-direction: column;
    gap: 0.35rem;
    flex: none;
  }
  .chip {
    appearance: none;
    min-height: 0;
    padding: 0.3rem 0.75rem;
    border-radius: 999px;
    border: 1px solid var(--border, #333);
    background: none;
    color: var(--fg, #ddd);
    font: inherit;
    font-size: 0.8rem;
    cursor: pointer;
    white-space: nowrap;
  }
  .chip:hover {
    border-color: var(--accent, #5eead4);
    color: var(--accent, #5eead4);
  }
  .chip.on {
    background: var(--accent-soft, rgba(94, 234, 212, 0.15));
    border-color: var(--accent, #5eead4);
    color: var(--accent, #5eead4);
  }

  .dot-row {
    display: flex;
    align-items: center;
    gap: 0.25rem;
    margin-top: 0.2rem;
    position: relative;
    cursor: default;
    /* Contain the absolutely-positioned tooltip. */
  }
  .qdot {
    display: inline-block;
    width: 0.55rem;
    height: 0.55rem;
    border-radius: 50%;
    border: 1px solid var(--border);
    flex-shrink: 0;
  }
  /* Traffic-light fills; 'none' is transparent with muted border. */
  .qdot-good {
    background: color-mix(in oklab, var(--good) 60%, transparent);
    border-color: var(--good);
  }
  .qdot-warn {
    background: color-mix(in oklab, var(--warn) 60%, transparent);
    border-color: var(--warn);
  }
  .qdot-bad {
    background: color-mix(in oklab, var(--bad) 60%, transparent);
    border-color: var(--bad);
  }
  .qdot-none {
    background: transparent;
    border-color: var(--fg-mute, #666);
  }

  .dot-popover {
    position: fixed;
    z-index: 50;
    min-width: 16rem;
    max-width: 22rem;
    padding: 0.55rem 0.7rem;
    background: var(--bg-elev, #1a1d22);
    border: 1px solid var(--border, #333);
    border-radius: 6px;
    box-shadow: 0 8px 20px rgba(0, 0, 0, 0.35);
    pointer-events: none;
    display: flex;
    flex-direction: column;
    gap: 0.25rem;
  }
  .dp-row {
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    gap: 1rem;
  }
  .dp-label {
    color: var(--fg-mute, #888);
    font-size: 0.7rem;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    font-family: var(--font-mono, monospace);
  }
  .dp-val {
    font-family: var(--font-mono, monospace);
    font-variant-numeric: tabular-nums;
    font-size: 0.78rem;
    color: var(--fg, #ddd);
    text-align: right;
    white-space: nowrap;
  }
  .dp-def {
    font-size: 0.68rem;
    color: var(--fg-mute, #888);
    line-height: 1.3;
    margin-bottom: 0.1rem;
  }

</style>
