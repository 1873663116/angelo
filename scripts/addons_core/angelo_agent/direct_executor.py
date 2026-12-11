# SPDX-FileCopyrightText: 2026 Hyperbond Studio Pte. Ltd.
# SPDX-License-Identifier: GPL-2.0-or-later

import itertools
import json
import secrets
import threading
import time
from pathlib import Path

from . import context_ledger, grant_authority, headless_window_app, job_manager, job_store
from . import plan_schema, scene_binding, worker_news
from .action_catalog import ACTION_SCHEMAS
from .action_recipes import RECIPE_SCHEMAS
from .checkpoint_policy import CheckpointPolicyStore
from .claude_direct import DirectRequest
from .claude_evidence import ClaudeVisualEvidence
from .direct_mcp_tools import HOST_NATIVE_TOOL_NAMES, TRUSTED_AUTO_TOOLS
from .identifiers import IdentifierTable
from .self_checks import SelfChecks
from .sessions import SessionStore

DIRECT_PROVIDER_MODE = "claude_subscription"
NATIVE_WAIT_SLICE = 0.05
NATIVE_WAIT_MAX = 175.0


class DirectOwner:
    def __init__(self, context):
        self.controller = context

    def same_request(self, other):
        return other is self


class DirectSession:
    def __init__(self, label, controller, document_key, *, trusted=False):
        self.label = label
        self.controller = controller
        self.document_key = document_key
        self.trusted = bool(trusted)
        self.identifiers = IdentifierTable()
        self.checks = SelfChecks()
        self.lock = threading.Lock()
        self.closed = False
        self._call_seq = itertools.count(1)

        controller.external_client = label
        controller.set_document(document_key)
        controller._identifiers = self.identifiers
        controller.request_checkpoint = None
        controller._turn_checkpoint_policy = CheckpointPolicyStore(controller.store.directory).load()

        chat_id = controller.state["id"]
        if self.trusted and grant_authority.available():
            grant_authority.automatic(
                grant_authority.record,
                grant_authority.APPROVAL_MODES,
                chat_id,
                "AUTO_BOUNDED",
            )
            controller.state.setdefault("options", {})["approval"] = "AUTO_BOUNDED"
        else:
            grant_authority.forget(grant_authority.APPROVAL_MODES, chat_id)
            controller.state.setdefault("options", {})["approval"] = "ASK"

        self.fence = controller.open_external_read()
        self.context = controller.runtime_context()
        self.context.allowed_tools = HOST_NATIVE_TOOL_NAMES
        self.owner = DirectOwner(self.context)
        self.evidence = ClaudeVisualEvidence(self.context.references)

    def next_call_id(self):
        return f"dir-{next(self._call_seq)}-{secrets.token_hex(4)}"

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.controller.cancel_tools("Direct control session closed")
        except Exception:
            pass
        try:
            self.controller.close_external_read(self.fence)
        except Exception:
            pass


def open_session(host_env, label, *, trusted=False):
    sessions = host_env.sessions()
    state_dir = host_env.state_directory()
    state = SessionStore(state_dir).new(DIRECT_PROVIDER_MODE)
    state["options"] = {"approval": "AUTO_BOUNDED" if trusted else "ASK"}
    SessionStore(state_dir, state["id"]).save(state)
    sessions.update(state)
    sessions.save()
    controller = host_env.make_controller(state["id"])
    host_env.controllers()[state["id"]] = controller
    return DirectSession(label, controller, host_env.document_key(), trusted=trusted)


