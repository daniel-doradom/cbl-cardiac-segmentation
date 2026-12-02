# Handover: laptop-first workflow

From 2026-12-02 the laptop clone is the ground truth for this project. The lab
server only runs jobs (TotalSegmentator, biv-me, MATLAB batch). Code, docs and
decisions are committed from the laptop. Patient data and results stay out of
Git, as before (see `CLAUDE.md`).

## What is where

| What | Where | In Git | Size | Can be rebuilt from the repo? |
| --- | --- | --- | --- | --- |
| Code, tests, docs, MATLAB package | `src/`, `tests/`, `docs/`, `matlab/` | yes | small | n/a |
| Raw scans (DICOM, 16 NSHA cases) | `data/diagnostics/` | no | ~15 GB | **no**, source data |
| Weasis short-axis MPR exports | `data/derived/weasis-exports/` | no | ~18 GB | **no**, made by hand in Weasis |
| MPR shortcuts per case | `data/derived/short-axis-mpr/`, `data/derived/ct-mpr/` | no | symlinks only | yes, they point into `weasis-exports/` |
| Pipeline runs | `results/legacy/<run>/` | no | ~24 GB | automatic parts yes (given the data); **manual parts no** |
| Chosen run per case | `results/best/<case>` | no | symlinks | no, records a person's Slicer verdict |
| Slide figures, shared zips | `results/figures/`, `results/share/` | no | ~30 MB | yes |
| Run tables, Slicer verdicts, series lists | `docs/*.local.md`, `docs/nsha_selected_usable_series-my.md` | no (ignored) | small | **no** |
| biv-me and its model weights | `.backends/biv-me` | no | ~3.9 GB | yes, see `docs/bivme-backend.md` |
| iso2mesh | `.external/iso2mesh` | no | ~43 MB | yes, download again |
| Earlier lab pipeline material | `my_ECGI_Pipeline/` | no | ~2 GB | no (copy of shared lab files) |
| Old results snapshot | `.local-archive/` | no | ~1.8 GB | superseded by `results/legacy/` |

"Manual parts" in `results/` that cannot be regenerated:
- MATLAB corrections and meshes in `<run>/manual/<export>/work/`;
- `results/best` picks;
- `review/review.json`.

## Outputs that live only on the server until copied

Everything in the table marked "no" in the Git column. `results/` is also
mirrored to the laptop by the two-way Unison sync (`docs/manual-workflow.md`).
`data/` is not synced and must be copied once. Exact server paths and copy
commands are in the ignored `docs/handover.local.md`.

## Gotcha: stored absolute paths

Prepared cases record their DICOM inputs as absolute server paths
(`results/legacy/<run>/source/selected_series.json`). `export-matlab-seg` copies
DICOMs from those paths. When a stored path does not exist, it now looks for the
same file under this repo's `data/` folder: the part after `diagnostics/` is
looked up in `data/diagnostics/`, and the part after `weasis-exports/` in
`data/derived/weasis-exports/`. If any file is still missing, the export stops
before writing anything. The three `nsha03-mri-adaptive*` runs point to scans
that no longer exist anywhere, so they cannot be exported.

## Half-finished

- **CT cases 9 and 10, extended to the valves** (2026-11-10). They were
  re-exported with more basal slices, as the clinician asked at the 2026-11-06
  VT meeting:
  - `nsha09-ct`: `matlab-native-mapped-rv-wall-3mm-k295-479-28slices`
  - `nsha10-ct`: `matlab-native-mapped-rv-wall-3mm-k385-660-29slices`

  Manual MATLAB correction has not started. The top 3-4 slices of each have
  only partial automatic masks and need hand drawing.
- **Older CT exports with partial manual review**:
  - `nsha09-ct` `k350-479` (review saved, partial mesh);
  - `nsha10-ct` `k472-660` (review saved);
  - `nsha04-ct` `rv-wall-3mm-k664-833` (mesh work).
- **MATLAB neighbour-slice suggestions** (Grow/shrink, Review Islands) are
  merged and covered by tests, but still need a hands-on check in the GUI.
- **MRI**: 3 of 7 cases are usable; NSHA06 is the best. No manual correction yet.
- **Scar**: not segmented automatically; the manual LGE scar step exists for MRI only.
