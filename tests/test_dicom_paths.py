import pytest

from vtseg.dicom.paths import resolve_source_dicoms
from vtseg.errors import NormalizationError


def _touch(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"dicom")
    return path


def test_existing_paths_are_used_as_stored(tmp_path):
    stored = _touch(tmp_path / "elsewhere" / "diagnostics" / "case" / "1.dcm")
    _touch(tmp_path / "repo" / "data" / "diagnostics" / "case" / "1.dcm")
    assert resolve_source_dicoms([str(stored)], tmp_path / "repo" / "data") == [stored]


def test_missing_paths_are_found_under_the_repo_data_folders(tmp_path):
    data = tmp_path / "data"
    scan = _touch(data / "diagnostics" / "case" / "a" / "1.dcm")
    mpr = _touch(data / "derived" / "weasis-exports" / "series" / "2.dcm")
    stored = [
        "/server/scratch/vtseg-data/diagnostics/case/a/1.dcm",
        "/server/scratch/vtseg-data/weasis-exports/series/2.dcm",
    ]
    assert resolve_source_dicoms(stored, data) == [scan, mpr]


def test_missing_files_stop_before_anything_is_copied(tmp_path):
    data = tmp_path / "data"
    _touch(data / "diagnostics" / "case" / "1.dcm")
    stored = [
        "/server/vtseg-data/diagnostics/case/1.dcm",
        "/server/vtseg-data/diagnostics/case/2.dcm",
        "/server/unrelated/3.dcm",
    ]
    with pytest.raises(NormalizationError, match="2 source DICOM file"):
        resolve_source_dicoms(stored, data)


def test_without_a_data_root_only_stored_paths_count(tmp_path):
    with pytest.raises(NormalizationError, match="first missing: /server/diagnostics/1.dcm"):
        resolve_source_dicoms(["/server/diagnostics/1.dcm"], None)
