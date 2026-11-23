"""Send's return-state fingerprint equals the heartbeat's, from one survey.

``send`` stamps ``assembly.signature_hash``; the heartbeat publishes
``return_state(app, options)["hash"]`` for the same document. WG compares the
two byte for byte, so they must agree. Send takes the fingerprint from the
survey it already made, except where its own inputs differ from
``return_state``'s: a source adopted during this Send (stamps were written),
or an automatic domain sent together with a declared one (``return_state``
then still derives throat fractions from the declared planes). Those cases
fall back to a fresh ``return_state`` call.
"""

from __future__ import annotations

import json
from pathlib import Path
import types

import pytest

from test_wglink_send import (  # noqa: F401 - send_module is a fixture
    _contract_design,
    _linked_cut_design,
    body,
    component,
    face,
    send_module,
)
from test_wglink_mesh_settings import document, fixture_mesh
from test_wglink_source_identity import _app, _painted_document, stamped_face
from test_wglink_fem_send import _declare, _design, _fem, air_body


def _counting_walks(send_module, monkeypatch) -> list[object]:
    calls: list[object] = []
    real = send_module._scope_walk

    def counted(design, selection=None, *args, **kwargs):
        calls.append(selection)
        return real(design, selection, *args, **kwargs)

    monkeypatch.setattr(send_module, "_scope_walk", counted)
    return calls


def _send_and_fingerprint(send_module, monkeypatch, app, options, **kwargs):
    walks = _counting_walks(send_module, monkeypatch)
    report = send_module.send(app, options, **kwargs)
    surveys = len(walks)
    state = send_module.return_state(app, options)
    assert state["hash"], state.get("reason")
    assert report["manifest"]["assembly"]["signature_hash"] == state["hash"]
    return report, surveys


def test_a_plain_send_fingerprints_from_its_own_survey(send_module, tmp_path, monkeypatch):
    shell = body("Plain", faces=[face("HF"), face("LF")])
    design, app, _manager = _contract_design(component("Plain", [shell]))
    monkeypatch.setattr(send_module.wglink_core, "_design", lambda _app: design)

    _report, surveys = _send_and_fingerprint(
        send_module, monkeypatch, app,
        {"output_folder": str(tmp_path), "capture_document": False},
    )

    assert surveys == 1


def test_saved_mesh_settings_and_zone_paint_agree(send_module, tmp_path, monkeypatch):
    app, design, _exterior, _source, back = document(monkeypatch, send_module)
    settings = fixture_mesh()
    settings.update(wall_size_mm=30, source_size_mm={"source-hf": 8})
    back.appearance = types.SimpleNamespace(name="WGMESH_back", id="WGMESH_back")
    send_module.save_mesh_settings(design, settings)

    report, surveys = _send_and_fingerprint(
        send_module, monkeypatch, app, {"output_folder": str(tmp_path)},
    )

    assert report["manifest"]["mesh"]["surface_groups"]
    assert surveys == 1


def test_automatic_domain_cut_evidence_and_document_up_agree(
    send_module, tmp_path, monkeypatch
):
    shell = body("Automatic", faces=[face("HF")])
    design, app, _manager = _contract_design(component("Automatic", [shell]))
    monkeypatch.setattr(send_module.wglink_core, "_design", lambda _app: design)
    monkeypatch.setattr(
        send_module, "read_cut_provenance",
        lambda _design, pairs, frame, *_args: [{
            "body_object_id": str(pairs[0][0]["object_id"]),
            "feature": {"kind": "split-body", "name": "Split Body 3"},
            "tool": {"kind": "origin-plane", "origin_plane": "YZ"},
            "plane": "x0",
            "kept_side": "positive",
            "export_frame": frame,
        }],
    )
    monkeypatch.setattr(send_module, "fusion_document_up", lambda _app: "+z")

    report, surveys = _send_and_fingerprint(
        send_module, monkeypatch, app,
        {"output_folder": str(tmp_path), "capture_document": False,
         "automatic_domain": True, "document_up": True, "selection": "root"},
    )

    state = send_module.return_state(
        app, {"automatic_domain": True, "document_up": True, "selection": "root"})
    assert state["state"]["cut_provenance"] and state["state"]["document_up"] == "+z"
    assert report["manifest"]["assembly"]["signature_hash"] == state["hash"]
    assert surveys == 1


