"""Export canonical masks as a MATLAB meshing case (raw/ DICOMs + seg/ mask stacks).

The downstream MATLAB workflow builds its own ``seg/info.mat`` from ``raw/`` via
``readdata``, so this stage deliberately writes only the DICOM subset and the mask
stacks and leaves all geometry derivation to that validated code.
"""

from __future__ import annotations

import json
import math
import shutil
from pathlib import Path
from typing import Any

import nibabel as nib
import numpy as np
import pydicom

from vtseg.dicom.paths import resolve_source_dicoms
from vtseg.errors import NormalizationError
from vtseg.provenance import (
    base_provenance,
    git_commit,
    package_version,
    software_versions,
    utc_now,
    write_json,
    write_provenance,
)
from vtseg.segmentation.normalize import CANONICAL_MASKS

# MATLAB file/variable name -> how it is built from the canonical masks.
MATLAB_MASKS = {
    "Lendo": "lv_blood_pool",
    "Rendo": "rv_blood_pool",
    "myocardium": "myocardium",
    "Epi": None,  # union of the three canonical masks
}
EXPORT_MANIFEST = "vtseg_export_manifest.json"


def _rv_free_wall_proxy(
    rv_blood_pool: np.ndarray,
    lv_blood_pool: np.ndarray,
    myocardium: np.ndarray,
    *,
    distance_mm: float,
    in_plane_spacing_mm: tuple[float, float],
) -> np.ndarray:
    """Return only the new voxels added by a per-slice physical RV dilation."""
    from scipy.ndimage import distance_transform_edt

    proxy = np.zeros_like(rv_blood_pool, dtype=bool)
    for index in range(rv_blood_pool.shape[2]):
        rv_slice = rv_blood_pool[:, :, index]
        if not np.any(rv_slice):
            continue
        expanded = distance_transform_edt(
            ~rv_slice,
            sampling=in_plane_spacing_mm,
        ) <= distance_mm
        proxy[:, :, index] = (
            expanded
            & ~rv_slice
            & ~lv_blood_pool[:, :, index]
            & ~myocardium[:, :, index]
        )
    return proxy


def _base_to_apex_indices(epicardium: np.ndarray) -> tuple[list[int], str]:
    """Infer which end of a short-axis stack is basal from endpoint area.

    The biv-me-derived epicardial extent is larger at the basal end than at the
    apical end for the expected short-axis acquisition.  When the endpoints are
    indistinguishable, preserve prepared-volume order and require visual review.
    """
    areas = epicardium.sum(axis=(0, 1))
    nonempty = np.flatnonzero(areas)
    if nonempty.size == 0:
        raise NormalizationError("masks are empty; nothing to export")
    first, last = int(nonempty[0]), int(nonempty[-1])
    reference_order = list(range(epicardium.shape[2]))
    if areas[last] > areas[first]:
        return list(reversed(reference_order)), "reference_last_endpoint_larger"
    if areas[first] > areas[last]:
        return reference_order, "reference_first_endpoint_larger"
    return reference_order, "endpoint_areas_indistinguishable_reference_order_used"


def select_slice_indices(
    ordered_indices: list[int],
    *,
    start_slice: int = 1,
    end_slice: int | None = None,
    count: int | None = None,
) -> list[int]:
    """Select a range in the chosen order, always retaining its two endpoints."""
    total = len(ordered_indices)
    end_slice = total if end_slice is None else end_slice
    if start_slice < 1 or end_slice < start_slice or end_slice > total:
        raise NormalizationError(
            f"slice range must be within 1-{total} and start must not exceed end"
        )
    selected = ordered_indices[start_slice - 1 : end_slice]
    if count is None:
        return selected
    if count < 2:
        raise NormalizationError("at least two slices are required when --slices is used")
    if count > len(selected):
        raise NormalizationError("requested slice count exceeds the selected base-to-apex range")
    # Integer rounding distributes any unavoidable one-slice differences over
    # the stack while retaining both selected endpoints exactly.
    positions = np.rint(np.linspace(0, len(selected) - 1, count)).astype(int)
    return [selected[int(position)] for position in positions]


