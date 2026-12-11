from __future__ import annotations

import hashlib
import json
import re
import tempfile
import typing as t
from dataclasses import dataclass
from pathlib import Path

import nibabel as nib
import numpy as np
import pandas as pd
import SimpleITK as sitk
from joblib import Parallel, delayed  # type: ignore
from tqdm import tqdm

from imgtools.coretypes import Mask, MedImage
from imgtools.loggers import logger, tqdm_logging_redirect
from imgtools.utils import timer

# ---------------------------------------------------------------------------
# Public constants and types
# ---------------------------------------------------------------------------

NIFTI_EXTENSIONS = (".nii.gz", ".nii")


class ParseNiftiDirResult(
    t.NamedTuple(
        "ParseNiftiDirResult",
        [
            ("index", pd.DataFrame),
            ("index_csv_path", Path),
            ("crawl_cache_path", Path),
            ("unmatched_files", list[str]),
            ("extensions", tuple[str, ...]),
            ("deep", bool),
            ("shared_keys", list[str]),
        ],
    ),
):
    """Result of parsing a directory: index DataFrame, paths to index/cache, and unmatched file list."""

    __slots__ = ()


# ---------------------------------------------------------------------------
# Pattern matching: template string -> regex
# ---------------------------------------------------------------------------

PLACEHOLDER_RE = re.compile(r"\{(\w+)(?::(\w+))?\}")
_TYPE_REGEX: dict[str, str] = {"d": r"\d+"}
_TYPE_NORMALIZERS: dict[str, t.Callable[[str], str]] = {
    "d": lambda v: str(int(v)),
}


@dataclass(frozen=True)
class PathPattern:
    """A ``{Key}`` / ``{Key:type}`` path template compiled to an anchored regex."""

    template: str
    regex: re.Pattern[str]
    keys: list[str]
    normalizers: dict[str, t.Callable[[str], str]]

    @classmethod
    def compile(cls, template: str) -> PathPattern:
        """Compile a template. A key used twice must match the same text both times."""
        parts = PLACEHOLDER_RE.split(template)
        keys: list[str] = []
        normalizers: dict[str, t.Callable[[str], str]] = {}
        regex_parts: list[str] = []
        # re.split with two groups yields [literal, key, type, literal, ...]
        for i in range(0, len(parts), 3):
            regex_parts.append(re.escape(parts[i]))
            if i + 1 >= len(parts):
                break
            key, type_spec = parts[i + 1], parts[i + 2]
            if key in keys:
                regex_parts.append(f"(?P={key})")
                continue
            keys.append(key)
            capture = _TYPE_REGEX.get(type_spec or "", "[^/]+")
            regex_parts.append(f"(?P<{key}>{capture})")
            if type_spec in _TYPE_NORMALIZERS:
                normalizers[key] = _TYPE_NORMALIZERS[type_spec]
        regex = re.compile("".join(regex_parts))
        return cls(template, regex, keys, normalizers)

    def match(self, rel_path: str) -> dict[str, str] | None:
        """Return the normalised placeholder values if the whole path matches."""
        m = self.regex.fullmatch(rel_path)
        if m is None:
            return None
        return {
            k: self.normalizers[k](v) if k in self.normalizers else v
            for k, v in m.groupdict().items()
        }


def _match_file(
    rel_path: str,
    scan: PathPattern,
    mask: PathPattern | None,
) -> tuple[dict[str, str], str] | None:
    """Return ``(values, file_type)`` for the pattern rel_path matches, or None.

    If both patterns match, the mask match wins and a warning is logged.
    """
    scan_values = scan.match(rel_path)
    mask_values = mask.match(rel_path) if mask is not None else None
    if mask_values is not None:
        if scan_values is not None:
            logger.warning(
                "File matched both scan and mask patterns; using mask.",
                path=rel_path,
            )
        return mask_values, "mask"
    if scan_values is not None:
        return scan_values, "scan"
    return None


def _match_all(
    rel_paths: t.Iterable[str],
    scan: PathPattern,
    mask: PathPattern | None,
    all_keys: list[str],
    shared_keys: list[str],
) -> tuple[list[dict[str, t.Any]], list[str]]:
    """Match every path; return one record per matched path and the unmatched paths."""
    records: list[dict[str, t.Any]] = []
    unmatched: list[str] = []
    for rel in rel_paths:
        result = _match_file(rel, scan, mask)
        if result is None:
            unmatched.append(rel)
            continue
        values, file_type = result
        record: dict[str, t.Any] = {k: values.get(k, "") for k in all_keys}
        record["filepath"] = rel
        record["file_type"] = file_type
        if shared_keys:
            record["reference_id"] = "_".join(values[k] for k in shared_keys)
        records.append(record)
    return records, unmatched


