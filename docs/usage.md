# Detailed usage

The full command walkthrough, moved here from the top-level README. For a
short overview see [the README](../README.md); for lab setup see
[README-short.md](../README-short.md).

This is an experimental, non-clinical environment for measuring how much of a
manual cardiac segmentation stage can be replaced or reduced while preserving
the geometry required by a later VT/ECGI workflow. It is intentionally separate
from the legacy MATLAB project and does not modify source DICOM data.

Milestone 1 provides structured DICOM inspection, explicit series/frame
selection, full-volume DICOM-to-NIfTI preparation, modality routing, a CT
TotalSegmentator adapter, an experimental cine-CMR biv-me adapter, canonical
masks, automated mask QC, provenance, and 3D Slicer-ready files. The maintained
MATLAB workflow reviews/corrects imported masks and generates biventricular
meshes for approved MRI and short-axis CT cases.

For the complete repeatable operator procedure, including authorized data
placement, server inference, Slicer review, MATLAB correction/meshing, and
result synchronization, use [the Manual Review and Mesh Runbook](manual-workflow.md).

## Canonical mask interface

Every configured automatic backend must produce these downstream names:

```text
lv_blood_pool.nii.gz
rv_blood_pool.nii.gz
myocardium.nii.gz
combined_labels.nii.gz
```

`combined_labels.nii.gz` is `uint8`: 0 background, 1 LV blood pool, 2 RV
blood pool, and 3 myocardium. Individual masks are the editable source of
truth; the combined file is validated from them. Backend-specific labels do not
leave the adapter. For CT, the mapping is:

```text
heart_ventricle_left  -> lv_blood_pool
heart_ventricle_right -> rv_blood_pool
heart_myocardium      -> myocardium
```

These volumetric masks are the inputs to the maintained MATLAB surface and
tetrahedral mesh workflow. Mesh quality still requires visual review.

## Modality status

- **CT:** TotalSegmentator `heartchambers_highres` is the first backend under
  evaluation. It is a licensed task (free academic/non-commercial licensing is
  available upstream). Native CT and a matching short-axis MPR can be compared
  on the MPR grid in Slicer; a reviewer explicitly promotes one candidate for
  MATLAB correction and meshing. See [the CT backend guide](ct-backend.md).
- **MRI:** biv-me is available as an experimental backend for multi-view cine
  CMR DICOM only. It is not valid for CT and does not segment scar in static
  MDE/LGE. A separate rigid alignment stage can transfer fitted cine geometry
  into a native LGE grid. The adapter preserves
  native guidepoints and meshes, then rasterizes one selected phase into the
  prepared source geometry. See [docs/bivme-backend.md](bivme-backend.md).
- **Human QC:** all outputs are research results and require visual inspection
  and, when necessary, correction in 3D Slicer before downstream experiments.

## Setup

Python 3.11/3.12 is a conservative choice for a fresh CT environment. On the
lab server, use the Python 3.11 / CUDA 12.1 `vtseg-ct121` environment for GPU
inference. The older `vtseg-ct` environment uses a CUDA 13 PyTorch build and is
discovery-only on the server's CUDA 12.4 driver.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e '.[dev]'
```

The base dependencies include `pylibjpeg`/`pylibjpeg-libjpeg` because the
representative local exports use JPEG Lossless Process 14 pixel encoding.

For CT inference, install the pinned optional backend in that isolated environment:

```bash
python -m pip install -e '.[ct]'
totalseg_info --classes -ta heartchambers_highres
totalseg_set_license -l YOUR_ACADEMIC_OR_COMMERCIAL_LICENSE
python -m vtseg check-ct-backend
```

Do not place a license value in Git-tracked configuration or shell history.
TotalSegmentator stores a validated license in its user configuration.

### Data

The scans are not stored in this repository. On the CBL server they live in
one shared folder, and `data/diagnostics` is a symlink to it, so every clone
reads the same authorized studies without uploading or copying them:

```text
/scratch/dd9585/VT/vtseg-data/diagnostics
```

After cloning, create the link once:

```bash
ln -s /scratch/dd9585/VT/vtseg-data/diagnostics data/diagnostics
```

New studies go into that same folder, one folder per case, so that every
clone sees them.

Git ignores everything under `data/` except `data/README.md`.

## Workflow

Inspect without loading pixels:

```bash
python -m vtseg inspect-dicom /path/to/local/patient-export
```

The command reports Study/Series UIDs, acquisition metadata, geometry
consistency, repeated positions, and defensible temporal structure. It does not
silently choose an acquisition.

Prepare a static series:

```bash
python -m vtseg prepare-series /path/to/local/patient-export \
  --series SERIES_INSTANCE_UID \
  --output results/local-case