def preview_matlab_slices(
    mask_directory: str | Path,
    reference_directory: str | Path,
    *,
    slice_order: str = "base_to_apex",
) -> dict[str, Any]:
    """Describe the ordered positions without writing a MATLAB case.

    Reference z-indices are zero-based, while the positions accepted by
    ``export-matlab-seg`` are one-based.  DICOM filenames are deliberately not
    included: the preview is for choosing a geometric range before DICOM files
    are copied into an ignored MATLAB review case.
    """
    masks_path = Path(mask_directory).expanduser().resolve()
    reference = Path(reference_directory).expanduser().resolve()
    selection_path = reference / "source" / "selected_series.json"
    image_path = reference / "volume" / "image.nii.gz"
    if not selection_path.is_file() or not image_path.is_file():
        raise NormalizationError(f"reference is not a prepared case: {reference}")

    image = nib.load(str(image_path))
    volumes: dict[str, np.ndarray] = {}
    for name in CANONICAL_MASKS:
        path = masks_path / f"{name}.nii.gz"
        if not path.is_file():
            raise NormalizationError(f"missing canonical mask: {path}")
        mask = nib.load(str(path))
        if mask.shape != image.shape or not np.allclose(mask.affine, image.affine, atol=1e-4):
            raise NormalizationError(f"{name} does not share the reference geometry")
        volumes[name] = np.asanyarray(mask.dataobj) > 0

    epicardium = volumes["lv_blood_pool"] | volumes["rv_blood_pool"] | volumes["myocardium"]
    for first, second in (
        ("lv_blood_pool", "rv_blood_pool"),
        ("lv_blood_pool", "myocardium"),
        ("rv_blood_pool", "myocardium"),
    ):
        overlap = int(np.count_nonzero(volumes[first] & volumes[second]))
        if overlap:
            raise NormalizationError(f"{first} and {second} overlap in {overlap} voxels")

    base_to_apex, reason = _base_to_apex_indices(epicardium)
    if slice_order == "base_to_apex":
        ordered, order_reason = base_to_apex, reason
    elif slice_order == "reference":
        ordered, order_reason = list(range(image.shape[2])), "explicit_reference_order"
    elif slice_order == "reverse_reference":
        ordered, order_reason = list(reversed(range(image.shape[2]))), "explicit_reverse_reference_order"
    else:
        raise NormalizationError("slice order must be 'base_to_apex', 'reference', or 'reverse_reference'")

    slices = [
        {
            "position": position,
            "reference_z_index": index,
            "foreground_voxels": int(epicardium[:, :, index].sum()),
        }
        for position, index in enumerate(ordered, start=1)
    ]
    nonempty = [item["position"] for item in slices if item["foreground_voxels"] > 0]
    if not nonempty:
        raise NormalizationError("masks are empty; nothing to export")
    return {
        "slice_order": slice_order,
        "slice_order_reason": order_reason,
        "total_positions": len(slices),
        "suggested_start_slice": nonempty[0],
        "suggested_end_slice": nonempty[-1],
        "slices": slices,
    }