# ---------------------------------------------------------------------------
# File discovery
# ---------------------------------------------------------------------------


def _normalise_extensions(
    extensions: str | t.Sequence[str] | None,
) -> tuple[str, ...]:
    """Coerce extensions into a tuple of dot-prefixed strings."""
    if not extensions:
        return NIFTI_EXTENSIONS
    if isinstance(extensions, str):
        extensions = [extensions]
    return tuple(
        ext if ext.startswith(".") else f".{ext}" for ext in extensions
    )


def find_niftis(
    directory: Path,
    extensions: tuple[str, ...] = NIFTI_EXTENSIONS,
) -> list[Path]:
    """Recursively find all files under directory matching the given extensions."""
    files: set[Path] = set()
    for ext in extensions:
        files.update(directory.rglob(f"*{ext}"))
    return sorted(files)


def _list_files(
    nifti_dir: Path,
    extensions: tuple[str, ...],
    files: list[str] | None,
) -> list[str]:
    """Relative POSIX paths to index: found under nifti_dir, or filtered from files."""
    if files is None:
        rel_paths = [
            p.relative_to(nifti_dir).as_posix()
            for p in find_niftis(nifti_dir, extensions=extensions)
        ]
    else:
        rel_paths = [p for p in files if p.endswith(extensions)]
    logger.info(f"Found {len(rel_paths)} NIfTI files in {nifti_dir}.")
    if not rel_paths:
        msg = f"No matching files in {nifti_dir}"
        raise FileNotFoundError(msg)
    return rel_paths


# ---------------------------------------------------------------------------
# Per-file introspection (deep mode)
# ---------------------------------------------------------------------------


def read_image(image_file: Path) -> sitk.Image:
    """Read an image with SimpleITK, falling back to nibabel for NIfTI files it rejects."""
    try:
        return sitk.ReadImage(image_file)
    except RuntimeError as sitk_error:
        logger.warning(
            "SimpleITK failed to read file, falling back to nibabel.",
            path=str(image_file),
            error=sitk_error,
        )
        img = nib.load(str(image_file))
        if not isinstance(img, nib.Nifti1Image):
            msg = f"nibabel fallback only supports NIfTI images, got {type(img).__name__}"
            raise TypeError(msg) from sitk_error
        # img.affine is the sform when set, else the qform; keep the stored dtype.
        rewritten = nib.Nifti1Image(np.asanyarray(img.dataobj), img.affine)
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpfile = Path(tmpdir) / "tmp.nii.gz"
            nib.save(rewritten, tmpfile)
            return sitk.ReadImage(tmpfile)


def _introspect(fpath: Path, file_type: str) -> dict[str, t.Any]:
    """Read one image and return its serialized fingerprint."""
    sitk_img = read_image(fpath)
    if file_type == "scan":
        return MedImage(sitk_img).serialized_fingerprint

    # Binarise before casting: a cast first truncates fractional values and
    # wraps labels above 255, which can turn a valid mask into an empty one.
    foreground = sitk.GetArrayFromImage(sitk_img) > 0
    if not foreground.any():
        logger.warning("Mask is empty.", path=str(fpath))
        return MedImage(
            sitk.Cast(sitk_img, sitk.sitkUInt8)
        ).serialized_fingerprint
    binary = sitk.GetImageFromArray(foreground.astype(np.uint8))
    binary.CopyInformation(sitk_img)
    return Mask(binary, metadata={}).serialized_fingerprint


def _safe_introspect(fpath: Path, file_type: str) -> dict[str, t.Any]:
    """Introspect one file; log and return no fields if it cannot be read."""
    try:
        return _introspect(fpath, file_type)
    except Exception as e:
        logger.error("Error reading image.", path=str(fpath), error=str(e))
        return {}


