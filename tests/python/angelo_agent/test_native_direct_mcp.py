# SPDX-FileCopyrightText: 2026 Hyperbond Studio Pte. Ltd.
# SPDX-License-Identifier: GPL-2.0-or-later

import suite_isolation  # noqa: F401

import base64
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts/addons_core"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import angelo_guard_twin  # noqa: E402
from angelo_agent import (
    codex_opening,
    direct_boot,
    direct_executor,
    direct_host,
    direct_mcp,
    direct_mcp_tools,
    direct_service,
    grant_authority,
    headless_window_app,
    job_manager,
    job_store,
    saved_keys_ui,
    worker_news,
)
from angelo_agent.controller import Controller, ToolDispatchBudget
from angelo_agent.external_cli import ClientInfo, Peer
from angelo_agent.external_clients import NEVER_FOR_APPS, AppRegistry
from angelo_agent.external_host import ExternalHost
from angelo_agent.external_mcp_tools import AGENT_NAMES
from angelo_agent.external_service import RequestService
from angelo_agent.sessions import SessionCollection

LONG_CUBE = "scn:0123456789abcdef0123456789abcdef:101"
LONG_SCENE = "scn:abcdef0123456789abcdef0123456789:1"
REV_A = "11111111" + "a" * 56
REV_B = "22222222" + "b" * 56
SCENE_REV = "33333333" + "c" * 56
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


def _make_peer():
    return Peer(os.geteuid() if hasattr(os, "geteuid") else 0, os.getpid(), True)


class FakeNativeJob:
    is_program_job = True

    def __init__(self, executor, arguments, invocation_id):
        self.id = "stage-1"
        self.executor = executor
        self.program = arguments
        self.invocation_id = invocation_id
        self.binding = {"originals": {}}
        self.ready_to_commit = True
        self.closed = False
        self.result = None
        self.stage = None

    def step(self):
        return {"status": "ready", "final": False, "scene_changed": False}

    def commit(self, before_apply=None):
        if callable(before_apply):
            before_apply()
        self.closed = True
        self.result = self.executor.execute("angelo_scene_program", self.program)
        return self.result

    def cancel(self):
        self.closed = True
        return {"scene_changed": False}


class FakeDirectExecutor:
    native_job_tools = ("angelo_scene_program",)

    def __init__(self, state):
        self.state = state
        self.studio_context = None
        self.observation_store = None
        self.calls = []
        self.live_revisions = {LONG_CUBE: REV_A}

    def start_native_job(self, name, arguments, invocation_id=None):
        return FakeNativeJob(self, arguments, invocation_id)

    def precondition(self, name, arguments):
        if name == "angelo_scene_program":
            for entry in arguments.get("write_set") or ():
                handle = entry.get("handle")
                expected = entry.get("revision")
                actual = self.live_revisions.get(handle)
                if actual is not None and actual != expected:
                    from angelo_agent.refusal_codes import RefusalError
                    raise RefusalError(
                        f"Object {handle} changed externally (expected {expected[:8]}, live {actual[:8]})",
                        code="STALE_REVISION",
                    )
        return {"name": name}

    def execute(self, name, arguments):
        self.calls.append((name, arguments))
        if name == "angelo_scene_program":
            self.live_revisions[LONG_CUBE] = REV_B
            return {
                "success": True,
                "changes": {"added": [], "removed": [], "modified": [{"name": "Cube", "fields": ["location"]}]},
                "checks": [],
                "operation_results": [{"index": 0, "kind": "transform", "status": "applied"}],
                "live_revisions": {
                    "status": "COMMITTED",
                    "objects": [
                        {
                            "handle": LONG_CUBE,
                            "name": "Cube",
                            "object_revision": REV_B,
                            "bounds": {"min": [0, 0, 0], "max": [2, 2, 2]},
                            "vertices": 8,
                            "faces": 6,
                        }
                    ],
                },
            }
        if name == "angelo_scene_settings":
            return {
                "handle": LONG_SCENE,
                "name": "Scene",
                "revision": SCENE_REV,
                "values": {"render.engine": "BLENDER_EEVEE"},
                "read_only": True,
            }
        if name == "angelo_job_start":
            return {"job": "j1", "kind": arguments.get("kind", "RETOPOLOGY"), "status": "running", "progress": 0.1}
        if name == "angelo_execute_python":
            return {"success": True, "result": {"executed": True}, "output": "", "undo": {"undoable": True}}
        if name == "angelo_view":
            ref_dir = self.observation_store.directory
            ref_dir.mkdir(parents=True, exist_ok=True)
            img_id = str(uuid.uuid4())
            img_path = ref_dir / f"{img_id}.png"
            img_path.write_bytes(PNG_1X1)
            return {
                "success": True,
                "views": [
                    {
                        "id": img_id,
                        "kind": "image",
                        "mime": "image/png",
                        "view": "FRONT",
                        "path": str(img_path),
                        "name": "Front",
                    }
                ],
                "timing": {"capture_wall_ms": 12},
            }
        return {"success": True, "tool": name}


