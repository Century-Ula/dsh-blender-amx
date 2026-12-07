# dsh-Blender-Amx

Drive Blender from DeepSeek Harness: the model calls `blender_*` tools to model, shade, render and export in a live session, while you watch the same session in the sidebar panel or the standalone console.

## What it is for

Without this, "have the AI make something in Blender" tends to become a one-shot script: you only find out whether it worked after it finishes, and a wrong result means running the whole thing again. dsh-Blender-Amx splits that into three parts:

- **Channel** — 15 `blender_*` tools covering the loop *inspect → change one thing → look at a frame → deliver*.
- **Skill** — `amx-modeling` ships in the package and teaches the model the order and the traps (leases, headless statelessness, the cost of a capture).
- **Panel** — the sidebar and the standalone console share one HTTP API, so you and the model are driving the same session.

## Tools you will actually use

| Tool | Purpose |
| --- | --- |
| `blender_viewport` | `op="status"` — is a session up, what scene, what is selected |
| `blender_rt_do` | run bpy in the persistent kernel; variables survive between calls |
| `blender_rt_see` | capture the viewport or a render and return it as an image the model can see |
| `blender_rt_plan` | execute one contract op (`blender_rt_cmd` lists the catalog and help) |
| `blender_rt_headless` / `blender_rt_job` | fresh headless Blender for exports, batches and long work |

Also available: `blender_rt_worker` (durable headless kernel), `blender_rt_txn` (checkpoint/rollback), `blender_rt_loop` (a short sequence with a capture per step), `blender_rt_opt` (scene suggestions), `blender_rt_perf` (latency sanity check), `blender_rt_preset` (named snippets), `blender_rt_watch` (frame series), `blender_rt_cmd` (catalog/help), `blender_rt_commands` (capability list).

## Panel and console

- Sidebar panel: three status lights (engine, licence, skill), a filterable contract-op list, a bpy runner, a capture button, a log tail.
- Standalone console: `/dsh-blender-amx` — same features, bookmarkable, happy on a second monitor.
- Both talk to `/dsh-blender-amx/api/*`, so there is no case where the panel shows something different from what the model sees.

## Settings

Every setting is optional; leaving it blank uses the default:

- `namespace` — tool-name prefix. Default `blender_`; this profile uses `blender_`, hence `blender_rt_do`.
- `host` / `port` / `token` — must match the add-on running inside Blender.
- `blenderExe` — blank means auto-detect; `autoLaunch` decides whether to start Blender when no session exists.
- `logDir` — defaults to `logs/` inside the package.
- `licenseKey` / `licenseStrict` — licence key; `licenseStrict: false` is for development.

The settings form is generated from the host's `schemastery`. It is not a hard dependency: when the host does not provide it the plugin still loads, it simply has no settings form (rather than disappearing entirely).

## Contract coverage

The contract declares the full 33-family / 217-op catalog, but **implementation is incremental**. `blender_rt_cmd op="catalog"` reports how many ops each family currently implements, and calling an op that is not implemented returns `NOT_IMPLEMENTED` rather than pretending to succeed.

In practice: 30 of the 33 families are fully covered (196/217 ops) — modelling, material, shape, sculpt, UV, fix, QC and visual acceptance (`qc_*`, `visualreport_*`, `face_*`, `montage_*`, `qc_render_*`), assembly (`contract_*`, `assembly_*`, `clearance_*`), parametric surfaces and vehicles (`sweep_*`, `shapesolve_*`, `vehicle_*`), blockout, print, calibration and regression (`calib_*`, `eval_*`), humanoids, and the delivery gates (`gate_*`, `deliver_*`). Only `motion_*` (10), `pipe_*` (7) and `gui_*` (4) are deliberate non-goals, each with its reason in `help` (needs a real armature / already covered by leased `rt_cmd` / we do not drive an interactive viewport). Any unimplemented op returns `NOT_IMPLEMENTED` with that reason rather than pretending to succeed.

## Relation to upstream `dsh-blender-plugin`

The tool surface matches upstream (the same 15 tools with the same `rt_*` semantics). They can coexist but **do not enable both**: you would get two prefixes (`blender_*` and `blender_*`) and models will mix them up. When switching, set `disabled: true` on the other one in the profile.

## Troubleshooting

- Startup log: `logs/startup.log` — the "log" button in the panel and console reads exactly this file.
- `/dsh-blender-amx-version` — confirms the adapter loaded, the licence mode, and which routes registered.
- `npm run doctor` and `npm run addon:selftest` — check the channel from the host side and from inside Blender.
