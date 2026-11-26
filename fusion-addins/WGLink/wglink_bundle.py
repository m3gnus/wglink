"""Read WGLink bundles and decide CAD-link policy without importing Fusion.

Fusion's embedded Python has only the standard library.  Keeping validation,
topology selection, identity comparison, and rebuild policy here makes the
security boundary testable without launching Fusion and prevents the API layer
from growing a second, subtly different implementation.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
from decimal import Decimal
import errno
from fractions import Fraction
import hashlib
from itertools import combinations
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
from typing import Any
import unicodedata
import zipfile


SOURCE_INTERFACE_FEATURE = "source-interface-v1"
# Mirrors hornlab_mesher.cad.THROAT_ORIGIN_FRAME_FEATURE: every coordinate of
# the bundle has the throat centre at the origin, and Mesh.VerticalOffset is
# not applied. Required, so an add-in that placed links by the offset refuses
# the bundle instead of moving an existing offset link on Update.
THROAT_ORIGIN_FRAME_FEATURE = "throat-origin-frame-v1"
# The newest bundle format this reader knows. Minor versions within major 1
# are read: 1.2 (Waveguide Generator from November 2026) writes no
# waveguide.step, because the body is lofted from point-grid.json, which every
# 1.x bundle carries; 1.0 and 1.1 bundles still hold a STEP and read
# unchanged. 1.3 puts the throat centre at the link origin
# (THROAT_ORIGIN_FRAME_FEATURE); earlier bundles are placed by their
# vertical_offset_mm. Mirrors hornlab_mesher.cad.WGLINK_BUNDLE_VERSION.
BUNDLE_VERSION = "1.3"
SUPPORTED_FEATURES = frozenset(
    {
        "checksummed-files-v1",
        "link-local-frame-v1",
        THROAT_ORIGIN_FRAME_FEATURE,
        SOURCE_INTERFACE_FEATURE,
    }
)
# The payload value Insert stamps on a link it built from a throat-origin
# bundle: its component origin is the throat and its own origin planes and Z
# axis are the link's throat plane and axis. A link without it was built in a
# bundle's placed frame and keeps its managed datums and its offset.
THROAT_ORIGIN_LINK_FRAME = "throat-origin"
# Mirrors hornlab_mesher.cad._SOURCE_INTERFACE_KEYS / _SOURCE_PATCH_POLICIES. The
# writer and this reader are the two halves of one contract, so they move together.
SOURCE_INTERFACE_KEYS = frozenset(
    {
        "id",
        "role",
        "required",
        "default_drive_channel_id",
        "patch_policy",
        "expected_connected_components",
        "suggested_resolution_mm",
    }
)
SOURCE_PATCH_POLICIES = frozenset({"single-connected", "explicit-disconnected"})
TAG_AREA_TOLERANCE = 0.01
IDENTITY_MATRIX = (
    (1.0, 0.0, 0.0, 0.0),
    (0.0, 1.0, 0.0, 0.0),
    (0.0, 0.0, 1.0, 0.0),
    (0.0, 0.0, 0.0, 1.0),
)
_PARAMETER_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# How far two spellings of one managed parameter may sit apart and still count
# as "the user changed nothing".
#
# Fusion parses a millimetre expression into its internal centimetre store and
# re-emits it, and that round trip is not bit-exact.  A 25.4 mm throat -- one
# inch, which has no finite binary representation -- was stored as
# "25.400000000000006 mm" and read back from Fusion as "25.400000000000009 mm":
# one unit in the last place, 3.6e-15 mm.  An exact string comparison called
# that a user edit and reported the parameter as drifted.
#
# 1e-9 sits in the empty band between the two scales that matter.  It is six
# orders of magnitude above the double-precision noise it has to absorb, and
# five or six below the smallest geometric difference this pipeline can even
# express: Fusion's default length display resolves 1e-3 mm, mesher tolerances
# are ~1e-4 mm, and machining a waveguide resolves 1e-2 mm at best.  On a
# 25.4 mm throat it still catches a change of 2.5e-8 mm, far below anything a
# user can type into the Fusion parameter table.  Managed parameters are
# millimetre lengths, so the absolute floor -- which only matters for a
# parameter whose stored value is 0, such as the vertical offset -- is 1e-9 mm.
EXPRESSION_REL_TOLERANCE = 1.0e-9
EXPRESSION_ABS_TOLERANCE = 1.0e-9
_PLAIN_MAGNITUDE = re.compile(
    r"\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*([A-Za-z]*)\s*"
)
_IDENTITY_ERROR = (
    "this bundle was not exported from Waveguide Generator; export it from WG "
    "so the link has an identity"
)


class WgLinkError(ValueError):
    """A refusal whose message is suitable for a Fusion dialog box."""


class BundleTooNew(WgLinkError):
    """The bundle needs a newer reader: a later major version or a feature this
    add-in lacks. Fusion says to let WG update its add-in (``wglink_text``)."""


@dataclass(frozen=True)
class Limits:
    """Resource ceilings applied before untrusted bundle bytes are hashed."""

    max_file_bytes: int = 256 * 1024 * 1024
    max_bundle_bytes: int = 512 * 1024 * 1024
    max_files: int = 64
    max_depth: int = 32
    max_decompression_ratio: float = 200.0


DEFAULT_LIMITS = Limits()


@dataclass(frozen=True)
class LinkIdentity:
    """The stable design and monotonic export identity used by Update."""

    design_id: str
    lineage_id: str | None
    export_id: str
    export_sequence: int


@dataclass
class Bundle:
    """A validated bundle, materialized root, and original source path."""

    manifest: dict[str, Any]
    grid: dict[str, Any]
    root: Path
    source: Path
    identity: LinkIdentity
    owns_root: bool = False

    def close(self) -> None:
        """Release an extracted zip root owned by this bundle."""

        if getattr(self, "owns_root", False):
            cleanup = getattr(shutil, "rmtree", None)
            if cleanup is not None:
                cleanup(self.root, ignore_errors=True)
            self.owns_root = False

    def __enter__(self) -> Bundle:
        return self

    def __exit__(self, _type: object, _value: object, _traceback: object) -> None:
        self.close()

    def __del__(self) -> None:
        # Fusion callers should use the context-manager scope.  This is a last
        # line of defence for older callers so successful zip reads do not
        # accumulate extraction roots for the lifetime of the Fusion process.
        self.close()


def bundle_identity(bundle: Bundle) -> dict[str, Any]:
    """Identify the export bytes validated by the add-in or resampler.

    The resampler reads the bundle independently. The add-in compares this
    mapping before changing the document to detect replacement between reads.
    File digests come from the manifest table verified by ``read_bundle``.
    """

    manifest = getattr(bundle, "manifest", None) or {}
    export = manifest.get("export", {})
    files = manifest.get("files", {})
    identity = bundle.identity
    return {
        "design_id": identity.design_id,
        "export_id": identity.export_id,
        "export_sequence": int(identity.export_sequence),
        "file_hashes": {
            str(name): str(record.get("sha256", ""))
            for name, record in sorted(files.items())
            if isinstance(record, Mapping)
        }
        if isinstance(files, Mapping)
        else {},
        "geometry_hash": (
            str(export.get("geometry_hash", "")) if isinstance(export, Mapping) else ""
        ),
        "lineage_id": identity.lineage_id,
    }


@dataclass(frozen=True)
class Parameter:
    """A realized document-global interface parameter from Waveguide Generator."""

    name: str
    value: float
    unit: str
    role: str

    @property
    def expression(self) -> str:
        return format_expression(self.value)


@dataclass(frozen=True)
class SectionPlan:
    """The stable point and station topology materialized in Fusion.

    ``ray_indices`` are the grid rays each ring sketch is fitted through, in
    order; ``points_per_ring`` is their count.
    """

    ray_indices: tuple[int, ...]
    ring_stride: int
    points_per_ring: int
    ring_indices: tuple[int, ...]

    @property
    def sections(self) -> int:
        return len(self.ring_indices)


@dataclass(frozen=True)
class LinkState:
    """Comparison between stored document attributes and an incoming bundle."""

    verdict: str
    stored_design_id: str | None
    bundle_design_id: str
    stored_lineage_id: str | None
    bundle_lineage_id: str | None
    stored_sequence: int | None
    bundle_sequence: int
    stored_export_id: str | None
    bundle_export_id: str


@dataclass(frozen=True)
class TagVerdict:
    """How to repair one acoustic-role appearance after a rebuild."""

    keep: object | None
    strip: tuple[object, ...]
    repaint: bool
    candidates: tuple[object, ...]


@dataclass(frozen=True)
class EnclosurePlan:
    """Parameter-driven enclosure sketch/extrude expressions and mm checks."""

    front_extent_expression: str
    back_extent_expression: str
    edge_expression: str
    edge_type: int
    plan_type: int
    rectangle_mm: tuple[float, float, float, float]
    front_extent_mm: float
    back_extent_mm: float
    edge_mm: float


@dataclass
class _OpenBundleFile:
    """One directory member held open across stat, hash, and JSON parsing."""

    path: Path
    size: int
    stream: Any


def _dialog_error(context: str, exc: Exception) -> WgLinkError:
    return WgLinkError(f"{context}: {exc}")


def _reject_json_constant(value: str) -> None:
    raise WgLinkError(f"JSON contains non-finite value {value!r}")


def _reject_nonfinite_tree(value: object, *, location: str) -> None:
    """Catch overflowed JSON numbers such as ``1e999`` in unused metadata too."""

    if isinstance(value, float) and not math.isfinite(value):
        raise WgLinkError(f"JSON contains non-finite value at {location}: {value!r}")
    if isinstance(value, Mapping):
        for key, child in value.items():
            _reject_nonfinite_tree(child, location=f"{location}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _reject_nonfinite_tree(child, location=f"{location}[{index}]")


def _load_json_stream(entry: _OpenBundleFile, label: str) -> dict[str, Any]:
    try:
        entry.stream.seek(0)
        payload = json.loads(
            entry.stream.read().decode("utf-8"),
            parse_constant=_reject_json_constant,
        )
    except WgLinkError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise _dialog_error(
            f"could not read {label} {entry.path.name!r}", exc
        ) from exc
    if not isinstance(payload, dict):
        raise WgLinkError(
            f"{label} {entry.path.name!r} must contain a JSON object"
        )
    _reject_nonfinite_tree(payload, location=entry.path.name)
    return payload


def _validate_limits(limits: Limits) -> None:
    values = {
        "max_file_bytes": limits.max_file_bytes,
        "max_bundle_bytes": limits.max_bundle_bytes,
        "max_files": limits.max_files,
        "max_depth": limits.max_depth,
        "max_decompression_ratio": limits.max_decompression_ratio,
    }
    for name, value in values.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise WgLinkError(f"bundle limit {name} must be positive, got {value!r}")


def _validate_member_name(name: object, *, label: str) -> str:
    if not isinstance(name, str) or not name:
        raise WgLinkError(f"{label} has an empty path {name!r}")
    if "\\" in name:
        raise WgLinkError(f"{label} path contains a backslash: {name!r}")
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise WgLinkError(f"{label} path is absolute: {name!r}")
    segments = name.split("/")
    if any(not segment for segment in segments):
        raise WgLinkError(f"{label} path has an empty segment: {name!r}")
    if ".." in segments:
        raise WgLinkError(f"{label} path contains '..': {name!r}")
    return name


def _normalised_name(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _check_name_collisions(names: Sequence[str], *, label: str) -> None:
    seen: dict[str, str] = {}
    for name in names:
        key = _normalised_name(name)
        previous = seen.get(key)
        if previous is not None:
            raise WgLinkError(
                f"{label} paths collide after Unicode/case normalization: "
                f"{previous!r} and {name!r}"
            )
        seen[key] = name


def _open_regular_file(path: Path, relative: str) -> _OpenBundleFile:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.EMLINK}:
            raise WgLinkError(f"bundle contains a symlink: {relative!r}") from exc
        raise _dialog_error(f"could not open bundle file {relative!r}", exc) from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise WgLinkError(f"bundle contains a non-file entry: {relative!r}")
        stream = os.fdopen(descriptor, "rb")
    except Exception:
        os.close(descriptor)
        raise
    return _OpenBundleFile(path=path, size=metadata.st_size, stream=stream)


def _scan_directory(root: Path, limits: Limits) -> dict[str, _OpenBundleFile]:
    if root.is_symlink():
        raise WgLinkError(f"bundle root is a symlink: {root}")
    if not root.exists() or not root.is_dir():
        raise WgLinkError(f"bundle path is not a directory: {root}")

    files: dict[str, _OpenBundleFile] = {}
    total_size = 0
    entry_count = 0
    pending: list[tuple[Path, int]] = [(root, 0)]
    try:
        while pending:
            directory, depth = pending.pop()
            if depth > limits.max_depth:
                raise WgLinkError(
                    f"bundle directory depth {depth} exceeds limit {limits.max_depth}"
                )
            try:
                entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
            except OSError as exc:
                raise _dialog_error(
                    f"could not inspect bundle directory {directory}", exc
                ) from exc
            child_directories: list[Path] = []
            for entry in entries:
                entry_count += 1
                if entry_count > limits.max_files:
                    raise WgLinkError(
                        f"bundle contains more than {limits.max_files} entries"
                    )
                candidate = Path(entry.path)
                relative = candidate.relative_to(root).as_posix()
                if entry.is_symlink():
                    raise WgLinkError(f"bundle contains a symlink: {relative!r}")
                if entry.is_dir(follow_symlinks=False):
                    if depth + 1 > limits.max_depth:
                        raise WgLinkError(
                            f"bundle directory {relative!r} exceeds depth limit "
                            f"{limits.max_depth}"
                        )
                    child_directories.append(candidate)
                    continue
                opened = _open_regular_file(candidate, relative)
                if opened.size > limits.max_file_bytes:
                    opened.stream.close()
                    raise WgLinkError(
                        f"bundle file {relative!r} is {opened.size} bytes; limit is "
                        f"{limits.max_file_bytes}"
                    )
                total_size += opened.size
                if total_size > limits.max_bundle_bytes:
                    opened.stream.close()
                    raise WgLinkError(
                        f"bundle files total {total_size} bytes; limit is "
                        f"{limits.max_bundle_bytes}"
                    )
                files[relative] = opened
            # Reverse push preserves the sorted depth-first order without recursion.
            pending.extend((child, depth + 1) for child in reversed(child_directories))
    except Exception:
        for opened in files.values():
            opened.stream.close()
        raise
    return files


def _validated_files_table(
    manifest: Mapping[str, Any],
    root: Path,
    actual: Mapping[str, _OpenBundleFile],
    limits: Limits,
) -> dict[str, Mapping[str, Any]]:
    raw_files = manifest.get("files")
    if not isinstance(raw_files, Mapping):
        raise WgLinkError("wglink manifest has no valid 'files' table")
    if len(raw_files) > limits.max_files:
        raise WgLinkError(
            f"manifest declares {len(raw_files)} files; limit is {limits.max_files}"
        )

    names: list[str] = []
    records: dict[str, Mapping[str, Any]] = {}
    declared_total = 0
    resolved_root = root.resolve()
    for raw_name, raw_record in raw_files.items():
        name = _validate_member_name(raw_name, label="manifest file")
        if name == "wglink.json":
            raise WgLinkError("manifest files table must not include 'wglink.json'")
        if not isinstance(raw_record, Mapping):
            raise WgLinkError(f"manifest file record for {name!r} is not an object")
        size = raw_record.get("size_bytes")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise WgLinkError(
                f"manifest size_bytes for {name!r} is invalid: {size!r}"
            )
        if size > limits.max_file_bytes:
            raise WgLinkError(
                f"manifest size_bytes for {name!r} is {size}; limit is "
                f"{limits.max_file_bytes}"
            )
        declared_total += size
        if declared_total > limits.max_bundle_bytes:
            raise WgLinkError(
                f"manifest file sizes total {declared_total} bytes; limit is "
                f"{limits.max_bundle_bytes}"
            )
        candidate = (root / name).resolve()
        try:
            candidate.relative_to(resolved_root)
        except ValueError as exc:
            raise WgLinkError(
                f"manifest file resolves outside the bundle root: {name!r}"
            ) from exc
        names.append(name)
        records[name] = raw_record

    _check_name_collisions(names, label="manifest file")
    actual_names = set(actual).difference({"wglink.json"})
    declared_names = set(records)
    extras = sorted(actual_names.difference(declared_names))
    if extras:
        raise WgLinkError(
            "bundle contains file(s) not listed in the files table: "
            + ", ".join(repr(name) for name in extras)
        )
    missing = sorted(declared_names.difference(actual_names))
    if missing:
        raise WgLinkError(
            "bundle is missing declared file(s): "
            + ", ".join(repr(name) for name in missing)
        )

    # Both sources of size information are checked before any hashing.  This
    # matters for a corrupt multi-gigabyte file whose manifest claims one byte.
    for name, record in records.items():
        actual_size = actual[name].size
        expected_size = record["size_bytes"]
        if actual_size != expected_size:
            raise WgLinkError(
                f"size mismatch for {name!r}: filesystem has {actual_size} bytes, "
                f"manifest names {expected_size}"
            )
    return records


def _sha256(entry: _OpenBundleFile) -> str:
    digest = hashlib.sha256()
    try:
        entry.stream.seek(0)
        for block in iter(lambda: entry.stream.read(1024 * 1024), b""):
            digest.update(block)
    except OSError as exc:
        raise _dialog_error(
            f"could not hash bundle file {entry.path.name!r}", exc
        ) from exc
    return "sha256:" + digest.hexdigest()


def _verify_hashes(
    records: Mapping[str, Mapping[str, Any]],
    actual: Mapping[str, _OpenBundleFile],
) -> None:
    for name in sorted(records):
        expected = records[name].get("sha256")
        observed = _sha256(actual[name])
        if not isinstance(expected, str) or observed != expected:
            raise WgLinkError(f"sha256 mismatch for bundle file {name!r}")


def _finite_number(value: object, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WgLinkError(f"{label} must be a finite number, got {value!r}")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise WgLinkError(f"{label} must be finite, got {value!r}") from exc
    if not math.isfinite(number):
        raise WgLinkError(f"{label} must be finite, got {value!r}")
    return number


def _validate_source_interface(manifest: Mapping[str, Any]) -> None:
    """Check the ``source-interface-v1`` table WG stamps onto every bundle.

    The add-in does not read the table to drive geometry -- the linked throat
    already carries its own ``source_role`` attribute -- but declaring support
    for a feature means failing loudly on a malformed table rather than
    silently ignoring it.
    """

    interface = manifest.get("interface")
    raw = interface.get("sources") if isinstance(interface, Mapping) else None
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise WgLinkError("interface.sources must be an array")

    declared = SOURCE_INTERFACE_FEATURE in manifest.get("required_features", [])
    if bool(raw) != declared:
        raise WgLinkError(
            f"{SOURCE_INTERFACE_FEATURE} is required exactly when "
            "interface.sources is non-empty"
        )

    seen: set[str] = set()
    for index, record in enumerate(raw):
        label = f"interface.sources[{index}]"
        if not isinstance(record, Mapping):
            raise WgLinkError(f"{label} must be an object")
        unknown = sorted(set(record).difference(SOURCE_INTERFACE_KEYS))
        missing = sorted(SOURCE_INTERFACE_KEYS.difference(record))
        if unknown or missing:
            details = []
            if missing:
                details.append("missing " + ", ".join(missing))
            if unknown:
                details.append("unknown " + ", ".join(unknown))
            raise WgLinkError(f"{label} is invalid: {'; '.join(details)}")
        for key in ("id", "role", "default_drive_channel_id"):
            value = record[key]
            if not isinstance(value, str) or not value.strip() or value != value.strip():
                raise WgLinkError(f"{label}.{key} must be a non-empty trimmed string")
        source_id = str(record["id"])
        if source_id in seen:
            raise WgLinkError(f"interface.sources has duplicate id {source_id!r}")
        seen.add(source_id)
        if not isinstance(record["required"], bool):
            raise WgLinkError(f"{label}.required must be boolean")
        policy = record["patch_policy"]
        if policy not in SOURCE_PATCH_POLICIES:
            raise WgLinkError(
                f"{label}.patch_policy must be single-connected or explicit-disconnected"
            )
        components = record["expected_connected_components"]
        if (
            isinstance(components, bool)
            or not isinstance(components, int)
            or components < 1
        ):
            raise WgLinkError(
                f"{label}.expected_connected_components must be an integer >= 1"
            )
        if policy == "single-connected" and components != 1:
            raise WgLinkError(
                f"{label}.expected_connected_components must be 1 for single-connected"
            )
        resolution = _finite_number(
            record["suggested_resolution_mm"], label=f"{label}.suggested_resolution_mm"
        )
        if resolution <= 0.0:
            raise WgLinkError(f"{label}.suggested_resolution_mm must be positive")


def _validate_manifest(manifest: Mapping[str, Any]) -> LinkIdentity:
    version = manifest.get("wglink_version")
    match = re.fullmatch(r"(\d+)\.(\d+)", version) if isinstance(version, str) else None
    if match is not None and int(match.group(1)) > 1:
        raise BundleTooNew(
            f"unsupported wglink_version {version!r}; expected major 1 "
            f"(this reader knows up to {BUNDLE_VERSION})"
        )
    if match is None or int(match.group(1)) != 1:
        raise WgLinkError(f"unsupported wglink_version {version!r}; expected major 1")

    required = manifest.get("required_features", [])
    if not isinstance(required, list) or not all(
        isinstance(feature, str) for feature in required
    ):
        raise WgLinkError(f"required_features is invalid: {required!r}")
    unknown = sorted(set(required).difference(SUPPORTED_FEATURES))
    if unknown:
        raise BundleTooNew(
            "unsupported required_features: " + ", ".join(repr(value) for value in unknown)
        )
    _validate_source_interface(manifest)

    coordinate_system = manifest.get("coordinate_system")
    if not isinstance(coordinate_system, Mapping):
        raise WgLinkError("coordinate_system is missing or invalid")
    expected_fields = {
        "length_unit": "mm",
        "handedness": "right",
        "matrix_convention": "row-major-local-to-parent",
    }
    for name, expected in expected_fields.items():
        observed = coordinate_system.get(name)
        if observed != expected:
            raise WgLinkError(
                f"coordinate_system.{name} is {observed!r}; expected {expected!r}"
            )
    matrix = coordinate_system.get("step_from_design")
    if not isinstance(matrix, list) or len(matrix) != 4:
        raise WgLinkError(f"step_from_design must be a finite 4x4 matrix, got {matrix!r}")
    converted: list[tuple[float, ...]] = []
    for row_index, row in enumerate(matrix):
        if not isinstance(row, list) or len(row) != 4:
            raise WgLinkError(
                f"step_from_design row {row_index} must have 4 values, got {row!r}"
            )
        converted.append(
            tuple(
                _finite_number(value, label=f"step_from_design[{row_index}][{column}]")
                for column, value in enumerate(row)
            )
        )
    if tuple(converted) != IDENTITY_MATRIX:
        raise WgLinkError(
            f"step_from_design is {matrix!r}; Phase 1 supports only the identity matrix"
        )

    design = manifest.get("design")
    export = manifest.get("export")
    if not isinstance(design, Mapping) or not isinstance(export, Mapping):
        raise WgLinkError(_IDENTITY_ERROR)
    design_id = design.get("id")
    export_id = export.get("id")
    sequence = export.get("sequence")
    if (
        not isinstance(design_id, str)
        or not design_id
        or not isinstance(export_id, str)
        or not export_id
        or isinstance(sequence, bool)
        or not isinstance(sequence, int)
    ):
        raise WgLinkError(_IDENTITY_ERROR)
    build_mode = design.get("build_mode")
    if build_mode not in {"enclosure", "freestanding"}:
        raise WgLinkError(
            f"design.build_mode {build_mode!r} is unsupported; CAD-LINK-PLAN.md §5.1 "
            "permanently excludes 'bare' and 'infinite_baffle'"
        )
    lineage = design.get("lineage_id")
    if lineage is not None and not isinstance(lineage, str):
        raise WgLinkError(f"design.lineage_id is invalid: {lineage!r}")
    return LinkIdentity(design_id, lineage, export_id, sequence)


def _validate_points(
    value: object,
    *,
    name: str,
    n_phi: int,
    n_length: int,
) -> None:
    if not isinstance(value, list) or len(value) != n_phi:
        actual = len(value) if isinstance(value, list) else type(value).__name__
        raise WgLinkError(
            f"{name} must have shape {n_phi}x{n_length}x3; first dimension is {actual!r}"
        )
    for phi, ray in enumerate(value):
        if not isinstance(ray, list) or len(ray) != n_length:
            actual = len(ray) if isinstance(ray, list) else type(ray).__name__
            raise WgLinkError(
                f"{name}[{phi}] must contain {n_length} rings, got {actual!r}"
            )
        for ring, point in enumerate(ray):
            if not isinstance(point, list) or len(point) != 3:
                raise WgLinkError(
                    f"{name}[{phi}][{ring}] must be an xyz triple, got {point!r}"
                )
            for axis, coordinate in enumerate(point):
                _finite_number(
                    coordinate,
                    label=f"{name}[{phi}][{ring}][{axis}]",
                )


def _grid_dimension(grid: Mapping[str, Any], name: str, minimum: int) -> int:
    value = grid.get(name)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise WgLinkError(f"point-grid {name} must be at least {minimum}, got {value!r}")
    return value


def _validate_grid(grid: Mapping[str, Any], manifest: Mapping[str, Any]) -> None:
    expected = {"frame": "link-local", "units": "mm"}
    for name, required in expected.items():
        observed = grid.get(name)
        if observed != required:
            raise WgLinkError(f"point-grid {name} is {observed!r}; expected {required!r}")
    if grid.get("closed") is not True:
        raise WgLinkError(f"point-grid closed must be true, got {grid.get('closed')!r}")
    # Do not apply vertical_offset_mm here or in Task B.  It is informational
    # and already present in every coordinate (0 in a throat-origin bundle);
    # doing it twice caused a measured 80 mm Tritonia misassembly before
    # mesher commit 0dfb9c9.
    if THROAT_ORIGIN_FRAME_FEATURE in manifest.get("required_features", []):
        offset = _finite_number(
            grid.get("vertical_offset_mm", 0.0), label="point-grid vertical_offset_mm"
        )
        if offset != 0.0:
            raise WgLinkError(
                f"point-grid vertical_offset_mm is {offset!r} in a bundle whose "
                "frame has the throat at the origin; it must be 0"
            )
    manifest_mode = manifest["design"]["build_mode"]
    grid_mode = grid.get("build_mode")
    if grid_mode != manifest_mode:
        raise WgLinkError(
            f"point-grid build_mode {grid_mode!r} does not match manifest "
            f"{manifest_mode!r}"
        )

    n_phi = _grid_dimension(grid, "n_phi", 3)
    n_length = _grid_dimension(grid, "n_length", 2)
    _validate_points(
        grid.get("inner_points"),
        name="inner_points",
        n_phi=n_phi,
        n_length=n_length,
    )
    ring_z = grid.get("ring_z_mm")
    if not isinstance(ring_z, list) or len(ring_z) != n_length:
        raise WgLinkError(
            f"ring_z_mm must contain {n_length} values, got {ring_z!r}"
        )
    for index, value in enumerate(ring_z):
        _finite_number(value, label=f"ring_z_mm[{index}]")
    ring_planar = grid.get("ring_planar")
    if (
        not isinstance(ring_planar, list)
        or len(ring_planar) != n_length
        or not all(isinstance(value, bool) for value in ring_planar)
    ):
        raise WgLinkError(
            f"ring_planar must contain {n_length} booleans, got {ring_planar!r}"
        )

    has_outer = grid.get("has_outer_points")
    if not isinstance(has_outer, bool):
        raise WgLinkError(f"has_outer_points must be boolean, got {has_outer!r}")
    outer = grid.get("outer_points")
    if has_outer:
        _validate_points(
            outer,
            name="outer_points",
            n_phi=n_phi,
            n_length=n_length,
        )
    elif outer is not None:
        raise WgLinkError(
            "outer_points is present while has_outer_points is false"
        )


def _read_directory(root: Path, limits: Limits, *, source: Path | None = None) -> Bundle:
    actual = _scan_directory(root, limits)
    try:
        manifest_entry = actual.get("wglink.json")
        if manifest_entry is None:
            raise WgLinkError(f"bundle has no wglink.json manifest: {root}")
        manifest = _load_json_stream(manifest_entry, "wglink manifest")
        identity = _validate_manifest(manifest)
        records = _validated_files_table(manifest, root, actual, limits)
        _verify_hashes(records, actual)
        grid_entry = actual.get("point-grid.json")
        if grid_entry is None or "point-grid.json" not in records:
            raise WgLinkError("bundle files table does not contain 'point-grid.json'")
        grid = _load_json_stream(grid_entry, "point grid")
        _validate_grid(grid, manifest)
        return Bundle(
            manifest=dict(manifest),
            grid=dict(grid),
            root=root,
            source=source or root,
            identity=identity,
        )
    finally:
        for entry in actual.values():
            entry.stream.close()


def _zip_member_kind(info: zipfile.ZipInfo) -> str:
    unix_mode = info.external_attr >> 16
    kind = stat.S_IFMT(unix_mode)
    if kind in (0, stat.S_IFREG):
        return "directory" if info.is_dir() else "file"
    if kind == stat.S_IFDIR and info.is_dir():
        return "directory"
    if kind == stat.S_IFLNK:
        return "symlink"
    return "device or special entry"


def _extract_zip(source: Path, destination_parent: Path, limits: Limits) -> Path:
    if destination_parent.is_symlink():
        raise WgLinkError(f"temporary extraction directory is a symlink: {destination_parent}")
    try:
        destination_parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise _dialog_error(
            f"could not create temporary extraction directory {destination_parent}", exc
        ) from exc
    if not destination_parent.is_dir():
        raise WgLinkError(
            f"temporary extraction path is not a directory: {destination_parent}"
        )
    root = Path(tempfile.mkdtemp(prefix="wglink-", dir=destination_parent))
    try:
        with zipfile.ZipFile(source) as archive:
            members = archive.infolist()
            if len(members) > limits.max_files:
                raise WgLinkError(
                    f"zip contains {len(members)} members; limit is "
                    f"{limits.max_files}"
                )
            names: list[str] = []
            logical_entries: dict[str, str] = {}
            declared_total = 0
            validated: list[tuple[zipfile.ZipInfo, str, str]] = []
            for info in members:
                candidate_name = info.filename[:-1] if info.is_dir() else info.filename
                name = _validate_member_name(candidate_name, label="zip member")
                depth = len(name.split("/")) - (0 if info.is_dir() else 1)
                if depth > limits.max_depth:
                    raise WgLinkError(
                        f"zip member {name!r} exceeds depth limit {limits.max_depth}"
                    )
                kind = _zip_member_kind(info)
                if kind not in {"file", "directory"}:
                    raise WgLinkError(f"zip member {name!r} is a {kind}")
                if info.file_size > limits.max_file_bytes:
                    raise WgLinkError(
                        f"zip member {name!r} declares {info.file_size} bytes; limit is "
                        f"{limits.max_file_bytes}"
                    )
                declared_total += info.file_size
                if declared_total > limits.max_bundle_bytes:
                    raise WgLinkError(
                        f"zip members declare {declared_total} bytes; limit is "
                        f"{limits.max_bundle_bytes}"
                    )
                if info.file_size:
                    if info.compress_size == 0:
                        raise WgLinkError(
                            f"zip member {name!r} has infinite decompression ratio"
                        )
                    ratio = info.file_size / info.compress_size
                    if ratio > limits.max_decompression_ratio:
                        raise WgLinkError(
                            f"zip member {name!r} decompression ratio {ratio:.1f}x exceeds "
                            f"{limits.max_decompression_ratio:g}x"
                        )
                names.append(name)
                pieces = name.split("/")
                for count in range(1, len(pieces) + 1):
                    logical_name = "/".join(pieces[:count])
                    logical_kind = (
                        kind if count == len(pieces) else "directory"
                    )
                    previous_kind = logical_entries.get(logical_name)
                    if previous_kind is not None and previous_kind != logical_kind:
                        raise WgLinkError(
                            f"zip path {logical_name!r} is both a file and a directory"
                        )
                    logical_entries[logical_name] = logical_kind
                    if len(logical_entries) > limits.max_files:
                        raise WgLinkError(
                            f"zip contains more than {limits.max_files} logical entries"
                        )
                validated.append((info, name, kind))
            _check_name_collisions(names, label="zip member")

            actual_total = 0
            for info, name, kind in validated:
                target = root.joinpath(*name.split("/"))
                if kind == "directory":
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                written = 0
                try:
                    with archive.open(info, "r") as incoming, target.open("xb") as outgoing:
                        while True:
                            block = incoming.read(1024 * 1024)
                            if not block:
                                break
                            written += len(block)
                            actual_total += len(block)
                            if written > info.file_size or written > limits.max_file_bytes:
                                raise WgLinkError(
                                    f"zip member {name!r} expanded beyond its declared or "
                                    "per-file size"
                                )
                            if actual_total > limits.max_bundle_bytes:
                                raise WgLinkError(
                                    f"zip expanded beyond bundle limit "
                                    f"{limits.max_bundle_bytes} bytes"
                                )
                            outgoing.write(block)
                except WgLinkError:
                    raise
                except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
                    raise _dialog_error(f"could not extract zip member {name!r}", exc) from exc
                if written != info.file_size:
                    raise WgLinkError(
                        f"zip member {name!r} expanded to {written} bytes, declared "
                        f"{info.file_size}"
                    )
    except WgLinkError:
        shutil.rmtree(root, ignore_errors=True)
        raise
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        shutil.rmtree(root, ignore_errors=True)
        raise _dialog_error(f"could not read zip bundle {source.name!r}", exc) from exc
    return root


def read_bundle(
    path: str | Path,
    *,
    limits: Limits = DEFAULT_LIMITS,
    temp_dir: str | Path | None = None,
) -> Bundle:
    """Read a bundle directory or safely extract and read a ``.wglink`` zip.

    ``temp_dir`` lets the Fusion caller own extracted-file lifetime.  When it
    is omitted a stable process-temporary directory is created; ``Bundle.root``
    identifies the exact directory and may be removed after Task B is done.
    """

    _validate_limits(limits)
    source = Path(path)
    if source.is_symlink():
        raise WgLinkError(f"bundle path is a symlink: {source}")
    if source.is_dir():
        return _read_directory(source, limits, source=source)
    if not source.exists() or not source.is_file():
        raise WgLinkError(f"bundle path does not exist or is not a file: {source}")
    try:
        is_zip = zipfile.is_zipfile(source)
    except OSError as exc:
        raise _dialog_error(f"could not inspect bundle {source}", exc) from exc
    if not is_zip:
        raise WgLinkError(f"bundle file is not a valid zip archive: {source.name!r}")
    parent = Path(temp_dir) if temp_dir is not None else Path(tempfile.gettempdir())
    extracted = _extract_zip(source, parent, limits)
    try:
        bundle = _read_directory(extracted, limits, source=source)
        bundle.owns_root = True
        return bundle
    except Exception:
        shutil.rmtree(extracted, ignore_errors=True)
        raise


def interface_parameters(bundle: Bundle) -> list[Parameter]:
    """Return only realized parameters that form the user's CAD interface."""

    raw_parameters = bundle.manifest.get("parameters", [])
    if not isinstance(raw_parameters, list):
        raise WgLinkError(f"manifest parameters must be a list, got {raw_parameters!r}")
    result: list[Parameter] = []
    for index, raw in enumerate(raw_parameters):
        if not isinstance(raw, Mapping):
            raise WgLinkError(f"manifest parameter {index} is not an object: {raw!r}")
        if raw.get("role") != "interface":
            continue
        name = raw.get("name")
        if not isinstance(name, str):
            raise WgLinkError(f"interface parameter name is invalid: {name!r}")
        validate_parameter_name(name)
        unit = raw.get("unit")
        if unit != "mm":
            raise WgLinkError(
                f"interface parameter {name!r} has unit {unit!r}; expected 'mm'"
            )
        value = _finite_number(raw.get("value"), label=f"interface parameter {name!r}")
        result.append(Parameter(name=name, value=value, unit=unit, role="interface"))
    return result


