# Viewer integration spec: progressive SolidWorks import for ipb_viz

Status: **helper and viewer patch implemented** (see `viewer/README.md`; the ipb_viz change is a patch file, not yet applied). This repo owns the converter side (sections 2-4); the viewer side
(section 5) is written down as a contract so it can be built separately. `ipb_viz` was read, never modified, to write this.

## 1. Goals

From the viewer's existing **Import CAD file** dialog, a user drops either
- a single `.sldprt`,
- a single `.sldasm` (parts alongside it are optional), or
- a SolidWorks **Pack and Go** `.zip` (flat folder of parts + assemblies; the converter already matches parts by file name,
  so a flat or nested layout both work),

and sees: (1) progress, (2) the assembly's *shape* almost immediately, (3) real part geometry appearing in its correct place
as each part finishes, (4) a usable partial model if anything stalls or fails.

## 2. What the viewer does today (read from `ipb_viz` @ 76ab6b1)

- `handleCadFile(file)` takes **one** file; `.sldprt/.sldasm` are rejected with a "convert to STEP first" message.
- `.glb` is parsed whole with `GLTFLoader.parse` -> `showImportedCad(group)`, which clears any other asset, calls
  `collectCadParts()` (numbers every `isMesh` by traversal order; used by the sidebar list, click-highlight, B/W callouts and
  the assembly manual), applies the orientation guess (`+Y` up / `+Z` front for `.glb`), and fits the camera.
- Every mesh is treated as one part, so the viewer expects **one Mesh per instance** (shared geometry is fine).
- Pack-and-Go bundles are already a concept in the repo (Windows-only `convert-solidworks*.ps1`: "if a bundle contains any
  `.sldasm`, only assemblies are converted"). The new path follows the same rule and needs no SolidWorks install.

## 3. Where conversion runs

GitHub Pages is static, so conversion cannot run in the page for large assemblies.

**Chosen: local helper** `python3 src/serve.py` (to be written), listening on `127.0.0.1:<port>`. The page talks to it with
`fetch` + Server-Sent Events. Nothing leaves the user's machine and there is no size limit. A hosted service and an in-browser
(Pyodide) path were considered and deferred (a 1.4 GB ZIP does not fit comfortably in browser memory).

Items to verify before building the viewer side (cannot be tested from this environment):
- An `https://` Pages origin calling `http://127.0.0.1` (allowed in Chromium/Firefox as a secure-context exception; Safari may
  block it). Chromium's Private Network Access preflight needs `Access-Control-Allow-Private-Network: true` from the helper.
- The helper sends `Access-Control-Allow-Origin` for the Pages origin only, and binds to loopback only.

## 4. Helper API (converter side)

All bodies JSON unless noted. Coordinates: **metres, SolidWorks' own frame (Y-up)**, i.e. the frame the current GLB export
already uses (no root rotation). Matrices are 16 numbers in glTF column-major order (the same list written into GLB nodes),
so `new THREE.Matrix4().fromArray(m)` applies directly.

| Endpoint | Purpose |
|---|---|
| `POST /jobs` | Body = the raw file (`.sldprt`, `.sldasm` or `.zip`), header `X-Filename`. Streams to disk. Returns `{job}`. |
| `POST /jobs` (JSON `{"cached": identity, "filename"}`) | Starts an import of a file the helper already imported, **without an upload** (the whole-assembly cache, `docs/perf-helper.md`). `identity` is `src/asmcache.py`'s `file_identity` (the viewer computes the same in `sld-helper-client.js`, `fileIdentity`). `200 {job, cached: true}`, or `404` when the helper does not have it: upload as usual. Events are the same as a cold import's, with `cached: true` on `plan`, on each `part_done` that came from the cache, and on `job_done` (plus `converted`, the number of parts it still had to convert). |
| `GET /jobs/{job}/events` | SSE stream of the events below (replays history on reconnect via `Last-Event-ID`). |
| `GET /jobs/{job}/parts/{key}.glb` | One part, in part coordinates, shared by all of its instances. |
| `GET /jobs/{job}/previews/{n}.glb` | One stage of a slow part's progressive detail: the `url` of a `part_preview` event (`docs/perf-helper.md`). |
| `GET /jobs/{job}/assembly.glb` | The assembly with whatever has finished so far (the "export partial" button). |
| `GET /jobs/{job}/docs/{n}.pdf` | A drawing PDF the upload's Pack-and-Go bundled alongside the model (`n` = the index from `plan`'s `docs`, not the filename -- see below). |
| `GET /jobs/{job}/sheets/{n}.png` | The 640x480 preview image of one sheet of a SolidWorks drawing (`.SLDDRW`) the upload carried (`n` = the `idx` from the `drawings` event). |
| `POST /jobs/{job}/cancel` | Stops workers; finished parts stay available. |
| `POST /jobs/{job}/select` | Body `{"all": true}` or `{"instance_ids": [...]}`. Answers the pause described under `plan` below. Returns `{ok}`; `ok: false` means the job already passed the gate (done, or already answered) and this had no effect. |
| `POST /jobs/{job}/keepalive` | No body. Bumps the `--select-timeout` clock while a "choose what to load" modal is still on screen (see "Selection gate" below). Returns `{ok}`; `ok: false` means the gate had already closed -- harmless, the next `select` call will surface that the normal way. |
| `GET /health` | `{version, ok, auth, replay}` so the page can tell the helper is not running and show how to start it. |

