# Third-party software bundled in the astrolab Docker image

astrolab shells out to several external programs to do its heaviest lifting.
This file credits the teams behind those tools and explains exactly how they're
used. Thank you for making your work available.

---

## Siril

**What astrolab uses it for:** Siril is the core image-processing engine.
astrolab calls `siril-cli` in headless mode to calibrate frames (bias, dark,
flat subtraction), register and align light sequences, plate-solve, and stack
into a master light. Without Siril, the pipeline cannot produce a stacked image.

**Project:** https://siril.org  
**Source:** https://gitlab.com/free-astro/siril  
**License:** GNU General Public License v3 (GPLv3)  
**Primary maintainer:** Cyril Richard and the Free Astronomy Software team

The Siril AppImage (extracted to `/opt/siril` in the container) is downloaded
unmodified from the official free-astro.org release page. astrolab invokes it as a
separate subprocess; no Siril source code is linked into astrolab.

Thank you to Cyril Richard, Cecile Melis, and everyone who has contributed to
Siril over the years. It is one of the few open-source tools that genuinely
matches commercial astrophotography software in what it can do.

---

## GraXpert

**What astrolab uses it for:** GraXpert handles background gradient extraction
(removing vignetting, sky gradients, and light pollution gradients from stacked
images) and ML-based denoise. It runs as a separate subprocess; astrolab passes
it a FITS file and parameters, then reads the result back.

**Project:** https://www.graxpert.com  
**Source:** https://github.com/Steffenhir/GraXpert  
**License:** GNU General Public License v3 (GPLv3)  
**Author:** Steffen Hirtle

The GraXpert binary (`graxpert-linux-amd64.zip`) is downloaded unmodified from
the official GitHub releases page. No GraXpert source code is linked into
astrolab.

Thank you to Steffen Hirtle for open-sourcing GraXpert and for maintaining a
stable CLI interface that tools like astrolab can rely on.

---

## StarNet++ v2

**What astrolab uses it for:** StarNet++ separates stars from the nebula/galaxy
background in a stacked image. astrolab's star-removal node calls the
`starnet++` binary with an input FITS and reads the star-free result, which can
then be recombined with the original at adjustable opacity.

**Project:** https://www.starnetastro.com  
**Author:** Nikita Misiura  
**License:** Proprietary freeware (free for personal, non-commercial use)

StarNet++ is **not** baked into the image by default. It is fetched at first
run only when you pass `ASTROLAB_ENABLE_STARNET=1` to the container. The binary
is downloaded from the author's own distribution URL
(`https://starnetastro.com/wp-content/uploads/2022/03/StarNetv2CLI_linux.zip`),
placed in the mounted `/data/tools/starnet/` directory, and is therefore subject
to the author's own terms of use. Please read them at
https://www.starnetastro.com before enabling this feature.

Thank you to Nikita Misiura for making StarNet++ freely available. Star removal
used to require fiddly manual masking; StarNet++ makes it a one-click operation
for any target.

---

## Naztronomy's Smart Telescope Preprocessing Script

**What astrolab uses it for:** The `calibrate_register_stack` template is shaped directly around the pipeline Naztronomy worked out in this script. The stage sequence -- convert, calibrate (CFA-aware, debayer), background extract, plate-solve, register, rejection stack -- is the same pipeline, in the same order, for the same reason: it's what actually produces clean stacks from smart-telescope OSC data. astrolab does not include any of Naz's Python source. What it took is the recipe: the understanding of which Siril commands to call, in which order, with which sequencing rationale. That recipe was independently reimplemented as a set of cacheable graph nodes in astrolab's DAG runner.

**Script:** https://github.com/naztronaut/siril-scripts/blob/main/Naztronomy-Smart_Telescope_PP.py  
**Project:** https://github.com/naztronaut/siril-scripts  
**Author:** Nazmus Nasir (Naztronomy) -- https://www.naztronomy.com  
**License:** GNU General Public License v3 or later (GPL-3.0-or-later); copyright (c) Nazmus Nasir 2025

