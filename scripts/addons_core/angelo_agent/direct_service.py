# SPDX-FileCopyrightText: 2026 Hyperbond Studio Pte. Ltd.
# SPDX-License-Identifier: GPL-2.0-or-later

from . import main_wake
from .direct_mcp_tools import HOST_NATIVE_TOOL_NAMES, direct_tools_catalog
from .external_requests import Work
from .tool_specs import READ_ONLY_TOOLS

DIRECT_ACTIONS = frozenset({"tools", "call", "scene", "job_status", "save", "undo", "ping"})
DIRECT_CALL_TIMEOUT = 180.0
DIRECT_SAVE_TIMEOUT = 30.0
MAX_JOB_WAIT = 50.0


def _finish_direct(service, work, client):
    response = dict(work.response)
    code = response.pop("code")
    message = response.pop("message")
    result = response.pop("result", None)
    response.pop("projection_roots", None)
    return service._envelope(code, message, client, result=result, **response)


def handle(service, args, client):
    if not getattr(client, "app", False):
        return service._envelope(
            "refused",
            "Direct control requires an authenticated MCP app client",
            client,
        )
    action = args.get("action")
    if action not in DIRECT_ACTIONS:
        return service._envelope(
            "invalid",
            "Use direct action tools, call, scene, job_status, save, undo or ping",
            client,
        )
    if action == "tools":
        return service._envelope("ok", "Direct tools", client, result=direct_tools_catalog())

    payload = {"action": action}
    wait_timeout = service.main_thread_timeout
    mutating = False

    if action == "call":
        tool = args.get("tool")
        if not isinstance(tool, str) or tool not in HOST_NATIVE_TOOL_NAMES:
            return service._envelope("invalid", f"Unknown direct tool {tool!r}", client)
        arguments = args.get("arguments", {})
        if not isinstance(arguments, dict):
            return service._envelope("invalid", "Tool arguments must be a JSON object", client)
        auto_refresh = args.get("auto_refresh_views", False)
        if not isinstance(auto_refresh, bool):
            return service._envelope("invalid", "auto_refresh_views must be a boolean", client)
        payload["tool"] = tool
        payload["arguments"] = arguments
        payload["auto_refresh_views"] = auto_refresh
        mutating = tool not in READ_ONLY_TOOLS
        wait_timeout = max(service.main_thread_timeout, getattr(service, "direct_call_timeout", DIRECT_CALL_TIMEOUT))
    elif action == "job_status":
        job = args.get("job")
        if job is not None and (not isinstance(job, str) or not job.strip() or len(job) > 32):
            return service._envelope("invalid", "job must be a 1-32 character job id", client)
        wait_seconds = args.get("wait_seconds", 0)
        if type(wait_seconds) not in (int, float) or not 0 <= wait_seconds <= MAX_JOB_WAIT:
            return service._envelope("invalid", f"wait_seconds must be 0-{MAX_JOB_WAIT:g}", client)
        payload["job"] = job
        payload["wait_seconds"] = float(wait_seconds)
        wait_timeout = service.main_thread_timeout + float(wait_seconds)
    elif action == "save":
        path = args.get("path")
        if path is not None and (not isinstance(path, str) or not path.strip() or len(path) > 4096 or "\x00" in path):
            return service._envelope("invalid", "path must be a non-empty .blend path up to 4096 characters", client)
        overwrite = args.get("overwrite", False)
        if not isinstance(overwrite, bool):
            return service._envelope("invalid", "overwrite must be a boolean", client)
        payload["path"] = path
        payload["overwrite"] = overwrite
        wait_timeout = max(service.main_thread_timeout, DIRECT_SAVE_TIMEOUT)

    bypass_limit = action == "job_status" or (action == "call" and payload.get("tool") == "angelo_job_cancel")
    if not bypass_limit and not service.limiter.allow(client.label):
        return service._envelope("busy", "Too many calls from this app; retry shortly", client)

    work = Work("direct", client, payload)
    if not service.work.submit(work):
        return service._envelope("busy", "Angelo's queue is full; retry shortly", client)
    main_wake.wake()
    if not work.wait_claimed(service.main_thread_timeout) and work.abandon():
        return service._envelope("busy", "Angelo's main thread did not respond in time; nothing was done", client)
    if not work.wait(wait_timeout):
        if mutating:
            return service._envelope(
                "uncertain",
                "Angelo accepted the direct call but did not finish in time; inspect the scene before retrying",
                client,
            )
        return service._envelope("busy", "Angelo did not finish the direct request in time", client)
    return _finish_direct(service, work, client)
