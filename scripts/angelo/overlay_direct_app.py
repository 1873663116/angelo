#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Hyperbond Studio Pte. Ltd.
# SPDX-License-Identifier: GPL-2.0-or-later

import argparse
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path

BLENDER_SERIES = "5.3"
APPS = ("claude_code", "codex", "claude_desktop", "cursor", "vscode", "other")
APPROVAL_FLOORS = ("AUTO_BOUNDED", "ASK", "READ_ONLY")
LABEL_RE = re.compile(r"[A-Za-z0-9._-]{1,32}\Z")
HEX_KEY_RE = re.compile(r"[0-9a-f]{64}\Z")
DEFAULT_BASE_APP = (
    Path("C:/DevSpace/AngeloBase") if os.name == "nt" else Path("/Volumes/Cortisol/DevSpace/.angelo-cache/Angelo.app")
)
DEFAULT_TARGET_APP = (
    Path("C:/DevSpace/AngeloDirectApp")
    if os.name == "nt"
    else Path("/Volumes/Cortisol/DevSpace/.angelo-direct-app/Angelo.app")
)
CODEX_TOOL_TIMEOUT = 900
CODEX_STARTUP_TIMEOUT = 30


def _load_windows_private(repo_root: Path):
    if os.name != "nt":
        return None
    addons_core = str(repo_root / "scripts" / "addons_core")
    if addons_core not in sys.path:
        sys.path.insert(0, addons_core)
    from angelo_agent import windows_private
    return windows_private


def _app_layout(app_path: Path) -> tuple[str, Path, Path, Path]:
    mac_resources = app_path / "Contents" / "Resources" / BLENDER_SERIES
    if (mac_resources / "scripts").is_dir() or app_path.suffix == ".app":
        return (
            "macos",
            mac_resources / "scripts",
            mac_resources / "python" / "bin" / "python3.13",
            app_path / "Contents" / "MacOS" / "Angelo",
        )
    series_dir = app_path / BLENDER_SERIES
    if os.name == "nt" or (app_path / "Angelo.exe").is_file():
        return (
            "windows",
            series_dir / "scripts",
            series_dir / "python" / "bin" / "python.exe",
            app_path / "Angelo.exe",
        )
    exe = app_path / "angelo"
    if not exe.is_file() and (app_path / "Angelo").is_file():
        exe = app_path / "Angelo"
    return (
        "linux",
        series_dir / "scripts",
        series_dir / "python" / "bin" / "python3.13",
        exe,
    )


def _ensure_private_dir(path: Path, windows_private=None) -> None:
    if path.is_symlink():
        raise RuntimeError(f"Refusing symlink directory: {path}")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if windows_private is not None:
        windows_private.make_private(path)
    elif os.name != "nt":
        os.chmod(path, 0o700)


def _atomic_write_private(target: Path, content: str, encoding: str) -> None:
    if target.is_symlink():
        raise RuntimeError(f"Refusing symlink target: {target}")
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding=encoding) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _valid_private_key(path: Path, windows_private=None) -> bool:
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode):
            return False
        if windows_private is not None:
            if windows_private.link_or_reparse(info) or not windows_private.private(path):
                return False
        elif hasattr(os, "geteuid") and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077):
            return False
        return HEX_KEY_RE.fullmatch(path.read_text(encoding="ascii").strip()) is not None
    except (OSError, UnicodeDecodeError):
        return False


def _load_existing_apps(path: Path) -> dict[str, dict[str, object]]:
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return {}
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    apps = raw.get("apps") if isinstance(raw, dict) else None
    if not isinstance(apps, dict):
        return {}
    result: dict[str, dict[str, object]] = {}
    for name, record in apps.items():
        if not LABEL_RE.fullmatch(str(name)) or not isinstance(record, dict) or record.get("app") not in APPS:
            continue
        stamp = record.get("connected_at")
        entry: dict[str, object] = {"app": record["app"], "connected_at": stamp if isinstance(stamp, (int, float)) else None}
        if record.get("approval") in APPROVAL_FLOORS:
            entry["approval"] = record["approval"]
        if record.get("goal_ended") is True:
            entry["goal_ended"] = True
        result[name] = entry
    return result


