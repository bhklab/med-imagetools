"""Pattern matching, mask linking, caching and image reading in parse_niftis."""

from pathlib import Path

import nibabel as nib
import numpy as np
import pandas as pd
import pytest
import SimpleITK as sitk

from imgtools.nifti.crawl import parse_niftis
from imgtools.nifti.crawl.parse_niftis import (
    PathPattern,
    _introspect,
    parse_nifti_dir,
    read_image,
)

pytestmark = pytest.mark.unittests


def _crawl(tmp_path: Path, files: list[str], scan: str, mask: str | None, **kw):
    return parse_nifti_dir(
        nifti_dir=Path("dataset"),
        scan_name_pattern=scan,
        mask_name_pattern=mask,
        output_dir=tmp_path / "out",
        dataset_name=None,
        force=kw.pop("force", True),
        n_jobs=1,
        files=files,
        **kw,
    )


def _by_path(index: pd.DataFrame, column: str) -> dict[str, object]:
    return dict(zip(index["filepath"], index[column]))


# ---------------------------------------------------------------------------
# PathPattern
# ---------------------------------------------------------------------------


def test_digit_placeholder_strips_leading_zeros() -> None:
    pattern = PathPattern.compile("{PID:d}/ct.nii.gz")
    assert pattern.match("0007/ct.nii.gz") == {"PID": "7"}
    assert pattern.match("p7/ct.nii.gz") is None


def test_placeholder_stays_within_one_folder() -> None:
    pattern = PathPattern.compile("{PID}/ct.nii.gz")
    assert pattern.match("a/b/ct.nii.gz") is None


def test_literal_text_is_escaped() -> None:
    pattern = PathPattern.compile("{PID}/ct.nii.gz")
    assert pattern.match("p1/ctXnii.gz") is None


def test_repeated_placeholder_must_match_same_text() -> None:
    pattern = PathPattern.compile("{PID}/{PID}_ct.nii.gz")
    assert pattern.keys == ["PID"]
    assert pattern.match("p1/p1_ct.nii.gz") == {"PID": "p1"}
    assert pattern.match("p1/p2_ct.nii.gz") is None


# ---------------------------------------------------------------------------
# Matching and linking
# ---------------------------------------------------------------------------


def test_file_matching_both_patterns_is_a_mask(tmp_path: Path) -> None:
    result = _crawl(
        tmp_path,
        ["P1/CT_1/CT.nii.gz", "P1/RTSTRUCT_2/GTV.nii.gz"],
        scan="{PID}/{Modality}_{Series}/{Name}.nii.gz",
        mask="{PID}/RTSTRUCT_{Series}/{ROI}.nii.gz",
    )
    types = _by_path(result.index, "file_type")
    assert types == {
        "P1/CT_1/CT.nii.gz": "scan",
        "P1/RTSTRUCT_2/GTV.nii.gz": "mask",
    }


def test_masks_link_to_scan_with_same_keys(tmp_path: Path) -> None:
    result = _crawl(
        tmp_path,
        [
            "s1/ct.nii.gz",
            "s1/seg/liver.nii.gz",
            "s2/ct.nii.gz",
            "s2/seg/liver.nii.gz",
        ],
        scan="{ID}/ct.nii.gz",
        mask="{ID}/seg/{ROI}.nii.gz",
    )
    assert result.shared_keys == ["ID"]
    linked = _by_path(result.index, "reference_scan")
    assert linked == {
        "s1/ct.nii.gz": "",
        "s1/seg/liver.nii.gz": "s1/ct.nii.gz",
        "s2/ct.nii.gz": "",
        "s2/seg/liver.nii.gz": "s2/ct.nii.gz",
    }


def test_link_uses_key_columns_not_joined_id(tmp_path: Path) -> None:
    """x_y + z and x + y_z join to the same reference_id but are different scans."""
    result = _crawl(
        tmp_path,
        [
            "x_y/z/ct.nii.gz",
            "x_y/z/m.nii.gz",
            "x/y_z/ct.nii.gz",
            "x/y_z/m.nii.gz",
        ],
        scan="{A}/{B}/ct.nii.gz",
        mask="{A}/{B}/m.nii.gz",
    )
    linked = _by_path(result.index, "reference_scan")
    assert linked["x_y/z/m.nii.gz"] == "x_y/z/ct.nii.gz"
    assert linked["x/y_z/m.nii.gz"] == "x/y_z/ct.nii.gz"


def test_ambiguous_and_orphan_masks(tmp_path: Path) -> None:
    result = _crawl(
        tmp_path,
        [
            "p1/CT.nii.gz",
            "p1/MR.nii.gz",
            "p1/seg/liver.nii.gz",
            "p2/seg/kidney.nii.gz",
        ],
        scan="{PID}/{Modality}.nii.gz",
        mask="{PID}/seg/{ROI}.nii.gz",
    )
    linked = _by_path(result.index, "reference_scan")
    # The first scan in path order is used when several share the keys.
    assert linked["p1/seg/liver.nii.gz"] == "p1/CT.nii.gz"
    assert pd.isna(linked["p2/seg/kidney.nii.gz"])


