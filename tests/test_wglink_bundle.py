"""Exercise the Fusion-free WGLink boundary with hostile synthetic bundles.

The production fixtures are useful measurements but are deliberately optional;
the security and policy contract must stay reproducible from tiny bundles made
inside each test's temporary directory.
"""

from __future__ import annotations

import ast
from dataclasses import replace
import hashlib
from io import BytesIO
import json
import math
import os
from pathlib import Path
import stat
import sys
import unicodedata
import zipfile

import numpy as np
import pytest

from hornlab_mesher.grid_resample import normalized_arc_positions


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "fusion-addins" / "WGLink"))
from wglink_bundle import (  # noqa: E402
    DEFAULT_LIMITS,
    EXPRESSION_ABS_TOLERANCE,
    EXPRESSION_REL_TOLERANCE,
    IDENTITY_MATRIX,
    TAG_AREA_TOLERANCE,
    Limits,
    WgLinkError,
    attribute_payload,
    bundle_identity,
    enclosure_plan,
    effective_parameters,
    expressions_equivalent,
    format_expression,
    fusion_matrix_to_mm,
    format_measurement_mm,
    health_regressions,
    interface_parameters,
    instance_parameter_prefix,
    link_state,
    mm_to_internal,
    parameter_slug,
    parameters_by_suffix,
    plan_sections,
    read_bundle,
    refreshed_body_evidence,
    rollback_target,
    section_arc_positions,
    tag_verdict,
    throat_area_mm2,
    transform_points,
    validate_parameter_name,
)


def _grid(*, n_phi: int = 4, n_length: int = 3, offset: float = 80.0, z0: float = 0.0) -> dict:
    points = []
    for phi in range(n_phi):
        angle = 2.0 * math.pi * phi / n_phi
        ray = []
        for station in range(n_length):
            radius = 10.0 + station * 5.0
            ray.append(
                [
                    radius * math.cos(angle),
                    offset + radius * math.sin(angle),
                    z0 + station * station * 10.0,
                ]
            )
        points.append(ray)
    return {
        "all_rings_planar": True,
        "build_mode": "enclosure",
        "check_points": [],
        "closed": True,
        "frame": "link-local",
        "has_outer_points": False,
        "inner_points": points,
        "n_length": n_length,
        "n_phi": n_phi,
        "outer_points": None,
        "ring_planar": [True] * n_length,
        "ring_z_mm": [z0 + float(station * station * 10.0) for station in range(n_length)],
        "units": "mm",
        # Informational and already applied to every point above.
        "vertical_offset_mm": offset,
        "wall_thickness_mm": 0.0,
    }


def _parameters(*, include_placement: bool = True) -> list[dict]:
    values = {
        "throat_dia": 25.399764,
        "mouth_w": 40.0,
        "mouth_h": 40.0,
        "depth": 40.0,
        "wall_t": 0.0,
        "vertical_offset": 80.0,
        "enc_w": 344.0,
        "enc_h": 579.0,
        "enc_depth": 280.0,
        "enc_edge": 18.0,
    }
    if include_placement:
        values.update({"enc_x0": -172.0, "enc_y0": -347.0, "enc_z_front": 94.77})
    return [
        {
            "name": f"wg_tiny_{name}",
            "role": "interface",
            "unit": "mm",
            "value": value,
        }
        for name, value in values.items()
    ] + [
        {
            "name": "wg_tiny_coverage_h",
            "role": "informational",
            "value": 48.5,
        }
    ]