### Events (in order of first occurrence)

- `plan` - sent within ~seconds, **before any geometry**. Built from the assembly's component tree (plain XML with a bounding
  box per component):
  `{name, instances:[{id, path, part, name, nha, level, matrix, bbox:[min3,max3], hidden, suppressed, config?, assembly?, key?, file?}], parts:[{key, file, bytes}], missing:[file], docs:{partKey:[{idx, filename}]}, sldasm_files_found, top_level_assemblies:[file], assembly_refs, part_refs}`.
- `properties` (sent in batches of up to 200 files, a little after `plan`, alongside the conversion; omitted for a file with no properties streams, e.g. the older OLE2 format):
  `{files:{key:{partNumber?, partNumberSource?, description?, revision?, custom:{name:value}, sw:{configuration, bomPartNumber, title, subject, comments, author}, configs:{configurationName:{partNumber?, description?, revision?, custom:{...}}}}}}`.
  `key` is the part's or sub-assembly's file name run through the same normalization as a part key, so match it exactly as `docs` is. Read by `src/props.py` from the file's own
  `docProps` streams: `partNumber` is a custom property you set (`partNumberSource: "custom:<property name>"`, matched by the names Part Number, PartNo, PN, Document Number ...)
  or, when none is set, SolidWorks' computed `SW-BOM Part Number` (`partNumberSource: "bom"`; it equals the file name unless the document's BOM option says otherwise).
  `configs` holds the same fields per configuration (a PDM setup usually sets the part number there): a component instance's `config` (see `plan`) names the one it uses.
  This service only reads the properties; what a part number means for a model is the viewer's decision.
