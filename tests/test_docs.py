from __future__ import annotations

from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]


def test_readme_local_links_exist():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    for target in re.findall(r"\]\(([^)]+)\)", text):
        if "://" not in target:
            assert (ROOT / target.split("#")[0]).exists(), target


def test_command_followup_source_spacing_and_docstring_width():
    text = (ROOT / "fusion-addins/WGLink/WGLink.py").read_text(encoding="utf-8")
    before = text.split("def _after_command()", 1)[0]
    assert before.endswith("\n\n\n")
    docstring = before.split("def _command_finished()", 1)[1].split('"""')[1]
    assert all(len(line) <= 88 for line in docstring.splitlines())


def test_wglink_install_docs_name_one_install_path():
    # WG's installer is the one install; development syncs over it in place.
    # A second registration (a symlinked or copied install beside WG's) makes
    # two add-in modules that delete each other's panel.
    for rel_path in ("README.md", "docs/WGLINK-GUIDE.md", "fusion-addins/WGLink/README.md"):
        text = (ROOT / rel_path).read_text(encoding="utf-8")
        assert "scripts/dev_sync_wglink.py" in text
        assert "--symlink" not in text
        assert "scripts/install_fusion_wg_metal_addin.py" not in text


def test_pipeline_guides_do_not_offer_removed_commands():
    for rel_path in ("docs/HEADLESS.md",):
        text = (ROOT / rel_path).read_text(encoding="utf-8")
        assert "python scripts/" not in text
        assert "Waveguide Generator" in text


def test_docs_cite_wgs_current_protocol_path():
    for rel_path in ("docs/MESH-SIZING-V1.md", "docs/REQUEST-STATUS.md",
                     "fusion-addins/WGLink/README.md"):
        text = (ROOT / rel_path).read_text(encoding="utf-8")
        assert "server/cadlink/wglink_protocol" not in text
    for rel_path in ("README.md", "docs/WGLINK-DEV-LOOP.md", "docs/WGLINK-GUIDE.md"):
        assert "R-2" not in (ROOT / rel_path).read_text(encoding="utf-8")
        assert "wglink_watch.py`" not in text or rel_path != "fusion-addins/WGLink/README.md"


def test_wglink_repin_docs_name_wgs_packaged_pair_provenance_and_both_pins():
    text = (ROOT / "fusion-addins/WGLink/README.md").read_text(encoding="utf-8")
    repin = text.split("When re-pinning,", 1)[1].split("##", 1)[0]
    assert "server/tests/fixtures/cadlink-endpoint-oracle/PROVENANCE.json" in repin
    assert "server/tests/fixtures/wgreturn-endpoint-oracle/PROVENANCE.json" not in repin
    assert "`addin_commit`" in repin and "`wg_commit`" in repin


def test_wglink_compatibility_docs_disclose_schema_3_and_queue_behavior_changes():
    text = (ROOT / "docs/WGLINK-GUIDE.md").read_text(encoding="utf-8")
    compatibility = text.split("### Compatibility", 1)[1].split("##", 1)[0]
    assert "Solve no longer falls back to schema 3" in compatibility
    assert "solveCommandDelivery >= 4" in compatibility
    assert "`.wglink-outbox`" in compatibility
    assert "stay queued" in compatibility and "removed" in compatibility
    assert "release notes" in compatibility
    assert "R-2" not in compatibility


def test_every_command_icon_folder_is_drawn_or_named_as_kept_art():
    import ast

    script = (ROOT / "scripts/make_wglink_icons.py").read_text(encoding="utf-8")
    tree = ast.parse(script)
    names: dict[str, object] = {}
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            if isinstance(target, ast.Name):
                names[target.id] = node.value
    drawn = {key.value for key in names["GLYPHS"].keys}
    kept = set(ast.literal_eval(names["KEPT_ART"]))
    folders = {path.name for path in (ROOT / "fusion-addins/WGLink/resources").iterdir()
               if path.is_dir()}
    assert not drawn & kept
    assert folders == drawn | kept