```

Prepare one explicitly selected cine frame (zero-based):

```bash
python -m vtseg prepare-series /path/to/local/patient-export \
  --series SERIES_INSTANCE_UID \
  --frame 0 \
  --output results/local-case
```

Run CT segmentation and QC:

```bash
python -m vtseg segment-ct results/local-case --device gpu

# For a very large CT with constrained system memory:
python -m vtseg segment-ct results/local-case --device gpu --force-split
```

For the complete CT route, prepare both the native cardiac CT and the matching
short-axis DICOM MPR in separate `results/legacy/` cases. Run TotalSegmentator
on each, map the native masks with `map-ct-masks-to-mpr`, inspect both pairs from
`collect-review`, then use `promote-ct-candidate` to create a MATLAB-ready
`results/best/` case. The exact commands and slice-selection instructions are
in [the manual workflow runbook](manual-workflow.md#ct-to-matlab-workflow).

Run the separately installed biv-me backend on a prepared cine-CMR case:

```bash
python -m vtseg check-bivme-backend \
  --bivme-root .backends/biv-me \
  --python-executable "$HOME/miniconda3/envs/bivme311/bin/python"

python -m vtseg segment-mri-bivme results/local-mri-case \
  --dicom-directory /path/to/multiview-cine-cmr-dicoms \
  --bivme-root .backends/biv-me \
  --python-executable "$HOME/miniconda3/envs/bivme311/bin/python" \
  --device gpu

python -m vtseg align-bivme-lge results/local-mri-case \
  --dicom-directory /path/to/full-cardiac-mr-study

python -m vtseg export-matlab-seg \
  results/local-mri-case/segmentation/bivme/lge_aligned/normalized \
  --reference results/local-mri-case/references/lge \
  --output results/local-mri-case/manual/matlab \
  --slicer-approved \
  --start-slice 1 --end-slice 100 --slices 12
```

`align-bivme-lge` registers and rasterizes in-process rather than shelling out,
so it needs the `registration` extra (`pip install -e ".[registration]"`,
SimpleITK and PyVista) or must be run from the biv-me environment.

The prepared source volume must be an explicit frame from a cine MR series. The
full multi-view CMR DICOM directory is passed to biv-me by a temporary symlink;
the adapter does not copy DICOM pixels into this repository.

`export-matlab-seg` writes an ignored MATLAB case with DICOM files in `raw/`
and matching `Lendo.mat`, `Rendo.mat`, `Epi.mat`, and `myocardium.mat` stacks
in `seg/`. The required `--slicer-approved` flag confirms that the matching
image and masks passed visual review and records that acknowledgment in
the export manifest and provenance. It orders the stack base-to-apex from the
mask extent. `--start-slice`
and `--end-slice` are one-based positions in that order; `--slices` retains
both endpoints and distributes intermediate slices as evenly as possible. In MATLAB, run
`vtseg.main_bivme_lge_tetmesh` from the tracked `matlab/` directory (after
`setup_vtseg` verifies an ignored repo-local `<repo>/.external/iso2mesh`
installation when present, or a separately installed iso2mesh configured by
`VTSEG_ISO2MESH`)
with the exported case directory; it opens the imported masks for correction,
then produces the legacy biventricular mesh outputs. Pass `true` as its third
argument to launch the manual LGE scar workflow before meshing.

Before meshing, `vtseg.visualize_bivme_lge_masks(case_directory)` opens an interactive
MATLAB review window with image/mask contours, a slice slider, a mask-fill
toggle, and adjustable fill opacity.

After meshing, `vtseg.visualize_bivme_lge_results(case_directory)` combines that
interactive review with generated surface/tetrahedral mesh and node-value
figures. Its optional third argument enables slice-to-mesh animation.

Re-run mask QC after a controlled mask update:

```bash
python -m vtseg qc-masks results/local-case
```

Import MATLAB-corrected masks back into the canonical manual location:

```bash
python -m vtseg import-matlab-seg results/local-mri-case/manual/matlab \
  --reference results/local-mri-case/references/lge \
  --output results/local-mri-case/manual/normalized
```

### Fresh Cine-MRI to Manual Review

Store authorized DICOM studies in ignored `data/diagnostics/` storage (a local
symlink is supported); do not add imaging data to Git. For each case, use the
full original cardiac-MR Diagnostics directory, not a Weasis MPR export. The
study must include multi-view cine bSSFP/FIESTA acquisitions for biv-me and a
native LGE/MDE acquisition for alignment.

```bash
study=data/diagnostics/CASE/Diagnostics
case=results/case-mri