def format_expression(value_mm: float) -> str:
    """Format an exact, locale-independent Fusion expression without exponents."""

    value = _finite_number(value_mm, label="millimetre expression value")
    shortest = repr(value)
    if "e" in shortest.lower():
        shortest = format(Decimal(shortest), "f")
    return f"{shortest} mm"


def _plain_magnitude(expression: str) -> tuple[float, str] | None:
    """Split a literal ``"<number> <unit>"`` expression, or refuse to guess."""

    match = _PLAIN_MAGNITUDE.fullmatch(str(expression))
    if match is None:
        return None
    try:
        value = float(match.group(1))
    except ValueError:  # pragma: no cover - the pattern already proved the shape
        return None
    if not math.isfinite(value):
        return None
    return value, match.group(2)


def expressions_equivalent(expected: object, actual: object) -> bool:
    """Report whether a live CAD expression still states the stored value.

    ``format_expression`` writes a literal number and a unit, so a literal in
    the same unit is the only thing that can be compared numerically.  Anything
    else -- a symbolic expression such as ``"wg_x_depth * 2"``, a different
    unit token, a missing or unreadable value -- is a difference and is
    reported as one.
    """

    if expected is None or actual is None:
        return False
    left = str(expected)
    right = str(actual)
    if left == right:
        return True
    expected_magnitude = _plain_magnitude(left)
    actual_magnitude = _plain_magnitude(right)
    if expected_magnitude is None or actual_magnitude is None:
        return False
    if expected_magnitude[1] != actual_magnitude[1]:
        return False
    return math.isclose(
        expected_magnitude[0],
        actual_magnitude[0],
        rel_tol=EXPRESSION_REL_TOLERANCE,
        abs_tol=EXPRESSION_ABS_TOLERANCE,
    )


