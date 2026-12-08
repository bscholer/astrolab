/**
 * Aspect ratios for the crop editor. A ratio is a preset (stored long side
 * first) plus an orientation; the box is width x height in its own frame,
 * before turning, so "landscape" means wider than tall along the box.
 */

export interface RatioPreset {
  id: string;
  label: string;
  /** Long side over short side; null for free, 0 for the canvas's own shape. */
  long: number | null;
}

export const PRESETS: RatioPreset[] = [
  { id: 'free', label: 'Free', long: null },
  { id: 'original', label: 'Original', long: 0 },
  { id: '1:1', label: '1:1', long: 1 },
  { id: '5:4', label: '5:4', long: 5 / 4 },
  { id: '4:3', label: '4:3', long: 4 / 3 },
  { id: '3:2', label: '3:2', long: 3 / 2 },
  { id: '16:9', label: '16:9', long: 16 / 9 },
  { id: '2:1', label: '2:1', long: 2 },
  { id: '65:24', label: 'Pano 65:24', long: 65 / 24 }
];

export type Orientation = 'landscape' | 'portrait';

/** Long over short side of a preset on this canvas, or null for free. */
export function longSide(id: string, canvasW: number, canvasH: number): number | null {
  const p = PRESETS.find((q) => q.id === id);
  if (!p || p.long == null) return null;
  if (p.long === 0) return Math.max(canvasW, canvasH) / Math.max(Math.min(canvasW, canvasH), 1);
  return p.long;
}

/** Width over height for a preset and orientation, or null for free. */
export function ratioOf(id: string, orient: Orientation, canvasW: number, canvasH: number): number | null {
  const l = longSide(id, canvasW, canvasH);
  if (l == null) return null;
  return orient === 'landscape' ? l : 1 / l;
}

/** The preset and orientation a box already has (within 1%), else free. */
export function detect(width: number, height: number, canvasW: number, canvasH: number): { id: string; orient: Orientation } {
  const orient: Orientation = width >= height ? 'landscape' : 'portrait';
  if (width <= 0 || height <= 0) return { id: 'free', orient };
  const l = Math.max(width, height) / Math.min(width, height);
  // Named ratios win over "original" when the canvas happens to be one.
  const named = PRESETS.filter((p) => p.long != null && p.long > 0);
  for (const p of named) if (Math.abs(l / p.long! - 1) < 0.01) return { id: p.id, orient };
  const o = longSide('original', canvasW, canvasH)!;
  if (Math.abs(l / o - 1) < 0.01) return { id: 'original', orient };
  return { id: 'free', orient };
}

/**
 * Reshape a box to a ratio (width / height) around its centre, keeping its
 * area, then shrink it to fit the canvas if it is no longer inside.
 */
export function reshape(
  box: { width: number; height: number },
  r: number,
  canvasW: number,
  canvasH: number
): { width: number; height: number } {
  const area = Math.max(box.width * box.height, 1);
  let width = Math.sqrt(area * r);
  let height = width / r;
  const s = Math.min(1, canvasW / width, canvasH / height);
  width *= s;
  height *= s;
  return { width, height };
}

/** The largest box of a ratio (width / height) that fits the canvas. */
export function largest(r: number, canvasW: number, canvasH: number): { width: number; height: number } {
  return canvasW / canvasH > r ? { width: canvasH * r, height: canvasH } : { width: canvasW, height: canvasW / r };
}

/**
 * Size for a box being dragged out under a ratio: the pointer's extent in
 * box-local units, taken by whichever side reaches further.
 */
export function fitDrag(dx: number, dy: number, r: number): { width: number; height: number } {
  const w = Math.max(Math.abs(dx), Math.abs(dy) * r);
  return { width: w, height: w / r };
}