- `drawings` (sent once, a little after `plan`, only when the upload held `.SLDDRW` files; read alongside the conversion):
  `{drawings:[{key, filename, sheets:[{idx, name, w, h, nativeSize?}], refs:[partKey]}]}`. `key` is the drawing's file name run through the same
  normalization as a part key, so match it to a part or assembly by name exactly as `docs` is; `refs` are the part keys of the models the
  drawing lists as referenced (its components, not a per-sheet link: the file does not record which model each sheet shows). Each sheet's
  `idx` addresses `GET /jobs/{job}/sheets/{idx}.png`. `nativeSize` (present only when found) is the sheet format the file names, read from its definition stream as text (`{system: "solidworks", style: "A3", standard: "ISO" | "ANSI", orientation, via: "text-scan", confidence: "low", scope: "sheet" | "document"}`): **best effort and unverified against real drawings** (none was available when it was written); it reports nothing rather than guess. Check it on a real file with `python3 src/slddrw.py FILE.SLDDRW`.
  `docs` maps a part key to the drawing PDF(s) the upload bundled under that same filename stem (matched purely by name --
  there is no cross-reference for this in the component tree itself, so an oddly-named drawing simply won't match). Each
  entry's `idx` addresses `GET /jobs/{job}/docs/{idx}.pdf`; `filename` is the original name, for display and for picking
  among several candidates when more than one PDF normalizes to the same key. Empty (`{}`) when the upload had no PDFs,
  or wasn't a `.zip` to begin with (a lone `.sldprt`/`.sldasm` upload has nothing alongside it to bundle).
  `id` is the stable per-instance index (0..n-1); it never changes for the life of the job. `level` is the indenture level
  (1 = direct child of the top assembly, incrementing per nesting level); `nha` is the "next higher assembly" -- the
  immediate parent's own key, `null` for a direct child of the top assembly. A row with `part: null` and `assembly: true`
  is a sub-assembly, not a part: it carries `key` (its own part-number-equivalent, from its `.SLDASM` filename) and `file`
  instead of `part`, exists purely to give the indentured tree structure and an `nha` to look up, and is never converted.
  A lone `.sldprt` is a plan with one identity-matrix instance (no assembly rows, `nha: null`, `level: 1`).
  The last four fields are a diagnostic for "why is everything the same level": `sldasm_files_found` is how many `.sldasm`
  files the upload contained at all; `top_level_assemblies` is which of those `plan()` actually walked as a top-level
  assembly (normally exactly one -- more than one either means the ZIP genuinely bundles unrelated assemblies, or that
  `top_level()` in `batch.py` failed to recognize one of them as referenced by another and is worth a second look);
  `assembly_refs`/`part_refs` count, across the whole walk, how many references resolved to another `.sldasm` vs. a leaf
  `.sldprt`. `assembly_refs: 0` against a real, present `.sldasm` means the component tree itself has no sub-assembly
  nesting in it -- every part really is a direct child of the top assembly in SolidWorks' own data, not a parsing bug.
  **The job then pauses** (see "Server behaviour" below) until the page answers with `POST /jobs/{job}/select`.
- `plan` also carries `duplicates_hidden: [{part, kept, hidden}]`: leaf instances of one part at the identical world pose (per-configuration copies, duplicate `<n>` components) are collapsed to the first, within one top-level assembly; the same part at different poses is never collapsed.
- `convert_started {instances_selected, instances_total}` - sent once the pause above is resolved, before the first
  `part_started`. `instances_total` counts every leaf (non-assembly) instance from `plan`; `instances_selected` is how many
  will actually be converted.
- `part_preview {key, url, stage, ...}` - progressive detail of a part still converting after a second (`docs/perf-helper.md`):
  `stage: "points"` (with `points`, the part's edges as a glTF POINTS mesh) first, then `stage: "faces"` (with `faces_done`,
  `faces_total`, `triangles`: the faces meshed so far) one or more times, always before that part's `part_done`. Only
  the newest matters; a viewer may ignore them all. Not sent with `--no-preview` or for a cached part.
- `part_started {key}` / `part_done {key, url, tris, failed_faces, sec}` / `part_failed {key, reason}`
  (reasons are short codes: `timeout`, `unsupported_surface:<type>`, `ole2`, `no_body`, `missing_file`, `error:<text>`). A part with no decodable body fails with `error:NoBody(... [class=<cls>: detail])` and the event also carries `class`: `reader_gap` (a body is present but could not be decoded: a body type/version the reader lacks), `faceless` (bodies decode, none has faces: wire/sheet/reference geometry) or `empty` (no Parasolid geometry in the file).
- `part_features {key, features}` - after a part's `part_done`, its mechanical features (`src/features.py`), for placing a circuit board in its
  enclosure: `{units: "m", holes: [{at, axis, d, depth, span}], bosses: [{at, axis, d, length, span, hole}], cutouts: [{at, normal, u_axis, v_axis,
  shape: "round"|"rect"|"other", w, h, area, outline: [[u, v]...], thickness}], standoff: {at, axis, length, od, hole, ends, section} | null}`, all in the
  part's own frame (the frame of its GLB and its instance matrix). Holes and bosses are concave / convex cylinders covering most of a turn; cutouts are a
  planar face's inner loops whose walls go in behind it (not where a boss rises), one record for both faces of a wall with its `thickness`; `standoff` is
  set when the whole part is a standoff-sized prism on one axis. Not sent for a part whose features could not be read (the part itself is unaffected).
- `progress {parts_done, parts_total, instances_ready, instances_total, elapsed_s}`. `instances_total` here is
  `instances_selected` from `convert_started`, not every instance in `plan` -- a deselected part is never "pending", it
  simply never existed for the rest of the job.
- `mates {joints, mates}` - the decoded mates/joints (same content as the GLB root `extras` today); sent when available.
- `job_done {ok, parts_ok, parts_failed, seconds}`. A stalled job emits no further events; the helper also sends a `: keep-alive`
  comment every 10 s so the page can tell "slow" from "dead".

### Server behaviour

- Parts are converted in parallel in **separate processes with a hard kill on timeout** (per-part default 600 s, configurable with `--timeout`; a part that times out is retried once with `--retry-factor` times that).
  The processes are `--jobs` **persistent workers** (`src/convpool.py`, `src/worker.py`) started with the helper and reused across parts and jobs; a killed or crashed worker is replaced, and each is replaced after 100 parts. `--one-shot-workers` goes back to a new process per part.
  Hangs inside native numpy code cannot be interrupted by an in-process alarm; this was observed on the facility data.
- Results are cached on disk by file hash (+ bounding box), so re-importing is instant and a cancelled job loses nothing.
- **Whole-assembly cache** (`src/asmcache.py`, `<work>/asm`, `--asm-cache-gb`, default 20, least recently used first): each imported file is kept with its plan, drawings, properties, mates and part GLBs. Opening it again replays those at once (no upload with `{"cached": ...}`, no extraction, no planning, no conversion) and only converts parts an earlier selection left out. `--no-cache` turns it off with the part cache.
- Order: smallest parts first (fast visible progress); heavy outliers last.
- A part referenced by an assembly but absent from the upload is reported as `missing_file` and stays a box. A `Copy_of_X` / `Copy of X` reference is first retried as `X` before being declared missing.
- One job at a time per helper by default; a second import cancels the first.
- **Selection gate:** after emitting `plan`, the job always pauses (up to `--select-timeout`, default 1800s/30min *of no
  activity*, see below) for a `POST /jobs/{job}/select`. This lets the page show a "pick which assemblies/parts to load"
  modal for a large import *before* spending any CPU converting parts the user doesn't want, without the helper needing
  to know or care how big "large" is -- that threshold lives entirely in the page, which can just answer `{"all": true}`
  immediately for a small import so the pause is imperceptible. A client that never answers (closed tab, a viewer built
  before this existed) does not hang the job forever: past the timeout the helper proceeds as if `{"all": true}` had
  been posted, i.e. exactly the old unconditional behavior. `POST .../cancel` while paused wakes the job immediately
  instead of waiting out the timeout.
- **Keepalive:** `--select-timeout` is measured from the last `POST /jobs/{job}/keepalive` (or from `plan` if none has
  arrived yet), not from a single fixed deadline -- a page showing a "choose what to load" modal should ping this
  endpoint periodically (e.g. every 60s) for as long as that modal is open, so a person taking their time with a huge
  instance list (or who just gets pulled away mid-decision) doesn't come back to find the helper already converted
  everything out from under them. An older page that doesn't know about this endpoint simply never pings, so its
  behavior is unchanged: the timeout still measures from `plan` in that case, same as before this existed.

## 5. Viewer contract (to be implemented in ipb_viz, not here)

1. **Entry points.** Drop/browse accepts `.sldprt .sldasm .zip` in addition to today's formats; `.zip`/SolidWorks files go to the
   helper, everything else keeps its current path. If `/health` fails, show "start the helper: `python3 src/serve.py`" instead of
   the current convert-to-STEP message.
2. **On `plan`:** decide which instances to actually load, then `POST /jobs/{job}/select` to unblock the job (see "Selection
   gate" above) -- below some instance-count threshold, answer `{"all": true}` immediately so small imports see no change at
   all; above it, show a modal built from `plan.instances` (sortable/filterable by `level`, `part`/`key`, `name`, `nha`),
   `POST /jobs/{job}/keepalive` on an interval for as long as that modal stays open (see "Keepalive" above -- otherwise a
   real person picking through a huge list can lose their selection to the timeout through no fault of their own), and
   answer with `{"instance_ids": [...]}` once the user confirms. **Check the response's `ok`.** `ok: false` means the gate had
   already closed (the `--select-timeout` elapsed first) and the job is already converting everything regardless of what was
   picked -- a selection that arrives late is silently discarded server-side, never queued or retried, so a page that doesn't
   check this will show a scene built for a selection the helper never used while it keeps converting far more in the
   background. On `ok: false`, fall back to loading everything client-side too (matching what's actually happening) and tell
   the user why, rather than building a group for instance ids the helper ignored. Only then create the import group and, for each *selected,
   non-assembly* instance, one `Mesh` with a `BoxGeometry` sized from `bbox`, a flat translucent "pending" material, `matrix`
   applied, `name` = last path segment, `userData.instanceId = id`. Then call the existing `collectCadParts()` and fit the
   camera **once**. Part numbers are therefore stable for the whole import (they are assigned from the selected instances'
   fixed order), so selection, the sidebar list and callouts do not shuffle as parts arrive. A deselected instance is simply
   never added to the scene -- not shown as a box, not counted anywhere.
3. **On `part_done`:** fetch the part GLB once, take its geometry/material, and assign `mesh.geometry` (shared) to every pending
   mesh of that part. Do not recreate meshes, do not renumber, do not refit the camera. Dispose of the box geometry.
4. **On `part_failed`:** leave the box, tint it red, tooltip = reason; list it in the progress panel.
5. **Progress panel** in the import dialog / sidebar: a bar from `progress`, counts `ready / total`, failed list, elapsed, and a
   "stalled?" hint if no event arrives for >30 s. Buttons: **Cancel** and **Keep partial model** (close the dialog, leave the
   scene as it is; boxes remain for unfinished parts).
6. **Orientation.** Use the `.glb` default (`+Y` up, `+Z` front) so the existing opt-in Orientation control still works.
7. **Scale/performance.** The viewer makes one `Mesh` per instance. The facility's biggest assembly has 2,890 instances, so
   expect to need either `InstancedMesh` per part or an option to hide/skip small hardware; decide after measuring in the viewer.
8. **Unresolved parts toggle.** Boxes for parts that failed or never finished are controlled by a user toggle ("Show unresolved
   parts", on by default while importing). It applies to the 3D view, the B/W callout diagram and the assembly manual; when off,
   those parts are hidden and skipped in the parts list numbering used for output. They are never drawn as if they were real geometry.
9. **Drawing PDFs.** On selecting a part (3D click, or the sidebar list), look up its `partKey` in `plan`'s `docs`; if present,
   offer the matching PDF(s) -- a direct open for one match, a small picker (by `filename`) for more than one -- fetched from
   `GET /jobs/{job}/docs/{idx}.pdf`. No match is the common case (not every part has its own drawing, and matching is by
   filename stem only) and should be silent, not an error.

## 6. What this repo will deliver

1. `src/serve.py` implementing section 4, built on `src/batch.py` (already does extraction, the process-per-part pool with kill on
   timeout, the disk cache and a per-file report).
2. Per-part GLB output + the `plan` builder (component-tree walk already exists in `sldasm2glb.py`).
3. A fake-data mode (`serve.py --replay report.json`) so the viewer can be developed without waiting for real conversions.
4. Converter fixes found on real data (listed in the README status section as they land).

## 7. Decisions

- **Packaging:** Python 3 on the user's machine is required for now (`pip install numpy scipy`). No bundled executable.
- **Large assemblies:** left to a performance evaluation once the viewer path exists. Default is one `Mesh` per instance; switch to
  `InstancedMesh` per part and/or hide-small-hardware only if measurements on the facility assembly demand it.
- **Unresolved parts:** the user can toggle them on/off. Each failed or pending part keeps its box; a "Show unresolved parts" toggle
  (sidebar + manual options) controls whether the boxes are shown in the 3D view, the B/W diagram and the assembly manual.

- **Desktop first.** Browser and helper on the same machine (`127.0.0.1`), so no tunnel is needed. An optional `--token` (header or `?token=`) is supported. The Android phone is a later viewer-only client (load the exported GLB, or use a tunnel to the desktop helper).
- **Delivery to ipb_viz:** landed via [ipb_viz#1](https://github.com/RonClemens/ipb_viz/pull/1), merged.

## Requested of the converter (open)

Questions from ipb_viz that need the converter side or real data. Masked: no part numbers (use `P1`, `A1`, ...). Tracked in ipb_viz, label `needs-host-answer`.

- **ipb_viz #90, reference designators:** do the SolidWorks files carry reference designators (component names, file properties) that could ride on each `plan` instance as `refDes`? Answer here or on the issue.
- **ipb_viz #91, over-counted part:** for one part whose instance count exceeds its BOM quantity, attach from the `plan` event: each instance's `path` (masked), `config`, `<n>`, `suppressed`, `hidden`, the translation of `matrix` in mm, and `duplicates_hidden`.

## Instance counts: what `plan` does and how to diagnose a mismatch

`plan` lists every placement in the component tree, **except** that within one top-level assembly an instance of the same part at the identical
pose (translation to 1 µm after rounding to 6 decimals in metres, same rotation, same hidden/suppressed flags) is kept once; the others are
reported in `duplicates_hidden: [{part, kept, hidden}]` (paths, not counts). Nothing else is merged. The collapse was added for ipb_viz #85
and has not yet been checked against that import.

To see why a part renders more often than its BOM quantity, run `python3 tools/plan_dups.py <assembly>.SLDASM --top 5`. It reads the instance
list **before** the collapse and prints, per part (masked as P1.. / A1..): instances, distinct poses, parents, configurations, same-pose
extras, hidden/suppressed counts and the first 12 instances. Reading: same-pose extras = instances - 1 -> duplicates the collapse removes;
distinct poses = instances -> placed several times (BOM quantity is per assembly); several configurations -> per-configuration copies.
Pose is rounded to 1 mm here. Tested by `tests/test_plan_dups.py`.