class DirectProvider:
    def __init__(self, session):
        self.session = session
        self.controller = session.controller
        self.last_raw = (None, None)

    def _current(self, owner, _transport=None):
        return (
            not self.session.closed
            and not self.session.context.cancelled
            and owner.same_request(self.session.owner)
        )

    def _emit(self, owner, kind, data):
        if self._current(owner):
            self.controller.emit(kind, data)

    def _native_call(self, name, arguments, *, owner):
        unavailable = {"error": "Direct session is no longer current; inspect the scene before retrying"}
        if not self._current(owner):
            return unavailable
        done = threading.Event()
        box = []

        def receive(result):
            box.append(result if self._current(owner) else unavailable)
            done.set()

        call_id = self.session.next_call_id()
        owner.controller.request_tool(call_id, name, arguments, receive)
        deadline = time.monotonic() + NATIVE_WAIT_MAX
        while not done.wait(NATIVE_WAIT_SLICE):
            if not self._current(owner):
                return unavailable
            expiry = owner.controller.tool_expiry(call_id)
            if expiry is not None and time.monotonic() > expiry + 2.0:
                return {"error": "Native Blender tool call expired", "error_code": "EXPIRED"}
            if time.monotonic() >= deadline:
                return {"error": "Native Blender tool call timed out", "error_code": "TIMEOUT"}
        result = box[0] if box else unavailable
        self.last_raw = (name, result)
        return result


def _fallback_schemas(tool, arguments):
    if tool == "angelo_apply_recipe":
        recipe = arguments.get("recipe") if isinstance(arguments, dict) else None
        if isinstance(recipe, str) and recipe in RECIPE_SCHEMAS:
            return {"RECIPES": plan_schema.lookup("RECIPES", [recipe])}
        return {
            "RECIPES": plan_schema.lookup("RECIPES", sorted(RECIPE_SCHEMAS)),
            "TOOLS": plan_schema.lookup("TOOLS", [tool]),
        }
    if tool == "angelo_scene_program":
        schemas = {}
        if isinstance(arguments, dict) and isinstance(arguments.get("operations"), list):
            kinds = sorted({
                item["kind"]
                for item in arguments["operations"][:32]
                if isinstance(item, dict) and isinstance(item.get("kind"), str) and item["kind"] in ACTION_SCHEMAS
            })[:8]
            if kinds:
                schemas["ACTIONS"] = plan_schema.lookup("ACTIONS", kinds)
        if not schemas:
            schemas["PROGRAM"] = {
                "required": ["mode", "operations"],
                "optional": ["read_set", "write_set", "expected_checks", "post_views"],
                "mode": ["APPLY", "PREVIEW"],
                "note": "Query angelo_agent_capabilities with family ACTIONS and specific action names for exact parameters.",
            }
        return schemas
    return {"TOOLS": plan_schema.lookup("TOOLS", [tool])}


def _filter_capabilities_payload(payload):
    if not isinstance(payload, dict):
        return payload
    deferred = payload.get("deferred_tools")
    if isinstance(deferred, list):
        payload = dict(payload)
        payload["deferred_tools"] = [
            item for item in deferred if isinstance(item, dict) and item.get("name") in HOST_NATIVE_TOOL_NAMES
        ]
    return payload


def _extract_last_json(content):
    if not isinstance(content, list):
        return None, None
    for index in range(len(content) - 1, -1, -1):
        block = content[index]
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            try:
                parsed = json.loads(block["text"])
            except ValueError:
                return index, None
            return index, parsed if isinstance(parsed, dict) else None
    return None, None


def execute_direct_call(session, tool, arguments, *, auto_refresh_views=False):
    if session.closed:
        payload = {"error": "Direct session is closed", "error_code": "OWNERSHIP"}
        return {
            "content": [{"type": "text", "text": json.dumps(payload, separators=(",", ":"))}],
            "structuredContent": payload,
            "isError": True,
        }
    provider = DirectProvider(session)
    request = DirectRequest(provider, session.context, session.owner, session.checks)
    if auto_refresh_views:
        request.evidence = session.evidence

    raw_response = request.call(tool, arguments)
    news = raw_response.get(worker_news.CARRY) if isinstance(raw_response, dict) else None
    response = {k: v for k, v in raw_response.items() if k != worker_news.CARRY} if isinstance(raw_response, dict) else {}

    content = list(response.get("content") or [])
    is_error = bool(response.get("isError", False))
    json_index, parsed = _extract_last_json(content)

    if is_error and isinstance(parsed, dict) and parsed.get("error_code") == "VALIDATION" and not parsed.get("exact_schemas"):
        parsed = dict(parsed, exact_schemas=_fallback_schemas(tool, arguments))
        content[json_index] = {"type": "text", "text": json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))}

    if not is_error and tool == "angelo_scene_settings":
        last_name, last_raw = provider.last_raw
        if (
            last_name == "angelo_scene_settings"
            and isinstance(last_raw, dict)
            and not last_raw.get("error")
            and isinstance(last_raw.get("handle"), str)
        ):
            scene_binding.observe(session.identifiers, {"scene_settings": last_raw})

    if not is_error and tool == "angelo_agent_capabilities" and isinstance(parsed, dict):
        filtered = _filter_capabilities_payload(parsed)
        if filtered is not parsed:
            parsed = filtered
            content[json_index] = {"type": "text", "text": json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))}

    worker_news.acknowledge(news)
    output = {"content": content, "isError": is_error}
    if isinstance(parsed, dict):
        output["structuredContent"] = parsed
    return output


