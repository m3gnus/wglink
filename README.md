# Waveguide Generator for Fusion

The Waveguide Generator Fusion add-in (0.3.4) is maintained for sending Fusion geometry to Waveguide Generator (WG), solving it there, and inserting or updating native WG geometry in Fusion. The add-in lives in `fusion-addins/WGLink/`. WG's platform installers package the Fusion add-in for macOS and Windows.

Send, Solve, Insert/Update handoffs, acknowledgements and status exchange use files in WG's IPC folder. Send imports a snapshot; Solve also requests a solve. Each explicit command has its own request id. Exports are no longer watched: the user presses Send, or explicitly requests Insert/Update. A new export alone never prompts Fusion.

WG exports immutable `<export-id>.wglink/` bundles and a `<design-id>.latest.json` locator in its existing exchange folder. Manual **Update** follows the locator even when the previously applied bundle still exists; invalid locators refuse without changing the document. Explicit handoffs apply only their named export and verify both bundle and export IDs. Without a locator, older WG layouts keep their existing behavior. The heartbeat advertises `immutableBundles: 1`; older add-ins can still receive automatic Sends but need the add-in update offered by WG for manual Update to follow newer exports.

File delivery is split into `wglink_inbox.py` (capabilities, requests and acknowledgements), `wglink_handoff.py` (Insert/Update handoffs) and `wglink_status.py` (Fusion status). Insert, Update and WG handoffs require capability schema 1 and Fusion delivery 3. The add-in acts only when a command runs (its own, or WG's Send to CAD); the former automatic coordination and WG-initiated return requests are retired. Send and Solve additionally require WG request inbox 4. Unsupported schemas or delivery versions ask for "Update Waveguide Generator"; an unavailable inbox asks you to start WG and check its WGLink folder. See the implementation guide for the WG packaged-pair references and re-pinning.

The former WG Metal pipeline is maintained separately as a frozen fallback. It is not part of this repository or the Waveguide Generator add-in's updater.

Send and Solve can start an installed WG backend through its advertised launcher when needed, falling back to the WG that installed this add-in (`wglink_install.json`) when no valid launcher advertisement is available, including before WG's first start. Concurrent commands share startup; export and submission resume through Fusion's main-thread custom event after fresh capability and version checks. Startup errors show WG's reason before any export or request is written. With `WG2_DATA_DIR`, Fusion must inherit the same override, and a fresh installation still needs a root chosen in WG before Send can export. See the implementation guide's packaged-pair references for the launcher and backend-owner contracts.

Fusion's Scripts and Add-Ins list keeps the registration name `WGLink`. The folder, manifest, stored attributes and protocol identifiers keep their names so updates and existing documents continue to work.

## Docs

For users:

- [User guide](docs/WGLINK-GUIDE.md)
- [Release notes](CHANGES.md)
- [Headless workflow status](docs/HEADLESS.md)

For developers:

- [Implementation and development guide](fusion-addins/WGLink/README.md)
- [Validating a change without a release](docs/WGLINK-DEV-LOOP.md)
- [Fusion wording rules](docs/WORDING.md)

Contracts shared with Waveguide Generator:

- [Request status](docs/REQUEST-STATUS.md)
- [Mesh snapshot protocol](docs/MESH-SIZING-V1.md)

History:

- [Repository history and commit map](docs/HISTORY.md) (extraction from `hornlab-fusion-addin`)
- [Archive](docs/archive/): superseded design records, such as
  [naming a link](docs/archive/WGLINK-LINK-NAMING.md)

The Waveguide Generator add-in's Send and Solve dialogs use an automatic model domain; there is no manual Model dropdown. With a current WG, explicit exports also record surviving Fusion origin-plane cut history and the Y-up/Z-up modelling orientation. Send/Solve also require WG to advertise those manifest capabilities before a return is exported.

## FEM regions

With WG's `femRegions >= 1` capability, **Declare FEM Region…** marks bounded
air bodies and their surface groups. Rigid groups can carry Miki absorbing
lining (default thickness 30 mm, flow resistivity 5000 Pa·s/m²); moving groups
can set a relative level from −120 to 0 dB inclusive (default 0). WG converts
it to the motion weight `10 ** (relative_level_db / 20)` and rejects a converted
weight that is zero or nonfinite. WG maps `lining` to BEAT
`wall_impedance {model: "miki", thickness_m: thickness_mm/1000, flow_resistivity_pa_s_per_m2: unchanged}`.
Several moving groups sharing one drive role mean **one physical driver**:
its shared diaphragm's front/rear surfaces or dome/surround. WG refuses
ideal-source channels with FEM diaphragms in more than one region. An
electrodynamic channel alone does not prove a shared diaphragm. Two separate
physical drivers must use separate drive channels (roles), then WG's **Combine**. See the
[protocol rules](fusion-addins/WGLink/README.md#fem-regions-fem-regions-v1).

## Install

There is one install path: the WG platform installer installs the packaged add-in and connects it to WG's runtime. To try changes from this checkout, copy them over that install in place ([dev loop](docs/WGLINK-DEV-LOOP.md)):

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/dev_sync_wglink.py
```

Then restart the add-in (Utilities > Add-Ins > WGLink > Stop, then Run). Never also register this checkout in Fusion, or run `scripts/install_wglink_addin.py`, on a machine where WG installed the add-in: two registrations of one add-in remove each other's panel. That script is only for a Mac without WG's installer.

## Dependencies

`requirements.txt` installs the Waveguide Generator add-in's development and test dependencies into the active environment. The packaged add-in uses WG's pinned runtime.

## Tests

```bash
.venv/bin/python -m pytest tests -v
```

## License

AGPL-3.0-or-later
