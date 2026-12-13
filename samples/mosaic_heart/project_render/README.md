# The project's own render with the mosaic fix

On 2026-12-13 project `e9d0e57f` rendered as version 31 (job `a46eb93c`), under the
ee78dd5 dev push. It now has 19 nights: the 16 from before, plus 112, 116 and 119, and
session 111 has grown.

I changed two settings through the editor's PATCH. Both can be reverted to version 30:
- `graxpert_bg.enabled`: true -> false
- `combine.feather`: default (200) -> 800

## Timings

- Whole job: 19 min 44 s (01:58:40 to 02:18:24 UTC). Most of that was the new stacks for
  nights 111, 112, 116 and 119.
- combine_stacks: 78 s. It took 5 s to align the 19 stacks, 36 s to match them and
  27 s to blend them. It reported "a mosaic (the smallest night covers 33% of the frame)",
  with no "shares too little sky" notes.
- The worker's peak RSS, child processes included, was 20.5 GB, during the per-night
  Siril runs. On the Dec 7 nights, the combine and finishing alone peaked at 5.8 GB.

## Files (all quarter size)

- `final_render_quarter.jpg`: the whole picture.
- `panel2_left_edge_quarter.jpg` and `panel2_bottom_edge_quarter.jpg`: the top-right
  panel's left and bottom edges.
- `bottom_strip_quarter.jpg`: the bottom of the frame.

## How it looks

- Top-right panel: with session 116 (532 frames) it is no longer one 11-minute night.
  Its left and bottom edges cannot be seen, and the Heart is whole across the seam.
- Background and seams: even overall, with no gradient. Faint low-level mottling
  remains, with a slightly darker soft band near the old vertical overlap in the
  left half and another along the horizontal overlap.
- Corner glow: gone. Instead, the lower-right edge carries a grainy blue and orange
  strip about 30 px tall at quarter size, where only a few nights reach. There is a
  small black notch at about x=930 on the bottom edge, and a black no-data wedge in
  the bottom-right corner, where the crop box runs past the data.
- Nebula: the Heart, the Soul and the Fish Head show far more structure than in the
  Dec 7 render.