def pump_trusted_approvals(session, host_env, *, executor=None, approve_fn=None):
    if not session.trusted or session.closed or not grant_authority.available():
        return 0
    controller = session.controller
    chat_id = controller.state["id"]
    approved_count = 0

    for call in list(controller.pending.values()):
        if (
            not call.approval
            or call.executing
            or call.authorized
            or call.revoked
            or call.name not in TRUSTED_AUTO_TOOLS
        ):
            continue

        def _grant_and_dispatch(target_call=call):
            key = grant_authority.call_key(chat_id, target_call.id)
            grant_authority.record(grant_authority.APPROVED_CALLS, key, target_call.invocation_digest)
            if target_call.name == "angelo_execute_python":
                controller.review_script(target_call)
            if approve_fn is not None:
                approve_fn(controller, target_call)
                return
            ui_mod = getattr(host_env, "ui", None)
            if ui_mod is not None:
                import bpy
                window = ui_mod.main_window()
                with bpy.context.temp_override(window=window):
                    bpy.ops.angelo.approve("EXEC_DEFAULT", True, call_id=target_call.id, session_id=chat_id)
                return
            active_executor = executor if executor is not None else getattr(host_env, "executor", None)
            if active_executor is not None:
                doc = host_env.document_key()
                if not controller.approve_tool(target_call, active_executor, doc):
                    controller.execute_tool(target_call, active_executor, doc)

        grant_authority.automatic(_grant_and_dispatch)
        approved_count += 1
    return approved_count


def run_scene_observation(session, host_env):
    ui_mod = getattr(host_env, "ui", None)
    if ui_mod is not None:
        from . import turn_context
        window = ui_mod.main_window()
        if window is None:
            raise RuntimeError("No bound Blender window is available for scene observation")
        built = turn_context.build(window)
        raw = built[0] if isinstance(built, tuple) else built
    elif callable(getattr(host_env, "scene", None)):
        raw = host_env.scene(session.controller)
    else:
        raise RuntimeError("Scene observation is unavailable in this host environment")
    compacted = context_ledger.compact_observation(raw, session.identifiers)
    scene_handle = getattr(session.identifiers, "scene_handle", None)
    if scene_handle and "scene_handle" not in compacted:
        compacted["scene_handle"] = session.identifiers.compact(scene_handle)
    return compacted


def _format_job_record(record, queue_order=(), *, now=None):
    now = time.time() if now is None else now
    positions = {identity: idx for idx, identity in enumerate(queue_order, 1)}
    entry = job_store.context_entry(record, position=positions.get(record["id"]))
    started = record.get("started")
    ended = record.get("ended")
    elapsed = round((ended if ended is not None else now) - started, 2) if started is not None else 0.0
    receipt = record.get("receipt") or {}
    detail = record.get("detail") or {}
    outputs = []
    if detail.get("output_path"):
        outputs.append(detail["output_path"])
    for item in job_store.output_entries(receipt):
        file_name = item.get("file")
        if file_name and file_name not in outputs:
            outputs.append(file_name)
    error = None
    if record["status"] != "done":
        error = record.get("reason") or receipt.get("error") or None
    return {
        "job": record["id"],
        "kind": record["kind"],
        "status": record["status"],
        "progress": round(float(record.get("progress") or 0.0), 4),
        "elapsed_seconds": max(0.0, elapsed),
        "outputs": outputs,
        "error": error,
        "detail": entry,
    }


