# After the mosaic fix (ee78dd5)

On 2026-12-12 I dev-pushed `claude/project-thread-1wclqs` at ee78dd5 (with the worker
restarted) and rendered the Dec 7 job again under it.

I could not re-render the project itself. It now includes sessions 112, 116 and 119,
and session 111 has grown. Those nights need new `extract` runs of about 50 GB each, and
the disk guard stops them: about 507 GB is free, and the guard keeps 488 GB free. Every
IC 1805 render since this morning has failed this way. So I submitted the Dec 7 job's
own template and job (`POST /api/jobs`, not forced): the same 16 nights and the same
overrides. Its per-night stacks were all cached, so only the combine onward ran, on
exactly the inputs of the "before" files. Neither job touches the project's history or
settings.

- Job `0c5f041a`: project settings, graxpert_bg on. combine_stacks took 68 s (it took
  26 s before): 5 s aligning, 28 s matching the 16 nights, 22 s blending, 7 s solving.
  It reported "a mosaic (the smallest night covers 33% of the frame)", with no "shares
  too little sky" notes. The worker's peak RSS, child processes included, was 5.8 GB.
  The whole job took 3 min 18 s.
- Job `4e592601`: the same with graxpert_bg off, for this render only.

## Files

- `combine_blend_bin8.fit`: the new combine output, binned 8x like `../combine_blend_bin8.fit`.
- `combine_linear_before.png` and `combine_linear_after.png`: old and new combine, the same
  plain linear stretch (0.5 to 99 percentile per channel).
- `final_render_quarter.jpg`: the new final render (compare with `../final_render_quarter.jpg`).
- `final_render_quarter_no_graxpert_bg.jpg`: the same with graxpert_bg off.

## What changed

- Combine, linear: the top-to-bottom gradient and the per-panel falloff are gone. The Heart
  and the Soul both show at a plain linear stretch, and the seams are faint. Some blotchy
  low-level unevenness remains along the old overlap zones.
- Final render, project settings: the dark horizontal band between the upper and lower
  panels is mostly gone, and the left half is even. The bottom-corner glow is reduced to
  a thin strip along the bottom edge. The top-right panel (session 111 alone, 11
  minutes) now stands out more: it is bright and grainy, with a hard edge.
- Final render, graxpert_bg off: the glow is gone, apart from a faint blue fringe at the
  very bottom edge. The Heart's nebula comes through much more strongly, because
  graxpert's AI background model was removing much of it. Panel 2 is a grey, noisy block
  with a step at its edge, and faint dark bands remain in the left half.
- Panel 2 needs more time on the sky. Nothing in the blend can make 11 minutes look like
  the hour or more each of the other panels has.