def validate_parameter_name(name: str) -> None:
    """Refuse names Fusion cannot install as document-global identifiers."""

    if not isinstance(name, str) or _PARAMETER_NAME.fullmatch(name) is None:
        raise WgLinkError(
            f"Fusion parameter name {name!r} is invalid; expected "
            "[A-Za-z_][A-Za-z0-9_]*"
        )


def parameter_slug(bundle: Bundle) -> str:
    """Return the one parameter namespace owned by this link.

    ``throat_dia`` is part of the interface contract in every supported solid
    build.  Deriving the namespace here keeps readers from growing their own guess
    about which document-global ``wg_*`` parameters belong to the link.
    """

    suffix = "_throat_dia"
    matches = [
        parameter.name[: -len(suffix)]
        for parameter in interface_parameters(bundle)
        if parameter.name.endswith(suffix)
    ]
    if len(matches) != 1 or not matches[0].startswith("wg_"):
        raise WgLinkError(
            "link requires exactly one 'wg_<slug>_throat_dia' interface "
            f"parameter; found {len(matches)}"
        )
    slug = matches[0][len("wg_") :]
    if not slug:
        raise WgLinkError("link parameter slug must not be empty")
    return slug


def parameters_by_suffix(bundle: Bundle) -> dict[str, Parameter]:
    """Index this link's interface parameters by suffix, anchored on the slug.

    Matching on ``name.endswith("_" + suffix)`` is wrong and was measured wrong
    in Fusion: ``wg_tritonia_depth`` and ``wg_tritonia_enc_depth`` BOTH end in
    ``_depth``, so a suffix lookup for the throat-to-baffle depth found two
    parameters and refused to insert at all.  Anchoring on ``wg_<slug>_`` makes
    every suffix exact, and drops any stray ``wg_*`` parameter that belongs to
    a different link in the same document-global table.
    """

    prefix = f"wg_{parameter_slug(bundle)}_"
    indexed: dict[str, Parameter] = {}
    for parameter in interface_parameters(bundle):
        if not parameter.name.startswith(prefix):
            continue
        suffix = parameter.name[len(prefix) :]
        if suffix in indexed:
            raise WgLinkError(
                f"link declares {parameter.name!r} twice in its interface table"
            )
        indexed[suffix] = parameter
    return indexed