class FakeDirectEnvironment:
    def __init__(self, state, executor=None):
        self.state = state
        self.document = ("doc-a", 1)
        self.requested = False
        self._controllers = {}
        self._sessions = SessionCollection(state)
        self.executor = executor or FakeDirectExecutor(state)

    def state_directory(self):
        return self.state

    def document_key(self):
        return self.document

    def controllers(self):
        return self._controllers

    def sessions(self):
        return self._sessions

    def access_requested(self):
        return self.requested

    def make_controller(self, session_id):
        controller = Controller(self.state, session_id=session_id)
        controller.set_document(self.document)
        return controller

    def describe(self):
        return {"blender_version": "5.3.0", "addon_version": "0.1.0"}

    def private_roots(self):
        return [(self.state, "<angelo-state>")]

    def scene(self, _controller):
        return {
            "scene": "Scene",
            "mode": "OBJECT",
            "scene_settings": {"handle": LONG_SCENE, "revision": SCENE_REV},
            "objects": [
                {
                    "handle": LONG_CUBE,
                    "name": "Cube",
                    "type": "MESH",
                    "object_revision": self.executor.live_revisions[LONG_CUBE],
                }
            ],
        }


class DirectCatalogTests(unittest.TestCase):
    def test_catalog_purity_descriptions_and_codex_safe_instructions(self):
        catalog = direct_mcp_tools.direct_tools_catalog()
        instructions = catalog["instructions"]
        tools = catalog["tools"]
        names = {tool["name"] for tool in tools}

        self.assertLess(len(instructions.encode("utf-8")), 1800)
        self.assertEqual(names & AGENT_NAMES, set(), "chat agent tools must not leak into direct catalog")
        self.assertEqual(names & NEVER_FOR_APPS, set(), "NEVER_FOR_APPS tools must not leak into direct catalog")
        for required in (
            "angelo_direct_scene",
            "angelo_job_status",
            "angelo_direct_open",
            "angelo_direct_save",
            "angelo_direct_close",
            "angelo_scene_program",
            "angelo_apply_recipe",
            "angelo_job_start",
            "angelo_job_cancel",
            "angelo_view",
            "angelo_execute_python",
            "angelo_agent_capabilities",
        ):
            self.assertIn(required, names)

        for tool in tools:
            with self.subTest(tool=tool["name"]):
                self.assertIsInstance(tool.get("description"), str)
                self.assertTrue(tool["description"].strip())
                self.assertIsInstance(tool.get("inputSchema"), dict)
                self.assertEqual(tool["inputSchema"].get("type"), "object")
                self.assertIsInstance(tool.get("annotations"), dict)