def _manifest(*, include_placement: bool = True) -> dict:
    return {
        "bundle": {"id": "wgb_test"},
        "coordinate_system": {
            "handedness": "right",
            "length_unit": "mm",
            "matrix_convention": "row-major-local-to-parent",
            "step_from_design": [
                [1, 0, 0, 0],
                [0, 1, 0, 0],
                [0, 0, 1, 0],
                [0, 0, 0, 1],
            ],
        },
        "datums": {
            "WG_MOUTH_OUTLINE_INNER": {
                "points_mm": [ray[-1] for ray in _grid()["inner_points"]]
            },
            "WG_THROAT_PLANE": {
                "origin_mm": [0.0, 80.0, 0.0],
                "normal": [0.0, 0.0, 1.0],
            }
        },
        "enclosure": {"edge_type": 2, "plan_type": 1},
        "design": {
            "build_mode": "enclosure",
            "config": {"formula": "R-OSSE", "R": {"value": 360, "raw": "180*2"}},
            "formula": "r-osse",
            "id": "wgd_test",
            "lineage_id": "wgl_test",
        },
        "export": {
            "geometry_hash": "sha256:geometry",
            "id": "wge_test_3",
            "sequence": 3,
        },
        "files": {},
        "parameters": _parameters(include_placement=include_placement),
        "required_features": ["checksummed-files-v1", "link-local-frame-v1"],
        "wglink_version": "1.0",
    }


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _write_bundle(
    path: Path,
    *,
    grid: dict | None = None,
    manifest: dict | None = None,
    extra_files: dict[str, bytes] | None = None,
) -> Path:
    path.mkdir()
    grid_bytes = (
        json.dumps(grid or _grid(), allow_nan=True, sort_keys=True).encode("utf-8")
        + b"\n"
    )
    files = {
        "point-grid.json": grid_bytes,
        "waveguide.step": b"ISO-10303-21;\nEND-ISO-10303-21;\n",
    }
    files.update(extra_files or {})
    payload = manifest or _manifest()
    payload["files"] = {
        name: {"sha256": _digest(data), "size_bytes": len(data)}
        for name, data in files.items()
    }
    for name, data in files.items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    (path / "wglink.json").write_text(
        json.dumps(payload, allow_nan=True, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return path


def _rewrite_manifest(path: Path, manifest: dict) -> None:
    (path / "wglink.json").write_text(
        json.dumps(manifest, allow_nan=True, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _rewrite_grid(path: Path, grid: dict) -> None:
    data = json.dumps(grid, allow_nan=True, sort_keys=True).encode("utf-8") + b"\n"
    (path / "point-grid.json").write_bytes(data)
    manifest = json.loads((path / "wglink.json").read_text(encoding="utf-8"))
    manifest["files"]["point-grid.json"].update(
        {"sha256": _digest(data), "size_bytes": len(data)}
    )
    _rewrite_manifest(path, manifest)


def _zip_directory(source: Path, target: Path) -> Path:
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_STORED) as archive:
        for path in sorted(source.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(source).as_posix())
    return target


def test_bundle_module_imports_only_the_standard_library():
    source = ROOT / "fusion-addins" / "WGLink" / "wglink_bundle.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".", 1)[0])

    assert imported <= sys.stdlib_module_names | {"__future__"}


def test_reads_valid_directory_and_resolves_identity(tmp_path):
    bundle = read_bundle(_write_bundle(tmp_path / "tiny.wglink"))

    assert bundle.root == tmp_path / "tiny.wglink"
    assert bundle.grid["n_phi"] == 4
    assert bundle.identity.design_id == "wgd_test"
    assert bundle.identity.export_sequence == 3


def test_accepts_newer_minor_version(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    manifest = json.loads((path / "wglink.json").read_text())
    manifest["wglink_version"] = "1.91"
    _rewrite_manifest(path, manifest)

    assert read_bundle(path).manifest["wglink_version"] == "1.91"


def test_rejects_unknown_major_version(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    manifest = json.loads((path / "wglink.json").read_text())
    manifest["wglink_version"] = "2.0"
    _rewrite_manifest(path, manifest)

    with pytest.raises(WgLinkError, match=r"wglink_version '2\.0'.*major 1"):
        read_bundle(path)


def test_reads_a_format_1_2_bundle_that_carries_no_step(tmp_path):
    """WG writes no STEP from bundle format 1.2: the body is the point grid."""

    from wglink_bundle import BUNDLE_VERSION

    files = {
        "point-grid.json": json.dumps(_grid(), allow_nan=True, sort_keys=True).encode("utf-8") + b"\n",
    }
    path = tmp_path / "grid-only.wglink"
    path.mkdir()
    (path / "point-grid.json").write_bytes(files["point-grid.json"])
    manifest = _manifest()
    manifest["wglink_version"] = "1.2"
    manifest["body"] = {"file": "point-grid.json", "kind": "point-grid-loft", "semantic_face_names": False}
    manifest["files"] = {
        name: {"sha256": _digest(data), "size_bytes": len(data)} for name, data in files.items()
    }
    _rewrite_manifest(path, manifest)

    bundle = read_bundle(path)

    assert BUNDLE_VERSION == "1.3"
    assert bundle.manifest["wglink_version"] == "1.2"
    assert bundle.grid["n_phi"] == 4
    assert not (path / "waveguide.step").exists()


@pytest.mark.parametrize("change", ["major", "feature"])
def test_a_newer_bundle_tells_the_user_to_let_wg_update_the_add_in(tmp_path, change):
    from wglink_bundle import BundleTooNew
    from wglink_text import user_message

    path = _write_bundle(tmp_path / "tiny.wglink")
    manifest = json.loads((path / "wglink.json").read_text())
    if change == "major":
        manifest["wglink_version"] = "2.0"
    else:
        manifest["required_features"].append("future-z")
    _rewrite_manifest(path, manifest)

    with pytest.raises(BundleTooNew) as refused:
        read_bundle(path)
    shown = user_message(refused.value, action="insert", logger=lambda _text: None)
    assert shown == (
        "This WG model was saved by a newer Waveguide Generator than this Fusion add-in can read. "
        "Close Fusion while Waveguide Generator is running so it can update its add-in, then "
        "reopen Fusion and send the model again."
    )


def test_rejects_unknown_required_feature(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    manifest = json.loads((path / "wglink.json").read_text())
    manifest["required_features"].extend(["future-z", "future-a"])
    _rewrite_manifest(path, manifest)

    with pytest.raises(WgLinkError, match=r"future-a.*future-z"):
        read_bundle(path)


def _source() -> dict:
    return {
        "id": "source-hf",
        "role": "HF",
        "required": True,
        "default_drive_channel_id": "drive-hf",
        "patch_policy": "single-connected",
        "expected_connected_components": 1,
        "suggested_resolution_mm": 1.5,
    }


def _with_sources(path, sources) -> None:
    manifest = json.loads((path / "wglink.json").read_text())
    manifest["required_features"].append("source-interface-v1")
    manifest["interface"] = {"sources": sources}
    _rewrite_manifest(path, manifest)


def test_accepts_source_interface_feature(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    _with_sources(path, [_source()])

    assert read_bundle(path) is not None


def test_rejects_source_interface_feature_without_sources(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    _with_sources(path, [])

    with pytest.raises(WgLinkError, match="required exactly when"):
        read_bundle(path)


def test_rejects_sources_without_source_interface_feature(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    manifest = json.loads((path / "wglink.json").read_text())
    manifest["interface"] = {"sources": [_source()]}
    _rewrite_manifest(path, manifest)

    with pytest.raises(WgLinkError, match="required exactly when"):
        read_bundle(path)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda s: s.pop("role"), "missing role"),
        (lambda s: s.update(extra=1), "unknown extra"),
        (lambda s: s.update(role=" HF"), r"role must be a non-empty"),
        (lambda s: s.update(required="yes"), "required must be boolean"),
        (lambda s: s.update(patch_policy="whatever"), "patch_policy must be"),
        (
            lambda s: s.update(expected_connected_components=2),
            "must be 1 for single-connected",
        ),
        (
            lambda s: s.update(suggested_resolution_mm=0.0),
            "suggested_resolution_mm must be positive",
        ),
    ],
)
def test_rejects_malformed_source_record(tmp_path, mutate, message):
    path = _write_bundle(tmp_path / "tiny.wglink")
    source = _source()
    mutate(source)
    _with_sources(path, [source])

    with pytest.raises(WgLinkError, match=message):
        read_bundle(path)


def test_rejects_duplicate_source_ids(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    _with_sources(path, [_source(), _source()])

    with pytest.raises(WgLinkError, match="duplicate id 'source-hf'"):
        read_bundle(path)


def test_rejects_nonfinite_manifest_json(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    manifest = json.loads((path / "wglink.json").read_text())
    manifest["body"] = {"volume_mm3": math.inf}
    _rewrite_manifest(path, manifest)

    with pytest.raises(WgLinkError, match="Infinity"):
        read_bundle(path)


def test_rejects_overflowed_json_number_in_unused_metadata(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    manifest = json.loads((path / "wglink.json").read_text())
    manifest["body"] = {"volume_mm3": "OVERFLOW"}
    text = json.dumps(manifest, sort_keys=True).replace('"OVERFLOW"', "1e999")
    (path / "wglink.json").write_text(text + "\n", encoding="utf-8")

    with pytest.raises(WgLinkError, match=r"non-finite.*body\.volume_mm3"):
        read_bundle(path)


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_rejects_each_nonfinite_point_grid_constant(tmp_path, value):
    path = _write_bundle(tmp_path / "tiny.wglink")
    grid = _grid()
    grid["check_points"] = [[value, 0.0, 0.0]]
    _rewrite_grid(path, grid)

    with pytest.raises(WgLinkError, match="non-finite"):
        read_bundle(path)


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("/absolute.step", "absolute"),
        ("nested/../escape.step", r"contains '\.\.'"),
        (r"nested\evil.step", "backslash"),
        ("nested//empty.step", "empty segment"),
    ],
)
def test_rejects_unsafe_manifest_file_names(tmp_path, name, message):
    path = _write_bundle(tmp_path / "tiny.wglink")
    manifest = json.loads((path / "wglink.json").read_text())
    manifest["files"][name] = {"sha256": _digest(b""), "size_bytes": 0}
    _rewrite_manifest(path, manifest)

    with pytest.raises(WgLinkError, match=message):
        read_bundle(path)


def test_rejects_manifest_name_that_resolves_outside_root(tmp_path, monkeypatch):
    path = _write_bundle(tmp_path / "tiny.wglink")
    manifest = json.loads((path / "wglink.json").read_text())
    manifest["files"]["escape.step"] = {"sha256": _digest(b""), "size_bytes": 0}
    _rewrite_manifest(path, manifest)
    original_resolve = Path.resolve

    def redirected_resolve(self, *args, **kwargs):
        if self == path / "escape.step":
            return tmp_path / "outside.step"
        return original_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", redirected_resolve)
    with pytest.raises(WgLinkError, match="resolves outside.*escape.step"):
        read_bundle(path)


def test_rejects_unicode_casefold_file_collision(tmp_path):
    composed = "caf\N{LATIN SMALL LETTER E WITH ACUTE}.bin"
    decomposed = unicodedata.normalize("NFD", composed).upper()
    path = _write_bundle(
        tmp_path / "tiny.wglink",
        extra_files={composed: b"one", decomposed: b"two"},
    )

    with pytest.raises(WgLinkError, match=r"collide.*caf"):
        read_bundle(path)


def test_rejects_real_file_missing_from_files_table(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    (path / "nested").mkdir()
    (path / "nested" / "swap.step").write_bytes(b"not declared")

    with pytest.raises(WgLinkError, match=r"not listed.*nested/swap\.step"):
        read_bundle(path)


def test_rejects_symlink_bundle_root(tmp_path):
    real = _write_bundle(tmp_path / "real.wglink")
    link = tmp_path / "linked.wglink"
    link.symlink_to(real, target_is_directory=True)

    with pytest.raises(WgLinkError, match="bundle path is a symlink"):
        read_bundle(link)


def test_rejects_symlink_directory_inside_bundle(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    (tmp_path / "outside").mkdir()
    (path / "linked-dir").symlink_to(tmp_path / "outside", target_is_directory=True)

    with pytest.raises(WgLinkError, match="symlink.*linked-dir"):
        read_bundle(path)


def test_rejects_symlink_file_inside_bundle(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    (path / "linked.step").symlink_to(path / "waveguide.step")

    with pytest.raises(WgLinkError, match="symlink.*linked.step"):
        read_bundle(path)


def test_rejects_sha256_mismatch_and_names_file(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    (path / "waveguide.step").write_bytes(b"same size but corrupt..............")
    manifest = json.loads((path / "wglink.json").read_text())
    size = (path / "waveguide.step").stat().st_size
    manifest["files"]["waveguide.step"]["size_bytes"] = size
    _rewrite_manifest(path, manifest)

    with pytest.raises(WgLinkError, match=r"sha256 mismatch.*waveguide\.step"):
        read_bundle(path)


def test_rejects_manifest_per_file_size_cap_before_hashing(tmp_path, monkeypatch):
    path = _write_bundle(tmp_path / "tiny.wglink")
    manifest = json.loads((path / "wglink.json").read_text())
    manifest["files"]["point-grid.json"]["size_bytes"] = 5_001
    _rewrite_manifest(path, manifest)
    monkeypatch.setattr("wglink_bundle._sha256", lambda _path: pytest.fail("hashed"))

    with pytest.raises(WgLinkError, match=r"size_bytes.*point-grid\.json.*limit"):
        read_bundle(path, limits=replace(DEFAULT_LIMITS, max_file_bytes=5_000))


def test_rejects_filesystem_bundle_size_cap_before_hashing(tmp_path, monkeypatch):
    path = _write_bundle(tmp_path / "tiny.wglink")
    monkeypatch.setattr("wglink_bundle._sha256", lambda _path: pytest.fail("hashed"))
    limit = sum(item.stat().st_size for item in path.iterdir()) - 1

    with pytest.raises(WgLinkError, match="bundle files total.*limit"):
        read_bundle(
            path,
            limits=replace(
                DEFAULT_LIMITS,
                max_file_bytes=10_000,
                max_bundle_bytes=limit,
            ),
        )


def test_rejects_manifest_file_count_cap(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")

    with pytest.raises(WgLinkError, match="more than 1 entries"):
        read_bundle(path, limits=replace(DEFAULT_LIMITS, max_files=1))


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("length_unit", "inch", "length_unit.*inch"),
        ("handedness", "left", "handedness.*left"),
        ("matrix_convention", "column-major", "matrix_convention.*column-major"),
    ],
)
def test_rejects_wrong_coordinate_system_contract(tmp_path, field, value, message):
    path = _write_bundle(tmp_path / "tiny.wglink")
    manifest = json.loads((path / "wglink.json").read_text())
    manifest["coordinate_system"][field] = value
    _rewrite_manifest(path, manifest)

    with pytest.raises(WgLinkError, match=message):
        read_bundle(path)


def test_rejects_nonfinite_step_matrix(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    manifest = json.loads((path / "wglink.json").read_text())
    manifest["coordinate_system"]["step_from_design"][2][1] = math.nan
    _rewrite_manifest(path, manifest)

    with pytest.raises(WgLinkError, match="NaN"):
        read_bundle(path)


def test_rejects_malformed_step_matrix(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    manifest = json.loads((path / "wglink.json").read_text())
    manifest["coordinate_system"]["step_from_design"][2] = [0, 0, 1]
    _rewrite_manifest(path, manifest)

    with pytest.raises(WgLinkError, match="row 2.*4 values"):
        read_bundle(path)


def test_rejects_nonidentity_step_placement(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    manifest = json.loads((path / "wglink.json").read_text())
    manifest["coordinate_system"]["step_from_design"][1][3] = 80
    _rewrite_manifest(path, manifest)

    with pytest.raises(WgLinkError, match="Phase 1.*identity"):
        read_bundle(path)


@pytest.mark.parametrize("mode", ["bare", "infinite_baffle", "surface"])
def test_rejects_out_of_scope_build_modes(tmp_path, mode):
    path = _write_bundle(tmp_path / "tiny.wglink")
    manifest = json.loads((path / "wglink.json").read_text())
    manifest["design"]["build_mode"] = mode
    _rewrite_manifest(path, manifest)

    with pytest.raises(WgLinkError, match=rf"{mode}.*§5\.1.*bare.*infinite_baffle"):
        read_bundle(path)


@pytest.mark.parametrize(
    ("section", "field"),
    [("design", "id"), ("export", "id"), ("export", "sequence")],
)
def test_rejects_missing_link_identity(tmp_path, section, field):
    path = _write_bundle(tmp_path / "tiny.wglink")
    manifest = json.loads((path / "wglink.json").read_text())
    del manifest[section][field]
    _rewrite_manifest(path, manifest)

    with pytest.raises(WgLinkError, match="not exported from Waveguide Generator"):
        read_bundle(path)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("frame", "design-local", "frame.*design-local"),
        ("units", "cm", "units.*cm"),
        ("closed", False, "closed must be true"),
        ("build_mode", "freestanding", "does not match manifest"),
        ("n_phi", 2, "n_phi must be at least 3"),
        ("n_length", 1, "n_length must be at least 2"),
    ],
)
def test_rejects_invalid_grid_header_fields(tmp_path, field, value, message):
    path = _write_bundle(tmp_path / "tiny.wglink")
    grid = _grid()
    grid[field] = value
    _rewrite_grid(path, grid)

    with pytest.raises(WgLinkError, match=message):
        read_bundle(path)


def test_rejects_wrong_inner_point_grid_shape(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    grid = _grid()
    grid["inner_points"][1][1] = [1.0, 2.0]
    _rewrite_grid(path, grid)

    with pytest.raises(WgLinkError, match=r"inner_points\[1\]\[1\].*xyz triple"):
        read_bundle(path)


def test_rejects_nonfinite_inner_coordinate_even_if_decoder_never_sees_constant(
    tmp_path,
):
    path = _write_bundle(tmp_path / "tiny.wglink")
    grid = _grid()
    grid["inner_points"][0][0][0] = 10**1000
    _rewrite_grid(path, grid)

    with pytest.raises(WgLinkError, match=r"inner_points\[0\]\[0\]\[0\].*finite"):
        read_bundle(path)


@pytest.mark.parametrize("field", ["ring_z_mm", "ring_planar"])
def test_rejects_wrong_ring_metadata_length(tmp_path, field):
    path = _write_bundle(tmp_path / "tiny.wglink")
    grid = _grid()
    grid[field].pop()
    _rewrite_grid(path, grid)

    with pytest.raises(WgLinkError, match=rf"{field}.*3"):
        read_bundle(path)


def test_rejects_outer_points_present_when_flag_is_false(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    grid = _grid()
    grid["outer_points"] = grid["inner_points"]
    _rewrite_grid(path, grid)

    with pytest.raises(WgLinkError, match="has_outer_points is false"):
        read_bundle(path)


def test_rejects_missing_outer_points_when_flag_is_true(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    grid = _grid()
    grid["has_outer_points"] = True
    _rewrite_grid(path, grid)

    with pytest.raises(WgLinkError, match="outer_points must have shape"):
        read_bundle(path)


def test_rejects_wrong_outer_point_grid_shape(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    grid = _grid()
    grid["has_outer_points"] = True
    grid["outer_points"] = grid["inner_points"][:-1]
    _rewrite_grid(path, grid)

    with pytest.raises(WgLinkError, match="outer_points must have shape 4x3x3"):
        read_bundle(path)


def test_directory_and_zip_accept_identically(tmp_path):
    directory = _write_bundle(tmp_path / "tiny-dir.wglink")
    archive = _zip_directory(directory, tmp_path / "tiny-zip.wglink")

    from_directory = read_bundle(directory)
    from_zip = read_bundle(archive, temp_dir=tmp_path / "extract")

    assert from_zip.manifest == from_directory.manifest
    assert from_zip.grid == from_directory.grid
    assert from_zip.root != directory
    assert from_zip.source == archive
    from_zip.close()


def test_zip_context_cleans_owned_extraction_on_success_and_exception(tmp_path):
    directory = _write_bundle(tmp_path / "tiny-dir.wglink")
    archive = _zip_directory(directory, tmp_path / "tiny-zip.wglink")
    extraction_parent = tmp_path / "extract"

    with read_bundle(archive, temp_dir=extraction_parent) as bundle:
        extracted = bundle.root
        assert extracted.is_dir()
    assert not extracted.exists()

    with pytest.raises(RuntimeError, match="caller failed"):
        with read_bundle(archive, temp_dir=extraction_parent) as bundle:
            failed_root = bundle.root
            raise RuntimeError("caller failed")
    assert not failed_root.exists()


@pytest.mark.skipif(
    os.name == "nt",
    reason=(
        "The simulation does not port, though the property does. This test "
        "swaps the file between hash check and parse with os.replace, and "
        "Windows refuses to replace a file while a descriptor on it is open "
        "-- WinError 5. That refusal happens because read_bundle holds the "
        "descriptor open, which is exactly the property being asserted, so "
        "Windows is more protective here, not less. Reaching it there needs a "
        "different hostile technique, and none has been verified on a Windows "
        "host."
    ),
)
def test_directory_hash_and_grid_parse_use_the_same_open_descriptor(
    tmp_path, monkeypatch
):
    path = _write_bundle(tmp_path / "tiny.wglink")
    original_verify = sys.modules["wglink_bundle"]._verify_hashes

    def verify_then_replace(records, actual):
        original_verify(records, actual)
        replacement = path / "replacement.json"
        replacement.write_text("{}\n", encoding="utf-8")
        os.replace(replacement, path / "point-grid.json")

    monkeypatch.setattr("wglink_bundle._verify_hashes", verify_then_replace)

    bundle = read_bundle(path)
    assert bundle.grid["n_phi"] == 4


def test_directory_walk_counts_directories_and_bounds_depth(tmp_path):
    path = _write_bundle(tmp_path / "tiny.wglink")
    cursor = path
    for index in range(6):
        cursor = cursor / f"d{index}"
        cursor.mkdir()

    with pytest.raises(WgLinkError, match="more than 5 entries"):
        read_bundle(path, limits=replace(DEFAULT_LIMITS, max_files=5))
    with pytest.raises(WgLinkError, match="depth limit 3"):
        read_bundle(
            path,
            limits=replace(DEFAULT_LIMITS, max_files=20, max_depth=3),
        )


def test_directory_and_zip_reject_corruption_identically(tmp_path):
    directory = _write_bundle(tmp_path / "tiny-dir.wglink")
    (directory / "waveguide.step").write_bytes(b"corrupt")
    archive = _zip_directory(directory, tmp_path / "tiny-zip.wglink")

    for path in (directory, archive):
        with pytest.raises(WgLinkError, match="size mismatch.*waveguide.step"):
            read_bundle(path, temp_dir=tmp_path / "extract")


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("/absolute", "absolute"),
        ("../escape", r"contains '\.\.'"),
        pytest.param(
            r"folder\evil",
            "backslash",
            marks=pytest.mark.skipif(
                os.sep == "\\",
                reason=(
                    "A literal backslash member cannot survive being read back "
                    "on Windows, so this input cannot be presented to the guard "
                    "there at all. zipfile normalises os.sep to '/' on BOTH "
                    "sides: ZipInfo.__init__ calls _sanitize_filename on write, "
                    "and _RealGetContents rebuilds every entry as "
                    "ZipInfo(filename) on read. Setting info.filename after "
                    "construction defeats the write side but not the read side, "
                    "so read_bundle sees 'folder/evil' and rejects it as a "
                    "missing manifest instead. The backslash branch is "
                    "therefore unreachable through zipfile on Windows, and "
                    "traversal there is still blocked by the '..' and absolute "
                    "rules that do run. The manifest-side twin, "
                    "test_rejects_unsafe_manifest_file_names, does exercise the "
                    "backslash rule on Windows, because a name written into "
                    "wglink.json survives as typed."
                ),
            ),
        ),
    ],
)
def test_zip_rejects_unsafe_member_names_before_writing(tmp_path, name, message):
    archive = tmp_path / "bad.wglink"
    with zipfile.ZipFile(archive, "w") as output:
        # The member name is set on the ZipInfo rather than passed to writestr,
        # because ZipInfo.__init__ rewrites os.sep to "/" -- so on Windows
        # writestr(r"folder\evil") stores "folder/evil", an ordinary nested
        # path, and this test stopped reaching the backslash guard at all
        # there. It failed on windows-latest for that reason: the bundle was
        # still rejected, but as a missing manifest rather than a bad name. A
        # hostile archive is not built by CPython and can carry a literal
        # backslash, so the guard has to be exercised on every platform.
        info = zipfile.ZipInfo("placeholder")
        info.filename = name
        output.writestr(info, b"bad")

    assert zipfile.ZipFile(archive).namelist() == [name]

    with pytest.raises(WgLinkError, match=message):
        read_bundle(archive, temp_dir=tmp_path / "extract")
    assert not list((tmp_path / "extract").glob("wglink-*"))


def test_zip_rejects_empty_member_segment(tmp_path):
    archive = tmp_path / "bad.wglink"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("one//two", b"bad")

    with pytest.raises(WgLinkError, match="empty segment"):
        read_bundle(archive, temp_dir=tmp_path / "extract")


def test_zip_rejects_unicode_casefold_member_collision(tmp_path):
    archive = tmp_path / "bad.wglink"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("Payload.bin", b"one")
        output.writestr("payload.BIN", b"two")

    with pytest.raises(WgLinkError, match="collide.*Payload.bin.*payload.BIN"):
        read_bundle(archive, temp_dir=tmp_path / "extract")


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        (stat.S_IFLNK | 0o777, "symlink"),
        (stat.S_IFCHR | 0o666, "device or special"),
    ],
)
def test_zip_rejects_symlink_and_device_members(tmp_path, mode, message):
    archive = tmp_path / "bad.wglink"
    info = zipfile.ZipInfo("bad-entry")
    info.create_system = 3
    info.external_attr = mode << 16
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr(info, b"target")

    with pytest.raises(WgLinkError, match=message):
        read_bundle(archive, temp_dir=tmp_path / "extract")


def test_zip_rejects_member_count_cap(tmp_path):
    archive = tmp_path / "bad.wglink"
    with zipfile.ZipFile(archive, "w") as output:
        for index in range(4):
            output.writestr(f"file-{index}", b"x")

    with pytest.raises(WgLinkError, match="4 members; limit is 2"):
        read_bundle(
            archive,
            temp_dir=tmp_path / "extract",
            limits=Limits(max_files=2),
        )


def test_zip_counts_implicit_directories_before_extraction(tmp_path):
    archive = tmp_path / "nested.wglink"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("one/two/three/payload.bin", b"x")
    extraction_parent = tmp_path / "extract"

    with pytest.raises(WgLinkError, match="more than 3 logical entries"):
        read_bundle(
            archive,
            temp_dir=extraction_parent,
            limits=replace(DEFAULT_LIMITS, max_files=3),
        )
    assert not list(extraction_parent.glob("wglink-*"))


def test_zip_rejects_declared_uncompressed_file_size_cap(tmp_path):
    archive = tmp_path / "bad.wglink"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as output:
        output.writestr("large.bin", b"0123456789")

    with pytest.raises(WgLinkError, match="large.bin.*10 bytes.*limit is 9"):
        read_bundle(
            archive,
            temp_dir=tmp_path / "extract",
            limits=Limits(max_file_bytes=9),
        )


def test_zip_rejects_declared_uncompressed_bundle_size_cap(tmp_path):
    archive = tmp_path / "bad.wglink"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as output:
        output.writestr("one.bin", b"123456")
        output.writestr("two.bin", b"123456")

    with pytest.raises(WgLinkError, match="declare 12 bytes; limit is 11"):
        read_bundle(
            archive,
            temp_dir=tmp_path / "extract",
            limits=Limits(max_file_bytes=10, max_bundle_bytes=11),
        )


def test_zip_rejects_decompression_ratio_above_200(tmp_path):
    archive = tmp_path / "bomb.wglink"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as output:
        output.writestr("bomb.bin", b"0" * 20_000)

    with pytest.raises(WgLinkError, match=r"bomb.bin.*ratio.*200x"):
        read_bundle(archive, temp_dir=tmp_path / "extract")


def test_zip_rejects_actual_expansion_past_declared_size(tmp_path, monkeypatch):
    archive = tmp_path / "lying.wglink"
    archive.write_bytes(b"not consulted by the fake archive")
    info = zipfile.ZipInfo("wglink.json")
    info.file_size = 1
    info.compress_size = 1

    class LyingArchive:
        def __init__(self, _path):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def infolist(self):
            return [info]

        def open(self, _info, _mode):
            return BytesIO(b"two bytes")

    monkeypatch.setattr("wglink_bundle.zipfile.is_zipfile", lambda _path: True)
    monkeypatch.setattr("wglink_bundle.zipfile.ZipFile", LyingArchive)

    with pytest.raises(WgLinkError, match="expanded beyond.*declared"):
        read_bundle(archive, temp_dir=tmp_path / "extract")


def test_format_expression_preserves_shortest_exact_decimal_without_exponents():
    assert [
        format_expression(value)
        for value in (0, 344.0, 25.399764, -347.0, 1e-7, 1e12)
    ] == [
        "0.0 mm",
        "344.0 mm",
        "25.399764 mm",
        "-347.0 mm",
        "0.0000001 mm",
        "1000000000000.0 mm",
    ]


# Measured on 2026-09-06 from design "260308Tritonia-M": WG stored a 25.4 mm
# throat (one inch) and Fusion read the same untouched parameter back one unit
# in the last place away.
TRITONIA_THROAT_STORED = "25.400000000000006 mm"
TRITONIA_THROAT_OBSERVED = "25.400000000000009 mm"


def test_untouched_inch_throat_is_not_a_difference():
    stored = float(TRITONIA_THROAT_STORED.split()[0])
    observed = float(TRITONIA_THROAT_OBSERVED.split()[0])

    # The two spellings really are different doubles, one ULP apart, so an
    # exact string or float comparison does call this an edit.
    assert TRITONIA_THROAT_STORED != TRITONIA_THROAT_OBSERVED
    assert stored != observed
    assert abs(observed - stored) == pytest.approx(math.ulp(25.4), rel=1e-12)

    assert expressions_equivalent(TRITONIA_THROAT_STORED, TRITONIA_THROAT_OBSERVED)


def test_expressions_equivalent_accepts_every_rounding_of_one_stored_value():
    assert expressions_equivalent("25.400000000000006 mm", "25.4 mm")
    assert expressions_equivalent("320.0 mm", "320 mm")
    assert expressions_equivalent("0.0 mm", "-0.0 mm")
    assert expressions_equivalent("0.0000001 mm", "1e-7 mm")
    assert expressions_equivalent("6.0 mm", "6.000000000000001 mm")


@pytest.mark.parametrize(
    "expected, actual",
    [
        # A tenth of a micron: five orders below anything machinable, and still
        # reported, so no real edit can hide under the tolerance.
        ("25.4 mm", "25.4001 mm"),
        ("25.4 mm", "25.4000001 mm"),
        ("0.0 mm", "0.000001 mm"),
        ("320.0 mm", "319.9999 mm"),
        # A unit change is a change; this helper cannot convert one.
        ("25.4 mm", "25.4 cm"),
        ("25.4 mm", "1.0 in"),
        ("25.4 mm", "25.4"),
        # A symbolic expression is never proven equal by inspection.
        ("50.0 mm", "wg_x_throat_dia * 2"),
        ("50.0 mm", "25.0 mm * 2"),
        ("25.4 mm", "(unreadable: RuntimeError)"),
        ("25.4 mm", None),
        (None, "25.4 mm"),
        ("25.4 mm", "nan mm"),
        ("25.4 mm", ""),
    ],
)
def test_expressions_equivalent_reports_a_real_difference(expected, actual):
    assert not expressions_equivalent(expected, actual)


def test_expression_tolerance_sits_between_binary_noise_and_geometry():
    """Pin the band the tolerance has to occupy.

    Below it is the float round-trip WGLink must absorb; above it is the
    finest geometric difference the pipeline can express (Fusion displays
    1e-3 mm, mesher tolerances are ~1e-4 mm).
    """

    throat = 25.4
    noise = math.ulp(throat)
    smallest_caught = throat * EXPRESSION_REL_TOLERANCE

    assert smallest_caught > 1000.0 * noise
    assert smallest_caught < 1.0e-4
    assert EXPRESSION_ABS_TOLERANCE < 1.0e-4

    assert expressions_equivalent(
        format_expression(throat), format_expression(throat + 0.1 * smallest_caught)
    )
    assert not expressions_equivalent(
        format_expression(throat), format_expression(throat + 10.0 * smallest_caught)
    )


@pytest.mark.parametrize("name", ["1_bad", "wg-bad", "wg bad", ""])
def test_validate_parameter_name_refuses_non_identifiers(name):
    with pytest.raises(WgLinkError, match=repr(name)):
        validate_parameter_name(name)


def test_interface_parameters_filters_and_formats(tmp_path):
    bundle = read_bundle(_write_bundle(tmp_path / "tiny.wglink"))
    parameters = interface_parameters(bundle)

    assert len(parameters) == 13
    assert all(parameter.role == "interface" for parameter in parameters)
    assert parameters[0].expression == "25.399764 mm"


def test_plan_sections_reference_counts_caps_endpoints_and_determinism():
    asro = plan_sections(168, 108)
    tritonia = plan_sections(60, 65)

    # The whole 64-ray budget, evenly by index when nothing is a corner.
    assert (asro.points_per_ring, asro.ring_stride, asro.sections) == (64, 8, 15)
    assert asro.ray_indices == tuple(index * 168 // 64 for index in range(64))
    assert (tritonia.points_per_ring, tritonia.ray_indices) == (60, tuple(range(60)))
    assert tritonia.sections == 17
    for n_phi, n_length in ((3, 2), (99, 3), (176, 125), (4097, 1000)):
        first = plan_sections(n_phi, n_length, max_points=64, max_sections=24)
        second = plan_sections(n_phi, n_length, max_points=64, max_sections=24)
        assert first == second
        assert first.ring_indices[0] == 0
        assert first.ring_indices[-1] == n_length - 1
        assert first.points_per_ring == min(n_phi, 64) == len(first.ray_indices)
        assert list(first.ray_indices) == sorted(set(first.ray_indices))
        assert 2 <= first.sections <= 24


def _rectangle_rings(n_phi: int, corners: tuple[int, ...], n_length: int = 3) -> list:
    """A ring whose rays turn sharply only at ``corners`` (a rectangle mouth)."""

    import math as _m

    angles = [2 * _m.pi * ray / n_phi for ray in range(n_phi)]
    ring = []
    for ray, angle in enumerate(angles):
        if ray in corners:
            ring.append([150.0 * _m.copysign(1, _m.cos(angle)), 200.0 * _m.copysign(1, _m.sin(angle))])
        else:
            scale = 1.0 / max(abs(_m.cos(angle)) / 150.0, abs(_m.sin(angle)) / 200.0)
            ring.append([scale * _m.cos(angle), scale * _m.sin(angle)])
    return [[[x, y, float(station)] for station in range(n_length)] for x, y in ring]


def test_thinning_keeps_every_corner_ray_on_odd_indices():
    """The ICW regression: 112 rays, corners at odd indices, a 64-ray budget."""

    corners = (17, 39, 73, 95)
    points = _rectangle_rings(112, corners)
    plan = plan_sections(112, 3, inner_points=points)

    assert set(corners) <= set(plan.ray_indices)
    assert plan.points_per_ring == 64 == len(plan.ray_indices)
    assert plan == plan_sections(112, 3, inner_points=points)
    gaps = [
        (plan.ray_indices[(k + 1) % 64] - plan.ray_indices[k]) % 112 for k in range(64)
    ]
    assert max(gaps) <= 2  # the remaining budget is spread, not bunched


def _polygon_rings(vertices: list, per_edge: int, n_length: int = 3) -> list:
    """A prism ring sampled ``per_edge`` rays per polygon edge, vertex first."""

    ring = []
    for k, (x0, y0) in enumerate(vertices):
        x1, y1 = vertices[(k + 1) % len(vertices)]
        for j in range(per_edge):
            t = j / per_edge
            ring.append([x0 + t * (x1 - x0), y0 + t * (y1 - y0)])
    return [[[x, y, float(station)] for station in range(n_length)] for x, y in ring]


def _circle_rings(n_phi: int, n_length: int = 3) -> list:
    return [
        [
            [100.0 * math.cos(2 * math.pi * ray / n_phi), 100.0 * math.sin(2 * math.pi * ray / n_phi), float(station)]
            for station in range(n_length)
        ]
        for ray in range(n_phi)
    ]


def test_more_corners_than_budget_keeps_the_sharpest():
    """A 60/120-degree rhombus: the 60-degree corners turn 120, the others 60."""

    from wglink_bundle import select_rays

    rhombus = [[0.0, 0.0], [100.0, 0.0], [150.0, 50.0 * math.sqrt(3)], [50.0, 50.0 * math.sqrt(3)]]
    points = _polygon_rings(rhombus, 6)  # vertices at rays 0, 6, 12, 18
    assert select_rays(points, 2) == (0, 12)
    assert select_rays(points, 3) == (0, 6, 12)  # the 60-degree tier is thinned by index


def test_equally_sharp_corners_over_budget_are_thinned_evenly():
    """A coarse regular polygon flags every ray; ties break by index, evenly,
    so the ring keeps every other ray instead of one side."""

    from wglink_bundle import select_rays

    assert select_rays(_circle_rings(12), 6) == (0, 2, 4, 6, 8, 10)
    assert select_rays(_circle_rings(16), 8) == (0, 2, 4, 6, 8, 10, 12, 14)


def test_a_repeated_point_is_one_corner_and_a_near_repeat_none():
    from wglink_bundle import _ray_turns_degrees, select_rays

    points = _rectangle_rings(112, (17, 39, 73, 95))
    points[18] = [list(point) for point in points[17]]  # the corner written twice
    turns = _ray_turns_degrees(points)
    assert turns[17] == pytest.approx(90.0, abs=1.0)
    assert turns[18] == 0.0
    assert {17, 39, 73, 95} <= set(select_rays(points, 64))

    circle = _circle_rings(128)
    circle[5] = [[x + 1e-7, y, z] for x, y, z in circle[4]]
    assert max(_ray_turns_degrees(circle)) < 20.0
    assert select_rays(circle, 32) == tuple(range(0, 128, 4))


@pytest.mark.parametrize(
    "points, count",
    [
        (_rectangle_rings(112, (17, 39, 73, 95)), 64),  # ICW: odd-index corners
        (_rectangle_rings(112, (0, 27, 56, 83)), 64),  # a corner on ray 0 (wraparound)
        (_rectangle_rings(120, ()), 64),  # corners between rays: both neighbours turn
        (_rectangle_rings(12, (1, 4, 7, 10)), 4),  # exactly as many corners as points
        (_polygon_rings([[0.0, 0.0], [100.0, 0.0], [100.0, 1.0]], 30), 16),  # adjacent sharp rays
        (_circle_rings(96), 64),  # no corner
        (_circle_rings(40), 64),  # fewer rays than points: every ray
    ],
)
def test_select_rays_invariants(points, count):
    from wglink_bundle import CORNER_TURN_DEGREES, _ray_turns_degrees, select_rays

    n_phi = len(points)
    rays = select_rays(points, count)
    corners = [ray for ray, turn in enumerate(_ray_turns_degrees(points)) if turn > CORNER_TURN_DEGREES]
    assert list(rays) == sorted(set(rays))
    assert len(rays) == min(n_phi, count)
    assert rays == select_rays(points, count)
    if len(corners) <= count:
        assert set(corners) <= set(rays)
        gaps = [(rays[(k + 1) % len(rays)] - rays[k]) % n_phi or n_phi for k in range(len(rays))]
        assert max(gaps) <= math.ceil(n_phi / count) + 1
    plan = plan_sections(n_phi, len(points[0]), inner_points=points, max_points=count)
    assert plan.ray_indices == rays


def _superellipse_rings(
    n_phi: int,
    n_length: int = 4,
    *,
    phase: float = 0.0,
    lopsided: float = 0.0,
    tall: float = 0.0,
    centre: tuple[float, float] = (0.0, 0.0),
) -> list:
    """A round throat morphing into a rounded-rectangle mouth, WG style.

    Ray ``i`` sits at angle ``2 pi (i + phase) / n_phi``: ``phase`` 0 puts a
    ray on every mirror plane when ``n_phi`` is a multiple of four, 0.5 puts
    the planes between rays. ``lopsided`` stretches +x only (one mirror
    plane left, about y = 0); ``tall`` stretches +y only (one plane left,
    about x = 0). ``centre`` offsets the whole grid (an old link's vertical
    offset).
    """

    rings = []
    for ray in range(n_phi):
        angle = 2 * math.pi * (ray + phase) / n_phi
        # Rounded so mirrored rays get mirrored trig values (cos 90 degrees is
        # 6e-17, which the superellipse power would blow up to 0.02 mm).
        cos, sin = round(math.cos(angle), 12), round(math.sin(angle), 12)
        stations = []
        for station in range(n_length):
            t = station / (n_length - 1)
            power = 2.0 + 6.0 * t
            a, b = 20.0 + 160.0 * t, 20.0 + 110.0 * t
            if cos > 0.0:
                a *= 1.0 + lopsided
            if sin > 0.0:
                b *= 1.0 + tall
            x = a * math.copysign(abs(cos) ** (2.0 / power), cos)
            y = b * math.copysign(abs(sin) ** (2.0 / power), sin)
            stations.append([x + centre[0], y + centre[1], 120.0 * t])
        rings.append(stations)
    return rings


def _lens_rings(n_phi: int) -> list:
    """The 188-ray superellipse with sharp points pulled out on x = 0 (top
    and bottom rays), so its only corners lie on that mirror plane."""

    rings = _superellipse_rings(n_phi)
    for ray in (n_phi // 4, 3 * n_phi // 4):
        rings[ray] = [[x, 1.3 * y, z] for x, y, z in rings[ray]]
    return rings


def _mirrors(rays: tuple[int, ...], n_phi: int, offset: int) -> bool:
    return {(offset - ray) % n_phi for ray in rays} == set(rays)


@pytest.mark.parametrize(
    "points, count, offsets, on_plane",
    [
        # Today's WG grid shape: 188 rays, 17 chosen in the first quadrant
        # (two on the planes) and mirrored: 4 * 17 - 4 = 64.
        (_superellipse_rings(188), 64, (94, 0), (0, 47, 94, 141)),
        # An old link's grid, 80 mm up: the planes pass through its centre.
        (_superellipse_rings(188, centre=(0.0, 80.0)), 64, (94, 0), (0, 47, 94, 141)),
        # The ICW rectangle: corners on odd rays survive, mirrored.
        (_rectangle_rings(112, (17, 39, 73, 95)), 64, (56, 0), (0, 28, 56, 84)),
        # 90 rays: the x = 0 plane falls between rays; a multiple-of-4 budget
        # then keeps no on-plane ray at all (0 and 45 are one pair).
        (_superellipse_rings(90), 64, (45, 0), ()),
        # Both planes between rays.
        (_superellipse_rings(96, phase=0.5), 64, (47, 95), ()),
        # A budget of 4k+2 keeps one pair of on-plane rays, the pair through ray 0.
        (_superellipse_rings(188), 62, (94, 0), (0, 94)),
        # Only y = 0 mirrors, with an even and an odd budget.
        (_superellipse_rings(150, lopsided=0.3), 64, (0,), (0, 75)),
        (_superellipse_rings(150, lopsided=0.3), 63, (0,), (0,)),
        # An odd ray count mirrors about y = 0 only; ray 0 is its one on-plane ray.
        (_superellipse_rings(101), 63, (0,), (0,)),
        (_superellipse_rings(101), 64, (0,), ()),
        # An odd budget cannot mirror both ways: it keeps x = 0 (left/right),
        # the plane BEAT and ground-plane solves can still use.
        (_superellipse_rings(188), 63, (94,), (47,)),
        # Only x = 0 mirrors (top/bottom differ): even and odd budgets, and
        # 90 rays, whose x = 0 plane falls between rays (the arc starts at
        # an odd doubled position).
        (_superellipse_rings(188, tall=0.3), 64, (94,), (47, 141)),
        (_superellipse_rings(188, tall=0.3), 63, (94,), (47,)),
        (_superellipse_rings(90, tall=0.3), 64, (45,), ()),
        # 101 rays starting one step round: the ray map's offset is 99 (odd),
        # so the arc starts past n_phi and its rays wrap around.
        (_superellipse_rings(101, phase=1.0), 63, (99,), (100,)),
        # Corners only on x = 0 with a 4k+2 budget: the arc keeps its end
        # ray on x = 0, not ray 0.
        (_lens_rings(188), 62, (94, 0), (47, 141)),
    ],
)
def test_a_mirrored_grid_gets_mirrored_fit_rays(points, count, offsets, on_plane):
    from wglink_bundle import CORNER_TURN_DEGREES, _mirror_offsets, _ray_turns_degrees, select_rays

    n_phi = len(points)
    rays = select_rays(points, count)

    assert len(rays) == count and list(rays) == sorted(set(rays))
    assert set(offsets) <= set(_mirror_offsets(points).values())
    for offset in offsets:
        assert _mirrors(rays, n_phi, offset), offset
    planes = {ray for ray in range(n_phi) for offset in _mirror_offsets(points).values()
              if (offset - ray) % n_phi == ray}
    assert planes & set(rays) == set(on_plane)
    corners = {ray for ray, turn in enumerate(_ray_turns_degrees(points)) if turn > CORNER_TURN_DEGREES}
    assert corners <= set(rays)
    assert rays == select_rays(points, count)
    plan = plan_sections(n_phi, len(points[0]), inner_points=points, max_points=count)
    assert plan.ray_indices == rays


def test_the_mirrored_selection_spreads_the_budget_evenly():
    """188 rays to 64: the first quadrant's 46 gaps hold 15 rays, two to three
    rays apart, and the gap across each plane is no wider than the others."""

    from wglink_bundle import select_rays

    rays = select_rays(_superellipse_rings(188), 64)
    assert [ray for ray in rays if ray <= 47] == [0, 3, 6, 9, 12, 15, 18, 21, 24, 26, 29, 32, 35, 38, 41, 44, 47]
    gaps = {(rays[(k + 1) % 64] - rays[k]) % 188 for k in range(64)}
    assert gaps == {2, 3}


@pytest.mark.parametrize(
    "corners, count, expected_offsets",
    [
        # Corners on both planes: both pairs are kept, the budget is met.
        ((0, 24, 48, 72), 64, (48, 0)),
        ((0, 24, 48, 72), 4, (48, 0)),
        # A 4k+2 budget cannot keep both on-plane corner pairs in a quarter,
        # so the selection mirrors about one plane (x = 0) and keeps every corner.
        ((0, 24, 48, 72), 62, (48,)),
    ],
)
def test_corners_on_the_mirror_planes_are_kept(corners, count, expected_offsets):
    from wglink_bundle import select_rays

    diamond = [[100.0, 0.0], [0.0, 150.0], [-100.0, 0.0], [0.0, -150.0]]
    points = _polygon_rings(diamond, 24)  # vertices at rays 0, 24, 48, 72
    rays = select_rays(points, count)

    assert len(rays) == count
    assert set(corners) <= set(rays)
    for offset in expected_offsets:
        assert _mirrors(rays, 96, offset)


@pytest.mark.parametrize(
    "points",
    [
        _superellipse_rings(188),
        _superellipse_rings(90),
        _superellipse_rings(101),
        _superellipse_rings(150, lopsided=0.3),
        _rectangle_rings(112, (17, 39, 73, 95)),
        _polygon_rings([[100.0, 0.0], [0.0, 150.0], [-100.0, 0.0], [0.0, -150.0]], 24),
    ],
)
def test_every_budget_is_met_exactly_with_every_corner(points):
    from wglink_bundle import CORNER_TURN_DEGREES, _ray_turns_degrees, select_rays

    n_phi = len(points)
    corners = {ray for ray, turn in enumerate(_ray_turns_degrees(points)) if turn > CORNER_TURN_DEGREES}
    for count in range(3, n_phi + 2):
        rays = select_rays(points, count)
        assert len(rays) == min(count, n_phi), count
        assert list(rays) == sorted(set(rays)) and all(0 <= ray < n_phi for ray in rays)
        if count >= len(corners):
            assert corners <= set(rays), count
        assert rays == select_rays(points, count)


def test_a_grid_that_does_not_mirror_keeps_the_plain_selection():
    """No mirror plane: the selection is the plain one, unchanged by stage 5."""

    from wglink_bundle import _mirror_offsets, select_rays

    lopsided = _superellipse_rings(188, lopsided=0.3)
    skewed = [[[x + 0.05 * y, y, z] for x, y, z in ray] for ray in lopsided]
    assert _mirror_offsets(skewed) == {}
    assert select_rays(skewed, 64) == tuple(index * 188 // 64 for index in range(64))
    # A grid off by more than the mirror tolerance in one coordinate is not mirrored.
    nudged = _superellipse_rings(188)
    nudged[5] = [[x, y + 1e-3, z] for x, y, z in nudged[5]]
    assert _mirror_offsets(nudged) == {}


def test_a_mirrored_grid_no_mirrored_choice_fits_keeps_the_plain_selection():
    """Both planes between rays (no on-plane ray) and an odd budget: neither
    the quarter nor either half can hold 63 rays, so the plain selection."""

    from wglink_bundle import _mirror_offsets, select_rays

    points = _superellipse_rings(96, phase=0.5)
    assert len(_mirror_offsets(points)) == 2
    assert select_rays(points, 63) == tuple(index * 96 // 63 for index in range(63))


def test_fill_ties_follow_the_ieee_remainder_then_position():
    """Corners at rays 0, 2 and 4 of a 12-ray scalene triangle, 6 points:
    the gaps hold 1, 1 and 7 rays, so the 3 fill rays share 1/3, 1/3, 7/3.
    The three remainders are equal as fractions, but 7/3 - 2 is the larger
    double, so the long gap takes the extra ray (exact ties by position
    would give (0, 1, 2, 4, 7, 9)). Pinned: Insert and Update on every
    machine compute the same doubles."""

    from wglink_bundle import _mirror_offsets, select_rays

    ring = [[0.0, 0.0], [40.0, 3.0], [80.0, 6.0], [70.0, 33.0], [60.0, 60.0]]
    ring += [[60.0 - 60.0 * k / 8, 60.0 - 60.0 * k / 8] for k in range(1, 8)]
    points = [[[x, y, float(station)] for station in range(3)] for x, y in ring]
    assert _mirror_offsets(points) == {}
    assert select_rays(points, 6) == (0, 2, 4, 6, 8, 10)


def _square_with_doubled_corners(eps: float, per_edge: int = 12) -> list:
    """A 200 mm square mouth, ray 0 on +x, each corner written twice (the
    second copy ``eps`` mm off), so it mirrors about both planes."""

    def edge(a, b, k):
        return [(a[0] + (b[0] - a[0]) * j / k, a[1] + (b[1] - a[1]) * j / k) for j in range(k)]

    ring = edge((100.0, 0.0), (100.0, 100.0), per_edge)
    ring += [(100.0 + eps, 100.0)] + edge((100.0, 100.0), (-100.0, 100.0), 2 * per_edge)
    ring += [(-100.0, 100.0 + eps)] + edge((-100.0, 100.0), (-100.0, -100.0), 2 * per_edge)
    ring += [(-100.0 - eps, -100.0)] + edge((-100.0, -100.0), (100.0, -100.0), 2 * per_edge)
    ring += [(100.0, -100.0 - eps)] + edge((100.0, -100.0), (100.0, 0.0), per_edge)
    return [[[x * (1 + 0.5 * s), y * (1 + 0.5 * s), 10.0 * s] for s in range(3)] for x, y in ring]


@pytest.mark.parametrize("eps", [0.0, 1e-7, 1e-4])
def test_a_doubled_corner_on_a_mirrored_grid_gets_one_fit_ray(eps):
    """The mirror reverses ring order, and a doubled corner turns on its first
    copy, so each mirror image of a corner turns on the other copy. The
    selection still keeps one ray per corner, mirrored, never both copies."""

    from wglink_bundle import _coincidence_limit, _mirror_offsets, select_rays

    points = _square_with_doubled_corners(eps)
    n_phi = len(points)
    offsets = _mirror_offsets(points)
    assert len(offsets) == 2
    rays = select_rays(points, 32)

    assert len(rays) == 32
    for offset in offsets.values():
        assert _mirrors(rays, n_phi, offset)
    for station in range(3):
        ring = [points[ray][station] for ray in range(n_phi)]
        limit = _coincidence_limit(ring)
        for corner in ((100.0, 100.0), (-100.0, 100.0), (-100.0, -100.0), (100.0, -100.0)):
            scale = 1 + 0.5 * station
            near = [ray for ray in rays if math.dist(ring[ray][:2], (corner[0] * scale, corner[1] * scale)) < 1e-3]
            assert len(near) == 1, (station, corner, near)
        kept = [ring[ray] for ray in rays]
        assert min(math.dist(kept[k - 1], kept[k]) for k in range(len(kept))) > limit


@pytest.mark.parametrize("offset_mm", [2e-6, 1e-5, 1e-3])
def test_a_near_repeat_within_the_ring_spacing_is_not_a_corner(offset_mm):
    """A near-repeat microns from its neighbour (a morph shrinking an edge) is
    one point, relative to the ring's spacing: no pair of false corners."""

    from wglink_bundle import _ray_turns_degrees, select_rays

    circle = _circle_rings(128)
    circle[5] = [[x + offset_mm, y, z] for x, y, z in circle[4]]
    assert max(_ray_turns_degrees(circle)) < 20.0
    assert select_rays(circle, 32) == tuple(range(0, 128, 4))


def test_curvature_section_plan_selects_a_sharp_knee_deterministically():
    n_phi = 12
    n_length = 9
    points = []
    for ray in range(n_phi):
        offset = float(ray)
        points.append(
            [
                [float(station), offset, 0.0]
                if station <= 4
                else [4.0, offset, float(station - 4)]
                for station in range(n_length)
            ]
        )

    first = plan_sections(
        n_phi,
        n_length,
        inner_points=points,
        max_sections=5,
        chord_tolerance_mm=0.02,
    )
    second = plan_sections(
        n_phi,
        n_length,
        inner_points=points,
        max_sections=5,
        chord_tolerance_mm=0.02,
    )

    assert first == second
    assert 4 in first.ring_indices
    assert first.sections <= 5


def test_optional_tritonia_plan_retains_dense_mouth_cluster():
    fixtures = os.environ.get("WGLINK_TEST_BUNDLES")
    if not fixtures:
        pytest.skip("set WGLINK_TEST_BUNDLES to exercise production bundles")
    bundle = read_bundle(Path(fixtures) / "tritonia-base.wglink")

    plan = plan_sections(
        bundle.grid["n_phi"],
        bundle.grid["n_length"],
        inner_points=bundle.grid["inner_points"],
    )

    assert plan.sections <= 40
    assert plan.ring_indices[-1] - plan.ring_indices[-2] < 4


def test_section_arc_positions_equal_mesher_implementation():
    points = _grid(n_phi=9, n_length=7)["inner_points"]
    indices = [0, 2, 5, 6]

    expected = normalized_arc_positions(np.asarray(points))[indices]
    assert section_arc_positions(points, indices) == pytest.approx(expected)


def test_attribute_payload_stores_document_topology(tmp_path):
    bundle = read_bundle(_write_bundle(tmp_path / "tiny.wglink"))
    plan = plan_sections(bundle.grid["n_phi"], bundle.grid["n_length"])

    attributes = attribute_payload(bundle, instance_id="instance-1", plan=plan)
    topology = json.loads(attributes["topology"])

    assert attributes["design_id"] == "wgd_test"
    assert attributes["export_sequence"] == "3"
    assert attributes["schema"] == "1"
    assert attributes["build_mode"] == "enclosure"
    assert attributes["slug"] == "tiny"
    assert attributes["bundle_path"] == str(bundle.root)
    assert attributes["design_hash"] == ""
    assert attributes["edit_version"] == ""
    assert attributes["design_name"] == ""
    assert attributes["formula"] == "r-osse"
    assert json.loads(attributes["config_json"]) == {
        "R": {"raw": "180*2", "value": 360},
        "formula": "R-OSSE",
    }
    assert "thicken_sign" not in attributes
    assert topology["has_outer"] is False
    assert topology["overshoot_mm"] == 0.0
    assert topology["point_count"] == 4
    assert topology["section_arc_positions"] == pytest.approx(
        normalized_arc_positions(np.asarray(bundle.grid["inner_points"]))
    )
    assert topology["sections"] == len(plan.ring_indices)
    assert topology["walls"] == 1


def test_parameters_by_suffix_does_not_confuse_depth_with_enc_depth(tmp_path):
    """MEASURED in Fusion: a '*_depth' suffix search matched two parameters.

    ``wg_tritonia_depth`` (throat plane to baffle) and ``wg_tritonia_enc_depth``
    (the cabinet's front-to-back size) both end in ``_depth``, so an unanchored
    suffix lookup found two and refused to insert the reference design at all.
    """

    bundle = read_bundle(_write_bundle(tmp_path / "tiny.wglink"))

    indexed = parameters_by_suffix(bundle)

    assert indexed["depth"].name == "wg_tiny_depth"
    assert indexed["enc_depth"].name == "wg_tiny_enc_depth"
    assert indexed["depth"].value != indexed["enc_depth"].value
    # A parameter belonging to a DIFFERENT link in the same document-global
    # table must not leak into this link's index.
    assert all(not name.startswith("wg_") for name in indexed)


def test_parameter_slug_comes_from_the_canonical_interface_parameter(tmp_path):
    bundle = read_bundle(_write_bundle(tmp_path / "tiny.wglink"))

    assert parameter_slug(bundle) == "tiny"


def test_instance_parameter_prefix_preserves_first_and_numbers_later_instances(tmp_path):
    bundle = read_bundle(_write_bundle(tmp_path / "tiny.wglink"))

    first = instance_parameter_prefix("tiny", [])
    second = instance_parameter_prefix("tiny", [first])
    third = instance_parameter_prefix("tiny", [first, second])
    parameters = effective_parameters(bundle, second)

    assert (first, second, third) == ("wg_tiny_", "wg_tiny2_", "wg_tiny3_")
    assert parameters["depth"].name == "wg_tiny2_depth"
    assert parameters["enc_depth"].name == "wg_tiny2_enc_depth"


def test_instance_parameter_prefix_skips_a_namespace_the_document_still_holds():
    # Detach removes a link's attributes and leaves its parameters, so the
    # record inventory and the document's own parameter table disagree. Both
    # occupy a namespace; only the parameter table can prove it is in use.
    detached = instance_parameter_prefix("tiny", [], ["wg_tiny_depth"])
    unrelated = instance_parameter_prefix("tiny", [], ["wg_other_depth"])
    both = instance_parameter_prefix("tiny", ["wg_tiny_"], ["wg_tiny2_depth"])
    partial = instance_parameter_prefix("tiny", [], ["wg_tiny_my_own_offset"])

    assert (detached, unrelated, both, partial) == (
        "wg_tiny2_",
        "wg_tiny_",
        "wg_tiny3_",
        "wg_tiny2_",
    )


def test_freestanding_attribute_payload_requires_and_stores_thicken_sign(tmp_path):
    grid = _grid()
    grid["build_mode"] = "freestanding"
    grid["has_outer_points"] = True
    grid["outer_points"] = [
        [[coordinate * 1.1 for coordinate in point] for point in ray]
        for ray in grid["inner_points"]
    ]
    manifest = _manifest()
    manifest["design"].update(
        {
            "build_mode": "freestanding",
            "design_hash": "sha256:design",
            "edit_version": 42,
            "name": "Tiny Horn",
        }
    )
    bundle = read_bundle(
        _write_bundle(tmp_path / "free.wglink", grid=grid, manifest=manifest)
    )
    plan = plan_sections(bundle.grid["n_phi"], bundle.grid["n_length"])

    with pytest.raises(WgLinkError, match="requires thicken_sign"):
        attribute_payload(bundle, instance_id="instance-1", plan=plan)

    attributes = attribute_payload(
        bundle,
        instance_id="instance-1",
        plan=plan,
        thicken_sign=-1,
    )

    assert attributes["thicken_sign"] == "-1"
    assert attributes["design_hash"] == "sha256:design"
    assert attributes["edit_version"] == "42"
    assert attributes["design_name"] == "Tiny Horn"

    one_wall = attribute_payload(
        bundle,
        instance_id="instance-2",
        plan=plan,
        walls=1,
        thicken_sign=1,
    )
    assert json.loads(one_wall["topology"])["has_outer"] is False
    assert json.loads(one_wall["topology"])["walls"] == 1


def test_enclosure_attribute_payload_rejects_thicken_sign(tmp_path):
    bundle = read_bundle(_write_bundle(tmp_path / "tiny.wglink"))
    plan = plan_sections(bundle.grid["n_phi"], bundle.grid["n_length"])

    with pytest.raises(WgLinkError, match="only valid for a freestanding"):
        attribute_payload(
            bundle,
            instance_id="instance-1",
            plan=plan,
            thicken_sign=1,
        )


def test_rollback_target_skips_assembly_occurrences_and_sketches():
    entries = [
        {"index": 0, "kind": "Occurrence"},
        {"index": 1, "kind": "Occurrence"},
        {"index": 2, "kind": "Sketch"},
        {"index": 3, "kind": "Sketch"},
        {"index": 4, "kind": "LoftFeature"},
        {"index": 5, "kind": "PatchFeature"},
    ]

    assert rollback_target(entries) == 4


def test_rollback_target_returns_none_without_a_dependent_feature():
    assert rollback_target(
        [{"index": 0, "kind": "Occurrence"}, {"index": 1, "kind": "Sketch"}]
    ) is None


def test_rollback_target_treats_unreadable_entry_as_a_safe_refusal_boundary():
    assert rollback_target(
        [{"index": 0, "kind": "Sketch"}, {"index": 1, "kind": None}]
    ) is None


def test_rollback_target_is_scoped_after_this_instances_last_sketch():
    entries = [
        {"index": 0, "kind": "Sketch"},
        {"index": 1, "kind": "LoftFeature"},
        {"index": 5, "kind": "Sketch"},
        {"index": 6, "kind": None},
        {"index": 7, "kind": "Sketch"},
        {"index": 8, "kind": "LoftFeature"},
    ]

    assert rollback_target(entries, after_index=5) == 8


@pytest.mark.parametrize(
    ("stored", "verdict"),
    [
        ({}, "no_link"),
        (
            {
                "design_id": "wgd_other",
                "lineage_id": "wgl_test",
                "export_id": "old",
                "export_sequence": "1",
            },
            "different_design",
        ),
        (
            {
                "design_id": "wgd_other",
                "lineage_id": "wgl_other",
                "export_id": "old",
                "export_sequence": "1",
            },
            "different_lineage",
        ),
        (
            {
                "design_id": "wgd_test",
                "lineage_id": "wgl_test",
                "export_id": "wge_test_3",
                "export_sequence": "3",
            },
            "same_export",
        ),
        (
            {
                "design_id": "wgd_test",
                "lineage_id": "wgl_test",
                "export_id": "old",
                "export_sequence": "2",
            },
            "newer_export",
        ),
        (
            {
                "design_id": "wgd_test",
                "lineage_id": "wgl_test",
                "export_id": "future",
                "export_sequence": "4",
            },
            "older_export",
        ),
    ],
)
def test_link_state_all_six_verdicts(tmp_path, stored, verdict):
    bundle = read_bundle(_write_bundle(tmp_path / "tiny.wglink"))

    state = link_state(stored, bundle)

    assert state.verdict == verdict
    assert state.bundle_sequence == 3


def test_link_state_refuses_same_sequence_with_different_export_identity(tmp_path):
    bundle = read_bundle(_write_bundle(tmp_path / "tiny.wglink"))

    state = link_state(
        {
            "design_id": "wgd_test",
            "lineage_id": "wgl_test",
            "export_id": "wge_other",
            "export_sequence": "3",
            "geometry_hash": "sha256:other",
        },
        bundle,
    )

    assert state.verdict == "corrupt_export"
    assert state.stored_export_id == "wge_other"
    assert state.bundle_export_id == "wge_test_3"


def test_health_regressions_include_unhealthy_and_disappeared_features():
    before = [
        {"name": "Loft", "type": "LoftFeature", "health": "Healthy"},
        {"name": "Cut", "type": "CombineFeature", "health": "Healthy"},
        {"name": "Already bad", "type": "Sketch", "health": "Error"},
    ]
    after = [
        {"name": "Loft", "type": "LoftFeature", "health": "Warning"},
        {"name": "Already bad", "type": "Sketch", "health": "Healthy"},
    ]

    assert health_regressions(before, after) == [
        {
            "name": "Loft",
            "type": "LoftFeature",
            "health": "Warning",
            "before_health": "Healthy",
        },
        {
            "name": "Cut",
            "type": "CombineFeature",
            "health": "Missing",
            "before_health": "Healthy",
        },
    ]


def test_tag_verdict_strips_u3b_appearance_spread():
    verdict = tag_verdict(
        [
            {
                "id": "throat",
                "planar": True,
                "at_throat_plane": True,
                "area_mm2": 506.707,
            },
            {
                "id": "rear-cap",
                "planar": True,
                "at_throat_plane": False,
                "area_mm2": 926.631,
            },
        ],
        expected_area_mm2=506.707,
        tolerance=0.01,
    )

    assert verdict.keep == "throat"
    assert verdict.strip == ("rear-cap",)
    assert verdict.repaint is False


def test_tag_verdict_requests_repaint_when_tag_is_missing():
    verdict = tag_verdict([], expected_area_mm2=506.707, tolerance=0.01)

    assert verdict.keep is None
    assert verdict.strip == ()
    assert verdict.repaint is True


def test_tag_verdict_strips_wrong_area_single_face_and_repaints():
    verdict = tag_verdict(
        [
            {
                "id": "spread-cap",
                "planar": True,
                "at_throat_plane": True,
                "area_mm2": 926.631,
            }
        ],
        expected_area_mm2=506.707,
        tolerance=0.01,
    )

    assert verdict.keep is None
    assert verdict.strip == ("spread-cap",)
    assert verdict.repaint is True


def test_tag_verdict_exposes_the_one_shared_tolerance_candidate_set():
    verdict = tag_verdict(
        [
            {"id": "inside", "planar": True, "at_throat_plane": True, "area_mm2": 99.01},
            {"id": "outside", "planar": True, "at_throat_plane": True, "area_mm2": 98.99},
        ],
        expected_area_mm2=100.0,
        tolerance=TAG_AREA_TOLERANCE,
    )

    assert verdict.candidates == ("inside",)


def test_enclosure_plan_carries_parameter_expressions_and_numeric_checks(tmp_path):
    bundle = read_bundle(_write_bundle(tmp_path / "tiny.wglink"))

    plan = enclosure_plan(bundle)

    assert plan is not None
    assert plan.front_extent_expression == "wg_tiny_enc_z_front"
    assert plan.back_extent_expression == (
        "wg_tiny_enc_depth - wg_tiny_enc_z_front"
    )
    assert plan.edge_expression == "wg_tiny_enc_edge"
    assert plan.edge_type == 2
    assert plan.plan_type == 1
    assert plan.rectangle_mm == pytest.approx((-172.0, -347.0, 172.0, 232.0))
    assert plan.front_extent_mm == pytest.approx(94.77)
    assert plan.back_extent_mm == pytest.approx(185.23)


def test_enclosure_plan_refuses_missing_absolute_placement_parameter(tmp_path):
    path = _write_bundle(
        tmp_path / "tiny.wglink",
        manifest=_manifest(include_placement=False),
    )

    with pytest.raises(WgLinkError, match=r"wg_tiny_enc_x0.*re-export it from WG"):
        enclosure_plan(read_bundle(path))


def test_enclosure_plan_refuses_legacy_bundle_without_edge_treatment(tmp_path):
    manifest = _manifest()
    del manifest["enclosure"]
    path = _write_bundle(tmp_path / "legacy.wglink", manifest=manifest)

    with pytest.raises(WgLinkError, match="re-export.*fillet versus chamfer"):
        enclosure_plan(read_bundle(path))


def test_enclosure_plan_reads_default_fillet_treatment(tmp_path):
    manifest = _manifest()
    manifest["enclosure"]["edge_type"] = 1
    path = _write_bundle(tmp_path / "fillet.wglink", manifest=manifest)

    assert enclosure_plan(read_bundle(path)).edge_type == 1


def test_enclosure_plan_is_none_for_freestanding(tmp_path):
    grid = _grid()
    grid["build_mode"] = "freestanding"
    grid["has_outer_points"] = True
    grid["outer_points"] = [
        [[[coordinate * 1.1 for coordinate in point] for point in ray]][0]
        for ray in grid["inner_points"]
    ]
    manifest = _manifest()
    manifest["design"]["build_mode"] = "freestanding"
    bundle = read_bundle(
        _write_bundle(tmp_path / "tiny.wglink", grid=grid, manifest=manifest)
    )

    assert enclosure_plan(bundle) is None


def test_mm_to_internal_is_the_single_mm_to_fusion_cm_boundary():
    assert mm_to_internal(25.399764) == pytest.approx(2.5399764)
    assert mm_to_internal(-347.0) == pytest.approx(-34.7)


def test_missing_deviation_formats_as_not_measured_instead_of_zero():
    assert format_measurement_mm(None) == "not measured"
    assert format_measurement_mm(0.125) == "0.1250 mm"


def test_link_local_check_points_transform_to_root_assembly_frame():
    matrix = [
        [1.0, 0.0, 0.0, 300.0],
        [0.0, 1.0, 0.0, -20.0],
        [0.0, 0.0, 1.0, 5.0],
        [0.0, 0.0, 0.0, 1.0],
    ]

    assert transform_points([[1.0, 2.0, 3.0]], matrix) == [[301.0, -18.0, 8.0]]


def test_body_evidence_preserves_modified_state_and_advances_clean_baseline():
    assert refreshed_body_evidence("modified", "old", "rebuilt") == (
        "modified",
        "old",
    )
    assert refreshed_body_evidence("unmodified", "old", "rebuilt") == (
        "unmodified",
        "rebuilt",
    )


def test_throat_area_uses_the_realized_interface_diameter(tmp_path):
    bundle = read_bundle(_write_bundle(tmp_path / "tiny.wglink"))

    assert throat_area_mm2(bundle) == pytest.approx(math.pi * (25.399764 / 2.0) ** 2)


def test_optional_real_fixtures_share_one_placed_link_local_frame():
    fixtures = os.environ.get("WGLINK_TEST_BUNDLES")
    if not fixtures:
        pytest.skip("set WGLINK_TEST_BUNDLES to exercise production bundles")
    root = Path(fixtures)
    for name in ("tritonia-base.wglink", "tritonia-changed.wglink"):
        bundle = read_bundle(root / name)
        throat_y = bundle.manifest["datums"]["WG_THROAT_PLANE"]["origin_mm"][1]
        throat_ring_y = [ray[0][1] for ray in bundle.grid["inner_points"]]
        # The grid already contains the 80 mm placement: its throat-ring centre
        # and datum agree. Adding vertical_offset_mm again would move it to 160.
        assert 0.5 * (min(throat_ring_y) + max(throat_ring_y)) == pytest.approx(
            throat_y
        )
        assert throat_y == pytest.approx(80.0)


def test_fusion_matrix_translation_is_converted_from_centimetres():
    """The one place a Fusion matrix crosses into the contract's frame.

    `Matrix3D.asArray()` is row-major with a CENTIMETRE translation column,
    while D1 says every outbound coordinate is millimetres. Emitting the raw
    array mixes both in one matrix and is silent while the wrapper sits at the
    origin.
    """

    rotation_30_deg = [
        0.8660254, -0.5, 0.0, 30.0,   # 30 cm  -> 300 mm
        0.5, 0.8660254, 0.0, -20.0,   # -20 cm -> -200 mm
        0.0, 0.0, 1.0, 1.0,           # 1 cm   -> 10 mm
        0.0, 0.0, 0.0, 1.0,
    ]

    rows = fusion_matrix_to_mm(rotation_30_deg)

    assert [row[3] for row in rows] == pytest.approx([300.0, -200.0, 10.0, 1.0])
    # The rotation block is dimensionless and must pass through untouched.
    assert rows[0][:3] == pytest.approx([0.8660254, -0.5, 0.0])
    assert rows[1][:3] == pytest.approx([0.5, 0.8660254, 0.0])
    assert rows[3] == [0.0, 0.0, 0.0, 1.0]


def test_fusion_matrix_identity_round_trips_unchanged():
    assert fusion_matrix_to_mm(
        [1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0]
    ) == [list(row) for row in IDENTITY_MATRIX]


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ([1.0] * 15, "16 values"),
        ([1.0] * 16, r"last row"),
    ],
)
def test_fusion_matrix_refuses_malformed_transforms(values, message):
    with pytest.raises(WgLinkError, match=message):
        fusion_matrix_to_mm(values)


_POSITIONS = {"vertical_offset": "y", "enc_x0": "x", "enc_y0": "y", "enc_z_front": "z"}


def _placed_bundle(tmp_path: Path, name: str = "placed.wglink", *, z0: float = 0.0):
    """A 1.2 bundle placed by an 80 mm offset, its throat at z = ``z0``."""

    manifest = _manifest()
    for entry in manifest["parameters"]:
        if entry["name"] == "wg_tiny_enc_z_front":
            entry["value"] += z0
    return read_bundle(
        _write_bundle(tmp_path / name, grid=_grid(z0=z0), manifest=manifest)
    )


def _throat_origin_bundle(tmp_path: Path, name: str = "origin.wglink"):
    """The same design as a format 1.3 bundle: throat at the origin, no offset,
    positions marked with ``position_axis`` as the mesher writes them."""

    from wglink_bundle import THROAT_ORIGIN_FRAME_FEATURE

    manifest = _manifest()
    manifest["wglink_version"] = "1.3"
    manifest["required_features"].append(THROAT_ORIGIN_FRAME_FEATURE)
    for entry in manifest["parameters"]:
        if entry["name"] == "wg_tiny_vertical_offset":
            entry["value"] = 0.0
        if entry["name"] == "wg_tiny_enc_y0":
            entry["value"] = -427.0
        suffix = entry["name"].removeprefix("wg_tiny_")
        if suffix in _POSITIONS:
            entry["position_axis"] = _POSITIONS[suffix]
    return read_bundle(
        _write_bundle(tmp_path / name, grid=_grid(offset=0.0), manifest=manifest)
    )


def test_a_throat_origin_bundle_reads_and_stamps_its_links(tmp_path):
    from wglink_bundle import (
        THROAT_ORIGIN_LINK_FRAME,
        bundle_link_offset_mm,
        throat_origin_bundle,
        throat_origin_link,
    )

    origin = _throat_origin_bundle(tmp_path)
    placed = _placed_bundle(tmp_path)
    plan = plan_sections(origin.grid["n_phi"], origin.grid["n_length"])

    assert throat_origin_bundle(origin) and not throat_origin_bundle(placed)
    assert bundle_link_offset_mm(origin) == 0.0
    assert bundle_link_offset_mm(placed) == 80.0
    stamped = attribute_payload(origin, instance_id="new", plan=plan)
    legacy = attribute_payload(placed, instance_id="old", plan=plan)
    assert stamped["link_frame"] == THROAT_ORIGIN_LINK_FRAME
    assert "link_frame" not in legacy
    assert throat_origin_link(stamped) and not throat_origin_link(legacy)


def test_a_throat_origin_bundle_must_not_carry_an_offset(tmp_path):
    from wglink_bundle import THROAT_ORIGIN_FRAME_FEATURE

    manifest = _manifest()
    manifest["required_features"].append(THROAT_ORIGIN_FRAME_FEATURE)
    path = _write_bundle(tmp_path / "contradiction.wglink", manifest=manifest)

    with pytest.raises(WgLinkError, match="vertical_offset_mm is 80.0 in a bundle whose frame"):
        read_bundle(path)


@pytest.mark.parametrize(
    "link, incoming, expected",
    [
        # A link built at the throat origin stays there.
        ("origin", "origin", (0.0, 0.0, 0.0)),
        # A link built at an 80 mm offset with its throat at z = 12 (an ATH
        # Slot.Length) keeps both: a 1.3 bundle is lifted to it, and a placed
        # bundle updates it exactly as before.
        ("placed", "origin", (0.0, 80.0, 12.0)),
        ("placed", "placed", (0.0, 0.0, 0.0)),
    ],
)
def test_update_keeps_every_link_where_insert_built_it(tmp_path, link, incoming, expected):
    from wglink_bundle import THROAT_ORIGIN_LINK_FRAME, update_lift_mm

    bundle = (
        _throat_origin_bundle(tmp_path)
        if incoming == "origin"
        else _placed_bundle(tmp_path, z0=12.0)
    )
    stored = (
        {"link_frame": THROAT_ORIGIN_LINK_FRAME, "throat_z_mm": "0.0"}
        if link == "origin"
        else {"throat_z_mm": "12.0"}
    )
    link_offset = 0.0 if link == "origin" else 80.0

    assert update_lift_mm(stored, link_offset, bundle) == expected


def test_update_refuses_what_it_cannot_keep_in_place(tmp_path):
    """Two links Update cannot place: say so before anything is written."""

    from wglink_bundle import THROAT_ORIGIN_LINK_FRAME, update_lift_mm

    # A pre-1.3 link that never recorded its throat station.
    with pytest.raises(WgLinkError, match="Detach the link and Insert the design again"):
        update_lift_mm({}, 80.0, _throat_origin_bundle(tmp_path))
    # A throat-origin link fed a placed bundle from an older WG.
    with pytest.raises(WgLinkError, match="Send the design to CAD again"):
        update_lift_mm(
            {"link_frame": THROAT_ORIGIN_LINK_FRAME}, 0.0, _placed_bundle(tmp_path)
        )
    # A placed bundle that is already at the throat origin is the same frame.
    level = read_bundle(
        _write_bundle(tmp_path / "level.wglink", grid=_grid(offset=0.0), manifest=_manifest())
    )
    assert update_lift_mm({"link_frame": THROAT_ORIGIN_LINK_FRAME}, 0.0, level) == (0.0, 0.0, 0.0)


@pytest.mark.parametrize("z0", [0.0, 12.0, -7.0])
def test_a_lifted_bundle_is_the_placed_bundle_of_the_same_design(tmp_path, z0):
    """Lifting a 1.3 bundle to the link's frame reproduces the 1.2 placement.

    That is what Update needs to leave an old link where it is: y by its
    80 mm offset and z by its throat station (an ATH Slot.Length puts it at
    z = 12, or -7): the same grid, ring stations and position parameters,
    every size untouched, and the resampler's output moved the same way.
    """

    from wglink_bundle import lift_bundle, lift_resampled

    origin = _throat_origin_bundle(tmp_path)
    placed = _placed_bundle(tmp_path, z0=z0)
    root = origin.root
    lift = (0.0, 80.0, z0)
    lifted = lift_bundle(origin, lift)

    np.testing.assert_allclose(lifted.grid["inner_points"], placed.grid["inner_points"])
    np.testing.assert_allclose(lifted.grid["ring_z_mm"], placed.grid["ring_z_mm"])
    assert lifted.grid["vertical_offset_mm"] == 80.0
    assert {
        suffix: pytest.approx(parameter.value)
        for suffix, parameter in parameters_by_suffix(lifted).items()
    } == {
        suffix: parameter.value for suffix, parameter in parameters_by_suffix(placed).items()
    }
    assert enclosure_plan(lifted).rectangle_mm == pytest.approx(
        enclosure_plan(placed).rectangle_mm
    )
    resampled = lift_resampled(
        {"points": [[[1.0, 2.0, 3.0]]], "outer_points": None, "check_points": [],
         "throat_z_mm": 0.0, "sections": 2},
        lift,
    )
    assert resampled == {"points": [[[1.0, 82.0, 3.0 + z0]]], "outer_points": None,
                         "check_points": [], "throat_z_mm": z0, "sections": 2}
    # The original is untouched, and the identity Update binds to is the same.
    assert origin.grid["inner_points"][0][0][1] == pytest.approx(0.0)
    assert bundle_identity(lifted) == bundle_identity(origin)
    assert lifted.root == root and root.exists()
    assert lift_bundle(origin, (0.0, 0.0, 0.0)) is origin
