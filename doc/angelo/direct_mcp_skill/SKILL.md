---
name: angelo-direct-mcp
description: Control Blender 5.3 via Angelo's direct MCP server for scene inspection, typed modeling, recipes, shading views, background jobs, asset exports, and .blend sessions.
---

# Angelo direct MCP

Operate Blender 5.3 directly through Angelo's MCP tools. Edits commit as one Blender Undo step with verified read-back.

## File sessions

1. Open a `.blend` via `angelo_direct_open` (`create_new=true` creates one).
2. Call `angelo_direct_scene` after opening or reloading for `o<n>` handles, 8-hex revisions, and `scene_handle`.
3. Run queries, edits, jobs, views, `angelo_direct_undo`, and exports.
4. Save via `angelo_direct_save` to `<stem>.angelo-<timestamp>.blend` or an explicit path (`overwrite=true` replaces the source).
5. End via `angelo_direct_close` to settle jobs, save, and release the lock.

## Handles, revisions, and bindings

Target objects by `o<n>` handle from `angelo_direct_scene` or `angelo_scene_search`, or by `$alias` created earlier in the same `angelo_scene_program`. Never target by name. Copy handles and 8-hex `object_revision` strings verbatim.

Omit `read_set`, `write_set`, and recipe `revision` when a prior observation or result gave that revision. The host binds that revision and returns `STALE_REVISION` after external edits. Reuse `live_revisions` and `angelo_execute_python` `after` directly. Undo, reload, or file switch invalidates old `o<n>` handles.

Call `angelo_scene_search` with `coverage=PAGE` for bounded lookups. Use `coverage=SCENE` only when `angelo_scene_delta` must detect added or removed objects scene-wide. An `OBJECTS` delta checks only baseline objects.

Read `scene_settings` from `angelo_direct_scene` or `angelo_scene_settings` to bind `scene_handle` and camera pose. Update settings via `property_set` with no target (`render.engine`, `render.resolution_x`, `render.resolution_y`, `cycles.samples`, `view_settings.view_transform`, `frame_start`, `frame_end`, `camera`).

## Tool tiering and lookups

1. **Typed programs.** Prefer `angelo_scene_program` (96 actions) over scripts. Repeat units with `batch`. Share materials via `material_principled` `also` or `material_assign`. The host verifies stated values, so add `expected_checks` only for derived outcomes like post-modifier dimensions. Stage with `mode="PREVIEW"`, then call `angelo_inspect_preview`, `angelo_accept_preview`, or `angelo_discard_preview`.
2. **Recipes.** Use `angelo_apply_recipe` for `bevel-and-shade`, `clean-mesh`, `fit-dimensions`, `material-setup`, `simple-animation`, and `uv-prep`. Call `angelo_expand_recipe` only to inspect or extend steps.
3. **Sandboxed Python.** Use `angelo_execute_python` or `angelo_script` only when no typed action fits, such as `from_pydata` meshes or per-element RNA and BMesh work. Scripts run in Angelo's PEP-578 sandbox, commit as one Undo step, and set `result` to concise read-back. Inspect errors before retrying. `main_data_restored` means Main data reloaded and pixels stay unverified.
4. **Lookups.** Use `angelo_read_data` for stored values, defaults, enums, and socket or modifier IDs. Use `angelo_blender_api` for uncertain RNA or BMesh APIs (`from_pydata` needs no lookup).

## Tool index and deferred schemas

- **Inspect.** `angelo_inspect_scene`, `angelo_scene_object`, `angelo_scene_relationships`, `angelo_scene_verify`, `angelo_blend_file`.
- **Core actions and modifiers.** `create_primitive`, `transform`, `modifier_add`, `modifier_configure`, `material_principled`, `parent_set`, `keyframe_insert`, and modifiers `BEVEL`, `SUBSURF`, `SOLIDIFY`, `MIRROR`, `BOOLEAN`.
- **Checks and exports.** `angelo_game_ready_check`, `angelo_skeleton_check`, `angelo_engine_check`, `angelo_engine_fix`, `angelo_engine_export`, `angelo_web_check`, `angelo_web_export`.
- **Deferred.** `angelo_sculpt_*` (9 tools), `angelo_rig_hand_*` (7 tools), plus non-core actions, checks, modifiers, and recipes.

Query absent schemas via `angelo_agent_capabilities` with `family` (`TOOLS`, `ACTIONS`, `CHECKS`, `RECIPES`, `FEATURES`) and `names`. Rejected calls change nothing and return `exact_schemas`.

## Visual checks with angelo_view

Call `angelo_view` at checkpoints for silhouettes, proportions, materials, or lighting. Pass `o<n>` handles in `targets` (empty frames the scene) and 1 to 3 `views` (`FRONT`, `BACK`, `LEFT`, `RIGHT`, `TOP`, `BOTTOM`, `ISO`, `FIT`, `SCENE_CAMERA`, a prior `view_id`, or `{location, look_at, lens | ortho_scale}`).

Shadings are `SOLID`, `WIREFRAME`, `MATCAP`, `CURVATURE`, `DEPTH`, `ATTRIBUTE`, `UV_CHECKER`, `WEIGHT`, `MATERIAL` (EEVEE built-in HDRI), `LIT` (EEVEE scene lights and world), and `RENDERED` (scene engine from `SCENE_CAMERA`, 32 samples, supports `region` `[left, top, right, bottom]` and `image` `RENDER_RESULT`, `LAST_JOB`, or `j<n>`). Iterate lighting with `LIT` and confirm with `RENDERED`. Post-edit auto-refresh is off unless `--auto-refresh-views` is set, so call `angelo_view` or pass `post_views` to `angelo_scene_program`.

## Async background jobs

Start `RENDER_STILL`, `RENDER_ANIMATION`, `RENDER_REGION`, `BAKE_TEXTURE`, `BAKE_MAPS`, `BAKE_PHYSICS`, `BAKE_SIMULATION`, `EXPORT_USD`, `EXPORT_ALEMBIC`, `RETOPOLOGY`, `UV_LAYOUT`, or `MOTION` via `angelo_job_start`. The call waits 3 to 10 seconds and returns `status: "running"` with a `job` ID when longer. Poll `angelo_job_status` (`job`, `wait_seconds` 0 to 50) until `done`, `failed`, or `cancelled` for `progress`, `elapsed_seconds`, `outputs`, and `error`. Stop jobs with `angelo_job_cancel`. One job runs at a time (`queue=true` queues). Edits fail while running, and locking jobs (`BAKE_PHYSICS`, `BAKE_SIMULATION`, `EXPORT_USD`, `EXPORT_ALEMBIC`) refuse reads too. Outputs never overwrite and append `-<job>`.

## Blender 5.3 API facts

- **Sky Texture.** `sky_type` is `SINGLE_SCATTERING`, `MULTIPLE_SCATTERING` (default, bluer above horizon), `PREETHAM`, or `HOSEK_WILKIE`. `NISHITA` is removed (old skies load as `SINGLE_SCATTERING`). Both scattering types render in EEVEE and Cycles. `aerosol_density` replaces `dust_density`. `sun_elevation` and `sun_rotation` are radians, clockwise from `+Y` seen from above (`0` toward `+Y`, `pi/2` toward `+X`).
- **Render engines.** `render.engine` is `BLENDER_EEVEE`, `BLENDER_WORKBENCH`, or `CYCLES` (no `BLENDER_EEVEE_NEXT`).
- **Action F-curves.** Actions have no `fcurves`. Use `bpy_extras.anim_utils.action_get_channelbag_for_slot(action, animation_data.action_slot).fcurves`.
- **Bump node.** `invert` is a property, not a socket.