class DirectBootTests(unittest.TestCase):
    def tearDown(self):
        direct_boot.restore_for_tests()

    def test_configure_before_ui_suppresses_llm_hooks_and_widens_direct_caps(self):
        orig_saved = saved_keys_ui.start
        orig_codex = codex_opening.prepare
        orig_access = headless_window_app._access_on
        orig_caps = headless_window_app.caps

        fake_prewarm = types.ModuleType("angelo_agent.prewarm_ui")
        fake_prewarm.pump = lambda _ui: "ran"
        sys.modules["angelo_agent.prewarm_ui"] = fake_prewarm
        self.addCleanup(sys.modules.pop, "angelo_agent.prewarm_ui", None)

        fake_team = types.ModuleType("angelo_agent.team_account_ui")
        fake_team.start = lambda *_a, **_kw: True
        fake_team.pump = lambda *_a, **_kw: "ran"
        sys.modules["angelo_agent.team_account_ui"] = fake_team
        self.addCleanup(sys.modules.pop, "angelo_agent.team_account_ui", None)

        fake_update = types.ModuleType("angelo_agent.update_ui")
        fake_update.enabled = lambda: True
        fake_update.start_check = lambda manual=False: True
        sys.modules["angelo_agent.update_ui"] = fake_update
        self.addCleanup(sys.modules.pop, "angelo_agent.update_ui", None)

        env = {"ANGELO_DIRECT_ONLY": "1", "ANGELO_DIRECT_MAX_MINUTES": "720"}
        self.assertTrue(direct_boot.configure_before_ui(env))
        self.assertIsNot(saved_keys_ui.start, orig_saved)
        self.assertIsNot(codex_opening.prepare, orig_codex)
        self.assertIsNot(headless_window_app._access_on, orig_access)
        self.assertIsNot(headless_window_app.caps, orig_caps)

        self.assertFalse(saved_keys_ui.start(None, background=False))
        self.assertFalse(fake_team.start(None, background=False))
        self.assertIsNone(fake_team.pump(None))
        self.assertIsNone(fake_prewarm.pump(None))
        self.assertIsNone(codex_opening.prepare(None))
        self.assertFalse(fake_update.enabled())
        self.assertFalse(fake_update.start_check(manual=True))
        self.assertTrue(headless_window_app._access_on(None))
        self.assertEqual(headless_window_app.caps(env), {"minutes": 720.0, "usd": None, "tokens": None})

        direct_boot.restore_for_tests()
        self.assertIs(saved_keys_ui.start, orig_saved)
        self.assertIs(headless_window_app._access_on, orig_access)

    def test_external_host_wanted_allows_direct_only_without_pref_toggle(self):
        root = Path(tempfile.mkdtemp(prefix="direct-wanted-"))
        self.addCleanup(shutil.rmtree, root, True)
        env = FakeDirectEnvironment(str(root / "state"))
        env.requested = False
        host_off = ExternalHost(env, environ={}, runtime_directory=root / "run")
        self.assertEqual(host_off.wanted(), (False, "Off"))
        host_direct = ExternalHost(env, environ={"ANGELO_DIRECT_ONLY": "1"}, runtime_directory=root / "run")
        self.assertEqual(host_direct.wanted(), (True, ""))