def test_no_mask_pattern_has_no_link_columns(tmp_path: Path) -> None:
    result = _crawl(tmp_path, ["s1/ct.nii.gz"], scan="{ID}/ct.nii.gz", mask=None)
    assert "reference_scan" not in result.index.columns
    assert result.shared_keys == []


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------

FILES = ["s1/ct.nii.gz", "s1/seg/liver.nii.gz"]
SCAN = "{ID}/ct.nii.gz"
MASK = "{ID}/seg/{ROI}.nii.gz"


def _mark_cached_index(index_csv_path: Path) -> None:
    index = pd.read_csv(index_csv_path)
    index["from_cache"] = True
    index.to_csv(index_csv_path, index=False)


def test_cache_reused_for_same_inputs(tmp_path: Path) -> None:
    first = _crawl(tmp_path, FILES, SCAN, MASK)
    _mark_cached_index(first.index_csv_path)
    again = _crawl(tmp_path, FILES, SCAN, MASK, force=False)
    assert "from_cache" in again.index.columns


@pytest.mark.parametrize(
    "change",
    [
        {"scan": "{Other}/ct.nii.gz"},
        {"mask": None},
        {"files": [*FILES, "s2/ct.nii.gz"]},
        {"extensions": [".nii.gz"]},
    ],
)
def test_cache_ignored_when_inputs_change(
    tmp_path: Path, change: dict
) -> None:
    first = _crawl(tmp_path, FILES, SCAN, MASK)
    _mark_cached_index(first.index_csv_path)
    args = {"files": FILES, "scan": SCAN, "mask": MASK, **change}
    extra = {"extensions": change["extensions"]} if "extensions" in change else {}
    again = _crawl(
        tmp_path, args["files"], args["scan"], args["mask"], force=False, **extra
    )
    assert "from_cache" not in again.index.columns


# ---------------------------------------------------------------------------
# Reading images (deep mode)
# ---------------------------------------------------------------------------


def _write(path: Path, arr: np.ndarray) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    sitk.WriteImage(sitk.GetImageFromArray(arr), str(path))
    return path


@pytest.mark.parametrize(
    ("dtype", "value"),
    [(np.float32, 0.5), (np.int16, 256)],
    ids=["fractional", "label-above-255"],
)
def test_mask_values_that_a_uint8_cast_would_zero(
    tmp_path: Path, dtype: type, value: float
) -> None:
    arr = np.zeros((4, 4, 4), dtype)
    arr[1:3, 1:3, 1:3] = value
    fingerprint = _introspect(_write(tmp_path / "m.nii.gz", arr), "mask")
    assert fingerprint["class"] == "Mask"
    assert fingerprint["sum"] == 8


def test_empty_mask_is_not_a_mask(tmp_path: Path) -> None:
    arr = np.zeros((4, 4, 4), np.uint8)
    fingerprint = _introspect(_write(tmp_path / "m.nii.gz", arr), "mask")
    assert fingerprint["class"] == "MedImage"


def test_nibabel_fallback_uses_sform_and_keeps_dtype(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    img = nib.Nifti1Image(
        np.ones((3, 4, 5), np.int16), np.diag([2.0, 3.0, 4.0, 1.0])
    )
    img.set_qform(None)  # only the sform carries the spacing
    path = tmp_path / "x.nii.gz"
    nib.save(img, path)

    real_read = sitk.ReadImage
    calls = []

    def flaky_read(p, *args, **kwargs):
        calls.append(p)
        if len(calls) == 1:
            raise RuntimeError("simulated SimpleITK failure")
        return real_read(p, *args, **kwargs)

    monkeypatch.setattr(parse_niftis.sitk, "ReadImage", flaky_read)
    image = read_image(path)
    assert image.GetSpacing() == pytest.approx((2.0, 3.0, 4.0))
    assert image.GetPixelID() == sitk.sitkInt16


def test_deep_directory_crawl(tmp_path: Path) -> None:
    root = tmp_path / "dataset"
    scan = np.zeros((4, 4, 4), np.int16)
    mask = np.zeros((4, 4, 4), np.uint8)
    mask[1:3, 1:3, 1:3] = 1
    _write(root / "s1" / "ct.nii.gz", scan)
    _write(root / "s1" / "seg" / "liver.nii.gz", mask)

    result = parse_nifti_dir(
        nifti_dir=root,
        scan_name_pattern=SCAN,
        mask_name_pattern=MASK,
        output_dir=tmp_path / "out",
        dataset_name=None,
        force=True,
        deep=True,
        n_jobs=1,
    )
    classes = _by_path(result.index, "class")
    assert classes == {"s1/ct.nii.gz": "MedImage", "s1/seg/liver.nii.gz": "Mask"}
    linked = _by_path(result.index, "reference_scan")
    assert linked["s1/seg/liver.nii.gz"] == "s1/ct.nii.gz"