def provision_client(
    state_dir: Path,
    client: str,
    app: str,
    rotate_key: bool,
    repo_root: Path | None = None,
) -> dict[str, object]:
    if not LABEL_RE.fullmatch(client):
        raise ValueError("Client label must be 1-32 characters from [A-Za-z0-9._-]")
    if app not in APPS:
        raise ValueError(f"Unsupported app kind: {app}")
    windows_private = _load_windows_private(repo_root or Path(__file__).resolve().parents[2])
    mcp_dir = state_dir / "mcp"
    keys_dir = mcp_dir / "keys"
    for directory in (state_dir, mcp_dir, keys_dir):
        _ensure_private_dir(directory, windows_private=windows_private)
    key_path = keys_dir / client
    key_created = rotate_key or not _valid_private_key(key_path, windows_private=windows_private)
    if key_created:
        _atomic_write_private(key_path, secrets.token_hex(32), "ascii")
    clients_path = mcp_dir / "clients.json"
    apps = _load_existing_apps(clients_path)
    previous = apps.get(client)
    if not (previous and previous.get("app") == app and not key_created and previous.get("connected_at") is not None):
        apps[client] = {"app": app, "connected_at": round(time.time())}
    _atomic_write_private(clients_path, json.dumps({"version": 1, "apps": apps}), "utf-8")
    return {"clients_json": str(clients_path), "key_path": str(key_path), "key_rotated": key_created}


def _unseal_macos_bundle(target_app: Path) -> None:
    if sys.platform != "darwin":
        return
    subprocess.run(["xattr", "-cr", str(target_app)], check=False)
    seal = target_app / "Contents" / "_CodeSignature"
    if seal.is_dir():
        shutil.rmtree(seal)
    executable = target_app / "Contents" / "MacOS" / "Angelo"
    if executable.is_file():
        subprocess.run(["codesign", "--force", "--sign", "-", str(executable)], check=True, capture_output=True)


def _copy_tree(base_resolved: Path, temp_app: Path, kind: str) -> None:
    if kind == "macos" and sys.platform == "darwin":
        subprocess.run(["cp", "-R", str(base_resolved), str(temp_app)], check=True)
        _unseal_macos_bundle(temp_app)
        return
    shutil.copytree(base_resolved, temp_app, symlinks=(os.name != "nt"))


def sync_bundle(base_app: Path, target_app: Path, refresh_base: bool) -> str:
    base_resolved, target_resolved = base_app.resolve(), target_app.resolve()
    if base_resolved == target_resolved:
        raise ValueError("target-app must differ from base-app")
    kind, base_scripts, _, _ = _app_layout(base_resolved)
    if not base_scripts.is_dir():
        raise FileNotFoundError(f"Invalid Angelo installation ({kind}): {base_app}")
    if not target_app.exists():
        target_app.parent.mkdir(parents=True, exist_ok=True)
        temp_app = target_app.parent / f".{target_app.name}.{uuid.uuid4().hex}.tmp"
        try:
            _copy_tree(base_resolved, temp_app, kind)
            temp_app.rename(target_app)
        except BaseException:
            shutil.rmtree(temp_app, ignore_errors=True)
            raise
        return "copied"
    if refresh_base:
        if kind == "macos" and sys.platform == "darwin":
            subprocess.run(["rsync", "-a", "--delete", f"{base_resolved}/", f"{target_app}/"], check=True)
            _unseal_macos_bundle(target_app)
            return "synced"
        temp_app = target_app.parent / f".{target_app.name}.{uuid.uuid4().hex}.tmp"
        try:
            _copy_tree(base_resolved, temp_app, kind)
            shutil.rmtree(target_app)
            temp_app.rename(target_app)
        except BaseException:
            shutil.rmtree(temp_app, ignore_errors=True)
            raise
        return "synced"
    return "reused"


def overlay_scripts(repo_root: Path, target_app: Path) -> int:
    src_addon = repo_root / "scripts" / "addons_core" / "angelo_agent"
    src_launcher = repo_root / "scripts" / "angelo" / "angelo_direct_mcp.py"
    if not src_addon.is_dir():
        raise FileNotFoundError(f"Missing addon directory: {src_addon}")
    if not src_launcher.is_file():
        raise FileNotFoundError(f"Missing direct MCP launcher: {src_launcher}")
    _, dst_scripts, _, _ = _app_layout(target_app)
    dst_addon, dst_angelo = dst_scripts / "addons_core" / "angelo_agent", dst_scripts / "angelo"
    dst_addon.mkdir(parents=True, exist_ok=True)
    dst_angelo.mkdir(parents=True, exist_ok=True)
    copied = 0
    for item in sorted(src_addon.glob("*.py")):
        shutil.copy2(item, dst_addon / item.name)
        copied += 1
    shutil.copy2(src_launcher, dst_angelo / src_launcher.name)
    for cache_dir in (dst_addon / "__pycache__", dst_angelo / "__pycache__"):
        if cache_dir.is_dir():
            shutil.rmtree(cache_dir)
    return copied + 1


