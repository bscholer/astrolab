/**
 * Zoom and pan for the editor's picture.
 *
 * The picture is drawn "contain" inside the stage and then moved by
 * translate(x, y) scale(s) about the stage's centre. Points are measured in
 * pixels from that centre, so a pointer at the middle of the stage is (0, 0).
 */

export type ZoomView = { s: number; x: number; y: number };
export type Size = { w: number; h: number };

export const MIN_ZOOM = 1;
export const MAX_ZOOM = 8;
export const FIT: ZoomView = { s: 1, x: 0, y: 0 };

const clamp = (n: number, lo: number, hi: number) => Math.max(lo, Math.min(hi, n));

/** The picture's size when it just fits the stage (object-fit: contain). */
export function fitSize(stage: Size, art: Size | null): Size {
  if (!art || !art.w || !art.h) return stage;
  const k = Math.min(stage.w / art.w, stage.h / art.h);
  return { w: art.w * k, h: art.h * k };
}

/** Keep the zoom in range and the picture from being dragged off the stage. */
export function clampView(v: ZoomView, stage: Size, art: Size | null): ZoomView {
  const s = clamp(v.s, MIN_ZOOM, MAX_ZOOM);
  const fit = fitSize(stage, art);
  // A picture smaller than the stage (along an axis) stays centred on it.
  const lx = Math.max(0, (fit.w * s - stage.w) / 2);
  const ly = Math.max(0, (fit.h * s - stage.h) / 2);
  // + 0 turns a -0 into 0, so a fitted picture is exactly (0, 0).
  return { s, x: clamp(v.x, -lx, lx) + 0, y: clamp(v.y, -ly, ly) + 0 };
}

/** Zoom to `s`, keeping the picture point under (px, py) where it is. */
export function zoomAt(v: ZoomView, s: number, px: number, py: number, stage: Size, art: Size | null): ZoomView {
  const next = clamp(s, MIN_ZOOM, MAX_ZOOM);
  const k = next / v.s;
  return clampView({ s: next, x: px - (px - v.x) * k, y: py - (py - v.y) * k }, stage, art);
}

/** Zoom that shows one picture pixel per screen pixel, but at least 2x. */
export function actualSize(stage: Size, art: Size | null, dpr: number): number {
  const fit = fitSize(stage, art);
  if (!art || !fit.w) return 2;
  return clamp(art.w / fit.w / Math.max(dpr, 1), 2, MAX_ZOOM);
}

/** The CSS transform for a view. */
export function viewStyle(v: ZoomView): string {
  return v.s === 1 && v.x === 0 && v.y === 0
    ? ''
    : `transform: translate(${v.x}px, ${v.y}px) scale(${v.s});`;
}
