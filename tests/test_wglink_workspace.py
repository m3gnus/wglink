"""WGLink reads WG's workspace rather than asking for it a second time."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "fusion-addins" / "WGLink"))
import wglink_workspace as ws  # noqa: E402


def _wg_data_dir(tmp_path: Path, workspace: Path | None) -> Path:
    data = tmp_path / "WaveguideGenerator"
    data.mkdir(parents=True, exist_ok=True)
    if workspace is not None:
        (data / ws.SETTINGS_NAME).write_text(
            json.dumps({"schemaVersion": 1, ws.SETTINGS_KEY: str(workspace)}),
            encoding="utf-8",
        )
    return data


def _bundle(folder: Path, name: str, sequence: int, design: str | None = None) -> Path:
    bundle = folder / f"{name}.wglink"
    bundle.mkdir(parents=True, exist_ok=True)
    (bundle / "wglink.json").write_text(
        json.dumps({
            "design": {"name": design if design is not None else name},
            "export": {"id": f"wge_{sequence}", "sequence": sequence},
        }),
        encoding="utf-8",
    )
    return bundle


def test_the_data_dir_follows_the_platform(tmp_path: Path) -> None:
    home = tmp_path / "home"
    mac = ws.data_dir(system="Darwin", environ={}, home=home)
    assert mac == home / "Library" / "Application Support" / "WaveguideGenerator"

    windows = ws.data_dir(system="Windows", environ={"APPDATA": str(tmp_path / "roam")}, home=home)
    assert windows == tmp_path / "roam" / "WaveguideGenerator"

    linux = ws.data_dir(system="Linux", environ={}, home=home)
    assert linux == home / ".local" / "share" / "WaveguideGenerator"

    xdg = ws.data_dir(system="Linux", environ={"XDG_DATA_HOME": str(tmp_path / "xdg")}, home=home)
    assert xdg == tmp_path / "xdg" / "WaveguideGenerator"


def test_the_data_dir_override_wins(tmp_path: Path) -> None:
    """WG honours WG2_DATA_DIR, so a machine using it must not be split in two."""

    override = tmp_path / "elsewhere"
    assert ws.data_dir(
        system="Darwin", environ={ws.DATA_DIR_ENV: str(override)}, home=tmp_path
    ) == override


def test_installed_routing_survives_a_reboot_before_wg_starts(monkeypatch, tmp_path):
    addin = tmp_path / 'AddIns' / 'WGLink'
    addin.mkdir(parents=True)
    data = tmp_path / 'development-data'
    workspace = tmp_path / 'exchange'
    workspace.mkdir()
    _wg_data_dir(tmp_path, None)  # An installed app's unrelated data folder.
    data.mkdir()
    (data / ws.SETTINGS_NAME).write_text(json.dumps({ws.SETTINGS_KEY: str(workspace)}))
    (addin / 'wglink_runtime.json').write_text(json.dumps({
        'schema': 1, 'root': str(tmp_path / 'runtime'), 'python': '/unused/python',
        'dataDir': str(data),
    }))
    monkeypatch.setattr(ws, '__file__', str(addin / 'wglink_workspace.py'))
    monkeypatch.delenv(ws.DATA_DIR_ENV, raising=False)
    # No backend or launchctl environment exists yet. Fusion must still use
    # the folder recorded by the installer for workspace, IPC and admission.
    assert ws.data_dir() == data
    assert ws.workspace_root() == workspace
    assert ws.ipc_folder(create=True) == data / ws.IPC_SUBDIRECTORY
    assert ws.launcher_data_dir() == data
    monkeypatch.setenv(ws.DATA_DIR_ENV, str(tmp_path / 'explicit'))
    assert ws.data_dir() == tmp_path / 'explicit'


@pytest.mark.parametrize('payload', [{}, {'schema': 2, 'dataDir': '/bad'},
                                     {'schema': 1, 'dataDir': 'relative'},
                                     {'schema': 1, 'dataDir': 7}])
def test_invalid_installed_routing_keeps_the_platform_default(monkeypatch, tmp_path, payload):
    addin = tmp_path / 'WGLink'
    addin.mkdir()
    (addin / 'wglink_runtime.json').write_text(json.dumps(payload))
    monkeypatch.setattr(ws, '__file__', str(addin / 'wglink_workspace.py'))
    assert ws.data_dir(system='Darwin', environ={}, home=tmp_path) == (
        tmp_path / 'Library' / 'Application Support' / ws.APP_DIRECTORY)


def test_windows_without_appdata_is_unknown_not_a_crash(tmp_path: Path) -> None:
    assert ws.data_dir(system="Windows", environ={}, home=tmp_path) is None


def test_the_selected_workspace_is_read_from_wg(tmp_path: Path) -> None:
    workspace = tmp_path / "Synergy Horns" / "fusion project"
    workspace.mkdir(parents=True)
    data = _wg_data_dir(tmp_path, workspace)
    assert ws.workspace_root(environ={ws.DATA_DIR_ENV: str(data)}) == workspace.resolve()
    assert ws.return_folder(environ={ws.DATA_DIR_ENV: str(data)}) == workspace.resolve() / "wgreturn"
    assert ws.ipc_folder(create=True, environ={ws.DATA_DIR_ENV: str(data)}) == data / "ipc" / "wglink"


def test_no_selected_wglink_folder_has_no_implicit_default(tmp_path: Path) -> None:
    data = _wg_data_dir(tmp_path, None)
    (data / "workspace").mkdir()
    assert ws.workspace_root(environ={ws.DATA_DIR_ENV: str(data)}) is None


def test_the_legacy_output_workspace_is_an_upgrade_fallback(tmp_path: Path) -> None:
    workspace = tmp_path / "old shared folder"
    workspace.mkdir()
    (workspace / ws.BUNDLE_SUBDIRECTORY).mkdir()
    data = _wg_data_dir(tmp_path, None)
    (data / ws.LEGACY_SETTINGS_NAME).write_text(
        json.dumps({"schemaVersion": 1, ws.LEGACY_SETTINGS_KEY: str(workspace)}),
        encoding="utf-8",
    )
    assert ws.workspace_root(environ={ws.DATA_DIR_ENV: str(data)}) == workspace.resolve()


def test_an_output_only_legacy_workspace_is_not_treated_as_wglink(tmp_path: Path) -> None:
    workspace = tmp_path / "output only"
    workspace.mkdir()
    data = _wg_data_dir(tmp_path, None)
    (data / ws.LEGACY_SETTINGS_NAME).write_text(
        json.dumps({ws.LEGACY_SETTINGS_KEY: str(workspace)}), encoding="utf-8"
    )
    assert ws.workspace_root(environ={ws.DATA_DIR_ENV: str(data)}) is None


def test_the_dedicated_setting_wins_when_both_files_exist(tmp_path: Path) -> None:
    cad = tmp_path / "cad"
    output = tmp_path / "output"
    cad.mkdir(); output.mkdir()
    data = _wg_data_dir(tmp_path, cad)
    (data / ws.LEGACY_SETTINGS_NAME).write_text(
        json.dumps({ws.LEGACY_SETTINGS_KEY: str(output)}), encoding="utf-8"
    )
    assert ws.workspace_root(environ={ws.DATA_DIR_ENV: str(data)}) == cad.resolve()


def test_a_corrupt_dedicated_setting_never_falls_back_to_output(tmp_path: Path) -> None:
    output = tmp_path / "output"
    output.mkdir()
    data = _wg_data_dir(tmp_path, None)
    (data / ws.SETTINGS_NAME).write_text("not json", encoding="utf-8")
    (data / ws.LEGACY_SETTINGS_NAME).write_text(
        json.dumps({ws.LEGACY_SETTINGS_KEY: str(output)}), encoding="utf-8"
    )
    assert ws.workspace_root(environ={ws.DATA_DIR_ENV: str(data)}) is None


def test_a_workspace_that_has_gone_away_reads_as_unknown(tmp_path: Path) -> None:
    data = _wg_data_dir(tmp_path, tmp_path / "on-a-disconnected-drive")
    assert ws.workspace_root(environ={ws.DATA_DIR_ENV: str(data)}) is None


@pytest.mark.parametrize("payload", ["not json", "[]", '{"cadLinkPath": ""}', '{}'])
def test_an_unusable_settings_file_reads_as_unknown(tmp_path: Path, payload: str) -> None:
    data = tmp_path / "WaveguideGenerator"
    data.mkdir()
    (data / ws.SETTINGS_NAME).write_text(payload, encoding="utf-8")
    assert ws.workspace_root(environ={ws.DATA_DIR_ENV: str(data)}) is None


def test_bundles_are_discovered_newest_first(tmp_path: Path) -> None:
    workspace = tmp_path / "project"
    folder = workspace / ws.BUNDLE_SUBDIRECTORY
    folder.mkdir(parents=True)
    older = _bundle(folder, "old-horn", 2)
    newer = _bundle(folder, "new-horn", 7, design="hans-rosse")
    os.utime(older / "wglink.json", (1_000, 1_000))
    os.utime(newer / "wglink.json", (9_000, 9_000))
    data = _wg_data_dir(tmp_path, workspace)

    found = ws.discover_bundles(environ={ws.DATA_DIR_ENV: str(data)})
    assert [item.path for item in found] == [newer, older]
    assert found[0].label() == "hans-rosse · sequence 7"


def test_discovery_skips_what_is_not_a_readable_bundle(tmp_path: Path) -> None:
    workspace = tmp_path / "project"
    folder = workspace / ws.BUNDLE_SUBDIRECTORY
    folder.mkdir(parents=True)
    _bundle(folder, "good", 1)
    (folder / "notes.txt").write_text("ignore me", encoding="utf-8")
    (folder / "empty.wglink").mkdir()
    broken = folder / "broken.wglink"
    broken.mkdir()
    (broken / "wglink.json").write_text("{{{", encoding="utf-8")
    (folder / "link.wglink").symlink_to(folder / "good.wglink")
    data = _wg_data_dir(tmp_path, workspace)

    found = ws.discover_bundles(environ={ws.DATA_DIR_ENV: str(data)})
    assert [item.path.name for item in found] == ["good.wglink"]


def test_no_workspace_means_no_bundles_not_an_error(tmp_path: Path) -> None:
    data = tmp_path / "WaveguideGenerator"
    data.mkdir()
    assert ws.discover_bundles(environ={ws.DATA_DIR_ENV: str(data)}) == []
    assert ws.bundle_folder(environ={ws.DATA_DIR_ENV: str(data)}) is None


def test_a_bundle_without_a_design_name_still_offers_a_label(tmp_path: Path) -> None:
    workspace = tmp_path / "project"
    folder = workspace / ws.BUNDLE_SUBDIRECTORY
    folder.mkdir(parents=True)
    bundle = folder / "unnamed.wglink"
    bundle.mkdir()
    (bundle / "wglink.json").write_text(json.dumps({"export": {"id": "wge_1"}}), encoding="utf-8")
    data = _wg_data_dir(tmp_path, workspace)

    found = ws.discover_bundles(environ={ws.DATA_DIR_ENV: str(data)})
    assert found[0].label() == "unnamed"


def test_discovery_offers_latest_per_design_and_legacy_bundles(tmp_path):
    from test_wglink_core import _latest_exports

    a, b, locator, _payload = _latest_exports(tmp_path / "project" / "wglink")
    legacy = _bundle(a.parent, "legacy-stable", 3)
    data = _wg_data_dir(tmp_path, a.parent.parent)
    found = ws.discover_bundles(environ={ws.DATA_DIR_ENV: str(data)})
    assert {item.path for item in found} == {b, legacy}
    locator.write_text("invalid json")
    assert [item.path for item in ws.discover_bundles(environ={ws.DATA_DIR_ENV: str(data)})] == [legacy]


def test_listing_latest_exports_reads_manifests_and_hashes_nothing(tmp_path, monkeypatch):
    """B5a: the Insert list checks each locator against its manifest; the insert verifies."""

    import wglink_bundle
    import wglink_locator
    from test_wglink_core import _latest_exports

    a, b, locator, payload = _latest_exports(tmp_path / "project" / "wglink")
    data = _wg_data_dir(tmp_path, a.parent.parent)
    real_sha = wglink_bundle._sha256
    monkeypatch.setattr(wglink_bundle, "_sha256", lambda *_a: pytest.fail("listing hashed a bundle"))
    assert [item.path for item in ws.discover_bundles(environ={ws.DATA_DIR_ENV: str(data)})] == [b]

    payload["sequence"] = 9  # a locator that does not match its bundle's manifest is still left out
    locator.write_text(json.dumps(payload))
    assert ws.discover_bundles(environ={ws.DATA_DIR_ENV: str(data)}) == []

    payload["sequence"] = 5
    locator.write_text(json.dumps(payload))
    (b / "waveguide.step").write_text("corrupt")  # listed; reading it to insert refuses
    monkeypatch.setattr(wglink_bundle, "_sha256", real_sha)
    assert [item.path for item in ws.discover_bundles(environ={ws.DATA_DIR_ENV: str(data)})] == [b]
    with pytest.raises(wglink_bundle.WgLinkError):
        wglink_locator.latest_bundle(b.parent, "wgd_swap")
