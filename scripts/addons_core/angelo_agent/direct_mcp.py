# SPDX-FileCopyrightText: 2026 Hyperbond Studio Pte. Ltd.
# SPDX-License-Identifier: GPL-2.0-or-later

import argparse
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

from . import cli_client, direct_boot, external_places
from . import external_cli_protocol as protocol
from .direct_mcp_tools import (
    DIRECT_INSTRUCTIONS,
    DIRECT_TOOL_NAMES,
    HOST_NATIVE_TOOL_NAMES,
    LAUNCHER_DIRECT_NAMES,
    direct_tools_catalog,
)
from .direct_service import DIRECT_CALL_TIMEOUT, DIRECT_SAVE_TIMEOUT
from .external_clients import AppRegistry
from .external_mcp import MAX_CANCELLED, PROTOCOLS, utf8_stdio
from .headless_window import QUIT_SECONDS, HeadlessUnavailable, HiddenWindow, angelo_binary

SERVER_NAME = "angelo-direct"
SERVER_TITLE = "Angelo Direct (Blender 5.3)"
DEFAULT_CLIENT = "direct-mcp"
NOT_REGISTERED = (
    "This direct MCP client is not registered in Angelo's state directory. "
    "Start with --auto-register or connect the client in Angelo."
)


def _version():
    try:
        return ".".join(map(str, __import__(__package__).bl_info["version"]))
    except Exception:
        return "1"


def _json_result(value, *, error=False):
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    output = {"content": [{"type": "text", "text": text}], "isError": bool(error)}
    if isinstance(value, dict):
        output["structuredContent"] = value
    return output


def _text_error(message, code="error"):
    return _json_result({"code": code, "error": message}, error=True)


def _create_empty_blend(target_path, *, binary=None, environ=None):
    target = Path(os.path.expanduser(str(target_path)))
    if not target.is_absolute():
        raise ValueError("file must be an absolute .blend path")
    if target.suffix.lower() != ".blend":
        raise ValueError("file must end with .blend")
    if target.exists():
        raise ValueError(f"File already exists: {target}; omit create_new to open it")
    target.parent.mkdir(parents=True, exist_ok=True)
    exe = binary or angelo_binary()
    env = dict(os.environ if environ is None else environ)
    env[direct_boot.ENV_DIRECT_ONLY] = "1"
    script = "import bpy, sys; bpy.ops.wm.save_as_mainfile(filepath=sys.argv[-1])"
    completed = subprocess.run(
        [str(exe), "--background", "--factory-startup", "--python-expr", script, "--", str(target)],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=60,
        check=False,
    )
    if completed.returncode != 0 or not target.is_file():
        detail = completed.stderr.decode("utf-8", "replace").strip()[-300:]
        raise RuntimeError(f"Could not create new .blend file: {detail or completed.returncode}")
    return target.resolve()


