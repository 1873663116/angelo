# SPDX-FileCopyrightText: 2026 Hyperbond Studio Pte. Ltd.
# SPDX-License-Identifier: GPL-2.0-or-later

import functools
import json

from .action_recipes import RECIPE_NAMES
from .claude_direct_schema import tool_list as direct_schema_tools
from .engine_check_spec import ENGINE_NAMES
from .external_clients import NEVER_FOR_APPS
from .game_ready_spec import GAME_READY_NAMES
from .job_spec import JOB_NAMES
from .program_spec import PROGRAM_NAMES
from .read_spec import READ_NAMES
from .rig_spec import RIG_NAMES
from .scene_spec import SCENE_NAMES
from .sculpt_spec import SCULPT_NAMES
from .skeleton_check_spec import SKELETON_NAMES
from .tool_specs import BOUNDED_MUTATIONS, TOOL_MAP
from .validation_spec import VALIDATION_NAMES
from .view_spec import VIEW_NAMES

DIRECT_INSTRUCTIONS = (
    "Angelo Direct Control for Blender 5.3. You control the bound Blender scene directly with no built-in chat proxy. "
    "Call angelo_direct_scene first to obtain o<n> object handles, 8-char revisions, and scene_handle. "
    "Omitted read_set, write_set, or recipe revision auto-bind from your last observed revisions; external edits fail "
    "closed with STALE_REVISION. "
    "Prefer typed angelo_scene_program and angelo_apply_recipe over angelo_execute_python. "
    "Call angelo_agent_capabilities to fetch exact schemas for deferred tools (sculpt, rig_hand, job_start, engine/web) "
    "and deferred action kinds before calling them. "
    "Use angelo_job_start with angelo_job_status for long retopology, UV, bake, render, and export jobs. "
    "Each modeling edit commits as one Undo step; Python runs inside Angelo's confined sandbox. "
    "Use angelo_direct_open, angelo_direct_save, and angelo_direct_close to manage hidden-window .blend file sessions."
)

LAUNCHER_DIRECT_NAMES = frozenset({"angelo_direct_open", "angelo_direct_close"})
HOST_EXTRA_DIRECT_NAMES = frozenset({"angelo_direct_scene", "angelo_job_status", "angelo_direct_save", "angelo_direct_undo"})

_CORE_OBSERVE = frozenset({"angelo_inspect_scene", "angelo_blender_api"})
_CORE_WEB = frozenset({"angelo_web_check", "angelo_web_export"})
_CORE_DIRECT_MISC = frozenset({"angelo_execute_python", "angelo_script", "angelo_agent_capabilities"})

_CANDIDATE_NATIVE = (
    _CORE_OBSERVE
    | SCENE_NAMES
    | VALIDATION_NAMES
    | READ_NAMES
    | PROGRAM_NAMES
    | RECIPE_NAMES
    | JOB_NAMES
    | GAME_READY_NAMES
    | SKELETON_NAMES
    | ENGINE_NAMES
    | _CORE_WEB
    | SCULPT_NAMES
    | RIG_NAMES
    | VIEW_NAMES
    | _CORE_DIRECT_MISC
)

HOST_NATIVE_TOOL_NAMES = frozenset(name for name in _CANDIDATE_NATIVE if name in TOOL_MAP and name not in NEVER_FOR_APPS)
DIRECT_TOOL_NAMES = LAUNCHER_DIRECT_NAMES | HOST_EXTRA_DIRECT_NAMES | HOST_NATIVE_TOOL_NAMES

TRUSTED_AUTO_TOOLS = frozenset(
    (
        (BOUNDED_MUTATIONS & HOST_NATIVE_TOOL_NAMES)
        | ({"angelo_job_start", "angelo_engine_export", "angelo_engine_fix", "angelo_web_export", "angelo_execute_python"}
           & HOST_NATIVE_TOOL_NAMES)
    )
    - NEVER_FOR_APPS
)

EXTRA_DIRECT_TOOLS = (
    {
        "name": "angelo_direct_scene",
        "description": (
            "Read a compact snapshot of the bound Blender scene through this session's identifier table, returning "
            "o<n> object handles, 8-char revisions, and scene_handle for inferred bindings."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "angelo_job_status",
        "description": (
            "Query or long-poll status, progress, elapsed seconds, published outputs, and errors for background "
            "Blender jobs started by angelo_job_start."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job": {"type": "string", "minLength": 1, "maxLength": 32, "description": "Job id such as j1."},
                "wait_seconds": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 50,
                    "description": "Optional long-poll duration in seconds until state changes or job ends.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "angelo_direct_open",
        "description": (
            "Open a .blend file in a hidden-window direct-control Angelo session (no built-in LLM processes). "
            "Pass create_new=true to initialize a new empty .blend at an unused path."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "minLength": 1, "maxLength": 4096, "description": "Absolute .blend path."},
                "create_new": {"type": "boolean", "description": "Create a new empty .blend at file if true."},
                "max_minutes": {
                    "type": "number",
                    "minimum": 1,
                    "maximum": 10080,
                    "description": "Optional session time cap in minutes.",
                },
            },
            "required": ["file"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "angelo_direct_save",
        "description": (
            "Save the current Blender document to its working copy or an explicit .blend path. Refuses to silently "
            "overwrite the source file or an existing target unless overwrite=true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "minLength": 1, "maxLength": 4096, "description": "Optional output .blend path."},
                "overwrite": {"type": "boolean", "description": "Allow replacing the source or an existing file."},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "angelo_direct_undo",
        "description": "Execute one Blender Undo step on the bound scene outside script confinement and return the updated object count.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
    },
    {
        "name": "angelo_direct_close",
        "description": (
            "Close the active hidden-window direct-control Angelo session, optionally saving changes before exit "
            "and releasing the state directory lock."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "save": {"type": "boolean", "description": "Save changes before closing (default true)."},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
)


def _plain_annotations(raw):
    if not isinstance(raw, dict):
        return {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}
    return {str(key): bool(value) for key, value in raw.items()}


@functools.lru_cache(maxsize=2)
def _catalog_json():
    tools = [dict(spec) for spec in EXTRA_DIRECT_TOOLS]
    for entry in direct_schema_tools(HOST_NATIVE_TOOL_NAMES):
        name = entry["name"]
        spec = TOOL_MAP[name]
        item = dict(entry)
        description = item.get("description")
        if not isinstance(description, str) or not description.strip():
            item["description"] = spec["description"]
        item["annotations"] = _plain_annotations(spec.get("annotations"))
        tools.append(item)
    return json.dumps(
        {"instructions": DIRECT_INSTRUCTIONS, "tools": tools},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def direct_tools_catalog():
    return json.loads(_catalog_json())
