# Helper performance: persistent workers, whole-assembly cache, part order

What `src/serve.py` does to make a big SolidWorks import faster, how it was measured, and what is still slow.
Measured with `tools/bench_helper.py` on the public Hydro assembly (`Hydro_CAD.zip`, the `v0.0.1` release asset of this
repository: 1.45 GB, 440 SolidWorks files, 453 parts to convert, 2,231 placed instances).

## What changed (0.2)

| | Before (0.1) | Now (0.2) |
|---|---|---|
| Conversion processes | a new Python process per part (`warm.py`): interpreter start plus the numpy/scipy/converter imports every time | `--jobs` persistent workers (`src/convpool.py`, `src/worker.py`), started with the helper and reused across parts and jobs. A part that hangs is still killed at `--timeout` (its worker is replaced), and each worker is replaced after 100 parts. `--one-shot-workers` goes back to the old way |
| Opening the same file again | upload again, extract again, plan again, and every part again: the part cache saved the meshing, but each part still started a process, wrote its GLB and read its features again, and the mates were solved again | **whole-assembly cache** (`src/asmcache.py`, `<work>/asm`): the file is kept with its plan, drawings, properties, mates and part GLBs, and a second open replays them at once. The viewer works out the file's identity from its last few KB and asks first (`POST /jobs {"cached": ...}`), so the file is not even uploaded. Only parts an earlier selection left out are converted. `--asm-cache-gb` (default 20) bounds it, least recently used first |
| Spline surfaces | evaluated with dense basis matrices: every point against every control point of the surface (`geom.py` `Nurbs.surface`, 82% of a big spline part's time) | each point blends only the (degree+1)² control points it depends on. The output is the same to the bit (2,504 surfaces compared; GLBs byte-identical), so existing part caches stay valid |
| Part order | smallest first | unchanged by default. `--order mixed` (a third of the workers start on the biggest parts) and `big-first` are there to compare: measured below, mixed ends at the same time and shows parts later |
| Mates | solved after the last part | solved alongside the conversion, on the core `--jobs` leaves free |
| Part reports | a part that converted but had no holes, bosses or openings was announced as done and then as failed (an `else` on the wrong `if`), so the viewer could draw it red | done only |

The identity of a ZIP is SHA-256 over its size and its central directory to the end of the file: the directory holds
every member's CRC-32, sizes and times, so a change to any member changes it, and the viewer reads only the tail of
even a multi-GB file (2 ms for Hydro). Other files are hashed whole. An entry is also tied to the converter version, so
a converter change makes every entry a miss.

Nothing leaves the helper's machine: the cache is in its own work dir, as the part cache always was.

## Measurements

4 cores, 15 GB, `--jobs 3`, nothing else running. Times in seconds from the start of the import (upload included).

| Hydro | 0.1 | 0.2 |
|---|---|---|
| Cold open: everything converted | 1,809 | **528** (3.4x faster) |
| Second open of the same file | 212 (uploaded, extracted and planned again; part cache warm) | **1.5** (no upload; after a helper restart too) |
| Plan ready (the boxes are on screen) | 18 | 13 |
| Parts done, 50% / 90% / all (from the selection) | 136 / 791 / 1,733 | 81 / 273 / 514 |
| Mates ready | 1,791 | 114 |
| Sum of the per-part conversion times | 4,804 | 1,291 |
| Slowest part | 218 | 103 |
| Parts reported failed | 19 (10 of them wrongly, see above) | 9 |

Step by step (cold open, all parts):

| Change | All parts done | 90% done | Sum of part times |
|---|---|---|---|
| 0.1 | 1,733 | 791 | 4,804 |
| + persistent workers, mates alongside | 1,200 | 492 | 3,309 |
| + `--order mixed` instead (not kept) | 1,205 | 655 | 3,409 |
| + sparse spline evaluation (0.2) | 514 | 273 | 1,291 |

The ten slowest parts on their own: 1,746 s before the spline change, 418 s after (up to 13x per part).

## Where the time still goes

A big part's time is almost all meshing of its curved (B-spline) faces: one of Hydro's slowest parts has 18 faces,
and decoding its file took 0.1 s while meshing took 199 s (before the spline change). After that change, a profile of
such a part would show what is next: `BSpline.design_matrix` (now the larger share of an evaluation), the Newton
projection (`BSurf.inv`, 12 fixed iterations for every point), and the ear clipping of the ring between a face's
interior grid and its boundary (10 s of that part's 144 s). Next steps, by expected value:

1. ~~Progressive detail for big parts~~: done, see "Progressive detail" below.
2. Faster spline meshing still: evaluate the basis once per knot span instead of through `design_matrix`, and stop the
   Newton projection per point once it has converged.
3. Smaller GLBs (quantized positions and normals, `KHR_mesh_quantization`): Hydro's parts are 514 MB of GLB.

## Progressive detail (points, faces, solid)

A part that is still converting after `SLD_PREVIEW_AFTER` seconds (default 1.0) shows its progress in the viewer
instead of a plain box, in three stages, each in the part's own coordinates:

1. **Points**: the part's edges, sampled as dots (a glTF `POINTS` mesh, at most 30,000 points), sent once its bodies
   are decoded, which takes well under a second even for Hydro's biggest parts.
2. **Faces**: every face meshed so far, as a triangle mesh, sent again at most every `SLD_PREVIEW_EVERY` seconds
   (default 2.0) while meshing goes on. The viewer draws it grey and see-through.
3. **Solid**: the finished part (`part_done`), as before.

Parts that finish within the first second (most of them) send no preview, so a small assembly sees no change and no
extra traffic. `--no-preview` turns it off. Code: `src/preview.py` (the `Previewer` hook called by `export.build_mesh`
after each face), `src/worker.py` / `src/convpool.py` (a `{"preview": ...}` line on the worker's stdout), `src/serve.py`
(the `part_preview` event and `GET /jobs/{job}/previews/{n}.glb`). Tests: `tests/test_preview.py` here and
`tests/sld-preview-browser.mjs` in ipb_viz.

What it costs: each faces stage re-writes every face so far on the converting thread, so the next one waits at least
30 times as long as the last write took (`SLD_PREVIEW_COST_RATIO`). Measured on Hydro's second-biggest part (13 MB
file, about 90 s), converted twice each way: 88.5 / 89.9 s without previews against 107.7 / 104.0 s (+19%, 25
stages) with a fixed 2 s interval, and 91.1 / 89.2 s against 90.6 / 97.1 s (+4% on average, 9 to 10 stages) with the
adaptive one. Smaller parts (15 and 47 s) showed no difference beyond run-to-run noise.

## Reproducing

```
python3 tools/bench_helper.py Hydro_CAD.zip --serve <old checkout>/src/serve.py --label OLD --opens 2 --json old.json
python3 tools/bench_helper.py Hydro_CAD.zip --label NEW --opens 2 --restart --json new.json [-- --order mixed]
```

Each run starts its own helper with a fresh work dir (or `--work`). Open 2 reuses the helper (with `--restart`, a new
helper on the same work dir), so it shows what a second look at the same model costs. Run nothing else meanwhile:
the numbers are CPU-bound.