def instance_parameter_prefix(
    slug: str,
    existing: Sequence[str],
    parameter_names: Sequence[str] = (),
) -> str:
    """Choose the first unused document-global namespace for one insertion.

    ``existing`` are the namespaces the document's live link records claim.
    ``parameter_names`` are the parameter names the document ACTUALLY holds,
    and they are not the same inventory: Detach removes a link's attributes
    but leaves its parameters and every feature they drive, so a namespace
    whose record is gone can still be fully occupied.  A user-authored
    ``wg_<slug>_*`` parameter occupies one the same way.  Allocating from the
    records alone hands the next insertion a namespace whose parameters it
    would then reassign, so both sources are consulted here.

    A namespace counts as taken when ANY existing parameter name carries it,
    not only the ones this link would create -- one namespace belongs to one
    link, and a partial overlap is exactly the shared ownership the frozen
    ``wg_<slug>_`` contract exists to prevent.
    """

    if not isinstance(slug, str) or not slug:
        raise WgLinkError(f"link parameter slug is invalid: {slug!r}")
    base = f"wg_{slug}"
    occupied = {str(value) for value in existing}
    names = [str(value) for value in parameter_names]

    def taken(candidate: str) -> bool:
        if candidate in occupied:
            return True
        return any(name.startswith(candidate) for name in names)

    first = f"{base}_"
    if not taken(first):
        return first
    index = 2
    while taken(f"{base}{index}_"):
        index += 1
    return f"{base}{index}_"


def effective_parameters(bundle: Bundle, prefix: str) -> dict[str, Parameter]:
    """Rename manifest parameter suffixes into this instance's namespace."""

    if not isinstance(prefix, str) or not prefix.endswith("_"):
        raise WgLinkError(f"instance parameter prefix is invalid: {prefix!r}")
    validate_parameter_name(prefix[:-1])
    return {
        suffix: Parameter(
            name=f"{prefix}{suffix}",
            value=parameter.value,
            unit=parameter.unit,
            role=parameter.role,
        )
        for suffix, parameter in parameters_by_suffix(bundle).items()
    }


#: A ray whose ring turns by more than this many degrees, at any station, is a
#: corner (a sharp mouth corner, an enclosure edge): the loft must pass through
#: it. Smooth sampling turns a few degrees per ray (5-12 measured on WG's CAD
#: grids); a sharp rectangle corner turns 90.
CORNER_TURN_DEGREES = 20.0
#: Ring points closer than this (mm), or closer than ``COINCIDENT_FRACTION``
#: of their station's median ring chord when that is larger, are one point: a
#: corner written twice is one corner, and a near-repeat is not a corner.
COINCIDENT_MM = 1e-6
#: The near-repeat limit relative to the ring's own spacing: 1e-3 of a 5.6 mm
#: median chord (112 rays at r = 100 mm) is 5.6 um. An edge a morph shrinks
#: below that (WG morphs leave about 1e-4..1e-2 mm) would otherwise turn twice
#: and keep two fit points a few microns apart, which Fusion's fitted spline
#: handles poorly.
COINCIDENT_FRACTION = 1e-3
#: Turns are compared at this many decimals of a degree, so equally sharp
#: corners tie exactly (and break by index) whatever libm computed them.
TURN_DECIMALS = 3
#: A grid mirrors about a plane when every ray's mirror image lands on a ray
#: within this fraction of the grid's bounding-box diagonal (6e-4 mm on a
#: 600 mm horn). WG's grids mirror to about 1e-12 mm; anything looser is not
#: a symmetric design, and its rays are chosen as for any other grid.
MIRROR_TOLERANCE_FRACTION = 1e-6


