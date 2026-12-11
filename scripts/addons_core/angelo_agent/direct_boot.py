# SPDX-FileCopyrightText: 2026 Hyperbond Studio Pte. Ltd.
# SPDX-License-Identifier: GPL-2.0-or-later

import math
import os
import sys

ENV_DIRECT_ONLY = "ANGELO_DIRECT_ONLY"
ENV_EXTERNAL_TRUST = "ANGELO_EXTERNAL_TRUST"
ENV_DIRECT_MAX_MINUTES = "ANGELO_DIRECT_MAX_MINUTES"
DEFAULT_DIRECT_MAX_MINUTES = 1440.0

_ORIGINALS = []
_CONFIGURED = False


def is_direct_only(environ=None):
    env = os.environ if environ is None else environ
    return env.get(ENV_DIRECT_ONLY) == "1"


def is_trusted(environ=None):
    env = os.environ if environ is None else environ
    return env.get(ENV_EXTERNAL_TRUST) == "1"


def max_minutes(environ=None):
    env = os.environ if environ is None else environ
    raw = env.get(ENV_DIRECT_MAX_MINUTES)
    if raw is None or not str(raw).strip():
        return DEFAULT_DIRECT_MAX_MINUTES
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_DIRECT_MAX_MINUTES
    return value if math.isfinite(value) and value > 0 else DEFAULT_DIRECT_MAX_MINUTES


def _patch(module, attr, replacement):
    if hasattr(module, attr):
        _ORIGINALS.append((module, attr, getattr(module, attr)))
        setattr(module, attr, replacement)


def _try_import(relative_name):
    full_name = f"{__package__}.{relative_name}"
    existing = sys.modules.get(full_name)
    if existing is not None:
        return existing
    try:
        return __import__(full_name, fromlist=[relative_name])
    except ImportError:
        return None


def _enable_background_undo():
    try:
        import bpy
        if not getattr(bpy.app, "background", False):
            return
        import _bpy
        undo = getattr(_bpy, "_angelo_undo", None)
        if undo is not None and callable(getattr(undo, "keep_background_document", None)):
            undo.keep_background_document()
    except Exception:
        pass


def configure_before_ui(environ=None):
    global _CONFIGURED
    env = os.environ if environ is None else environ
    if not is_direct_only(env):
        return False
    if _CONFIGURED:
        return True
    _CONFIGURED = True

    saved_keys_ui = _try_import("saved_keys_ui")
    if saved_keys_ui is not None:
        _patch(saved_keys_ui, "start", lambda *_args, **_kwargs: False)
        _patch(saved_keys_ui, "pump", lambda *_args, **_kwargs: False)

    team_account_ui = _try_import("team_account_ui")
    if team_account_ui is not None:
        _patch(team_account_ui, "start", lambda *_args, **_kwargs: False)
        _patch(team_account_ui, "pump", lambda *_args, **_kwargs: None)

    prewarm_ui = _try_import("prewarm_ui")
    if prewarm_ui is not None:
        _patch(prewarm_ui, "pump", lambda *_args, **_kwargs: None)

    codex_opening = _try_import("codex_opening")
    if codex_opening is not None:
        _patch(codex_opening, "prepare", lambda *_args, **_kwargs: None)

    update_ui = _try_import("update_ui")
    if update_ui is not None:
        _patch(update_ui, "enabled", lambda: False)
        _patch(update_ui, "start_check", lambda manual=False: False)

    for optional_ui in ("endpoint_ui", "personal_endpoint_ui", "quick_connect"):
        module = _try_import(optional_ui)
        if module is not None:
            _patch(module, "pump", lambda *_args, **_kwargs: False)
            if optional_ui == "personal_endpoint_ui":
                _patch(module, "refresh", lambda *_args, **_kwargs: None)

    headless_window_app = _try_import("headless_window_app")
    if headless_window_app is not None:
        original_caps = headless_window_app.caps

        def _direct_caps(caps_environ=None):
            active_env = env if caps_environ is None else caps_environ
            if is_direct_only(active_env):
                return {"minutes": max_minutes(active_env), "usd": None, "tokens": None}
            return original_caps(caps_environ)

        _patch(headless_window_app, "_access_on", lambda _ui: True)
        _patch(headless_window_app, "caps", _direct_caps)

    _enable_background_undo()
    return True


def restore_for_tests():
    global _CONFIGURED
    while _ORIGINALS:
        module, attr, original = _ORIGINALS.pop()
        setattr(module, attr, original)
    _CONFIGURED = False