@timer("Reading all matched images")
def _introspect_all(
    nifti_dir: Path,
    records: list[dict[str, t.Any]],
    n_jobs: int,
) -> None:
    """Add each record's image fingerprint to it, reading files in parallel."""
    tasks = (
        delayed(_safe_introspect)(nifti_dir / r["filepath"], r["file_type"])
        for r in records
    )
    results = Parallel(n_jobs=n_jobs, return_as="generator")(tasks)
    for record, fingerprint in tqdm(
        zip(records, results, strict=False),
        total=len(records),
        desc=f"Reading {len(records)} images",
        mininterval=1,
        leave=False,
        colour="green",
    ):
        record.update(fingerprint)


# ---------------------------------------------------------------------------
# Linking masks to scans
# ---------------------------------------------------------------------------


def _link_masks_to_scans(
    index: pd.DataFrame, shared_keys: list[str]
) -> pd.DataFrame:
    """Add ``reference_scan``: for each mask, the scan with the same shared key values.

    When several scans share key values, masks link to the first of them
    (in path order) and a warning is logged. Masks with no scan get NaN.
    """
    is_scan = (index["file_type"] == "scan").to_numpy()
    scans = index.loc[is_scan, [*shared_keys, "filepath"]]

    per_id = scans.groupby(shared_keys, sort=False)["filepath"].agg(list)
    ambiguous = per_id[per_id.map(len) > 1]
    if not ambiguous.empty:
        logger.warning(
            "Several scans share the same key values; their masks are "
            "linked to the first scan. Add a placeholder that tells them apart.",
            shared_keys=shared_keys,
            ambiguous_count=len(ambiguous),
            examples=ambiguous.head(3).tolist(),
        )

    lookup = scans.drop_duplicates(shared_keys).rename(
        columns={"filepath": "reference_scan"}
    )
    linked = index.merge(lookup, on=shared_keys, how="left")
    linked.loc[is_scan, "reference_scan"] = ""

    orphans = linked.loc[~is_scan & linked["reference_scan"].isna()]
    if not orphans.empty:
        logger.warning(
            "Some masks have no scan with the same key values.",
            shared_keys=shared_keys,
            orphan_count=len(orphans),
            examples=orphans["filepath"].head(5).tolist(),
        )
    return linked


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


def _crawl_inputs(
    nifti_dir: Path,
    scan_name_pattern: str,
    mask_name_pattern: str | None,
    extensions: tuple[str, ...],
    deep: bool,
    files: list[str] | None,
) -> dict[str, t.Any]:
    """The inputs that determine an index; a cached index is reused only if they match."""
    files_sha256 = None
    if files is not None:
        files_sha256 = hashlib.sha256(
            "\n".join(sorted(files)).encode()
        ).hexdigest()
    return {
        "nifti_dir": str(nifti_dir),
        "scan_name_pattern": scan_name_pattern,
        "mask_name_pattern": mask_name_pattern,
        "extensions": list(extensions),
        "deep": deep,
        "files_sha256": files_sha256,
    }