class Server:
    def __init__(
        self,
        client,
        state_directory,
        *,
        stdout=None,
        auto_refresh_views=False,
        trust=False,
        max_minutes=None,
        auto_register=False,
        request_fn=None,
        environ=None,
        state_override=None,
        binary=None,
    ):
        self.client = client
        self.state = Path(state_directory)
        self.stdout = stdout or sys.stdout
        self.auto_refresh_views = bool(auto_refresh_views)
        self.trust = bool(trust)
        self.max_minutes = float(max_minutes) if max_minutes is not None else direct_boot.max_minutes(environ)
        self.auto_register = bool(auto_register)
        self._request_fn = request_fn
        self.environ = dict(os.environ if environ is None else environ)
        self.state_override = state_override
        self.binary = binary
        self._write_lock = threading.Lock()
        self._cancelled = set()
        self._lock = threading.Lock()
        self._hidden_lock = threading.Lock()
        self._hidden = None
        self._hidden_ended = False

        if self.auto_register:
            self.ensure_registered()

    def ensure_registered(self):
        registry = AppRegistry(self.state)
        if registry.key(self.client) is None:
            registry.connect("other", name=self.client)

    def send(self, message):
        line = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        with self._write_lock:
            self.stdout.write(line + "\n")
            self.stdout.flush()

    def serve(self, stdin=None):
        stdin = stdin or sys.stdin
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                continue
            for item in message if isinstance(message, list) else [message]:
                self.dispatch(item)

    def dispatch(self, message):
        if not isinstance(message, dict):
            return
        method, identity = message.get("method"), message.get("id")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if method is None:
            return
        if method == "notifications/cancelled":
            with self._lock:
                if len(self._cancelled) < MAX_CANCELLED:
                    self._cancelled.add(json.dumps(params.get("requestId")))
            return
        if identity is None:
            return
        if method == "tools/call":
            try:
                threading.Thread(
                    target=self._run_call,
                    args=(identity, params),
                    daemon=True,
                    name="AngeloDirectMcpCall",
                ).start()
            except RuntimeError as error:
                self.send({"jsonrpc": "2.0", "id": identity, "result": _text_error(str(error), "unavailable")})
            return
        try:
            result = self.answer(method, params)
        except LookupError:
            self.send({"jsonrpc": "2.0", "id": identity, "error": {"code": -32601, "message": "Method not found"}})
            return
        self.send({"jsonrpc": "2.0", "id": identity, "result": result})

    def answer(self, method, params):
        if method == "initialize":
            requested = params.get("protocolVersion")
            return {
                "protocolVersion": requested if requested in PROTOCOLS else PROTOCOLS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "title": SERVER_TITLE, "version": _version()},
                "instructions": DIRECT_INSTRUCTIONS,
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": direct_tools_catalog()["tools"]}
        if method in {"resources/list", "prompts/list", "resources/templates/list"}:
            return {method.split("/")[0] if "templates" not in method else "resourceTemplates": []}
        if method == "logging/setLevel":
            return {}
        raise LookupError(method)

    def _cancelled_request(self, identity):
        with self._lock:
            return json.dumps(identity) in self._cancelled

    def _run_call(self, identity, params):
        try:
            result = self.call(params)
        except Exception as error:
            result = _text_error(f"Direct MCP launcher failed: {type(error).__name__}: {error}", "internal_error")
        if result is not None and not self._cancelled_request(identity):
            self.send({"jsonrpc": "2.0", "id": identity, "result": result})
        with self._lock:
            self._cancelled.discard(json.dumps(identity))

    def request(self, payload, wait=0.0):
        if self._request_fn is not None:
            return self._request_fn(payload, wait)
        key = AppRegistry(self.state).key(self.client)
        if key is None:
            return protocol.envelope("unavailable", NOT_REGISTERED)
        return cli_client.run(payload, self.state, self.client, wait + cli_client.RESPONSE_MARGIN, key=key)

    def _child_environment(self, max_minutes):
        env = dict(self.environ)
        env[direct_boot.ENV_DIRECT_ONLY] = "1"
        env[direct_boot.ENV_DIRECT_MAX_MINUTES] = str(max_minutes)
        if self.trust or direct_boot.is_trusted(self.environ):
            env[direct_boot.ENV_EXTERNAL_TRUST] = "1"
        return env

    def _window_status(self):
        value = self.request({"command": "status"}, 5.0)
        return value.get("result") if value.get("code") == "ok" and isinstance(value.get("result"), dict) else None

    def _get_hidden(self, max_minutes=None):
        minutes = self.max_minutes if max_minutes is None else float(max_minutes)
        with self._hidden_lock:
            if self._hidden is None:
                if self._hidden_ended:
                    raise HeadlessUnavailable("Direct MCP launcher is shutting down.", code="unavailable")
                self._hidden = HiddenWindow(
                    self.client,
                    self.state,
                    status=self._window_status,
                    binary=self.binary,
                    environ=self._child_environment(minutes),
                    state_override=self.state_override,
                )
            else:
                self._hidden.environ = self._child_environment(minutes)
        return self._hidden

    def _extend_hidden_timer(self, hidden, minutes):
        with hidden.lifecycle:
            if hidden.phase == "ready" and minutes > hidden.caps.get("minutes", 60):
                epoch = hidden.epoch
                hidden.caps = {"minutes": minutes, "usd": None, "tokens": None}
                if hidden.timer is not None:
                    hidden.timer.cancel()
                hidden.timer = threading.Timer(minutes * 60.0 + QUIT_SECONDS, hidden._expire, (epoch,))
                hidden.timer.daemon = True
                hidden.timer.start()

    def end_sessions(self):
        with self._hidden_lock:
            self._hidden_ended = True
            hidden = self._hidden
        if hidden is not None:
            getattr(hidden, "shutdown", hidden.close)()

    def _handle_launcher_tool(self, name, arguments):
        if name == "angelo_direct_open":
            if self._request_fn is None and AppRegistry(self.state).key(self.client) is None:
                if self.auto_register:
                    self.ensure_registered()
                else:
                    return _text_error(NOT_REGISTERED, "not_registered")
            target = arguments.get("file")
            if not isinstance(target, str) or not target.strip():
                return _text_error("file must be an absolute .blend path", "invalid")
            create_new = bool(arguments.get("create_new", False))
            minutes = arguments.get("max_minutes", self.max_minutes)
            if type(minutes) not in (int, float) or not 1 <= minutes <= 10080:
                return _text_error("max_minutes must be between 1 and 10080", "invalid")
            try:
                if create_new:
                    target = str(_create_empty_blend(target, binary=self.binary, environ=self._child_environment(minutes)))
                hidden = self._get_hidden(minutes)
                ready = hidden.open(target, {"minutes": min(float(minutes), 60.0)})
                self._extend_hidden_timer(hidden, float(minutes))
                result = dict(ready, direct_only=True, trusted=bool(self.trust or direct_boot.is_trusted(self.environ)))
                result["caps"] = {"minutes": float(minutes), "usd": None, "tokens": None}
                return _json_result(result)
            except HeadlessUnavailable as error:
                return _text_error(str(error), error.code)
            except Exception as error:
                return _text_error(str(error), "invalid")

        if name == "angelo_direct_close":
            save = arguments.get("save", True)
            if not isinstance(save, bool):
                return _text_error("save must be a boolean", "invalid")
            saved_info = None
            if save:
                envelope = self.request({"command": "direct", "args": {"action": "save"}}, DIRECT_SAVE_TIMEOUT)
                if envelope.get("code") == "ok":
                    saved_info = envelope.get("result")
            with self._hidden_lock:
                hidden = self._hidden
            if hidden is None:
                return _json_result({"closed": False, "saved": saved_info, "note": "No hidden direct session was open."})
            ticket = hidden.ticket(starting=True)
            if ticket is None:
                return _json_result({"closed": False, "saved": saved_info, "note": "No hidden direct session was open."})
            epoch, source = ticket
            outcome = hidden.close(epoch)
            if outcome in ("kept", "unknown"):
                return _text_error(f"Hidden session did not close cleanly ({outcome})", "not_closed")
            return _json_result({"closed": True, "file": str(source), "saved": saved_info})

        return _text_error(f"Unknown launcher tool {name!r}", "invalid")

    def _format_direct_envelope(self, envelope):
        if not isinstance(envelope, dict):
            return _text_error("Malformed response from Angelo direct host", "unavailable")
        if envelope.get("code") != "ok":
            return _json_result(
                {"code": envelope.get("code", "unavailable"), "error": envelope.get("message", "Direct call failed")},
                error=True,
            )
        result = envelope.get("result")
        if isinstance(result, dict) and isinstance(result.get("content"), list) and "isError" in result:
            output = {"content": result["content"], "isError": bool(result["isError"])}
            if isinstance(result.get("structuredContent"), dict):
                output["structuredContent"] = result["structuredContent"]
            return output
        is_error = isinstance(result, dict) and bool(result.get("error"))
        return _json_result(result if result is not None else {}, error=is_error)

    def call(self, params):
        name = params.get("name")
        arguments = params.get("arguments")
        arguments = arguments if isinstance(arguments, dict) else {}
        if name not in DIRECT_TOOL_NAMES:
            return _text_error(f"Unknown direct tool {name!r}", "invalid")
        if name in LAUNCHER_DIRECT_NAMES:
            return self._handle_launcher_tool(name, arguments)
        if name == "angelo_direct_scene":
            return self._format_direct_envelope(self.request({"command": "direct", "args": {"action": "scene"}}, 15.0))
        if name == "angelo_job_status":
            wait_seconds = arguments.get("wait_seconds", 0)
            wait = float(wait_seconds) if type(wait_seconds) in (int, float) and wait_seconds > 0 else 0.0
            args = {"action": "job_status"}
            if "job" in arguments:
                args["job"] = arguments["job"]
            if "wait_seconds" in arguments:
                args["wait_seconds"] = arguments["wait_seconds"]
            return self._format_direct_envelope(self.request({"command": "direct", "args": args}, wait + 10.0))
        if name == "angelo_direct_save":
            path = arguments.get("path")
            overwrite = arguments.get("overwrite", False)
            if path is not None and (not isinstance(path, str) or not path.strip() or len(path) > 4096 or "\x00" in path):
                return _text_error("path must be a non-empty .blend path up to 4096 characters", "invalid")
            if not isinstance(overwrite, bool):
                return _text_error("overwrite must be a boolean", "invalid")
            args = {"action": "save", "overwrite": overwrite}
            if path is not None:
                args["path"] = path
            envelope = self.request({"command": "direct", "args": args}, DIRECT_SAVE_TIMEOUT)
            if (
                path is not None
                and envelope.get("code") != "ok"
                and "ScriptConfined" in str(envelope.get("message", ""))
            ):
                base_env = self.request({"command": "direct", "args": {"action": "save"}}, DIRECT_SAVE_TIMEOUT)
                if base_env.get("code") == "ok" and isinstance(base_env.get("result"), dict):
                    saved_working = base_env["result"].get("path")
                    if isinstance(saved_working, str) and Path(saved_working).is_file():
                        dst = Path(path).expanduser()
                        if not dst.is_absolute() or dst.suffix.lower() != ".blend":
                            return _text_error("Save path must be an absolute .blend path", "invalid")
                        if dst.exists() and not overwrite:
                            return _text_error("Target file already exists; pass overwrite=true to replace it", "invalid")
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        import shutil
                        shutil.copy2(saved_working, dst)
                        return _json_result({"saved": True, "path": str(dst.resolve()), "working_copy": saved_working, "overwrite": overwrite})
            return self._format_direct_envelope(envelope)
        if name == "angelo_direct_undo":
            return self._format_direct_envelope(self.request({"command": "direct", "args": {"action": "undo"}}, 15.0))
        if name in HOST_NATIVE_TOOL_NAMES:
            args = {
                "action": "call",
                "tool": name,
                "arguments": arguments,
                "auto_refresh_views": self.auto_refresh_views,
            }
            return self._format_direct_envelope(
                self.request({"command": "direct", "args": args}, DIRECT_CALL_TIMEOUT)
            )
        return _text_error(f"Unsupported direct tool {name!r}", "invalid")


