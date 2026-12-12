# Heart and Soul mosaic samples

These samples come from project `e9d0e57f` ("IC 1805", template stack_per_night_duo v5) and its
current job `5eeb69a4` (2026-12-07). It ran astrolab's blend: "a mosaic (the smallest night
covers 33% of the frame)", feather 200, no notes. I re-ran the alignment by hand in the pod
(`link night`, `seqplatesolve night -nocache -force`, `seqapplyreg night -framing=max`). Then
I re-ran `_mosaic.blend` on the result. It reproduced the cached combine output exactly.

Everything is binned 8x8 (mean, float32, all three channels). A block with any zero pixel is
0, so the no-data border stays 0. At 4x the samples would have been about 125 MB.

- `r_night_000NN.fit`: registered nights. `r_night_.seq` is Siril's file with the I sizes
  binned and the R-line shifts divided by 8. The shifts are pure translations.
- `combine_blend_bin8.fit`: the combine output (`/cache/834d86dc…/image.fit`), binned.
- `final_render.jpg` (full size) and `final_render_quarter.jpg`: the job's rendered PNG.
- `nights_contact_sheet.jpg`: each registered night stretched on its own, display
  orientation.

| night | session | panel | frames | sky noise (Ha, pack stack) |
|---|---|---|---|---|
| 1 | 81 | 3 | 126 | 1.37e-4 |
| 2 | 85 | 4 | 53 | 1.82e-4 |
| 3 | 86 | 1 | 247 | 0.86e-4 |
| 4 | 87 | 4 | 262 | 0.92e-4 |
| 5 | 88 | 3 | 447 | 0.66e-4 |
| 6 | 89 | 1 | 79 | 1.35e-4 |
| 7 | 93 | 1 | 160 | 1.12e-4 |
| 8 | 94 | 4 | 55 | 4.34e-4 |
| 9 | 98 | 1 | 161 | 1.03e-4 |
| 10 | 99 | 3 | 181 | 1.03e-4 |
| 11 | 100 | 4 | 182 | 1.03e-4 |
| 12 | 107 | 1 | 188 | 1.10e-4 |
| 13 | 108 | 4 | 116 | 1.52e-4 |
| 14 | 109 | 1 | 170 | 1.00e-4 |
| 15 | 110 | 3 | 151 | 1.20e-4 |
| 16 | 111 | 2 | 44 | 6.07e-4 |

All frames are 15 s, gain 60, Duo-band, tele. Each night's stack is scaled by its own
brightest pixel, so levels and noise are only comparable after matching.

## What the job did (measured 2026-12-12)

- Layout: a 2x2 grid of pure translations. Panels 1 and 3 sit at x of about 0 to 50 px,
  panels 2 and 4 at about 3100 px (overlap about 1000 px). Panels 1 and 2 are at the top
  (Siril ty 0 to 45), panels 3 and 4 below (ty about 1700 to 1770, overlap about 750 px).
- Blend order: 87, 108, 100, 94, 85 (panel 4), 111 (panel 2), 88, 81, 110, 99 (panel 3),
  98, 86, 93, 109, 107, 89 (panel 1). Each night's per-channel match (Ha, OIII):
  108 1.04/1.01, 100 1.09/1.02, 94 0.54/0.93, 85 0.98/1.00, 111 0.34/0.83,
  88 1.21/1.01, 81 1.19/1.02, 110 1.15/1.02, 99 1.32/1.16, 98 1.07/1.08,
  86 1.07/1.05, 93 1.32/1.48, 109 1.02/0.99, 107 1.01/1.01, 89 0.99/0.99.
  The 50 to 99.5% quantiles of the shared blocks span only about 10% above sky
  (for example 0.0170 to 0.0187), so these slopes mostly follow background shape.
  Even nights of the same panel come out 1.3 to 1.5.
- Weights use each night's sky noise measured before the match scales it. So
  night 111 (scale 0.34) counts about 8x less than its scaled noise warrants.
- Every night has the same sensor-fixed background shape: one long edge brighter,
  the other darker with dark corners (`nights_contact_sheet.jpg`). The factory
  HaOIII flat (used) corrects only about 3%. The raw sky is only about 7 ADU above the
  dark level (raw light about 205.7, dark about 198.6). All nights used one 3-frame dark
  taken at 27C, against frames at 11 to 15C. The dark's own row structure is about
  0.3 ADU, about 5% of the sky. The pattern repeats in each panel, and one scale and
  offset per night cannot remove it. That leaves the steps and bands at the seams.
- The project overrides turn on `graxpert_bg` (AI, smoothing 0) and `graxpert_denoise`,
  and set `stretch: auto` and a crop sky box. graxpert_bg took the darkest corner
  (bottom right, panel 4's lower edge, 0.0237) up to 0.0252, above the flattened sky
  (0.0249). auto_bp_shift leaves the sky 0.00005 above black, so that corner sits about
  14x higher, and the stretch (midtones 0.0007) takes it to 0.50 against a sky of 0.06.
  That is the orange and blue glow.
