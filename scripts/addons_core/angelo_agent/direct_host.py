# SPDX-FileCopyrightText: 2026 Hyperbond Studio Pte. Ltd.
# SPDX-License-Identifier: GPL-2.0-or-later

import threading
import time

from . import direct_boot, direct_executor, edit_tool_hold, headless_window_app, job_store, main_wake
from .tool_specs import READ_ONLY_TOOLS

JOB_POLL_INTERVAL = 0.25


def _sessions(host):
    sessions = getattr(host, "_direct_sessions", None)
    if sessions is None:
        sessions = {}
        host._direct_sessions = sessions
    return sessions


def get_or_open_session(host, label):
    sessions = _sessions(host)
    current_doc = host.env.document_key()
    session = sessions.get(label)
    if (
        session is not None
        and not session.closed
        and session.document_key == current_doc
        and not session.controller.document_invalid
        and session.controller.busy
    ):
        return session
    if session is not None:
        session.close()
    trusted = direct_boot.is_trusted(host.environ)
    session = direct_executor.open_session(host.env, label, trusted=trusted)
    sessions[label] = session
    return session


def _reply(host, work, session, code, message, result=None):
    controller = session.controller if session is not None else None
    host._reply(work, controller, code, message, result=result)


def _run_call_worker(host, work, session, tool, arguments, auto_refresh_views):
    try:
        with session.lock:
            result = direct_executor.execute_direct_call(
                session,
                tool,
                arguments,
                auto_refresh_views=auto_refresh_views,
            )
        _reply(host, work, session, "ok", "Direct tool completed", result=result)
    except Exception as error:
        _reply(host, work, session, "unavailable", f"Direct tool failed: {type(error).__name__}: {error}")


def _run_job_wait_worker(host, work, session, state_dir, job_id, wait_seconds):
    deadline = time.monotonic() + wait_seconds
    session_id = session.controller.state["id"]
    try:
        initial = direct_executor.run_job_status(state_dir, job_id, session_id)
        if _job_settled(initial, job_id):
            _reply(host, work, session, "ok", "Job status", result=initial)
            return
        baseline = _job_signature(initial, job_id)
        while time.monotonic() < deadline and not session.closed:
            time.sleep(min(JOB_POLL_INTERVAL, max(0.01, deadline - time.monotonic())))
            current = direct_executor.run_job_status(state_dir, job_id, session_id)
            if _job_settled(current, job_id) or _job_signature(current, job_id) != baseline:
                _reply(host, work, session, "ok", "Job status", result=current)
                return
        final = direct_executor.run_job_status(state_dir, job_id, session_id)
        _reply(host, work, session, "ok", "Job status", result=final)
    except Exception as error:
        _reply(host, work, session, "unavailable", f"Job status failed: {type(error).__name__}: {error}")


def _job_settled(status, job_id):
    if not isinstance(status, dict) or status.get("error"):
        return True
    if job_id is not None:
        return status.get("status") in job_store.TERMINAL
    return status.get("active") is None


def _job_signature(status, job_id):
    if not isinstance(status, dict):
        return None
    if job_id is not None:
        return (status.get("status"), status.get("progress"))
    active = status.get("active")
    return (active.get("job"), active.get("status"), active.get("progress")) if isinstance(active, dict) else None


def handle(host, work):
    label = work.client.label
    payload = work.payload
    action = payload.get("action")
    session = get_or_open_session(host, label)

    if action == "ping":
        _reply(
            host,
            work,
            session,
            "ok",
            "Direct host ready",
            result={
                "ok": True,
                "direct_only": direct_boot.is_direct_only(host.environ),
                "trusted": direct_boot.is_trusted(host.environ),
                "session": session.controller.state["id"],
            },
        )
        return

    if action == "scene":
        try:
            snapshot = direct_executor.run_scene_observation(session, host.env)
        except Exception as error:
            _reply(host, work, session, "unavailable", f"Scene observation failed: {type(error).__name__}: {error}")
            return
        _reply(host, work, session, "ok", "Direct scene observation", result=snapshot)
        return

    if action == "save":
        if edit_tool_hold.running():
            _reply(host, work, session, "busy", "Finish the active Blender modal tool before saving")
            return
        try:
            saved = direct_executor.run_save(
                payload.get("path"),
                overwrite=bool(payload.get("overwrite", False)),
                environ=host.environ,
            )
        except ValueError as error:
            _reply(host, work, session, "invalid", str(error))
            return
        except Exception as error:
            _reply(host, work, session, "unavailable", f"Save failed: {type(error).__name__}: {error}")
            return
        _reply(host, work, session, "ok", "Saved document", result=saved)
        return

    if action == "undo":
        if edit_tool_hold.running():
            _reply(host, work, session, "busy", "Finish the active Blender modal tool before undoing")
            return
        try:
            undone = direct_executor.run_undo(host.env)
        except Exception as error:
            _reply(host, work, session, "unavailable", f"Undo failed: {type(error).__name__}: {error}")
            return
        _reply(host, work, session, "ok", "Undid one step", result=undone)
        return

    if action == "job_status":
        job_id = payload.get("job")
        wait_seconds = float(payload.get("wait_seconds") or 0.0)
        state_dir = host.env.state_directory()
        if wait_seconds <= 0.0:
            result = direct_executor.run_job_status(state_dir, job_id, session.controller.state["id"])
            _reply(host, work, session, "ok", "Job status", result=result)
            return
        thread = threading.Thread(
            target=_run_job_wait_worker,
            args=(host, work, session, state_dir, job_id, wait_seconds),
            daemon=True,
            name="AngeloDirectJobWait",
        )
        thread.start()
        return

    if action == "call":
        tool = payload["tool"]
        arguments = payload.get("arguments") or {}
        auto_refresh = bool(payload.get("auto_refresh_views", False))
        if headless_window_app.active():
            headless_window_app.touch()
            if tool not in READ_ONLY_TOOLS:
                headless_window_app.arm()
        thread = threading.Thread(
            target=_run_call_worker,
            args=(host, work, session, tool, arguments, auto_refresh),
            daemon=True,
            name="AngeloDirectCall",
        )
        thread.start()
        main_wake.wake()
        return

    _reply(host, work, session, "invalid", f"Unknown direct action {action!r}")


def pump(host):
    sessions = getattr(host, "_direct_sessions", None)
    if not sessions:
        return 0
    if not direct_boot.is_trusted(host.environ):
        return 0
    approved = 0
    for session in list(sessions.values()):
        if not session.closed:
            approved += direct_executor.pump_trusted_approvals(session, host.env)
    if approved:
        main_wake.wake()
    return approved


def close(host):
    sessions = getattr(host, "_direct_sessions", None)
    if not sessions:
        return
    for session in list(sessions.values()):
        session.close()
    sessions.clear()