# Write an ignored inventory, review it locally, and select an explicit cine
# short-axis series UID and temporal frame.
python -m vtseg inspect-dicom "$study" --json "$case/source/dicom_inventory.json"
python -m vtseg prepare-series "$study" --series SERIES_INSTANCE_UID --frame FRAME \
  --output "$case"

# Run only after confirming this shell owns the selected GPU allocation.
CUDA_VISIBLE_DEVICES=GPU_ID python -m vtseg check-bivme-backend
CUDA_VISIBLE_DEVICES=GPU_ID python -m vtseg segment-mri-bivme "$case" \
  --dicom-directory "$study" --device gpu

# Selects native LGE/MDE, phase-matches cine geometry, and writes LGE-space masks.
python -m vtseg align-bivme-lge "$case" --dicom-directory "$study"
```

Both stages collect the reviewable pairs into `<case>/review/`:
`1_cine_fit/`, `2_cine_lge_phase/`, and `3_lge/`, each holding an
`_image.nii.gz` and a `_labels.nii.gz` of matching geometry, named for the run
they came from (`3_nsha06-mri-bound_lge_image.nii.gz`). In 3D Slicer open one
folder at a time, loading the image as a Volume and the labels as a
LabelMapVolume; because the run name is in the file name, two runs can be
compared side by side without their node names clashing. `vtseg collect-review "$case"` rebuilds them for an
existing case. Review alignment and masks before choosing the base-to-apex
slice range for MATLAB export. Preview the one-based
export positions first; the suggested range excludes empty slices, and each
entry maps an export position to a zero-based LGE reference index:

```bash
python -m vtseg preview-matlab-slices \
  "$case/segmentation/bivme/lge_aligned/normalized" \
  --reference "$case/references/lge"
```

Then export the reviewed range:

```bash
python -m vtseg export-matlab-seg \
  "$case/segmentation/bivme/lge_aligned/normalized" \
  --reference "$case/references/lge" --output "$case/manual/matlab" \
  --slicer-approved \
  --start-slice START --end-slice END --slices COUNT
```

`--start-slice` and `--end-slice` use the one-based **source slice** numbers
shown during the base-to-apex MATLAB review. Use those reviewed source numbers
directly with the default slice order. For example, retaining source slice 25
through source slice 100 as 20 evenly spaced MATLAB slices is:

```bash
python -m vtseg export-matlab-seg \
  "$case/segmentation/bivme/lge_aligned/normalized" \
  --reference "$case/references/lge" \
  --output "$case/manual/matlab-source-025-100-20slices" \
  --slicer-approved \
  --start-slice 25 --end-slice 100 --slices 20
```

This retains both endpoints. Do not add `--slice-order reference` when
selecting reviewed source slice numbers; that option instead selects by the
prepared NIfTI reference-volume order.

The export directory holds `work/`, the case MATLAB reads and writes, and
`original/`, a read-only copy of the exported masks and DICOMs that nothing
touches afterwards (`--flat` writes the single-folder layout instead).

In MATLAB, add the repository `matlab/` folder, run `setup_vtseg`, then run
`vtseg.main_bivme_lge_tetmesh` on the export directory; it steps into `work/`.
After correction and mesh generation, use `import-matlab-seg` above on the same
directory to create canonical manual NIfTI masks and QC.

Expected case outputs are:

```text
results/local-case/
├── source/
│   ├── dicom_inventory.json
│   ├── selected_series.json
│   └── preparation_provenance.json
├── volume/image.nii.gz
├── segmentation/totalsegmentator/
│   ├── raw/
│   ├── normalized/
│   │   ├── lv_blood_pool.nii.gz
│   │   ├── rv_blood_pool.nii.gz
│   │   ├── myocardium.nii.gz
│   │   └── combined_labels.nii.gz
│   ├── segmentation_metadata.json
│   └── provenance.json
└── manual/
    ├── slicer/
    ├── matlab/{raw,seg,mesh,remesh,global}/
    └── normalized/