def _load_cache(
    index_csv_path: Path,
    crawl_cache_path: Path,
    inputs: dict[str, t.Any],
) -> ParseNiftiDirResult | None:
    """Return the cached result if it exists and was built from the same inputs."""
    if not (index_csv_path.exists() and crawl_cache_path.exists()):
        return None
    cache = json.loads(crawl_cache_path.read_text())
    changed = sorted(k for k, v in inputs.items() if cache.get(k) != v)
    if changed:
        logger.info(
            "Crawl inputs changed since the cached index; re-crawling.",
            changed=changed,
        )
        return None
    logger.warning(
        "Loading cached crawl results, use force=True to re-crawl.",
        index_csv_path=str(index_csv_path),
    )
    return ParseNiftiDirResult(
        index=pd.read_csv(index_csv_path),
        index_csv_path=index_csv_path,
        crawl_cache_path=crawl_cache_path,
        unmatched_files=cache.get("unmatched_files", []),
        extensions=tuple(cache["extensions"]),
        deep=cache["deep"],
        shared_keys=cache.get("shared_keys", []),
    )


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def parse_nifti_dir(  # noqa: PLR0917
    nifti_dir: Path,
    scan_name_pattern: str,
    mask_name_pattern: str | None,
    output_dir: Path,
    dataset_name: str | None,
    force: bool,
    extensions: str | t.Sequence[str] | None = None,
    deep: bool = False,
    n_jobs: int = -1,
    files: list[str] | None = None,
) -> ParseNiftiDirResult:
    """Parse a directory of image files and build an index of matched scan/mask pairs.

    Parameters
    ----------
    nifti_dir
        Root directory containing image files.
    scan_name_pattern
        Template for scan paths, e.g. ``"{PatientID}/{Modality}.nii.gz"``.
        ``{Key:d}`` matches digits and stores them without leading zeros.
    mask_name_pattern
        Optional template for mask paths, e.g. ``"{PatientID}/segmentations/{ROI}.nii.gz"``.
        Keys shared with the scan pattern link each mask to its scan.
    output_dir
        Directory where index and cache are written.
    dataset_name
        Subdir name under output_dir; defaults to nifti_dir.name.
    force
        If True, ignore the cache and re-crawl. Without it, a cached index is
        reused only when it was built from the same inputs.
    extensions
        File extension(s) to search. Single string or list; default NIfTI.
    deep
        If True, read each matched image and add its fingerprint.
    n_jobs
        Parallel jobs for reading images when ``deep`` is True. -1 uses all cores.
    files
        Relative POSIX paths to index instead of walking ``nifti_dir``.
        When set, ``nifti_dir`` is only a label (it need not exist) and ``deep`` must be False.

    Returns
    -------
    ParseNiftiDirResult
        NamedTuple with: index, index_csv_path, crawl_cache_path,
        unmatched_files, extensions, deep, shared_keys.

    Raises
    ------
    FileNotFoundError
        If nifti_dir does not exist (directory mode) or no matching files found.
    ValueError
        If all files are unmatched, or if ``files`` is set and ``deep`` is True.
    """
    if files is not None and deep:
        msg = "deep must be False when files is provided."
        raise ValueError(msg)

    if files is None:
        nifti_dir = nifti_dir.resolve()
        if not nifti_dir.is_dir():
            msg = f"Directory does not exist: {nifti_dir}"
            raise FileNotFoundError(msg)

    resolved_extensions = _normalise_extensions(extensions)
    out_root = output_dir / (dataset_name or nifti_dir.name)
    out_root.mkdir(parents=True, exist_ok=True)
    index_csv_path = out_root / "index.csv"
    crawl_cache_path = out_root / "crawl_cache.json"
    inputs = _crawl_inputs(
        nifti_dir,
        scan_name_pattern,
        mask_name_pattern,
        resolved_extensions,
        deep,
        files,
    )

    if not force:
        cached = _load_cache(index_csv_path, crawl_cache_path, inputs)
        if cached is not None:
            return cached

    rel_paths = _list_files(nifti_dir, resolved_extensions, files)

    scan = PathPattern.compile(scan_name_pattern)
    mask = (
        PathPattern.compile(mask_name_pattern) if mask_name_pattern else None
    )
    mask_keys = mask.keys if mask is not None else []
    all_keys = list(dict.fromkeys(scan.keys + mask_keys))
    shared_keys = [k for k in scan.keys if k in mask_keys]
    if shared_keys:
        logger.info(
            "Linking masks to scans on shared keys.", shared_keys=shared_keys
        )

    records, unmatched = _match_all(
        rel_paths, scan, mask, all_keys, shared_keys
    )
    if unmatched:
        logger.warning(
            "Some files did not match any pattern.",
            unmatched_count=len(unmatched),
            total_count=len(rel_paths),
            example_paths=unmatched[:5],
            patterns_tried=[
                p for p in (scan_name_pattern, mask_name_pattern) if p
            ],
            hint="Check that patterns include all path segments between root and filename.",
        )
    if not records:
        msg = (
            f"All {len(rel_paths)} files were unmatched. "
            f"Check scan_name_pattern and mask_name_pattern."
        )
        raise ValueError(msg)

    if deep:
        with tqdm_logging_redirect():
            _introspect_all(nifti_dir, records, n_jobs)

    index = pd.DataFrame.from_records(records)
    if shared_keys:
        index = _link_masks_to_scans(index, shared_keys)

    index.to_csv(index_csv_path, index=False)
    logger.info("Saved index.", path=str(index_csv_path), rows=len(index))

    crawl_cache_path.write_text(
        json.dumps(
            {
                **inputs,
                "unmatched_files": unmatched,
                "shared_keys": shared_keys,
            },
            indent=2,
        )
    )

    return ParseNiftiDirResult(
        index=index,
        index_csv_path=index_csv_path,
        crawl_cache_path=crawl_cache_path,
        unmatched_files=unmatched,
        extensions=resolved_extensions,
        deep=deep,
        shared_keys=shared_keys,
    )