def export_matlab_case(
    mask_directory: str | Path,
    reference_directory: str | Path,
    output_directory: str | Path,
    *,
    slices: int | None = None,
    start_slice: int = 1,
    end_slice: int | None = None,
    slice_order: str = "base_to_apex",
    slicer_approved: bool = False,
    keep_original: bool = True,
    rv_free_wall_mm: float = 0.0,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Export canonical masks as a MATLAB meshing case.

    With ``keep_original`` (the default) the export folder holds two copies of
    the case: ``work/``, where MATLAB reads, corrects and meshes, and
    ``original/``, a read-only copy of the exported masks and DICOMs that
    nothing later touches. Keeping the pristine export beside the working copy
    means a manual stage can always be compared with, or restarted from, what
    was exported, and a two-way file sync never sees the same file edited on
    both sides. ``keep_original=False`` writes the single flat layout.
    """
    masks_path = Path(mask_directory).expanduser().resolve()
    reference = Path(reference_directory).expanduser().resolve()
    output = Path(output_directory).expanduser().resolve()
    if not slicer_approved:
        raise NormalizationError(
            "MATLAB export requires completed 3D Slicer review; rerun with --slicer-approved"
        )
    if output.exists():
        raise NormalizationError(f"refusing to overwrite existing MATLAB case: {output}")
    case_root = output / "work" if keep_original else output

    selection_path = reference / "source" / "selected_series.json"
    image_path = reference / "volume" / "image.nii.gz"
    if not selection_path.is_file() or not image_path.is_file():
        raise NormalizationError(f"reference is not a prepared case: {reference}")
    selection = json.loads(selection_path.read_text(encoding="utf-8"))
    modality = selection.get("series_characterization", {}).get("modality")
    if modality not in {"CT", "MR"}:
        raise NormalizationError(f"MATLAB export requires CT or MR reference data, got {modality!r}")
    if not math.isfinite(rv_free_wall_mm) or rv_free_wall_mm < 0:
        raise NormalizationError("--rv-free-wall-mm must be a finite, non-negative distance")
    if rv_free_wall_mm > 0 and modality != "CT":
        raise NormalizationError("--rv-free-wall-mm is supported only for CT MATLAB exports")
    instance_paths = resolve_source_dicoms(
        selection["selected_instance_paths"],
        data_root=Path(repo_root) / "data" if repo_root is not None else None,
    )

    image = nib.load(str(image_path))
    volumes: dict[str, np.ndarray] = {}
    for name in CANONICAL_MASKS:
        path = masks_path / f"{name}.nii.gz"
        if not path.is_file():
            raise NormalizationError(f"missing canonical mask: {path}")
        mask = nib.load(str(path))
        if mask.shape != image.shape or not np.allclose(mask.affine, image.affine, atol=1e-4):
            raise NormalizationError(f"{name} does not share the reference geometry")
        volumes[name] = np.asanyarray(mask.dataobj) > 0
    if len(instance_paths) != image.shape[2]:
        raise NormalizationError("prepared volume and selected instance list disagree")

    canonical_epicardium = (
        volumes["lv_blood_pool"] | volumes["rv_blood_pool"] | volumes["myocardium"]
    )
    for first, second in (
        ("lv_blood_pool", "rv_blood_pool"),
        ("lv_blood_pool", "myocardium"),
        ("rv_blood_pool", "myocardium"),
    ):
        overlap = int(np.count_nonzero(volumes[first] & volumes[second]))
        if overlap:
            raise NormalizationError(f"{first} and {second} overlap in {overlap} voxels")

    rv_proxy: np.ndarray | None = None
    in_plane_spacing_mm = tuple(float(value) for value in image.header.get_zooms()[:2])
    if rv_free_wall_mm > 0:
        if any(not math.isfinite(value) or value <= 0 for value in in_plane_spacing_mm):
            raise NormalizationError(
                "RV free-wall initialization requires valid positive in-plane NIfTI spacing"
            )
        rv_proxy = _rv_free_wall_proxy(
            volumes["rv_blood_pool"],
            volumes["lv_blood_pool"],
            volumes["myocardium"],
            distance_mm=rv_free_wall_mm,
            in_plane_spacing_mm=in_plane_spacing_mm,
        )
        epicardium = canonical_epicardium | rv_proxy
        matlab_myocardium = (
            epicardium & ~volumes["lv_blood_pool"] & ~volumes["rv_blood_pool"]
        )
    else:
        # Keep the established export path exactly unchanged when the feature is off.
        epicardium = canonical_epicardium
        matlab_myocardium = volumes["myocardium"]

    # A MATLAB-only initialization must not change the established source-slice
    # direction or selection semantics.
    base_to_apex, base_to_apex_reason = _base_to_apex_indices(canonical_epicardium)
    base_to_apex_positions = {index: position + 1 for position, index in enumerate(base_to_apex)}
    if slice_order == "base_to_apex":
        ordered, order_reason = base_to_apex, base_to_apex_reason
    elif slice_order == "reference":
        ordered, order_reason = list(range(image.shape[2])), "explicit_reference_order"
    elif slice_order == "reverse_reference":
        ordered, order_reason = list(reversed(range(image.shape[2]))), "explicit_reverse_reference_order"
        base_to_apex_positions = {index: position + 1 for position, index in enumerate(ordered)}
    else:
        raise NormalizationError("slice order must be 'base_to_apex', 'reference', or 'reverse_reference'")
    indices = select_slice_indices(
        ordered,
        start_slice=start_slice,
        end_slice=end_slice,
        count=slices,
    )
    slice_selection = "all_selected_range_slices" if slices is None else "evenly_spaced_selected_range"
    slicer_approval_time = utc_now()

    # MATLAB reads raw/ in lexical file-name order.  Give each copied source a
    # generated, zero-padded name so that this order is exactly NIfTI's z-index
    # order, independent of the original export's filenames or InstanceNumber.
    ordered = indices

    raw_dir = case_root / "raw"
    seg_dir = case_root / "seg"
    for directory in (
        raw_dir, seg_dir, case_root / "mesh", case_root / "remesh", case_root / "global",
        case_root / "visualizations",
    ):
        directory.mkdir(parents=True)
    if output.name == "matlab":
        (output.parent / "slicer").mkdir(exist_ok=True)

    # MATLAB's readdata globs strcat(path,'*.dcm') and is case-sensitive on Linux, so the
    # extension is mandatory; appending it to a zero-padded stem preserves dir()'s name sort.
    names = [f"slice_{position + 1:04d}.dcm" for position in range(len(ordered))]
    for index, name in zip(ordered, names):
        shutil.copy2(instance_paths[index], raw_dir / name)

    source_slice_metadata = []
    for index in ordered:
        dataset = pydicom.dcmread(str(instance_paths[index]), stop_before_pixels=True)
        position = getattr(dataset, "ImagePositionPatient", None)
        source_slice_metadata.append({
            "source_dicom_filename": instance_paths[index].name,
            "source_dicom_path": str(instance_paths[index]),
            "image_position_patient": [float(value) for value in position] if position is not None else None,
        })

    try:
        from scipy.io import savemat
    except ImportError as exc:
        raise NormalizationError("SciPy is required for MATLAB mask export") from exc

    stacks = {
        "Lendo": volumes["lv_blood_pool"],
        "Rendo": volumes["rv_blood_pool"],
        "myocardium": matlab_myocardium,
        "Epi": epicardium,
    }
    if rv_proxy is not None:
        stacks["rv_free_wall_proxy"] = rv_proxy
    written = {}
    for label, volume in stacks.items():
        stack = np.ascontiguousarray(volume[:, :, ordered])
        savemat(str(seg_dir / f"{label}.mat"), {label: stack}, do_compression=True)
        written[label] = [int(stack[:, :, k].sum()) for k in range(stack.shape[2])]

    manifest = {
        "schema_version": 1,
        "mask_source": str(masks_path),
        "reference_case": str(reference),
        "series_uid": selection["series_uid"],
        "slice_count": len(ordered),
        "slice_selection": slice_selection,
        "slice_order": slice_order,
        "slice_order_reason": order_reason,
        "slicer_review": {
            "approved": True,
            "approval_recorded_at": slicer_approval_time,
        },
        "start_slice_base_to_apex": start_slice,
        "end_slice_base_to_apex": end_slice if end_slice is not None else image.shape[2],
        "reference_index_steps": [
            abs(int(ordered[index + 1]) - int(ordered[index]))
            for index in range(len(ordered) - 1)
        ],
        "matlab_variable_names": {name: name for name in stacks},
        "mask_dimensions": [int(image.shape[0]), int(image.shape[1]), len(ordered)],
        "slices": [
            {
                "matlab_index": position + 1,
                "dicom_file": names[position],
                "reference_volume_index": int(index),
                "base_to_apex_reference_slice": base_to_apex_positions[int(index)],
                **source_slice_metadata[position],
                "epi_voxels": written["Epi"][position],
                "lendo_voxels": written["Lendo"][position],
                "rendo_voxels": written["Rendo"][position],
            }
            for position, index in enumerate(ordered)
        ],
    }
    manifest["modality"] = modality
    if rv_proxy is not None:
        proxy_counts = written["rv_free_wall_proxy"]
        manifest["rv_free_wall_proxy"] = {
            "enabled": True,
            "requested_dilation_mm": float(rv_free_wall_mm),
            "method": "per-slice 2D Euclidean distance transform",
            "in_plane_spacing_mm": list(in_plane_spacing_mm),
            "source_mask": "rv_blood_pool.nii.gz",
            "output_stack": "seg/rv_free_wall_proxy.mat",
            "definition": (
                "dilated RV minus original RV, LV blood pool, and canonical myocardium"
            ),
            "proxy_voxels_per_matlab_slice": proxy_counts,
        }
        for entry, count in zip(manifest["slices"], proxy_counts):
            entry["rv_free_wall_proxy_voxels"] = count
    write_json(seg_dir / EXPORT_MANIFEST, manifest)
    write_json(case_root / "manifest.json", manifest)

    model_options = {
        "mask_source": str(masks_path),
        "slice_selection": slice_selection,
        "slice_order": slice_order,
        "slice_order_reason": order_reason,
        "matlab_stack_order": "zero-padded generated raw file names match NIfTI z-index order",
        "matlab_geometry": "per-slice DICOM positions; supports nonuniform selected spacing",
        "info_mat": "not written; generate with readdata(raw_path, seg_path)",
        "slicer_review": {
            "approved": True,
            "approval_recorded_at": slicer_approval_time,
        },
    }
    warnings = [
        "MATLAB mask stacks assume readdata orders raw/ by file name; verify against "
        f"seg/{EXPORT_MANIFEST} before meshing",
        "selected endpoints are always retained; intermediate selected slices can differ by one "
        "reference slice and MATLAB uses their actual DICOM positions",
        "base-to-apex ordering is inferred from endpoint epicardial area; visually confirm "
        "the first and last exported slices before manual correction",
        "masks are model-derived, not manual contours; review them before meshing",
    ]
    if rv_proxy is not None:
        model_options["rv_free_wall_proxy"] = manifest["rv_free_wall_proxy"]
        warnings.append(
            "RV free-wall proxy is a geometric initialization from RV blood-pool dilation, "
            "not an automated RV myocardium segmentation; inspect and correct every slice"
        )

    provenance = base_provenance(
        git_commit=git_commit(repo_root) if repo_root else None,
        input_study_uid=selection["study_uid"],
        selected_series_uid=selection["series_uid"],
        selected_temporal_frame=selection.get("selected_temporal_frame"),
        modality=modality,
        source_dicom_count=len(ordered),
        prepared_volume_dimensions=manifest["mask_dimensions"],
        voxel_spacing=list(image.header.get_zooms()[:3]),
        affine=image.affine.tolist(),
        segmentation_backend="matlab-meshing-export",
        model_task="canonical_masks_to_matlab_seg_case",
        model_options=model_options,
        device="cpu",
        output_files=[str(Path("raw") / name) for name in names]
        + [str(Path("seg") / f"{label}.mat") for label in stacks],
        software_versions={**software_versions(), "scipy": package_version("scipy")},
        warnings=warnings,
    )
    write_provenance(case_root / "provenance.json", provenance)
    if keep_original:
        _write_original_copy(output, case_root)
    return manifest


def _write_original_copy(output: Path, work: Path) -> None:
    """Copy the exported masks and DICOMs to ``original/`` and make them read-only."""
    original = output / "original"
    original.mkdir()
    for name in ("raw", "seg"):
        shutil.copytree(work / name, original / name)
    for name in ("manifest.json", "provenance.json"):
        shutil.copy2(work / name, original / name)
    for path in sorted(original.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        path.chmod(0o555 if path.is_dir() else 0o444)
    original.chmod(0o555)
    (output / "README.md").write_text(
        "# MATLAB export\n\n"
        "- `work/` is the MATLAB case: run `vtseg.main_bivme_lge_tetmesh` or "
        "`vtseg.main_ct_tetmesh` on it (or on this folder; they step into `work/`). "
        "Corrections and meshes are written here, and only here.\n"
        "- `original/` is a read-only copy of the exported DICOMs and mask stacks, "
        "kept so the manual stage can always be compared with or restarted from "
        "what was exported. Nothing writes here after the export.\n\n"
        "To restart the manual stage, delete `work/`, copy `original/` to `work/`, "
        "make the copy writable, and recreate the empty `mesh/`, `remesh/`, "
        "`global/` and `visualizations/` folders.\n",
        encoding="utf-8",
    )