def check_bundle(target_app: Path, resign: bool) -> dict[str, object]:
    resigned, codesign_ok = False, None
    kind, _, _, executable = _app_layout(target_app)
    if kind == "macos" and sys.platform == "darwin":
        if resign:
            _unseal_macos_bundle(target_app)
            resigned = True
        verify = subprocess.run(["codesign", "--verify", "--strict", str(executable)], capture_output=True, text=True)
        codesign_ok = verify.returncode == 0
    run = subprocess.run([str(executable), "--version"], capture_output=True, text=True, timeout=30)
    if run.returncode != 0:
        raise RuntimeError(f"Angelo --version failed: {(run.stderr or run.stdout).strip()}")
    version_line = next((line.strip() for line in run.stdout.splitlines() if line.strip()), "")
    return {"kind": kind, "codesign_ok": codesign_ok, "resigned": resigned, "version": version_line}


def render_config(
    target_app: Path,
    state_dir: Path,
    client: str,
    server_name: str,
    trust: bool,
    auto_refresh_views: bool,
    fmt: str,
    auto_register: bool = False,
) -> str:
    _, dst_scripts, python_bin, _ = _app_layout(target_app)
    launcher = dst_scripts / "angelo" / "angelo_direct_mcp.py"
    args = ["-I", str(launcher), "--client", client, "--state-dir", str(state_dir)]
    if trust:
        args.append("--trust")
    if auto_refresh_views:
        args.append("--auto-refresh-views")
    if auto_register:
        args.append("--auto-register")
    if fmt == "codex":
        quoted_args = ", ".join(json.dumps(item) for item in args)
        return "\n".join([
            f"[mcp_servers.{server_name}]",
            f"command = {json.dumps(str(python_bin))}",
            f"args = [{quoted_args}]",
            f"startup_timeout_sec = {CODEX_STARTUP_TIMEOUT}",
            f"tool_timeout_sec = {CODEX_TOOL_TIMEOUT}",
        ])
    if fmt == "opencode":
        return json.dumps(
            {"mcp": {server_name: {"type": "local", "command": [str(python_bin), *args], "enabled": True}}},
            indent=2,
        )
    return json.dumps({"mcpServers": {server_name: {"command": str(python_bin), "args": args}}}, indent=2)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Overlay Angelo direct MCP Python modules onto a macOS or Windows Angelo installation and provision an MCP client.",
    )
    parser.add_argument("--base-app", type=Path, default=DEFAULT_BASE_APP, help="Source Angelo bundle or install directory.")
    parser.add_argument("--target-app", type=Path, default=DEFAULT_TARGET_APP, help="Destination Angelo bundle or install directory.")
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[2], help="Git repository root.")
    parser.add_argument("--state-dir", type=Path, default=None, help="MCP state directory (default: <target-app>/../state).")
    parser.add_argument("--client", default="direct-mcp", help="MCP client label (1-32 chars [A-Za-z0-9._-]).")
    parser.add_argument("--app", choices=APPS, default="other", help="App kind recorded in clients.json.")
    parser.add_argument("--server-name", default="angelo-direct", help="Server key in emitted MCP config.")
    parser.add_argument("--resign", action="store_true", help="Ad-hoc re-sign macOS Angelo.app with codesign.")
    parser.add_argument("--refresh-base", action="store_true", help="Re-sync target-app from base-app before overlaying.")
    parser.add_argument("--rotate-key", action="store_true", help="Generate a fresh 32-byte key even if one exists.")
    parser.add_argument("--trust", action=argparse.BooleanOptionalAction, default=True, help="Include --trust in MCP args.")
    parser.add_argument("--auto-refresh-views", action="store_true", help="Include --auto-refresh-views in MCP args.")
    parser.add_argument("--auto-register", action="store_true", help="Include --auto-register in MCP args.")
    parser.add_argument("--format", choices=("json", "codex", "opencode"), default="json", help="Output MCP configuration format.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    opts = parse_args(argv)
    target_app = opts.target_app.expanduser().resolve()
    base_app = opts.base_app.expanduser().resolve()
    repo_root = opts.repo_root.expanduser().resolve()
    state_dir = (opts.state_dir.expanduser() if opts.state_dir else target_app.parent / "state").resolve()
    bundle_action = sync_bundle(base_app, target_app, opts.refresh_base)
    overlaid = overlay_scripts(repo_root, target_app)
    bundle_status = check_bundle(target_app, opts.resign)
    client_status = provision_client(state_dir, opts.client, opts.app, opts.rotate_key, repo_root=repo_root)
    print(
        f"kind={bundle_status['kind']} bundle={bundle_action} overlaid={overlaid} version={bundle_status['version']!r} "
        f"codesign_ok={bundle_status['codesign_ok']} resigned={bundle_status['resigned']} "
        f"key_rotated={client_status['key_rotated']}",
        file=sys.stderr,
    )
    if bundle_status["codesign_ok"] is False and not opts.resign:
        print("note: codesign --verify reported modified sealed resources; pass --resign if needed.", file=sys.stderr)
    print(
        render_config(
            target_app,
            state_dir,
            opts.client,
            opts.server_name,
            opts.trust,
            opts.auto_refresh_views,
            opts.format,
            auto_register=opts.auto_register,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