```

biv-me outputs are backend-scoped so they can coexist with other experiments:

```text
results/local-mri-case/
├── segmentation/bivme/
│   ├── raw/
│   │   ├── guidepoints/
│   │   ├── models/
│   │   └── execution.log
│   ├── normalized/
│   │   ├── lv_blood_pool.nii.gz
│   │   ├── rv_blood_pool.nii.gz
│   │   ├── myocardium.nii.gz
│   │   └── combined_labels.nii.gz
│   ├── segmentation_metadata.json
│   └── provenance.json
└── segmentation/bivme/qc/mask_qc.json
```

The entire `results/` tree is ignored except its placeholder README. UIDs and
source paths occur only in ignored case-level metadata and console output.

## ECG recordings (VT validation data)

The NIPS/mapper recordings (`.dat`, Halifax body-surface-mapping format: 154
channels at 8192 Hz) can be measured to check VT cycle length, duration and
morphology:

```bash
PYTHONPATH=src python -m vtseg ecg-measure data/clinical/<...>/*.dat --output <folder>
```

For each recording it writes a JSON file and a 12-lead PNG (derived from
electrodes RA 1, LA 2, LL 3, V1 25, V2 39, V3 54, V4 61, V5 72, V6 76), plus a
`summary.tsv`. It reports the longest fast, regular run of beats (cycle length,
duration, whether it fills the file), the bundle-branch pattern from lead V1,
dead leads and a signal-quality grade. The frontal axis is not reported: it
was unreliable in validation and the vest's "limb" electrodes sit on the torso
(the JSON keeps it as `frontal_axis_deg_unreliable` for internal checks only). Beats preceded by a
pacing stimulus (drive trains, ATP) are excluded, and recordings where most
12-lead electrodes carry no ECG are reported as unusable. A 15-second file can
only show part of an episode, so "sustained" is not decided from the file
alone. The headers contain a timestamp and an identifier: keep recordings and
outputs in ignored folders. The PNG needs the optional `ecg` extra
(`matplotlib`).

Helper scripts for the VT inventory (all outputs belong in ignored folders):

- `scripts/scan_ecg_runs.py OUT.tsv FILES...` lists *every* fast, regular,
  unpaced run in each recording, not just the longest. Use it on long
  (10-minute) files or on folders without a NIPS log to find the VT episodes.
- `scripts/carto_summary.py EXPORT_DIR OUT_DIR` summarises an unpacked CARTO 3
  text export: maps, voltage of the main map, rhythm during mapping, VisiTag
  ablation sites, PaSo VT templates (with timing relative to the first ablation burn) and
  pace maps matching each VT template (JSON + figure). Always pass `--map NAME`
  for the substrate (voltage) map: the largest map can be an activation map
  recorded during VT. `--site-map NAME` (repeatable) adds maps, such as the RV
  map, for the voltage at ablation sites (nearest point within 5 mm; farther
  sites are reported as unresolved). RF time is the time with power > 5 W
  (`rf_on_s`); the VisiTag tag time is reported separately and is shorter.
  Pace-map matches use CARTO's own score (`PMISCorrelations.txt`, >= 0.8);
  PaSo strips that cannot be read in full are flagged. The pace-map exit
  estimate in the JSON is experimental and unvalidated (pace-map positions are
  not exported). Wall labels (basal/mid, septal/lateral...) are a rough,
  unvalidated frame built from the aortic, RV and pulmonary-artery meshes and
  are only given when a mesh named exactly "PA" exists.
  Only `Version.txt`, `*_car.txt`, `*.mesh`, `VisiTagExport/`, `PaSoExport/`,
  `*_Point_Export.xml` and the main map's `*_ECG_Export.txt` are read, so a
  partial unzip that skips the other per-point files is enough.
- `scripts/carto_timing.py PATIENT_DIRS... --dates-dir data/clinical/_dates`
  says whether each CARTO VT template was saved before the first ablation
  burn, during ablation or after it, and gives the CARTO study day relative
  to the documented NIPS and ablation days (days only).

CARTO exports from the lab are password-protected zips; a person enters the
password (`7z x`), and the inner export zip is then unpacked normally.

## Conservative behavior

- All coherent spatial slices are retained; no 12/16/20-slice subsampling occurs.
- Repeated positions require a consistent `TemporalPositionIdentifier` or
  `TriggerTime` across all slice locations and an explicit `--frame`.
- Instance-number patterns alone are not considered proof of cardiac phase.
- Mixed geometry, irregular spacing, ambiguous cine, and enhanced multiframe
  DICOM fail clearly instead of being collapsed into a questionable volume.
- NIfTI affines are built from DICOM patient geometry. DICOM LPS world
  coordinates are explicitly converted to NIfTI RAS; array order is never used
  as a substitute for patient-space orientation.

## Tests

```bash
python -m pytest
```

Tests use synthetic non-PHI DICOM and NIfTI fixtures. TotalSegmentator model
inference and real-case Slicer review are intentionally separate integration and
validation activities.

## Current non-goals

The pipeline does not automate CT scar/fat segmentation or downstream VT/ECGI
analysis. The MATLAB `Gen_mesh`, `iso2meshEP`, and `corLoc2Gol` stages are still
required for manual mesh generation; this repository has not replaced them.

See [docs/pipeline.md](pipeline.md),
[docs/legacy-pipeline.md](legacy-pipeline.md), and
[docs/validation.md](validation.md).