def test_a_linked_instance_with_a_declared_domain_agrees(send_module, tmp_path, monkeypatch):
    design, app = _linked_cut_design(
        send_module, retained_fraction=0.5, low=(-40.0, 0.0, 0.0), high=(40.0, 90.0, 120.0)
    )
    monkeypatch.setattr(send_module.wglink_core, "_design", lambda _app: design)

    report, surveys = _send_and_fingerprint(
        send_module, monkeypatch, app,
        {"output_folder": str(tmp_path), "capture_document": False, "domain": ["y0"]},
    )

    assert report["manifest"]["instances"][0]["instance_id"] == "wgi-cut"
    assert surveys == 1


def test_a_declared_fem_region_agrees(send_module, tmp_path, monkeypatch):
    air, cone, port = air_body()
    _declare(send_module, air, cone, port, _fem(send_module))
    root = component("Speaker", [body("cabinet", faces=[face("LF")]), air])
    _design_value, app = _design(send_module, monkeypatch, root)

    report, surveys = _send_and_fingerprint(
        send_module, monkeypatch, app,
        {"output_folder": str(tmp_path), "capture_document": False, "fem_regions": True},
    )

    assert report["manifest"]["scope"]["fem_regions"]
    assert surveys == 1


def test_an_adopting_send_fingerprints_the_adopted_document(send_module, tmp_path, monkeypatch):
    # Adoption writes stamps during the Send, so the fingerprint is taken again
    # of the document as it now is. On these fakes reusing the survey would give
    # the same hash; the second survey is a conservative choice, kept because
    # stamps written mid-survey are not proven inert in live Fusion.
    _painted_document(send_module, monkeypatch, [stamped_face("LF"), stamped_face("LF")])
    asked = []

    report, surveys = _send_and_fingerprint(
        send_module, monkeypatch, _app(),
        {"output_folder": str(tmp_path), "capture_document": False, "source_identity": True},
        confirm_adoption=lambda role, faces: asked.append((role, faces)) or True,
    )

    assert asked == [("LF", 2)]
    assert report["adopted_sources"] == ["LF"]
    assert surveys == 2


def test_a_stamped_second_send_reuses_its_survey(send_module, tmp_path, monkeypatch):
    # The common case once a document is stamped: source identities, no adoption.
    _painted_document(send_module, monkeypatch, [stamped_face("LF"), stamped_face("LF")])
    options = {"output_folder": str(tmp_path), "capture_document": False, "source_identity": True}
    send_module.send(_app(), {**options, "request_id": "adopt"},
                     confirm_adoption=lambda _role, _faces: True)

    report, surveys = _send_and_fingerprint(
        send_module, monkeypatch, _app(), {**options, "request_id": "second"},
        confirm_adoption=lambda _role, _faces: pytest.fail("already stamped"),
    )

    assert report["adopted_sources"] == []
    assert surveys == 1


def test_automatic_domain_with_a_declared_domain_keeps_return_states_refusal(
    send_module, tmp_path, monkeypatch
):
    # Send ignores the declared planes under an automatic domain; return_state
    # still derives the throat fraction from them. On a whole linked throat
    # that fraction resolves no throat face, so return_state refuses -- and
    # Send must keep refusing, not stamp the hash its own survey would give.
    design, app = _linked_cut_design(
        send_module, retained_fraction=1.0, low=(-40.0, -90.0, 0.0), high=(40.0, 90.0, 120.0)
    )
    monkeypatch.setattr(send_module.wglink_core, "_design", lambda _app: design)
    monkeypatch.setattr(send_module, "read_cut_provenance", lambda *_args: [])
    options = {"output_folder": str(tmp_path), "capture_document": False,
               "automatic_domain": True, "domain": ["y0"]}

    assert send_module.return_state(app, options)["hash"] is None
    # What reusing Send's own survey would have hashed (no declared planes).
    assert send_module.return_state(app, {**options, "domain": None})["hash"]
    with pytest.raises(send_module.wglink_core.WgLinkError, match="Could not fingerprint"):
        send_module.send(app, options)