class DirectExecutionTests(unittest.TestCase):
    def setUp(self):
        angelo_guard_twin.reset()
        angelo_guard_twin.strict_for(self)
        self.root = Path(tempfile.mkdtemp(prefix="direct-exec-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.state = str(self.root / "state")
        self.executor = FakeDirectExecutor(self.state)
        self.env = FakeDirectEnvironment(self.state, executor=self.executor)
        self.addCleanup(lambda: [c.close() for c in self.env._controllers.values()])
        self.addCleanup(angelo_guard_twin.reset)

    def _run_with_pump(self, host, fn):
        stop = threading.Event()
        result_box = []
        error_box = []

        def worker():
            try:
                result_box.append(fn())
            except BaseException as exc:
                error_box.append(exc)
            finally:
                stop.set()

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10.0
        while not stop.is_set() and time.monotonic() < deadline:
            direct_host.pump(host)
            for controller in list(self.env._controllers.values()):
                controller.pump_events()
                controller.pump_tools(
                    self.executor,
                    self.env.document_key(),
                    apply_mutation=lambda call, c=controller: grant_authority.automatic(
                        lambda: c.approve_tool(call, self.executor, self.env.document_key())
                        or c.execute_tool(call, self.executor, self.env.document_key())
                    ),
                    commit_mutation=lambda call, c=controller: c.commit_native_job(
                        call, self.executor, self.env.document_key()
                    ),
                    budget=ToolDispatchBudget(seconds=0.05, max_admissions=8, max_executions=4),
                )
            time.sleep(0.005)
        thread.join(timeout=2.0)
        if error_box:
            raise error_box[0]
        self.assertTrue(result_box, "worker did not finish before deadline")
        return result_box[0]

    def test_session_isolation_document_rotation_auto_bind_and_stale_revision(self):
        host = ExternalHost(self.env, environ={"ANGELO_DIRECT_ONLY": "1", "ANGELO_EXTERNAL_TRUST": "1"})
        self.addCleanup(lambda: direct_host.close(host))

        session_a = direct_host.get_or_open_session(host, "client-a")
        session_b = direct_host.get_or_open_session(host, "client-b")
        self.assertIsNot(session_a.controller, session_b.controller)
        self.assertIsNot(session_a.identifiers, session_b.identifiers)

        obs_a = direct_executor.run_scene_observation(session_a, self.env)
        cube_handle = obs_a["objects"][0]["handle"]
        self.assertTrue(cube_handle.startswith("o"), cube_handle)
        self.assertEqual(obs_a["objects"][0]["object_revision"], REV_A[:8])
        self.assertEqual(getattr(session_a.identifiers, "scene_handle", None), LONG_SCENE)
        self.assertIn("scene_handle", obs_a)

        with self.assertRaises(ValueError):
            session_b.controller.resolve_call(
                "angelo_scene_program",
                {"mode": "APPLY", "operations": [{"kind": "transform", "target": cube_handle, "parameters": {"location": [1, 0, 0]}}]},
            )

        ok_resp = self._run_with_pump(
            host,
            lambda: direct_executor.execute_direct_call(
                session_a,
                "angelo_scene_program",
                {"mode": "APPLY", "operations": [{"kind": "transform", "target": cube_handle, "parameters": {"location": [1, 2, 3]}}]},
            ),
        )
        self.assertFalse(ok_resp["isError"], ok_resp)
        self.assertEqual(self.executor.calls[-1][0], "angelo_scene_program")
        self.assertEqual(
            self.executor.calls[-1][1]["write_set"],
            [{"handle": LONG_CUBE, "revision": REV_A}],
        )

        self.executor.live_revisions[LONG_CUBE] = "99999999" + "f" * 56
        stale_resp = self._run_with_pump(
            host,
            lambda: direct_executor.execute_direct_call(
                session_a,
                "angelo_scene_program",
                {"mode": "APPLY", "operations": [{"kind": "transform", "target": cube_handle, "parameters": {"location": [4, 5, 6]}}]},
            ),
        )
        self.assertTrue(stale_resp["isError"])
        self.assertEqual(stale_resp["structuredContent"].get("error_code"), "STALE_REVISION")

        self.env.document = ("doc-b", 2)
        rotated = direct_host.get_or_open_session(host, "client-a")
        self.assertIsNot(rotated, session_a)
        self.assertTrue(session_a.closed)
        with self.assertRaises(ValueError):
            rotated.controller.resolve_call(
                "angelo_scene_program",
                {"mode": "APPLY", "operations": [{"kind": "transform", "target": cube_handle, "parameters": {"location": [0, 0, 0]}}]},
            )

    def test_scene_settings_feeds_scene_binding_observe(self):
        host = ExternalHost(self.env, environ={"ANGELO_DIRECT_ONLY": "1", "ANGELO_EXTERNAL_TRUST": "1"})
        self.addCleanup(lambda: direct_host.close(host))
        session = direct_host.get_or_open_session(host, "settings-client")
        self.assertIsNone(getattr(session.identifiers, "scene_handle", None))

        resp = self._run_with_pump(
            host,
            lambda: direct_executor.execute_direct_call(session, "angelo_scene_settings", {}),
        )
        self.assertFalse(resp["isError"], resp)
        self.assertEqual(getattr(session.identifiers, "scene_handle", None), LONG_SCENE)

    def test_trusted_writes_c_ledger_and_approves_jobs_and_scripts_while_untrusted_blocks(self):
        host_trusted = ExternalHost(self.env, environ={"ANGELO_DIRECT_ONLY": "1", "ANGELO_EXTERNAL_TRUST": "1"})
        self.addCleanup(lambda: direct_host.close(host_trusted))
        session = direct_host.get_or_open_session(host_trusted, "trusted-client")
        chat_id = session.controller.state["id"]
        self.assertTrue(grant_authority.chat_in_auto(chat_id))

        obs = direct_executor.run_scene_observation(session, self.env)
        cube_handle = obs["objects"][0]["handle"]

        job_resp = self._run_with_pump(
            host_trusted,
            lambda: direct_executor.execute_direct_call(
                session,
                "angelo_job_start",
                {"kind": "RETOPOLOGY", "target": cube_handle, "faces": 2000},
            ),
        )
        self.assertFalse(job_resp["isError"], job_resp)

        code = "result = {'ok': 42}"
        script_resp = self._run_with_pump(
            host_trusted,
            lambda: direct_executor.execute_direct_call(
                session,
                "angelo_execute_python",
                {"description": "Return ok", "code": code},
            ),
        )
        self.assertFalse(script_resp["isError"], script_resp)

        ledger_calls = angelo_guard_twin._ledger[grant_authority.APPROVED_CALLS][1]
        ledger_scripts = angelo_guard_twin._ledger[grant_authority.APPROVED_SCRIPTS][1]
        self.assertTrue(any(k.startswith(chat_id + "/") for k in ledger_calls))
        self.assertTrue(
            any(k.startswith(chat_id + "/") and v == grant_authority.text_digest(code) for k, v in ledger_scripts.items())
        )
        for key in ledger_scripts:
            self.assertNotIn("external-call/", key)

        angelo_guard_twin.reset()
        host_untrusted = ExternalHost(self.env, environ={"ANGELO_DIRECT_ONLY": "1"})
        self.addCleanup(lambda: direct_host.close(host_untrusted))
        untrusted = direct_host.get_or_open_session(host_untrusted, "untrusted-client")
        untrusted_id = untrusted.controller.state["id"]
        self.assertFalse(grant_authority.chat_in_auto(untrusted_id))

        done = threading.Event()
        untrusted.context.request_tool(
            "dir-untrusted-1",
            "angelo_execute_python",
            {"description": "Should wait", "code": "result = 1"},
            lambda _r: done.set(),
        )
        untrusted.controller.pump_tools(
            self.executor,
            self.env.document_key(),
            apply_mutation=lambda call: None,
            budget=ToolDispatchBudget(seconds=0.05, max_admissions=4, max_executions=2),
        )
        self.assertEqual(direct_host.pump(host_untrusted), 0)
        self.assertFalse(done.is_set())
        self.assertEqual(len(untrusted.controller.pending), 1)
        self.assertEqual(angelo_guard_twin._ledger[grant_authority.APPROVED_SCRIPTS][1], {})

    def test_validation_rejection_returns_exact_schemas_with_zero_mutations(self):
        host = ExternalHost(self.env, environ={"ANGELO_DIRECT_ONLY": "1", "ANGELO_EXTERNAL_TRUST": "1"})
        self.addCleanup(lambda: direct_host.close(host))
        session = direct_host.get_or_open_session(host, "val-client")

        bad_prog = direct_executor.execute_direct_call(session, "angelo_scene_program", {"bogus": 1})
        self.assertTrue(bad_prog["isError"])
        self.assertEqual(bad_prog["structuredContent"]["error_code"], "VALIDATION")
        self.assertFalse(bad_prog["structuredContent"]["scene_changed"])
        self.assertIn("PROGRAM", bad_prog["structuredContent"].get("exact_schemas", {}))

        bad_view = direct_executor.execute_direct_call(session, "angelo_view", {"views": ["NOT_A_VIEW"]})
        self.assertTrue(bad_view["isError"])
        self.assertEqual(bad_view["structuredContent"]["error_code"], "VALIDATION")
        self.assertIn("TOOLS", bad_view["structuredContent"].get("exact_schemas", {}))

        bad_recipe = direct_executor.execute_direct_call(
            session,
            "angelo_apply_recipe",
            {"recipe": "bevel-and-shade", "target": "o1", "parameters": {"segments": 999}},
        )
        self.assertTrue(bad_recipe["isError"])
        self.assertEqual(bad_recipe["structuredContent"]["error_code"], "VALIDATION")
        self.assertIn("RECIPES", bad_recipe["structuredContent"].get("exact_schemas", {}))

        self.assertEqual(self.executor.calls, [])

    def test_worker_news_carry_is_stripped_and_acknowledged(self):
        host = ExternalHost(self.env, environ={"ANGELO_DIRECT_ONLY": "1", "ANGELO_EXTERNAL_TRUST": "1"})
        self.addCleanup(lambda: direct_host.close(host))
        session = direct_host.get_or_open_session(host, "news-client")

        acknowledged = []
        orig_call = direct_executor.DirectRequest.call
        orig_ack = worker_news.acknowledge

        def fake_call(self_req, name, arguments, ticket=None):
            return {
                "content": [{"type": "text", "text": json.dumps({"ok": True})}],
                "isError": False,
                worker_news.CARRY: ("lead-1", {("w-1", 1)}, set()),
            }

        direct_executor.DirectRequest.call = fake_call
        worker_news.acknowledge = lambda pending: acknowledged.append(pending)
        try:
            resp = direct_executor.execute_direct_call(session, "angelo_inspect_scene", {})
        finally:
            direct_executor.DirectRequest.call = orig_call
            worker_news.acknowledge = orig_ack

        self.assertNotIn(worker_news.CARRY, resp)
        self.assertEqual(acknowledged, [("lead-1", {("w-1", 1)}, set())])

    def test_job_status_returns_structured_progress_and_outputs(self):
        store = job_store.JobStore(self.state)
        record = job_store.new_record(
            "j1",
            "sess-1",
            "call-1",
            {"kind": "RETOPOLOGY", "object": "Cube", "faces": 2000},
            now=100.0,
        )
        record["status"] = "done"
        record["started"] = 101.0
        record["ended"] = 104.5
        record["progress"] = 1.0
        record["detail"] = {"output_path": str(self.root / "cube_retopo.blend")}
        record["receipt"] = {"outputs": [{"file": "cube_retopo.blend"}]}
        store.add(record)

        mgr = job_manager.JobManager(store)
        prev = job_manager.shared()
        job_manager.install(mgr)
        self.addCleanup(job_manager.install, prev)

        status = direct_executor.run_job_status(self.state, "j1", "sess-1")
        self.assertEqual(status["job"], "j1")
        self.assertEqual(status["kind"], "RETOPOLOGY")
        self.assertEqual(status["status"], "done")
        self.assertEqual(status["progress"], 1.0)
        self.assertEqual(status["elapsed_seconds"], 3.5)
        self.assertIn("cube_retopo.blend", status["outputs"])
        self.assertIsNone(status["error"])


class DirectMcpServerTests(unittest.TestCase):
    def setUp(self):
        angelo_guard_twin.reset()
        angelo_guard_twin.strict_for(self)
        self.root = Path(tempfile.mkdtemp(prefix="direct-mcp-e2e-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.state = str(self.root / "state")
        self.executor = FakeDirectExecutor(self.state)
        self.env = FakeDirectEnvironment(self.state, executor=self.executor)
        self.host = ExternalHost(
            self.env,
            environ={"ANGELO_DIRECT_ONLY": "1", "ANGELO_EXTERNAL_TRUST": "1"},
            runtime_directory=self.root / "run",
        )
        self.registry = AppRegistry(self.state)
        self.client_label = self.registry.connect("other", name="direct-test")
        self.host.reload_apps(force=True)
        self.service = RequestService(lambda: self.host._snapshot, main_thread_timeout=2.0)
        self.service.direct_call_timeout = 10.0
        self.host.service = self.service
        self.host.publish()
        self.addCleanup(lambda: direct_host.close(self.host))
        self.addCleanup(lambda: [c.close() for c in self.env._controllers.values()])
        self.addCleanup(angelo_guard_twin.reset)

        self._stop_pump = threading.Event()
        self._pump_thread = threading.Thread(target=self._pump_loop, daemon=True)
        self._pump_thread.start()
        self.addCleanup(self._stop_pump_loop)

    def _stop_pump_loop(self):
        self._stop_pump.set()
        self._pump_thread.join(timeout=2.0)

    def _pump_loop(self):
        while not self._stop_pump.is_set():
            self.host.drain()
            direct_host.pump(self.host)
            for controller in list(self.env._controllers.values()):
                controller.pump_events()
                controller.pump_tools(
                    self.executor,
                    self.env.document_key(),
                    apply_mutation=lambda call, c=controller: grant_authority.automatic(
                        lambda: c.approve_tool(call, self.executor, self.env.document_key())
                        or c.execute_tool(call, self.executor, self.env.document_key())
                    ),
                    commit_mutation=lambda call, c=controller: c.commit_native_job(
                        call, self.executor, self.env.document_key()
                    ),
                    budget=ToolDispatchBudget(seconds=0.05, max_admissions=8, max_executions=4),
                )
            time.sleep(0.005)

    def test_direct_service_refuses_unauthenticated_non_app_client(self):
        non_app = ClientInfo("plain-cli", _make_peer(), False)
        envelope = self.service.handle({"command": "direct", "args": {"action": "scene"}}, non_app)
        self.assertEqual(envelope["code"], "refused")

    def test_jsonrpc_handshake_tools_list_scene_program_and_image_view(self):
        from angelo_agent.external_cli import key_id

        app_key = self.registry.key(self.client_label)
        app_client = ClientInfo(self.client_label, _make_peer(), True, key=key_id(app_key))
        out = io.StringIO()
        server = direct_mcp.Server(
            self.client_label,
            self.state,
            stdout=out,
            request_fn=lambda payload, _wait: self.service.handle(payload, app_client),
        )

        server.dispatch({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        server.dispatch({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        scene_res = server.call({"name": "angelo_direct_scene", "arguments": {}})
        self.assertFalse(scene_res["isError"], scene_res)
        cube_handle = scene_res["structuredContent"]["objects"][0]["handle"]
        self.assertTrue(cube_handle.startswith("o"), cube_handle)

        prog_res = server.call(
            {
                "name": "angelo_scene_program",
                "arguments": {
                    "mode": "APPLY",
                    "operations": [{"kind": "transform", "target": cube_handle, "parameters": {"location": [1, 2, 3]}}],
                },
            }
        )
        self.assertFalse(prog_res["isError"], prog_res)
        self.assertIn("live_revisions", prog_res["structuredContent"])

        view_res = server.call({"name": "angelo_view", "arguments": {"views": ["FRONT"]}})
        self.assertFalse(view_res["isError"], view_res)
        types_present = {block["type"] for block in view_res["content"]}
        self.assertIn("text", types_present)
        self.assertIn("image", types_present)

        store = job_store.JobStore(self.state)
        record = job_store.new_record(
            "j7",
            "direct-sess",
            "call-7",
            {"kind": "UV_LAYOUT", "target": LONG_CUBE},
            now=time.time(),
        )
        record["status"] = "running"
        record["started"] = time.time()
        record["progress"] = 0.2
        store.add(record)
        mgr = job_manager.JobManager(store)
        prev = job_manager.shared()
        job_manager.install(mgr)
        self.addCleanup(job_manager.install, prev)

        def finish_job():
            time.sleep(0.15)
            record["status"] = "done"
            record["progress"] = 1.0
            record["ended"] = time.time()
            record["receipt"] = {"outputs": [{"file": "uv_done.png"}]}

        threading.Thread(target=finish_job, daemon=True).start()
        t0 = time.monotonic()
        job_res = server.call({"name": "angelo_job_status", "arguments": {"job": "j7", "wait_seconds": 3}})
        elapsed = time.monotonic() - t0
        self.assertFalse(job_res["isError"], job_res)
        self.assertEqual(job_res["structuredContent"]["status"], "done")
        self.assertIn("uv_done.png", job_res["structuredContent"]["outputs"])
        self.assertLess(elapsed, 2.0)

        lines = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertLess(len(lines[0]["result"]["instructions"].encode("utf-8")), 1800)
        tool_names = {t["name"] for t in lines[1]["result"]["tools"]}
        self.assertIn("angelo_direct_scene", tool_names)
        self.assertNotIn("angelo_send", tool_names)


if __name__ == "__main__":
    unittest.main()