When getting into astrophotography, and after purchasing a Dwarf 3, Naztronomy had the best videos on how to process the data in Siril, along with a hand-crafted Siril script to make this easier for beginners. Without this script, I likely would have given up on trying to learn how Siril worked. That said, Siril's UI/UX is still quite complex (even with Naz's script), and quickly iterating on renders can be quite time-intensive.

As such, I set out to build Astrolab, to make the process easier. While it doesn't necessarily directly use Naz's code, it does make heavy use of the processing OSC processing pipeline.

Thank you, Naz.

---

## starbash (prior art for multi-scope ingest)

**What astrolab took from it:** The FITS-header signatures used to identify
NINA, ZWO ASIAIR, and Seestar captures (see
[`server/catalog/classify.py`](../server/catalog/classify.py)) and the
filter alias map ([`server/catalog/filter_aliases.py`](../server/catalog/filter_aliases.py))
were derived by inspecting the per-scope header dumps that
[starbash](https://github.com/geeksville/starbash) ships under
`doc/fits/` along with its alias tables.

**Project:** https://github.com/geeksville/starbash
**Author:** Kevin Hester (`kevinh@geeksville.com`)
**License:** GNU General Public License v3 (GPLv3); copyright (c) Kevin Hester 2025

No starbash code is included in astrolab. The mappings here are factual
observations about how each capture program writes its FITS headers, re-
implemented clean-room. starbash is a CLI-driven, batch-oriented "recipe
runner" - a different shape of tool than astrolab - but its cross-scope
inventory of FITS dialects and filter-name conventions saved several days
of guesswork.

Thank you, Kevin.

---

## Siril SPCC database

**What astrolab uses it for:** Spectrophotometric color calibration (the
`color_calibrate` node). Siril needs the camera sensor's and filter's spectral
curves; astrolab vendors the few it uses under `catalogs/spcc/`.

**Source:** https://gitlab.com/free-astro/siril-spcc-database  
**License:** GNU General Public License v3 (GPLv3)

`osc_filters/DWARFLAB_DWARF_3_Astro.json` is not in that database: astrolab
digitized it from DWARFLAB's "D3 Astro Filter" graph. It is published under the
same license so it can go upstream.

---

## OpenNGC catalog

**What astrolab uses it for:** Target name resolution and sky coordinate lookup.
The catalog is vendored under `catalogs/openngc/` as CSV files.

**Source:** https://github.com/mattiaverga/OpenNGC  
**Author:** Mattia Verga  
**License:** CC BY-SA 4.0

This catalog is covered by a separate license carve-out in astrolab's own
`LICENSE` file.

---

## d3-celestial constellation lines

**What astrolab uses it for:** The constellation lines and names drawn on the
sky atlas. Converted to `ui/static/atlas/constellations.json` (positions rounded
to 0.01 degrees, other languages dropped).

**Source:** https://github.com/ofrohn/d3-celestial  
**Author:** Olaf Frohn  
**License:** BSD 3-Clause

```
Copyright (c) 2015, Olaf Frohn
All rights reserved.

Redistribution and use in source and binary forms, with or without modification, are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the above copyright notice, this list of conditions and the following disclaimer.

2. Redistributions in binary form must reproduce the above copyright notice, this list of conditions and the following disclaimer in the documentation and/or other materials provided with the distribution.

3. Neither the name of the copyright holder nor the names of its contributors may be used to endorse or promote products derived from this software without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
```

---

## DSS colour survey (HiPS)

**What astrolab uses it for:** The sky imagery on the atlas and the Tonight
thumbnails. Tiles are fetched from ESA Sky on demand and cached on disk; none
are bundled.

**Source:** https://skies.esac.esa.int/DSSColor  
**Credit:** Digitized Sky Survey, STScI/NASA; colour composite by CDS.