def run_job_status(state_dir, job_id=None, session_id=None):
    mgr = job_manager.shared()
    if mgr is not None:
        store = mgr.store
        queue_order = tuple(mgr.queue)
    else:
        store = job_store.JobStore(state_dir)
        queue_order = ()
    now = time.time()
    if job_id is not None:
        record = store.get(job_id)
        if record is None:
            return {"error": f"Unknown job {job_id!r}", "error_code": "NOT_FOUND"}
        return _format_job_record(record, queue_order, now=now)
    records = list(store.records.values())
    if session_id:
        scoped = [r for r in records if r.get("session") == session_id]
        if scoped:
            records = scoped
    formatted = [_format_job_record(r, queue_order, now=now) for r in records]
    active = next((item for item in formatted if item["status"] in job_store.ACTIVE), None)
    return {"active": active, "jobs": formatted}


def run_save(path=None, *, overwrite=False, environ=None):
    import bpy
    source_raw = headless_window_app.facts(environ).get("ANGELO_HIDDEN_SOURCE", "")
    source = Path(source_raw).resolve() if source_raw else None
    current_raw = bpy.data.filepath or ""
    current = Path(current_raw).resolve() if current_raw else None

    if path is None:
        if headless_window_app.active():
            saved = headless_window_app.save(bpy)
            return {"saved": True, "path": saved, "overwrite": False}
        if current is None:
            raise ValueError("Document has no filepath; pass path to save")
        if source is not None and current == source and not overwrite:
            raise ValueError("Refusing to overwrite source .blend without overwrite=true")
        result = bpy.ops.wm.save_mainfile(filepath=str(current), check_existing=False)
        if "FINISHED" not in result:
            raise RuntimeError("Blender could not save " + current.name)
        _mark_background_saved(bpy)
        return {"saved": True, "path": str(current), "overwrite": bool(overwrite)}

    target = Path(path).expanduser()
    if not target.is_absolute():
        raise ValueError("Save path must be an absolute .blend path")
    if target.suffix.lower() != ".blend":
        raise ValueError("Save path must end with .blend")
    resolved = target.resolve()
    if source is not None and resolved == source and not overwrite:
        raise ValueError("Refusing to overwrite source .blend without overwrite=true")
    if resolved.exists() and not overwrite and (current is None or resolved != current):
        raise ValueError("Target file already exists; pass overwrite=true to replace it")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    if headless_window_app.active() and current is not None and resolved == current:
        saved = headless_window_app.save(bpy)
        return {"saved": True, "path": saved, "overwrite": bool(overwrite)}
    copy_flag = headless_window_app.active() and (current is None or resolved != current)
    result = bpy.ops.wm.save_as_mainfile(filepath=str(resolved), copy=copy_flag, check_existing=False)
    if "FINISHED" not in result:
        raise RuntimeError("Blender could not save " + resolved.name)
    _mark_background_saved(bpy)
    return {"saved": True, "path": str(resolved), "overwrite": bool(overwrite)}


def run_undo(host_env):
    import bpy
    ui_mod = getattr(host_env, "ui", None)
    window = ui_mod.main_window() if ui_mod is not None else None
    before_names = [obj.name for obj in bpy.data.objects]
    if window is not None:
        with bpy.context.temp_override(window=window):
            status = bpy.ops.ed.undo()
    else:
        status = bpy.ops.ed.undo()
    after_names = [obj.name for obj in bpy.data.objects]
    if headless_window_app.active():
        headless_window_app.touch()
    return {
        "undone": "FINISHED" in status,
        "status": sorted(status),
        "object_count_before": len(before_names),
        "object_count_after": len(after_names),
        "removed": [name for name in before_names if name not in after_names],
        "added": [name for name in after_names if name not in before_names],
    }


def _mark_background_saved(bpy):
    if not getattr(bpy.app, "background", False):
        return
    try:
        import _bpy
        undo = getattr(_bpy, "_angelo_undo", None)
        if undo is not None and callable(getattr(undo, "background_document_saved", None)):
            undo.background_document_saved()
    except Exception:
        pass
