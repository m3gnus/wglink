# Validating a Waveguide Generator change without a release

Waveguide Generator reaches Fusion as a copy that Waveguide Generator installs from a pinned
commit. That is right for users and wrong for development: proving a one-line
change means push the add-in, bump WG's pin, build the package, install it and
restart Fusion — minutes of round trip for an edit that took a second, and
nothing on the way back states which build Fusion actually loaded.

The short way round replaces the *contents* of the add-in Fusion already has
registered.

```
python scripts/dev_sync_wglink.py     # copy this checkout over the install
```

Then restart the add-in in Fusion — **Utilities → Add-Ins → WGLink → Stop, then
Run**. A full Fusion restart is not needed.

```
python scripts/dev_sync_wglink.py --status
```

`--status` compares the installed file hash with this checkout and prints the
commit reported by the running add-in, when Fusion has published status. Check
that the installed hash matches and that the running commit is the new commit
after restarting Waveguide Generator. Status is published at startup and after
commands; there is no periodic tick. `--watch` re-syncs
on every save.

For a WG development data folder, install from that WG once with
`WG2_DATA_DIR` set to its data folder before syncing. The installer persists
the route in `wglink_runtime.json`, which a sync preserves. After upgrading an
older install, do this once to add its `dataDir` field. Fusion can then start
before the development launcher after a reboot and still publish into the
correct IPC folder; it no longer depends on the launcher's `launchctl` state.

## Do not register the repository as a second add-in

Fusion's registry, not `WGLink.manifest`, decides what loads. Adding the
checkout under **Scripts and Add-Ins** leaves two registrations of one add-in,
which are two Python modules with separate globals: the second deletes the
first's panel and command definitions, and the symptoms (an empty panel, or
buttons that vanish on stop) look nothing like the cause. Syncing in place keeps
exactly one registration at exactly one path.

## File delivery layout

`WGLink.py` owns the UI and main-thread request service. `wglink_inbox.py`
handles WG capabilities, Send/Solve request writes and acknowledgement reads;
`wglink_handoff.py` handles explicit Insert/Update handoffs;
`wglink_status.py` writes `.fusion-status.json`. The old `wglink_watch.py`
and export watcher are removed. Exports are no longer watched: the user presses
Send, and new WG exports require an explicit Insert/Update command or handoff.
Explicit WG handoffs use the follow-up event; WG-initiated return requests are
retired. Press **Send to WG** in Fusion to bring its model back to WG.

Insert, Update and WG handoffs require advertised
`fusionRequestDelivery >= 3` under capability schema 1. Send and Solve also
require `solveCommandDelivery >= 4`. Test both the older-version refusal and
Fusion-bound delivery with WG's request consumer off; product version strings are ignored.
The Waveguide Generator add-in is version 0.3.4; WG's package pin must use the same `addinVersion`.
The add-in files and symbols WG's tests load, and the
re-pinning steps, are in the implementation guide's packaged-pair section.

## Reading file status

Waveguide Generator exchanges requests and acknowledgements through files; there is no HTTP
session to restart or inspect.

Start-up and explicit commands publish `.fusion-status.json` in WG's IPC
folder; there is no watch tick (the retired `automatic_coordination` setting is
ignored). A two-second file-only poll picks up explicit WG **Send to CAD**
requests, and their completion publishes status. Empty inbox polls make no
Fusion calls and publish nothing. Under `diagnostics` each publication reports
the cost of the snapshot it published:

```json
"diagnostics": {
  "lastTickMs": {
    "resolve_links_ms": 12.4,
    "geometry_state_ms": 0.3,
    "geometry_state": "cached",
    "geometry_state_age_s": 37.2,
    "per_link_ms": 3.1,
    "snapshot_ms": 16.4
  },
  "source": {"sourceCommit": "abc1234+dirty", "syncedAt": "..."}
}
```

`geometry_state_ms` is the export-scope walk and body fingerprint — the work
Send does short of writing STEP, and the only part of a snapshot that evaluates
geometry rather than reading a property. `geometry_state` says which of four
things the snapshot did:

| | |
|---|---|
| `measured` | the document moved, so it was measured; this is the real cost |
| `cached` | nothing moved — the tick was free |
| `deferred` | it moved, but the last measurement was expensive enough that another one is not due yet |
| `unavailable` | a measurement is not due yet *and* the cached one does not describe this document, or is older than the sixty-second ceiling — so the tick publishes no signature and no fingerprints rather than another document's, or a stale one |
| `not-linked` | the active document contains no Waveguide Generator records, so the tick deliberately does no export-scope walk or geometry measurement |

A healthy idle document reads `cached` with `geometry_state_ms` near zero. A
run of `measured` ticks at hundreds of milliseconds on a document nobody is
editing is the bug this instrumentation exists to catch. `source` appears only
after a dev sync; a managed install stays silent.

Everything under `geometry_state` is **advisory**, whichever verdict it
carries. WG displays it; nothing authorizes a geometry-changing operation from
it. An explicit update or return WG asks for measures the live document once,
at the moment it runs, and refuses if that measurement disagrees with the token
WG is holding or cannot be taken at all — a cached token cannot agree with
itself into a rebuild of the user's sketches and parameters.

## Running scripted checks inside Fusion

A dev-synced add-in (the `wglink_dev.json` marker is present) also runs a small
test runner. A worker thread watches `<ipc>/.dev-tests/requests/` and does
nothing except fire a custom event. Every scenario step runs in that event's
handler, on Fusion's main thread. Results are written to
`<ipc>/.dev-tests/results/<id>.json`, and viewport screenshots go in
`results/<id>/`:

    python scripts/fusion_dev_test.py --ipc <ipc> --scenario noop
    python scripts/fusion_dev_test.py --ipc <ipc> --scenario sources-mesh-baseline --wait 120
    python scripts/fusion_dev_test.py --ipc <ipc> --scenario reload --modules wglink_mesh

`<ipc>` is the add-in's IPC folder, which is WG's data folder plus `ipc/wglink`.
The script exits with 0 if the scenario passed, 1 if it failed or hit an
error, and 2 if no result arrived in time.

- `sources-mesh-baseline` creates an unsaved scratch design containing a box.
  It drives Sources & Mesh… through its own handlers: fixed driver rows, live
  preview colours, Save/reopen, size zones, face moves, row selection, and clearing
  a driver. Repeated previews must have the same colours, and Cancel must restore
  appearances, attributes and authoring counters. Only the 3D viewport is captured.
  It closes the scratch design without saving and confirms the user's own
  document is unchanged.
- `wg-send-handoff` takes `--bundle <completed.wglink>` and uses an isolated test
  IPC folder. It proves empty polls advance while WG event fires, status writes,
  timeline changes and `isModified` changes stay zero, then publishes a real
  new-document handoff and waits for the normal registered timer/event path to
  insert it and report its exact outcome. It closes the scratch document without
  saving and checks the original document again. Run it as:

      python scripts/fusion_dev_test.py --ipc <ipc> --scenario wg-send-handoff --bundle <completed.wglink>

- `reload` reloads the runner, plus any helper modules you name, inside
  Fusion. That saves a restart after a dev sync. `WGLink.py` itself still
  needs Stop and Run.

## Going back to the managed install

Reinstall from Waveguide Generator (Help → Install Fusion add-in), or run WG's
`scripts/install_wglink.py`. Either restores the pinned copy and removes the dev
marker's claim by overwriting it.
