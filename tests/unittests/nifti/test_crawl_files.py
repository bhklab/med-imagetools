"""Index a NIfTI dataset from an explicit relative-path list."""

from pathlib import Path

import pandas as pd
import pytest

from imgtools.nifti.crawl.crawler import Crawler
from imgtools.nifti.crawl.parse_niftis import parse_nifti_dir

# mark this module as 'unittests'
pytestmark = pytest.mark.unittests

SCAN_PATTERN = "{ImageID}/ct.nii.gz"
MASK_PATTERN = "{ImageID}/segmentations/{ROIName}.nii.gz"
REL_FILES = [
    "s0001/ct.nii.gz",
    "s0001/segmentations/liver.nii.gz",
    "s0001/segmentations/spleen.nii.gz",
    "s0002/ct.nii.gz",
    "notes.txt",
    "other/x.nii.gz",
]


def _write_layout(root: Path) -> None:
    for rel in REL_FILES:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")


def _sorted_frame(df: pd.DataFrame) -> pd.DataFrame:
    columns = sorted(df.columns)
    return (
        df[columns].sort_values(columns, kind="mergesort").reset_index(drop=True)
    )


def test_files_list_matches_directory_crawl(tmp_path: Path) -> None:
    """Directory crawl and a relative file list produce the same index."""
    root = tmp_path / "dataset"
    _write_layout(root)
    missing_root = tmp_path / "does-not-exist"

    from_dir = parse_nifti_dir(
        nifti_dir=root,
        scan_name_pattern=SCAN_PATTERN,
        mask_name_pattern=MASK_PATTERN,
        output_dir=tmp_path / "out-dir",
        dataset_name=None,
        force=True,
        deep=False,
        n_jobs=1,
    )
    from_files = parse_nifti_dir(
        nifti_dir=missing_root,
        scan_name_pattern=SCAN_PATTERN,
        mask_name_pattern=MASK_PATTERN,
        output_dir=tmp_path / "out-files",
        dataset_name=None,
        force=True,
        deep=False,
        n_jobs=1,
        files=REL_FILES,
    )

    pd.testing.assert_frame_equal(
        _sorted_frame(from_dir.index),
        _sorted_frame(from_files.index),
    )
    assert from_files.unmatched_files == from_dir.unmatched_files
    assert from_files.index_csv_path.parent.name == missing_root.name
    assert not missing_root.exists()


def test_files_with_deep_raises(tmp_path: Path) -> None:
    """File-list indexing cannot read image bytes."""
    with pytest.raises(ValueError, match="deep must be False"):
        parse_nifti_dir(
            nifti_dir=tmp_path / "missing",
            scan_name_pattern=SCAN_PATTERN,
            mask_name_pattern=MASK_PATTERN,
            output_dir=tmp_path / "out",
            dataset_name=None,
            force=True,
            deep=True,
            files=["s0001/ct.nii.gz"],
        )


def test_files_without_nifti_entries_raises(tmp_path: Path) -> None:
    """A list with no NIfTI paths is an empty crawl."""
    with pytest.raises(FileNotFoundError, match="No matching files"):
        parse_nifti_dir(
            nifti_dir=tmp_path / "missing",
            scan_name_pattern=SCAN_PATTERN,
            mask_name_pattern=MASK_PATTERN,
            output_dir=tmp_path / "out",
            dataset_name=None,
            force=True,
            deep=False,
            files=["notes.txt", "readme.md"],
        )


def test_crawler_files_end_to_end(tmp_path: Path) -> None:
    """Crawler.files is passed through crawl() and writes an index."""
    nifti_dir = tmp_path / "remote-label"
    crawler = Crawler(
        nifti_dir=nifti_dir,
        scan_name_pattern=SCAN_PATTERN,
        mask_name_pattern=MASK_PATTERN,
        files=REL_FILES,
        output_dir=tmp_path / "crawl-out",
        force=True,
        deep=False,
        n_jobs=1,
    )
    crawler.crawl()

    result = crawler._crawl_results
    assert result is not None
    assert set(result.index["filepath"]) == {
        "s0001/ct.nii.gz",
        "s0001/segmentations/liver.nii.gz",
        "s0001/segmentations/spleen.nii.gz",
        "s0002/ct.nii.gz",
    }
    assert result.unmatched_files == ["other/x.nii.gz"]
    assert result.index_csv_path.is_file()
    assert not nifti_dir.exists()
