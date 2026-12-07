---
name: amx-modeling
description: Drive Blender through dsh-Blender-Amx's blender_* tools — build or modify geometry in the live viewport, verify the result from a real frame, and gate the deliverable before export. Use when the task needs Blender geometry, a rendered preview, a headless batch job, or an exported asset.
whenToUse: Use when the user asks to model, sculpt, retopologise, material, light, render, inspect or export something in Blender, or to check what is currently open in a Blender session.
---

# Driving Blender through dsh-Blender-Amx

dsh-Blender-Amx ships two halves: a channel (`blender_*` tools) and this procedure. The
channel can do anything `bpy` can do; this file is about the order that keeps
you from authoring geometry you cannot see.

## The five tools you actually reach for

| Need | Tool | Why this one |
| --- | --- | --- |
| What is open? | `blender_viewport` with `op="status"` | Cheapest call. Answers "is Blender up, what scene, what selection" without touching geometry. |
| Run code | `blender_rt_do` | Persistent kernel: variables you define survive between calls, so build incrementally instead of one giant script. |
| Look at the result | `blender_rt_see` | Returns the frame as an image you can actually see. A modelling loop without this is guesswork. |
| One contract op | `blender_rt_plan` | Structured operations with argument validation and a lease, instead of hand-written bpy. |
| Offline batch | `blender_rt_headless` / `blender_rt_job` | Fresh `blender -b` for exports and renders that must not depend on the open session. |

The other tools are situational: `blender_rt_worker` (a durable headless kernel),
`blender_rt_txn` (checkpoint/rollback before a risky edit), `blender_rt_cmd` (the contract
catalogue and help), `blender_rt_loop` (a short sequence with a capture after each
step), `blender_rt_opt` (scene/channel suggestions), `blender_rt_perf` (latency sanity
check), `blender_rt_preset` (named snippets), `blender_rt_watch` (a frame series).

## The loop

1. **Orient.** `blender_viewport op="status"`. If it reports offline, say so and stop;
   do not write code against a session that is not there.
2. **Look first.** `blender_rt_see` before changing anything. "Add a bevel" means
   nothing until you know the current silhouette.
3. **Change one thing.** `blender_rt_do` with a small, reversible step. Keep the
   kernel state; name the intermediate object so the next step can find it.
4. **Verify visually.** `blender_rt_see` again. Compare against what the user asked
   for in words, not against what you intended to write.
5. **Only then** move on, and repeat. Two or three verified steps beat one large
   script that has to be debugged blind.

If a step is expensive or risky (boolean, remesh, subdivide of a dense mesh),
`blender_rt_txn op="begin"` first, so `op="restore"` is one call away.

## Rules that keep the session healthy

- **One writer at a time.** Contract ops take a lease. If a call fails with a
  lease error, someone else holds it; do not blind-retry with a new holder —
  read the error and either wait or pass `force` only when you know the previous
  holder is gone.
- **Do not reload the file under yourself.** `bpy.ops.wm.open_mainfile` inside
  the live session resets the kernel and invalidates the session; prefer
  `blender_rt_headless` for "work on this .blend and hand me the file".
- **Headless is not interactive.** `blender_rt_headless` starts a fresh Blender per
  call: no prior variables, no prior selection. Everything it needs must be in
  the code you pass, starting with opening the file.
- **Long work goes to a job.** Anything over roughly a minute belongs in
  `blender_rt_job`, so the call returns an id instead of holding the turn open. Poll
  with `op="get"`, stop with `op="cancel"`.
- **Captures cost time.** `blender_rt_see` renders. Do not call it after every single
  vertex tweak; call it when a human would want to look.

## Contract ops vs raw bpy

Prefer a contract op when it exists: it validates arguments, reports a stable
error code, and is covered by tests. Discover what exists before inventing
something:

```
blender_rt_cmd op="catalog"                 # families and their op counts
blender_rt_cmd op="catalog" family="qc"     # one family
blender_rt_cmd op="help" op="audit_mesh"      # signature and semantics
```

Coverage is real but partial: the registry declares the full 33-family / 217-op
contract, and `catalog` reports which ops are implemented today. If an op you
want answers `NOT_IMPLEMENTED`, that is an honest gap — fall back to
`blender_rt_do` and write the bpy yourself rather than pretending the op succeeded.

## Finishing a deliverable

Before you say a model is finished:

1. `blender_rt_see` from the angle the user cares about — front for a character,
   three-quarter for a prop, top for a floor plan.
2. Check the things a render hides: `audit_mesh` reports non-manifold and boundary
   edges, loose vertices and edges, degenerate faces, n-gons, and unapplied
   scale/rotation per object. `audit_scene` gives counts, hidden objects and meshes
   with no material; `audit_duplicates` finds meshes shared between objects.
3. Export with an explicit format and path, and state both in your answer. Prefer
   `deliver_export` (glb/gltf/fbx/obj/stl/usd) over hand-written bpy export calls:
   it asserts the file exists on disk and reports its size.
4. Gate the hand-off: `gate_preflight files=[...]` reports missing, empty, undersized
   or duplicated deliverables without side effects, and `gate_deliver` records their
   sha256 — it refuses when preflight fails. `deliver_verify` re-checks a file later.
5. Report what you verified and what you did not. "Rendered front view, 12
   objects, non-manifold edges 0, gate passed on 3 files" is a verdict; "looks good"
   is not.

## Reporting back

Name the tool you used, the numbers you saw, and the file you produced. When a
result is an image, describe what it shows. When you could not verify something,
say which check you skipped and why — that is more useful than a confident
summary.
