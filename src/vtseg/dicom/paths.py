"""Find a prepared case's source DICOMs when the stored absolute paths are gone.

Prepared cases record their DICOM inputs as absolute paths on the machine that
prepared them (``source/selected_series.json``). When the case is used on
another machine, those paths usually do not exist, but the same files sit in
this repository's ``data/`` folder. The two data folders keep their names
everywhere, so the part of the stored path after the folder name is enough to
find the file again.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from vtseg.errors import NormalizationError

# Folder name in a stored path -> where that folder lives under the repo's data/.
DATA_FOLDERS = {
    "diagnostics": Path("diagnostics"),
    "weasis-exports": Path("derived") / "weasis-exports",
}


def _repo_relative_candidate(stored: Path, data_root: Path) -> Path | None:
    parts = stored.parts
    for index, part in enumerate(parts):
        if part in DATA_FOLDERS:
            return data_root / DATA_FOLDERS[part] / Path(*parts[index + 1 :])
    return None


def resolve_source_dicoms(paths: Iterable[str | Path], data_root: Path | None) -> list[Path]:
    """Return a readable location for every stored DICOM path, or raise.

    A stored path that exists is used as is. Otherwise, when ``data_root`` is
    given and the path runs through a known data folder (``diagnostics`` or
    ``weasis-exports``), the same file is looked up under ``data_root``. All
    paths are checked before anything is copied, so a missing scan stops the
    export before it writes a half-finished case.
    """
    resolved: list[Path] = []
    missing: list[Path] = []
    for value in paths:
        stored = Path(value)
        if stored.is_file():
            resolved.append(stored)
            continue
        candidate = _repo_relative_candidate(stored, data_root) if data_root else None
        if candidate is not None and candidate.is_file():
            resolved.append(candidate)
        else:
            missing.append(stored)
    if missing:
        where = f" or under {data_root}" if data_root else ""
        raise NormalizationError(
            f"{len(missing)} source DICOM file(s) not found at their stored paths{where}; "
            f"first missing: {missing[0]}"
        )
    return resolved
