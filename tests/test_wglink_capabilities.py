"""One reader for WG's ``wg-capabilities.json`` and each caller's own rule.

Every add-in question about WG's advertisement goes through
``wglink_inbox._read_capabilities``; these tests pin what each caller answers
for the same files, so routing them through the one reader changes nothing.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
ADDIN = ROOT / "fusion-addins" / "WGLink"
sys.path.insert(0, str(ADDIN))
import wglink_inbox  # noqa: E402
import wglink_launcher  # noqa: E402
import wglink_protocol  # noqa: E402
import wglink_requests  # noqa: E402


FULL = {
    "schemaVersion": 1,
    "solveCommandDelivery": 4,
    "fusionRequestDelivery": 3,
    "solveAcknowledgement": 1,
    "requestStatus": 1,
    "sourceIdentity": 1,
    "documentUp": 2,
    "showRequest": 1,
    "solveSettings": 1,
    "meshLimits": {"solvedTriangles": 22000, "fullDomainWarning": 30000},
    "launcher": {"ensureBackend": True, "argv": None},
    "stoppedAt": "2026-11-23T10:00:00Z",
}


def _write(tmp_path: Path, payload) -> Path:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    (tmp_path / wglink_inbox.CAPABILITIES_FILENAME).write_text(text, encoding="utf-8")
    return tmp_path


def _answers(ipc: Path) -> dict:
    def require(fn):
        try:
            fn(ipc)
            return "ok"
        except wglink_inbox.WgNotCollectingError:
            return "not-collecting"
        except wglink_inbox.WgOutdatedError:
            return "outdated"

    return {
        "acknowledges": wglink_inbox.wg_acknowledges(ipc),
        "status": wglink_inbox.wg_reports_request_status(ipc),
        "stopped": wglink_inbox.wg_stopped(ipc),
        "delivery": wglink_inbox.wg_delivery_version(ipc, wglink_inbox.SOLVE_COMMAND_DELIVERY),
        "document_up": wglink_inbox.wg_delivery_version(ipc, wglink_inbox.DOCUMENT_UP),
        "source_identity": wglink_inbox.wg_source_identity(ipc),
        "feature": wglink_inbox.wg_manifest_feature(ipc, wglink_inbox.SOURCE_IDENTITY),
        "speaks": wglink_inbox.wg_speaks_delivery_version(ipc),
        "fusion": require(wglink_inbox.require_fusion_delivery),
        "wg": require(wglink_inbox.require_wg_delivery),
        "limits": wglink_inbox.wg_mesh_limits(ipc),
        "show": wglink_requests.can_show(ipc),
        "settings": wglink_requests.can_change_settings(ipc),
        "launcher": wglink_launcher.launcher_argv(ipc),
    }


NONE = {
    "acknowledges": False, "status": False, "delivery": 1, "document_up": 1,
    "source_identity": False, "feature": False, "speaks": False,
    "limits": {}, "show": False, "settings": False, "launcher": None,
}


def test_a_full_advertisement_answers_yes_everywhere(tmp_path: Path) -> None:
    assert _answers(_write(tmp_path, FULL)) == {
        "acknowledges": True, "status": True, "stopped": True, "delivery": 4,
        "document_up": 2, "source_identity": True, "feature": True, "speaks": True,
        "fusion": "ok", "wg": "ok",
        "limits": {"solvedTriangles": 22000, "fullDomainWarning": 30000},
        "show": True, "settings": True, "launcher": None,
    }


def test_a_missing_or_unreadable_file_answers_no(tmp_path: Path) -> None:
    assert _answers(tmp_path) == {**NONE, "stopped": False,
                                  "fusion": "not-collecting", "wg": "not-collecting"}
    assert _answers(_write(tmp_path, "{not json")) == {**NONE, "stopped": False,
                                                       "fusion": "not-collecting",
                                                       "wg": "not-collecting"}


@pytest.mark.parametrize("schema", [2, True, "1", 1.0, None])
def test_an_unknown_schema_answers_no_but_still_reports_a_stop(tmp_path: Path, schema) -> None:
    # stoppedAt is read whatever the schema; everything else needs schema 1 as an integer.
    payload = {**FULL, "schemaVersion": schema}
    assert _answers(_write(tmp_path, payload)) == {**NONE, "stopped": True,
                                                   "fusion": "outdated", "wg": "outdated"}


def test_a_non_object_file_is_outdated_not_missing(tmp_path: Path) -> None:
    assert _answers(_write(tmp_path, [1, 2])) == {**NONE, "stopped": False,
                                                  "fusion": "outdated", "wg": "outdated"}


def test_each_caller_keeps_its_own_value_rule(tmp_path: Path) -> None:
    payload = {**FULL, "solveCommandDelivery": True, "documentUp": 1,
               "showRequest": 2, "solveSettings": True, "sourceIdentity": 0}
    answers = _answers(_write(tmp_path, payload))
    # A boolean is not a version; a delivery version under 2 reads as 1.
    assert answers["delivery"] == 1 and answers["document_up"] == 1
    # showRequest and solveSettings must match exactly, not "at least".
    assert answers["show"] is False and answers["settings"] is False
    assert answers["source_identity"] is False and answers["feature"] is False
    # Acknowledgement needs only the key solveCommandDelivery present.
    assert answers["acknowledges"] is True
    assert answers["wg"] == "outdated"
    assert answers["fusion"] == "ok"


def test_require_wg_delivery_without_the_inbox_key_is_not_collecting(tmp_path: Path) -> None:
    payload = {key: value for key, value in FULL.items() if key != "solveCommandDelivery"}
    assert _answers(_write(tmp_path, payload))["wg"] == "not-collecting"


def test_only_one_function_names_the_capability_file() -> None:
    readers = []
    for path in sorted(ADDIN.glob("*.py")):
        if path.name in {"wglink_protocol.py", "wglink_dev_tests.py"}:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for inner in ast.walk(node):
                    if isinstance(inner, (ast.Name, ast.Attribute)) and (
                            getattr(inner, "id", None) == "CAPABILITIES_FILENAME"
                            or getattr(inner, "attr", None) == "CAPABILITIES_FILENAME"):
                        readers.append(f"{path.name}:{node.name}")
                        break
    # WGLink._admit_backend only asks whether the file exists before calling
    # require_wg_delivery, which reads it through the one reader.
    assert sorted(set(readers)) == ["WGLink.py:_admit_backend",
                                    "wglink_inbox.py:_read_capabilities"]
