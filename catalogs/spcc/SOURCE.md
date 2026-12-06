# SPCC curves

Siril's spectrophotometric color calibration (SPCC) needs the spectral response
of the camera's sensor and filter. These files are the ones astrolab uses, laid
out the way Siril 1.4 reads its SPCC database. The `color_calibrate` node links
this directory to `~/.local/share/siril-spcc-database` before it runs.

| File | Source |
| --- | --- |
| `osc_sensors/Sony_IMX678.json` | Siril SPCC database, unchanged. The DWARF 3 telephoto camera's sensor. |
| `wb_refs/Average_spiral_galaxy.json` | Siril SPCC database, unchanged. Siril's default white reference. |
| `osc_filters/DWARFLAB_DWARF_3_Astro.json` | Digitized by astrolab from DWARFLAB's "D3 Astro Filter" graph. |

The Siril SPCC database is https://gitlab.com/free-astro/siril-spcc-database,
licensed GPLv3. These files are covered by that license, separately from the
rest of astrolab (see the note in the top-level LICENSE).

## The DWARF 3 Astro filter curve

The database has DWARFLAB's Dwarf Mini filters but nothing for the DWARF 3.
DWARFLAB sent a user its DWARF 3 filter graphs (Astro, VIS, Duo-Band) for SPCC
work; they were posted in the Astrotreff forum's "Dwarf III" thread, post #238,
14 May 2025 (page 10). The file posted as `IR-CUT.png` is the graph titled
"D3 Astro Filter".

The curve was read off that image: the orange line's pixels, column by column,
with the y axis scaled from the chart's gridlines (0 to 100 percent) and the x
axis from 350 to 1100 nm across the plot, then resampled every 2 nm. The result
is flat at about 98 percent from 440 to 685 nm, with half transmission at
428 nm and 694 nm, which matches DWARFLAB's stated range of about 430 to 690 nm.
Expect a few nanometres of error at the edges. `dataQualityMarker` is 2, the
same as DWARFLAB's own Dwarf Mini curves in the database.

Siril only loads a file whose top level is an array, so the entry is wrapped
in one.