def _coincidence_limit(ring: Sequence[Sequence[float]]) -> float:
    """The distance (mm) under which two points of one station ring are one point."""

    chords = sorted(math.dist(ring[ray - 1], ring[ray]) for ray in range(len(ring)))
    return max(COINCIDENT_MM, COINCIDENT_FRACTION * chords[len(chords) // 2])


def _station_turns(
    points: Sequence[Sequence[Sequence[float]]],
) -> tuple[list[list[float]], list[float]]:
    """Each station's ray turning angles (degrees, rounded to ``TURN_DECIMALS``)
    and its coincidence limit (``_coincidence_limit``).

    A point within the station's coincidence limit of its ring predecessor
    repeats it: it does not turn, and the predecessor measures its turn past
    it.
    """

    n_phi = len(points)
    station_turns: list[list[float]] = []
    limits: list[float] = []
    for station in range(len(points[0])):
        ring = [[float(value) for value in points[ray][station]] for ray in range(n_phi)]
        limit = _coincidence_limit(ring)
        turns = [0.0] * n_phi
        station_turns.append(turns)
        limits.append(limit)
        for ray in range(n_phi):
            here, before = ring[ray], ring[ray - 1]
            if math.dist(before, here) <= limit:
                continue
            after = next(
                (
                    ring[(ray + step) % n_phi]
                    for step in range(1, n_phi)
                    if math.dist(ring[(ray + step) % n_phi], here) > limit
                ),
                None,
            )
            if after is None:
                continue
            incoming = [here[axis] - before[axis] for axis in range(3)]
            outgoing = [after[axis] - here[axis] for axis in range(3)]
            norm = math.sqrt(sum(v * v for v in incoming)) * math.sqrt(sum(v * v for v in outgoing))
            cosine = sum(a * b for a, b in zip(incoming, outgoing)) / norm
            turns[ray] = round(math.degrees(math.acos(max(-1.0, min(1.0, cosine)))), TURN_DECIMALS)
    return station_turns, limits


def _ray_turns_degrees(points: Sequence[Sequence[Sequence[float]]]) -> list[float]:
    """Each ray's largest turning angle over all stations (``_station_turns``)."""

    station_turns, _limits = _station_turns(points)
    return [max(turns[ray] for turns in station_turns) for ray in range(len(points))]


def _even_ray_indices(n_phi: int, count: int) -> tuple[int, ...]:
    return tuple(sorted({index * n_phi // count for index in range(count)}))


def _corner_rays(turns: Sequence[float], count: int) -> list[int]:
    """At most ``count`` corner rays, sorted.

    Should there be more corners than ``count``, whole sharpness tiers are
    kept, sharpest first, and the tier that does not fit is thinned evenly by
    index (a coarse regular polygon keeps every other ray, not one side).
    """

    corners = [ray for ray, turn in enumerate(turns) if turn > CORNER_TURN_DEGREES]
    if len(corners) <= count:
        return corners
    kept: list[int] = []
    for sharpness in sorted({turns[ray] for ray in corners}, reverse=True):
        room = count - len(kept)
        if room <= 0:
            break
        tier = [ray for ray in corners if turns[ray] == sharpness]
        if len(tier) > room:
            tier = [tier[index] for index in _even_ray_indices(len(tier), room)]
        kept.extend(tier)
    return sorted(kept)


def _mirror_offsets(points: Sequence[Sequence[Sequence[float]]]) -> dict[int, int]:
    """The grid's mirror planes, as ``{axis: offset}``.

    ``axis`` 0 is the plane normal to x and 1 the plane normal to y, both
    through the grid's centroid (the horn axis of a symmetric design, whatever
    the link's frame). ``offset`` names the ray map: about that plane ray
    ``i`` mirrors onto ray ``(offset - i) % n_phi`` at every station, within
    ``MIRROR_TOLERANCE_FRACTION`` of the grid's diagonal. A plane that does
    not mirror the grid is absent.
    """

    n_phi = len(points)
    n_length = len(points[0])
    grid = [[tuple(float(value) for value in point) for point in ray] for ray in points]
    low = list(grid[0][0])
    high = list(grid[0][0])
    total = [0.0, 0.0, 0.0]
    for ray in grid:
        for point in ray:
            for axis in range(3):
                low[axis] = min(low[axis], point[axis])
                high[axis] = max(high[axis], point[axis])
                total[axis] += point[axis]
    tolerance = MIRROR_TOLERANCE_FRACTION * math.dist(low, high)
    if tolerance <= 0.0:
        return {}
    squared = tolerance * tolerance
    twice_centre = [2.0 * value / (n_phi * n_length) for value in total]

    def mirrors(point: tuple[float, ...], image: tuple[float, ...], axis: int) -> bool:
        # ``point`` mirrored about the plane normal to ``axis`` lands on ``image``.
        error = [point[k] - image[k] for k in range(3)]
        error[axis] = twice_centre[axis] - point[axis] - image[axis]
        return error[0] * error[0] + error[1] * error[1] + error[2] * error[2] <= squared

    offsets: dict[int, int] = {}
    last = n_length - 1
    for axis in (0, 1):
        for offset in range(n_phi):
            if not mirrors(grid[0][last], grid[offset][last], axis):
                continue
            # Each mirror pair (ray, offset - ray) is checked once.
            if all(
                mirrors(grid[ray][station], grid[(offset - ray) % n_phi][station], axis)
                for ray in range(n_phi)
                if ray <= (offset - ray) % n_phi
                for station in range(n_length)
            ):
                offsets[axis] = offset
                break
    return offsets


def _segment_rays(left: int, right: int, left_plane: bool, right_plane: bool, extra: int) -> list[int]:
    """``extra`` evenly spaced rays strictly inside one segment of a ring.

    ``left`` and ``right`` are doubled ray positions (ray ``u`` sits at
    ``2u``; a mirror plane between two rays at an odd value). Each end is a
    kept ray or, in a mirrored selection, a mirror plane. Spacing assumes the
    ring continues mirrored past a plane, so a plane end sits half a gap from
    the nearest fill ray and the mirrored ring is as even as the grid allows.
    Every result lies strictly inside the segment and no two coincide while
    ``extra`` does not exceed the segment's rays.
    """

    width = right - left
    if not left_plane and not right_plane:
        return [left // 2 + round(Fraction(j * width, 2 * (extra + 1))) for j in range(1, extra + 1)]
    if not left_plane:
        return [left // 2 + round(Fraction(j * width, 2 * extra + 1)) for j in range(1, extra + 1)]
    if not right_plane:
        return [right // 2 - round(Fraction(j * width, 2 * extra + 1)) for j in range(1, extra + 1)]
    return [round(Fraction(left, 2) + Fraction((2 * j - 1) * width, 4 * extra)) for j in range(1, extra + 1)]


def _fill_segments(segments: Sequence[tuple[int, int, bool, bool]], remaining: int) -> list[int]:
    """Spread ``remaining`` rays over ``segments`` by how many rays each holds.

    Each segment is ``(left, right, left_plane, right_plane)`` as in
    ``_segment_rays``. Returns unwrapped ray indices.
    """

    interior = [(right - 1) // 2 - left // 2 for left, right, _lp, _rp in segments]
    total = sum(interior)
    shares = [remaining * free / total if total else 0.0 for free in interior]
    extra = [min(int(share), free) for share, free in zip(shares, interior)]
    # Largest remainder, never more than a segment holds. The remainders are
    # IEEE doubles, the same on every machine: remainders that are equal as
    # fractions can differ in the last bit (7/3 - 2 is above 1/3), and the
    # larger double wins; only exactly equal doubles fall back to position.
    order = sorted(range(len(segments)), key=lambda k: (-(shares[k] - int(shares[k])), k))
    while sum(extra) < remaining:
        progressed = False
        for k in order:
            if sum(extra) >= remaining:
                break
            if extra[k] < interior[k]:
                extra[k] += 1
                progressed = True
        if not progressed:
            break
    return [
        ray
        for (left, right, left_plane, right_plane), count in zip(segments, extra)
        for ray in _segment_rays(left, right, left_plane, right_plane, count)
    ]


def _mirror_groups(offsets: Mapping[int, int], n_phi: int) -> list[list[int]]:
    """The mirror groups to try, most symmetric first, as lists of ray-map offsets.

    Both planes when they are perpendicular in ray terms (mirroring about one
    then the other turns the ring by half), then each plane alone: x = 0
    (left/right) before y = 0, because it is the plane a BEAT or ground-plane
    solve can still use when only one survives.
    """

    groups: list[list[int]] = []
    if (
        len(offsets) == 2
        and n_phi % 2 == 0
        and (offsets[0] - offsets[1]) % n_phi == n_phi // 2
    ):
        groups.append(sorted(offsets.values()))
    singles = dict.fromkeys(offsets[axis] for axis in (0, 1) if axis in offsets)
    groups.extend([offset] for offset in singles)
    return groups


def _mirrored_selection(
    points: Sequence[Sequence[Sequence[float]]],
    station_turns: Sequence[Sequence[float]],
    limits: Sequence[float],
    count: int,
    offsets: Sequence[int],
    n_phi: int,
) -> tuple[int, ...] | None:
    """``count`` rays closed under the mirrors ``offsets``, or None if they cannot be.

    The rays are chosen in one fundamental arc, from a mirror plane to the
    next (a quarter of the ring for two planes, a half for one), and mirrored
    into the rest. A ray on a plane is its own image under that plane, so
    the arc's end rays count half as often as its inner ones; the budget
    decides which end rays are kept, preferring both, then the one at the
    arc's start (ray 0 when a plane passes through it). Every corner is kept
    with its whole mirror orbit, so corners mirror onto corners even when a
    mirror image turns a hair under ``CORNER_TURN_DEGREES``. A corner written
    twice (or a micron edge) turns on the first copy in ring order, which the
    mirror reverses, so an orbit with a ray coincident with an already kept
    corner, at a station where it turns, is the same corner and is skipped:
    one fit point per corner, as on an unmirrored grid. None when the budget
    cannot be met exactly with every corner kept, so the caller tries a
    smaller group.
    """

    def orbit(ray: int) -> set[int]:
        seen = {ray}
        frontier = [ray]
        while frontier:
            current = frontier.pop()
            for offset in offsets:
                image = (offset - current) % n_phi
                if image not in seen:
                    seen.add(image)
                    frontier.append(image)
        return seen

    group_order = 2 * len(offsets)
    corners: set[int] = set()
    for ray in range(n_phi):
        turning = [
            station
            for station, turns in enumerate(station_turns)
            if turns[ray] > CORNER_TURN_DEGREES
        ]
        if not turning or ray in corners:
            continue
        images = orbit(ray)
        if any(
            math.dist(points[image][station], points[other][station]) <= limits[station]
            for station in turning
            for image in images
            for other in images
            if image < other
        ):
            return None  # a corner written twice across a plane: its copies mirror each other
        if not any(
            math.dist(points[image][station], points[kept][station]) <= limits[station]
            for station in turning
            for image in images
            for kept in corners
        ):
            corners |= images
    planes = sorted({(offset + shift) % (2 * n_phi) for offset in offsets for shift in (0, n_phi)})
    start = 0 if 0 in planes else next((plane for plane in planes if plane % 2 == 0), planes[0])
    stop = start + 2 * n_phi // group_order
    ends = [ray for ray in (start // 2, stop // 2) if 2 * ray in (start, stop)]
    inner = [ray for ray in range(start // 2, stop // 2 + 1) if start < 2 * ray < stop]

    inner_corners = [ray for ray in inner if ray % n_phi in corners]
    forced = {ray for ray in ends if ray % n_phi in corners}
    for size in range(len(ends), -1, -1):
        for kept_ends in combinations(ends, size):
            if not forced <= set(kept_ends):
                continue
            rest = count - (group_order // 2) * size
            if rest < 0 or rest % group_order:
                continue
            budget = rest // group_order
            if not len(inner_corners) <= budget <= len(inner):
                continue
            bounds = (
                [(start, start // 2 not in kept_ends)]
                + [(2 * ray, False) for ray in inner_corners]
                + [(stop, stop // 2 not in kept_ends)]
            )
            segments = [
                (left, right, left_plane, right_plane)
                for (left, left_plane), (right, right_plane) in zip(bounds, bounds[1:])
            ]
            arc = set(kept_ends) | set(inner_corners) | set(
                _fill_segments(segments, budget - len(inner_corners))
            )
            return tuple(sorted({image for ray in arc for image in orbit(ray % n_phi)}))
    return None


def select_rays(
    inner_points: Sequence[Sequence[Sequence[float]]] | None,
    count: int,
    *,
    n_phi: int | None = None,
) -> tuple[int, ...]:
    """The ``count`` rays a ring is fitted through: every corner, then even fill.

    Every ray that turns by more than ``CORNER_TURN_DEGREES`` survives (see
    ``_corner_rays`` should there be more corners than the budget). The rest
    of the budget is spread between consecutive kept rays in proportion to
    the number of grid rays between them, evenly by index, so the grid's own
    angular density (denser at corner arcs) carries over.

    A grid that mirrors about x and/or y (``_mirror_offsets``) gets a
    selection that mirrors too (``_mirrored_selection``: both planes, else
    one, whichever meets the budget exactly with every corner), so the
    fitted rings, and the body lofted through them, keep the design's
    symmetry. Any other grid, and a mirrored one whose budget no mirrored
    choice meets, gets the plain selection. With no corner, or with no grid
    (``inner_points`` None, ``n_phi`` given), that is an even index thinning
    from ray 0. Always exactly ``min(count, n_phi)`` rays. Deterministic.
    """

    if inner_points is not None:
        n_phi = len(inner_points)
    if n_phi is None:
        raise WgLinkError("select_rays needs inner_points or n_phi")
    if count >= n_phi:
        return tuple(range(n_phi))
    if inner_points is None:
        return _even_ray_indices(n_phi, count)
    station_turns, limits = _station_turns(inner_points)
    turns = [max(station[ray] for station in station_turns) for ray in range(n_phi)]
    for group in _mirror_groups(_mirror_offsets(inner_points), n_phi):
        rays = _mirrored_selection(inner_points, station_turns, limits, count, group, n_phi)
        if rays is not None:
            return rays
    kept = _corner_rays(turns, count)
    if not kept:
        return _even_ray_indices(n_phi, count)
    segments = [
        (2 * ray, 2 * (ray + ((kept[(k + 1) % len(kept)] - ray) % n_phi or n_phi)), False, False)
        for k, ray in enumerate(kept)
    ]
    filled = _fill_segments(segments, count - len(kept))
    return tuple(sorted(set(kept) | {ray % n_phi for ray in filled}))


def _ring_indices(n_length: int, stride: int) -> tuple[int, ...]:
    indices = list(range(0, n_length, stride))
    if indices[-1] != n_length - 1:
        indices.append(n_length - 1)
    return tuple(indices)


def _sample_ray_indices(n_phi: int, maximum: int = 12) -> tuple[int, ...]:
    count = min(n_phi, maximum)
    return tuple(sorted({index * n_phi // count for index in range(count)}))


def _point_segment_distance(
    point: Sequence[float],
    start: Sequence[float],
    end: Sequence[float],
) -> float:
    direction = [float(end[axis]) - float(start[axis]) for axis in range(3)]
    offset = [float(point[axis]) - float(start[axis]) for axis in range(3)]
    squared_length = sum(value * value for value in direction)
    if squared_length <= 0.0:
        return math.sqrt(sum(value * value for value in offset))
    fraction = max(
        0.0,
        min(1.0, sum(offset[axis] * direction[axis] for axis in range(3)) / squared_length),
    )
    return math.sqrt(
        sum(
            (offset[axis] - fraction * direction[axis]) ** 2
            for axis in range(3)
        )
    )


def _interval_chord_error(
    points: Sequence[Sequence[Sequence[float]]],
    rays: Sequence[int],
    left: int,
    right: int,
) -> tuple[float, int | None]:
    worst_error = 0.0
    worst_station = None
    for station in range(left + 1, right):
        station_error = max(
            _point_segment_distance(
                points[ray][station], points[ray][left], points[ray][right]
            )
            for ray in rays
        )
        if station_error > worst_error:
            worst_error = station_error
            worst_station = station
    return worst_error, worst_station


def _curvature_ring_indices(
    points: Sequence[Sequence[Sequence[float]]],
    n_phi: int,
    n_length: int,
    max_sections: int,
    tolerance_mm: float,
) -> tuple[int, ...]:
    _validate_points(
        list(points), name="inner_points", n_phi=n_phi, n_length=n_length
    )
    rays = _sample_ray_indices(n_phi)
    selected = {0, n_length - 1}
    while len(selected) < max_sections:
        ordered = sorted(selected)
        candidates = []
        for left, right in zip(ordered, ordered[1:]):
            error, station = _interval_chord_error(points, rays, left, right)
            if station is not None:
                candidates.append((error, -left, -right, station))
        if not candidates:
            break
        error, _left_key, _right_key, station = max(candidates)
        if error < tolerance_mm:
            break
        selected.add(station)
    return tuple(sorted(selected))


def plan_sections(
    n_phi: int,
    n_length: int,
    *,
    max_points: int = 64,
    max_sections: int = 40,
    inner_points: Sequence[Sequence[Sequence[float]]] | None = None,
    chord_tolerance_mm: float = 0.02,
) -> SectionPlan:
    """Choose deterministic curvature-aware stations within Fusion's build caps."""

    if isinstance(n_phi, bool) or not isinstance(n_phi, int) or n_phi < 3:
        raise WgLinkError(f"n_phi must be at least 3, got {n_phi!r}")
    if isinstance(n_length, bool) or not isinstance(n_length, int) or n_length < 2:
        raise WgLinkError(f"n_length must be at least 2, got {n_length!r}")
    if isinstance(max_points, bool) or not isinstance(max_points, int) or max_points < 3:
        raise WgLinkError(f"max_points must be at least 3, got {max_points!r}")
    if (
        isinstance(max_sections, bool)
        or not isinstance(max_sections, int)
        or max_sections < 2
    ):
        raise WgLinkError(f"max_sections must be at least 2, got {max_sections!r}")
    tolerance = _finite_number(chord_tolerance_mm, label="chord_tolerance_mm")
    if tolerance < 0.0:
        raise WgLinkError(
            f"chord_tolerance_mm must not be negative, got {chord_tolerance_mm!r}"
        )

    # Rays: the whole point budget, with every corner ray kept and, for a
    # grid that mirrors about x and/or y, chosen in one quadrant (or half)
    # and mirrored, so the lofted body is as symmetric as the design
    # (select_rays). This replaced a power-of-two stride, which kept 42 of 168 rays or 36 of
    # 72 and dropped the sharp mouth corners of a rectangular morph whenever
    # they sat on a skipped index (3 mm off on the ICW fixture). Rings follow
    # the grid's curvature (_curvature_ring_indices) whenever a grid is given,
    # as every Insert does; only a count-only call without a grid uses a
    # power-of-two ring stride (108 rings: stride 8, 15 sections).
    ray_indices = select_rays(inner_points, max_points, n_phi=n_phi)
    points_per_ring = len(ray_indices)
    ring_stride = 1
    indices = _ring_indices(n_length, ring_stride)
    # Preserve the established count-only topology cap for callers without a
    # grid. Curvature-aware callers may spend the larger section budget needed
    # to retain dense terminations.
    uniform_budget = min(max_sections, 24)
    while len(indices) > uniform_budget:
        ring_stride *= 2
        indices = _ring_indices(n_length, ring_stride)
    if inner_points is not None:
        indices = _curvature_ring_indices(
            inner_points,
            n_phi,
            n_length,
            max_sections,
            tolerance,
        )
    return SectionPlan(ray_indices, ring_stride, points_per_ring, indices)


def section_arc_positions(
    inner_points: Sequence[Sequence[Sequence[float]]],
    indices: Sequence[int],
) -> list[float]:
    """Match the mesher's averaged normalized cumulative ray arc lengths."""

    if not isinstance(inner_points, Sequence) or isinstance(inner_points, (str, bytes)):
        raise WgLinkError("inner_points must be a point-grid sequence")
    n_phi = len(inner_points)
    if n_phi < 3:
        raise WgLinkError(f"inner_points must contain at least 3 rays, got {n_phi}")
    first = inner_points[0]
    n_length = len(first)
    if n_length < 2:
        raise WgLinkError(
            f"inner_points must contain at least 2 sections, got {n_length}"
        )
    _validate_points(
        list(inner_points),
        name="inner_points",
        n_phi=n_phi,
        n_length=n_length,
    )
    if (
        not isinstance(indices, Sequence)
        or isinstance(indices, (str, bytes))
        or len(indices) < 2
    ):
        raise WgLinkError(f"section indices must contain at least 2 entries: {indices!r}")
    selected: list[int] = []
    for value in indices:
        if isinstance(value, bool) or not isinstance(value, int):
            raise WgLinkError(f"section index is invalid: {value!r}")
        if value < 0 or value >= n_length:
            raise WgLinkError(
                f"section index {value} is outside 0..{n_length - 1}"
            )
        selected.append(value)
    if any(right <= left for left, right in zip(selected, selected[1:])):
        raise WgLinkError(f"section indices must be strictly increasing: {selected!r}")

    sums = [0.0] * n_length
    for ray_index, ray in enumerate(inner_points):
        cumulative = [0.0]
        for left, right in zip(ray, ray[1:]):
            step = math.sqrt(
                sum((float(right[axis]) - float(left[axis])) ** 2 for axis in range(3))
            )
            cumulative.append(cumulative[-1] + step)
        length = cumulative[-1]
        if length <= 0.0:
            raise WgLinkError(f"inner_points ray {ray_index} has zero arc length")
        for station, value in enumerate(cumulative):
            sums[station] += value / length
    positions = [value / n_phi for value in sums]
    if any(right <= left for left, right in zip(positions, positions[1:])):
        raise WgLinkError("averaged inner_points arc positions are not increasing")
    return [positions[index] for index in selected]


def attribute_payload(
    bundle: Bundle,
    *,
    instance_id: str,
    plan: SectionPlan,
    overshoot_mm: float = 0.0,
    walls: int | None = None,
    assembly_from_link: Sequence[Sequence[float]] = IDENTITY_MATRIX,
    chirality: str = "original",
    local_body_state: str = "unmodified",
    thicken_sign: int | None = None,
    parameter_prefix: str | None = None,
) -> dict[str, str]:
    """Serialize the complete deterministic attribute set Task B commits."""

    if not isinstance(instance_id, str) or not instance_id:
        raise WgLinkError(f"instance_id is invalid: {instance_id!r}")
    overshoot = _finite_number(overshoot_mm, label="overshoot_mm")
    if overshoot < 0.0:
        raise WgLinkError(f"overshoot_mm must not be negative, got {overshoot_mm!r}")
    outer_available = bool(bundle.grid.get("has_outer_points"))
    resolved_walls = 2 if outer_available else 1
    if walls is not None:
        if walls not in (1, 2):
            raise WgLinkError(f"walls must be 1 or 2, got {walls!r}")
        resolved_walls = walls
    if resolved_walls == 2 and not outer_available:
        raise WgLinkError(
            "walls=2 requires bundle outer_points, but has_outer_points is false"
        )
    matrix = [list(row) for row in assembly_from_link]
    if len(matrix) != 4 or any(len(row) != 4 for row in matrix):
        raise WgLinkError(f"assembly_from_link must be 4x4, got {matrix!r}")
    for row_index, row in enumerate(matrix):
        for column, value in enumerate(row):
            _finite_number(value, label=f"assembly_from_link[{row_index}][{column}]")

    positions = section_arc_positions(bundle.grid["inner_points"], plan.ring_indices)
    topology = {
        # This describes the document topology, not every wall available in
        # the bundle.  The proven patch/stitch/thicken path materializes one
        # fitted-spline wall even when WG also exports sampled outer points.
        "has_outer": resolved_walls == 2,
        "overshoot_mm": overshoot,
        "point_count": plan.points_per_ring,
        "section_arc_positions": positions,
        "sections": plan.sections,
        "walls": resolved_walls,
    }
    identity = bundle.identity
    design = bundle.manifest.get("design", {})
    if not isinstance(design, Mapping):
        design = {}
    build_mode = str(design.get("build_mode", ""))
    if build_mode == "freestanding":
        if isinstance(thicken_sign, bool) or thicken_sign not in (-1, 1):
            raise WgLinkError(
                "freestanding attribute payload requires thicken_sign -1 or 1"
            )
    elif thicken_sign is not None:
        raise WgLinkError("thicken_sign is only valid for a freestanding link")
    payload = {
        "assembly_from_link": json.dumps(matrix, separators=(",", ":")),
        "build_mode": build_mode,
        "bundle_id": str(bundle.manifest.get("bundle", {}).get("id", "")),
        "bundle_path": str(bundle.source),
        "chirality": str(chirality),
        "design_hash": str(design.get("design_hash", "")),
        "design_id": identity.design_id,
        "design_name": str(design.get("name", "")),
        "config_json": json.dumps(
            design.get("config", {}), sort_keys=True, separators=(",", ":")
        ),
        "formula": str(design.get("formula", "")),
        "edit_version": str(design.get("edit_version", "")),
        "export_id": identity.export_id,
        "export_sequence": str(identity.export_sequence),
        "geometry_hash": str(bundle.manifest.get("export", {}).get("geometry_hash", "")),
        "instance_id": instance_id,
        "lineage_id": identity.lineage_id or "",
        "local_body_state": str(local_body_state),
        "parameter_prefix": parameter_prefix or f"wg_{parameter_slug(bundle)}_",
        "schema": "1",
        "slug": parameter_slug(bundle),
        "topology": json.dumps(topology, sort_keys=True, separators=(",", ":")),
    }
    if thicken_sign is not None:
        payload["thicken_sign"] = str(thicken_sign)
    if throat_origin_bundle(bundle):
        payload["link_frame"] = THROAT_ORIGIN_LINK_FRAME
    return payload


def throat_origin_bundle(bundle: Bundle) -> bool:
    """Whether every coordinate in ``bundle`` has the throat at the origin."""

    return THROAT_ORIGIN_FRAME_FEATURE in bundle.manifest.get("required_features", [])


def throat_origin_link(stored: Mapping[str, object]) -> bool:
    """Whether a link's stored payload says Insert built it at the throat origin."""

    return stored.get("link_frame") == THROAT_ORIGIN_LINK_FRAME


def bundle_link_offset_mm(bundle: Bundle) -> float:
    """The y of the horn axis in ``bundle``'s coordinates.

    A bundle before format 1.3 is placed by ``Mesh.VerticalOffset`` and says so
    in ``vertical_offset_mm``; a throat-origin bundle says 0 (``_validate_grid``).
    """

    return _finite_number(
        bundle.grid.get("vertical_offset_mm", 0.0), label="point-grid vertical_offset_mm"
    )


def _bundle_throat_z_mm(bundle: Bundle) -> float:
    ring_z = bundle.grid.get("ring_z_mm") or [0.0]
    return _finite_number(ring_z[0], label="ring_z_mm[0]")


def update_lift_mm(
    stored: Mapping[str, object], link_offset_mm: float, bundle: Bundle
) -> tuple[float, float, float]:
    """How far (x, y, z in mm) Update moves ``bundle`` so the link stays put.

    A link Insert built at the throat origin stays there. A placed (pre-1.3)
    bundle is accepted for it only when its frame is already the throat
    origin (no offset, throat at z = 0); one that is not is refused, because
    such a bundle does not say which of its parameters are positions.

    A link built in a placed frame keeps it when a throat-origin bundle (format
    1.3) updates it: the bundle is lifted to where that link's throat is, y by
    the link's ``vertical_offset`` parameter (``link_offset_mm``) and z by the
    throat station it stored (an ATH ``Slot.Length`` puts it at z = Slot
    length), so neither its geometry nor the user's features on it move. A
    link with no stored station cannot be placed and is refused. A placed
    bundle updates a placed link as it always did.
    """

    if throat_origin_link(stored):
        if throat_origin_bundle(bundle):
            return (0.0, 0.0, 0.0)
        if bundle_link_offset_mm(bundle) != 0.0 or _bundle_throat_z_mm(bundle) != 0.0:
            raise WgLinkError(
                "This model was saved by an older Waveguide Generator, which placed the "
                "throat away from the origin, and this link has its throat at the origin. "
                "Send the design to CAD again from the current Waveguide Generator, then "
                "run Update."
            )
        return (0.0, 0.0, 0.0)
    if not throat_origin_bundle(bundle):
        return (0.0, 0.0, 0.0)
    raw_z = stored.get("throat_z_mm")
    try:
        throat_z = _finite_number(float(str(raw_z)), label="stored throat_z_mm")
    except (TypeError, ValueError):
        raise WgLinkError(
            "This link was inserted before Waveguide Generator put the throat at the "
            "origin, and it does not record where its throat is, so Update cannot keep "
            "it in place. Detach the link and Insert the design again; your own features "
            "built on it need repointing."
        ) from None
    return (0.0, float(link_offset_mm), throat_z)


def _lift_points(points: object, lift: Sequence[float]) -> object:
    """``points`` (nested lists of xyz triples, or None) moved by ``lift``."""

    if points is None:
        return None
    if (
        isinstance(points, list)
        and len(points) == 3
        and all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in points)
    ):
        return [float(value) + float(delta) for value, delta in zip(points, lift)]
    if isinstance(points, list):
        return [_lift_points(item, lift) for item in points]
    raise WgLinkError(f"expected nested xyz points, got {type(points).__name__}")


def lift_resampled(payload: dict[str, Any], lift: Sequence[float]) -> dict[str, Any]:
    """The resampler's output for ``bundle`` moved by ``lift``, as ``lift_bundle`` moves the bundle."""

    if not any(lift):
        return payload
    lifted = dict(payload)
    for name in ("points", "outer_points", "check_points"):
        if name in lifted:
            lifted[name] = _lift_points(lifted[name], lift)
    if lifted.get("throat_z_mm") is not None:
        lifted["throat_z_mm"] = float(lifted["throat_z_mm"]) + float(lift[2])
    return lifted


_AXES = {"x": 0, "y": 1, "z": 2}


def lift_bundle(bundle: Bundle, lift: Sequence[float]) -> Bundle:
    """``bundle`` moved by ``lift`` (x, y, z in mm), as Update applies it to a placed link.

    The point grid (inner, outer and check points, ring stations) moves, and so
    does every interface parameter the bundle marks as a position
    (``position_axis``, format 1.3); ``vertical_offset_mm`` records the new y
    placement. The datum catalogue is Insert's input and stays as written. The
    returned bundle takes over ``bundle``'s extraction root, if it owns one.
    """

    if not any(lift):
        return bundle
    grid = deepcopy(bundle.grid)
    for name in ("inner_points", "outer_points", "check_points"):
        grid[name] = _lift_points(grid.get(name), lift)
    grid["ring_z_mm"] = [float(value) + float(lift[2]) for value in grid.get("ring_z_mm", [])]
    grid["vertical_offset_mm"] = bundle_link_offset_mm(bundle) + float(lift[1])
    manifest = deepcopy(bundle.manifest)
    for entry in manifest.get("parameters", []):
        axis = entry.get("position_axis") if isinstance(entry, dict) else None
        if axis is None:
            continue
        if axis not in _AXES:
            raise WgLinkError(f"parameter {entry.get('name')!r} has position_axis {axis!r}")
        entry["value"] = _finite_number(entry.get("value"), label=str(entry.get("name"))) + float(
            lift[_AXES[axis]]
        )
    owns = bool(getattr(bundle, "owns_root", False))
    bundle.owns_root = False
    return replace(bundle, manifest=manifest, grid=grid, owns_root=owns)


def rollback_target(
    entries: Sequence[Mapping[str, object]],
    *,
    after_index: int = -1,
) -> int | None:
    """Choose the first dependent timeline entry, preserving assembly rings.

    Occurrences can precede the managed sketches in an assembly timeline.  A
    rollback to one of them suppresses the sketches and invalidates captured
    fit-point references, so both kinds are deliberately skipped.
    """

    for position, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            raise WgLinkError(f"timeline entry {position} is not an object")
        index = entry.get("index")
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            raise WgLinkError(
                f"timeline entry {position} has invalid index {index!r}"
            )
        if index <= after_index:
            continue
        kind = entry.get("kind")
        if kind is not None and not isinstance(kind, str):
            raise WgLinkError(
                f"timeline entry {index} has invalid kind {kind!r}"
            )
        if kind is None:
            continue
        if kind not in {"Sketch", "Occurrence"}:
            return index
    return None


def _stored_text(stored: Mapping[str, object], name: str) -> str | None:
    value = stored.get(name)
    if value is None:
        return None
    text = str(value)
    return text or None


def link_state(stored: Mapping[str, object], bundle: Bundle) -> LinkState:
    """Classify freshness while preserving every identity value that decided it."""

    identity = bundle.identity
    stored_design = _stored_text(stored, "design_id")
    stored_lineage = _stored_text(stored, "lineage_id")
    stored_export = _stored_text(stored, "export_id")
    stored_geometry = _stored_text(stored, "geometry_hash")
    bundle_geometry = _stored_text(bundle.manifest.get("export", {}), "geometry_hash")
    raw_sequence = stored.get("export_sequence")
    try:
        stored_sequence = int(raw_sequence) if raw_sequence is not None else None
    except (TypeError, ValueError):
        stored_sequence = None

    if stored_design is None or stored_export is None or stored_sequence is None:
        verdict = "no_link"
    elif (
        stored_lineage is not None
        and identity.lineage_id is not None
        and stored_lineage != identity.lineage_id
    ):
        verdict = "different_lineage"
    elif stored_design != identity.design_id:
        verdict = "different_design"
    elif identity.export_sequence == stored_sequence:
        export_disagrees = stored_export != identity.export_id
        geometry_disagrees = (
            stored_geometry is not None
            and bundle_geometry is not None
            and stored_geometry != bundle_geometry
        )
        verdict = "corrupt_export" if export_disagrees or geometry_disagrees else "same_export"
    elif identity.export_sequence > stored_sequence:
        verdict = "newer_export"
    else:
        verdict = "older_export"
    return LinkState(
        verdict=verdict,
        stored_design_id=stored_design,
        bundle_design_id=identity.design_id,
        stored_lineage_id=stored_lineage,
        bundle_lineage_id=identity.lineage_id,
        stored_sequence=stored_sequence,
        bundle_sequence=identity.export_sequence,
        stored_export_id=stored_export,
        bundle_export_id=identity.export_id,
    )


def health_regressions(
    before: Sequence[Mapping[str, object]],
    after: Sequence[Mapping[str, object]],
) -> list[dict[str, object]]:
    """Return Healthy-to-unhealthy transitions, treating disappearance as failure."""

    after_by_key = {
        (str(row.get("name")), str(row.get("type"))): row for row in after
    }
    regressions: list[dict[str, object]] = []
    for row in before:
        if row.get("health") != "Healthy":
            continue
        key = (str(row.get("name")), str(row.get("type")))
        observed = after_by_key.get(key)
        if observed is None:
            regressions.append(
                {
                    "name": row.get("name"),
                    "type": row.get("type"),
                    "health": "Missing",
                    "before_health": "Healthy",
                }
            )
        elif observed.get("health") != "Healthy":
            result = dict(observed)
            result["before_health"] = "Healthy"
            regressions.append(result)
    return regressions


def _face_value(face: object, name: str, default: object = None) -> object:
    if isinstance(face, Mapping):
        return face.get(name, default)
    return getattr(face, name, default)


def _face_identifier(face: object, index: int) -> object:
    for name in ("id", "token", "index"):
        value = _face_value(face, name)
        if value is not None:
            return value
    return index


def tag_verdict(
    faces: Sequence[object],
    *,
    expected_area_mm2: float,
    tolerance: float,
) -> TagVerdict:
    """Choose the tagged throat face geometrically and strip appearance spread.

    ``faces`` describes the faces currently carrying one role.  Each descriptor
    supplies ``planar``, ``at_throat_plane``, ``area_mm2`` and preferably an
    ``id`` or ``token``.  Paint is only an input inventory; it is never the
    evidence that a face is the throat disc.
    """

    expected = _finite_number(expected_area_mm2, label="expected_area_mm2")
    relative_tolerance = _finite_number(tolerance, label="tag area tolerance")
    if expected <= 0.0:
        raise WgLinkError(f"expected_area_mm2 must be positive, got {expected_area_mm2!r}")
    if relative_tolerance < 0.0:
        raise WgLinkError(f"tag area tolerance must not be negative: {tolerance!r}")

    described: list[tuple[object, float, bool]] = []
    for index, face in enumerate(faces):
        identifier = _face_identifier(face, index)
        area = _finite_number(
            _face_value(face, "area_mm2"),
            label=f"tagged face {identifier!r} area_mm2",
        )
        matches = (
            _face_value(face, "planar") is True
            and _face_value(face, "at_throat_plane") is True
            and math.isclose(area, expected, rel_tol=relative_tolerance, abs_tol=0.0)
        )
        described.append((identifier, abs(area - expected), matches))

    candidates = [entry for entry in described if entry[2]]
    # U3b, measured 2026-08-10: HF spread from the 506.707 mm² throat disc to
    # a 926.631 mm² derived rear cap.  Keeping every painted face would silently
    # create a second acoustic source in the STEP preparation path.
    keep = min(candidates, key=lambda entry: entry[1])[0] if candidates else None
    strip = tuple(identifier for identifier, _difference, _matches in described if identifier != keep)
    return TagVerdict(
        keep=keep,
        strip=strip,
        repaint=keep is None,
        candidates=tuple(identifier for identifier, _difference, matches in described if matches),
    )


def _enclosure_parameter_values(bundle: Bundle) -> dict[str, Parameter]:
    required = (
        "enc_x0",
        "enc_y0",
        "enc_w",
        "enc_h",
        "enc_z_front",
        "enc_depth",
        "enc_edge",
    )
    parameters = parameters_by_suffix(bundle)
    missing = [suffix for suffix in required if suffix not in parameters]
    if missing:
        slug = parameter_slug(bundle)
        raise WgLinkError(
            "enclosure link requires the realized placement parameters "
            + ", ".join(f"wg_{slug}_{suffix}" for suffix in missing)
            + "; this bundle predates wglink 1.1, so re-export it from WG "
            "rather than letting CAD guess where the cabinet sits"
        )
    return {suffix: parameters[suffix] for suffix in required}


def enclosure_plan(
    bundle: Bundle,
    parameter_prefix: str | None = None,
) -> EnclosurePlan | None:
    """Return the parameter-driven cabinet plan, never guessed placement."""

    if bundle.manifest["design"]["build_mode"] == "freestanding":
        return None
    treatment = bundle.manifest.get("enclosure")
    if not isinstance(treatment, Mapping):
        raise WgLinkError(
            "enclosure bundle has no edge treatment metadata; re-export it from WG "
            "rather than letting CAD guess fillet versus chamfer"
        )
    edge_type = treatment.get("edge_type")
    plan_type = treatment.get("plan_type")
    if isinstance(edge_type, bool) or edge_type not in (1, 2):
        raise WgLinkError(f"enclosure.edge_type must be 1 or 2, got {edge_type!r}")
    if isinstance(plan_type, bool) or plan_type != 1:
        raise WgLinkError(f"enclosure.plan_type must be 1, got {plan_type!r}")
    parameters = _enclosure_parameter_values(bundle)
    if parameter_prefix is not None:
        parameters = effective_parameters(bundle, parameter_prefix)
        missing = [
            suffix
            for suffix in ("enc_x0", "enc_y0", "enc_w", "enc_h", "enc_z_front", "enc_depth", "enc_edge")
            if suffix not in parameters
        ]
        if missing:
            raise WgLinkError(
                "enclosure link is missing placement parameter suffixes: "
                + ", ".join(missing)
            )
    x0 = parameters["enc_x0"]
    y0 = parameters["enc_y0"]
    width = parameters["enc_w"]
    height = parameters["enc_h"]
    front = parameters["enc_z_front"]
    depth = parameters["enc_depth"]
    edge = parameters["enc_edge"]
    back_extent = depth.value - front.value
    return EnclosurePlan(
        front_extent_expression=front.name,
        back_extent_expression=f"{depth.name} - {front.name}",
        edge_expression=edge.name,
        edge_type=edge_type,
        plan_type=plan_type,
        rectangle_mm=(
            x0.value,
            y0.value,
            x0.value + width.value,
            y0.value + height.value,
        ),
        front_extent_mm=front.value,
        back_extent_mm=back_extent,
        edge_mm=edge.value,
    )


def format_measurement_mm(value: object, *, digits: int = 4) -> str:
    """Format a measured distance without turning missing evidence into zero."""

    if value is None:
        return "not measured"
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return "not measured"
    if not math.isfinite(number):
        return "not measured"
    return f"{number:.{digits}f} mm"


def transform_points(
    points: Sequence[Sequence[float]],
    matrix: Sequence[Sequence[float]],
) -> list[list[float]]:
    """Transform link-local millimetres into the root assembly frame."""

    rows = [list(row) for row in matrix]
    if len(rows) != 4 or any(len(row) != 4 for row in rows):
        raise WgLinkError(f"assembly transform must be 4x4, got {matrix!r}")
    result = []
    for index, point in enumerate(points):
        if len(point) != 3:
            raise WgLinkError(f"check point {index} must have 3 coordinates")
        xyz = [_finite_number(value, label=f"check point {index}") for value in point]
        result.append(
            [
                sum(float(rows[axis][column]) * xyz[column] for column in range(3))
                + float(rows[axis][3])
                for axis in range(3)
            ]
        )
    return result


def refreshed_body_evidence(
    local_state: str,
    stored_fingerprint: str | None,
    rebuilt_fingerprint: str,
) -> tuple[str, str | None]:
    """Advance the baseline only when CAD says the managed body was untouched."""

    state = str(local_state)
    if state == "unmodified":
        return state, str(rebuilt_fingerprint)
    return state, stored_fingerprint


def throat_area_mm2(bundle: Bundle) -> float:
    """Return the realized circular source-disc area from its interface API."""

    matches = [
        parameter
        for parameter in interface_parameters(bundle)
        if parameter.name.endswith("_throat_dia")
    ]
    if len(matches) != 1:
        raise WgLinkError(
            "link requires exactly one '*_throat_dia' interface parameter; "
            f"found {len(matches)}"
        )
    diameter = matches[0].value
    if diameter <= 0.0:
        raise WgLinkError(
            f"interface parameter {matches[0].name!r} must be positive, got {diameter}"
        )
    return math.pi * (diameter / 2.0) ** 2


def mm_to_internal(value_mm: float) -> float:
    """Convert link-local millimetres to Fusion's centimetre internal unit."""

    return _finite_number(value_mm, label="millimetre coordinate") / 10.0


def fusion_matrix_to_mm(values: Sequence[float]) -> list[list[float]]:
    """Turn a Fusion 4x4 into the contract's row-major MILLIMETRE matrix.

    `Matrix3D.asArray()` hands back 16 row-major values whose translation
    column is in Fusion's internal centimetres, while D1 says every outbound
    coordinate in this contract is millimetres. Emitting the raw array mixes
    the two in one matrix: the rotation block is dimensionless and correct, and
    the three translations are 10x too small. It is latent only while the
    wrapper sits at the origin, which is exactly how a frame bug survives to
    the first user who moves something.
    """

    numbers = [
        _finite_number(value, label=f"transform[{index}]")
        for index, value in enumerate(values)
    ]
    if len(numbers) != 16:
        raise WgLinkError(f"a Fusion transform must have 16 values, got {len(numbers)}")
    rows = [numbers[index : index + 4] for index in range(0, 16, 4)]
    for row in rows[:3]:
        row[3] *= 10.0
    if rows[3] != [0.0, 0.0, 0.0, 1.0]:
        raise WgLinkError(
            f"a Fusion transform's last row must be [0,0,0,1], got {rows[3]!r}"
        )
    return rows


__all__ = [
    "Bundle",
    "DEFAULT_LIMITS",
    "EXPRESSION_ABS_TOLERANCE",
    "EXPRESSION_REL_TOLERANCE",
    "EnclosurePlan",
    "Limits",
    "LinkIdentity",
    "LinkState",
    "Parameter",
    "SectionPlan",
    "TAG_AREA_TOLERANCE",
    "TagVerdict",
    "WgLinkError",
    "attribute_payload",
    "bundle_identity",
    "effective_parameters",
    "enclosure_plan",
    "expressions_equivalent",
    "format_expression",
    "fusion_matrix_to_mm",
    "format_measurement_mm",
    "health_regressions",
    "interface_parameters",
    "instance_parameter_prefix",
    "link_state",
    "mm_to_internal",
    "parameter_slug",
    "plan_sections",
    "select_rays",
    "read_bundle",
    "refreshed_body_evidence",
    "rollback_target",
    "section_arc_positions",
    "tag_verdict",
    "throat_area_mm2",
    "transform_points",
    "validate_parameter_name",
]