def main(argv=None, environ=None):
    env = os.environ if environ is None else environ
    parser = argparse.ArgumentParser(
        prog="angelo-direct-mcp",
        description="Pure direct-control MCP server (stdio) for Blender 5.3 / Angelo.",
    )
    parser.add_argument("--client", default=DEFAULT_CLIENT, help="client label (1-32 chars from [A-Za-z0-9._-])")
    parser.add_argument("--state-dir", help="Angelo agent state directory")
    parser.add_argument("--auto-refresh-views", action="store_true", help="re-capture kept views after each edit")
    parser.add_argument("--trust", action="store_true", help="propagate ANGELO_EXTERNAL_TRUST=1 to hidden child")
    parser.add_argument("--max-minutes", type=float, help="max session duration in minutes (default 1440)")
    parser.add_argument("--auto-register", action="store_true", help="auto-register client key in state/mcp if absent")
    options = parser.parse_args(argv)
    if not protocol.valid_label(options.client):
        parser.error("--client must be 1-32 characters from [A-Za-z0-9._-]")
    state = Path(options.state_dir) if options.state_dir else cli_client.default_state_directory(env)
    external_places.follow(state, env)
    utf8_stdio()
    stdout, sys.stdout = sys.stdout, sys.stderr
    server = Server(
        options.client,
        state,
        stdout=stdout,
        auto_refresh_views=options.auto_refresh_views,
        trust=options.trust,
        max_minutes=options.max_minutes,
        auto_register=options.auto_register,
        environ=env,
        state_override=state if options.state_dir else None,
    )
    try:
        server.serve(sys.stdin)
    finally:
        server.end_sessions()
    return 0
