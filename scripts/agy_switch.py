#!/usr/bin/env python3
"""agy-switch: High-reliability multi-account switcher for Antigravity 2.0 & CLI.

Thin re-export facade launcher providing 100% backward compatibility for all
legacy imports, dynamic test patches, and CLI executions.
Optimized fast-path dispatch for hook-pre-invocation via deferred lazy-imports.
"""

import math
import os
import sys
import time


_JSON_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}


def _fast_json_loads(raw: str) -> object:
    """Zero-import RFC 8259 JSON parser for fast-path startup without loading json/re/enum."""
    if len(raw) > 16384:
        import json as _stdlib_json
        return _stdlib_json.loads(raw)

    n = len(raw)
    ws = " \t\n\r"

    def skip_ws(pos: int) -> int:
        while pos < n and raw[pos] in ws:
            pos += 1
        return pos

    def parse_str(pos: int) -> tuple[str, int]:
        pos += 1
        out: list[str] = []
        start = pos
        while pos < n:
            ch = raw[pos]
            if ch == '"':
                if out:
                    out.append(raw[start:pos])
                    return "".join(out), pos + 1
                return raw[start:pos], pos + 1
            if ord(ch) < 0x20:
                raise ValueError("Unescaped control character in JSON string")
            if ch == "\\":
                out.append(raw[start:pos])
                pos += 1
                if pos >= n:
                    raise ValueError("Unterminated JSON escape")
                esc = raw[pos]
                if esc in _JSON_ESCAPES:
                    out.append(_JSON_ESCAPES[esc])
                    pos += 1
                elif esc == "u":
                    hex_end = pos + 5
                    if hex_end > n:
                        raise ValueError("Truncated \\u escape")
                    code = int(raw[pos + 1 : hex_end], 16)
                    pos = hex_end
                    if 0xD800 <= code <= 0xDBFF and pos + 6 <= n and raw[pos : pos + 2] == "\\u":
                        low = int(raw[pos + 2 : pos + 6], 16)
                        if 0xDC00 <= low <= 0xDFFF:
                            code = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
                            pos += 6
                    out.append(chr(code))
                else:
                    raise ValueError(f"Invalid JSON escape '\\{esc}'")
                start = pos
                continue
            pos += 1
        raise ValueError("Unterminated JSON string")

    def parse_num(pos: int) -> tuple[int | float, int]:
        start = pos
        if raw[pos] == "-":
            pos += 1
        if pos >= n or not raw[pos].isdigit():
            raise ValueError("Invalid JSON number")
        if raw[pos] == "0":
            pos += 1
            if pos < n and raw[pos].isdigit():
                raise ValueError("Leading zero in JSON number")
        else:
            while pos < n and raw[pos].isdigit():
                pos += 1
        is_float = False
        if pos < n and raw[pos] == ".":
            is_float = True
            pos += 1
            if pos >= n or not raw[pos].isdigit():
                raise ValueError("Invalid decimal in JSON number")
            while pos < n and raw[pos].isdigit():
                pos += 1
        if pos < n and raw[pos] in "eE":
            is_float = True
            pos += 1
            if pos < n and raw[pos] in "+-":
                pos += 1
            if pos >= n or not raw[pos].isdigit():
                raise ValueError("Invalid exponent in JSON number")
            while pos < n and raw[pos].isdigit():
                pos += 1
        token = raw[start:pos]
        if is_float:
            val = float(token)
            if not math.isfinite(val):
                raise ValueError("Non-finite JSON number")
            return val, pos
        return int(token), pos

    def parse_val(pos: int, depth: int) -> tuple[object, int]:
        if depth > 64:
            raise ValueError("JSON nesting depth exceeded")
        pos = skip_ws(pos)
        if pos >= n:
            raise ValueError("Unexpected end of JSON input")
        ch = raw[pos]
        if ch == '"':
            return parse_str(pos)
        if ch == "{":
            obj: dict[str, object] = {}
            pos = skip_ws(pos + 1)
            if pos < n and raw[pos] == "}":
                return obj, pos + 1
            while True:
                pos = skip_ws(pos)
                if pos >= n or raw[pos] != '"':
                    raise ValueError("Expected JSON object key")
                key, pos = parse_str(pos)
                pos = skip_ws(pos)
                if pos >= n or raw[pos] != ":":
                    raise ValueError("Expected ':' in JSON object")
                val, pos = parse_val(pos + 1, depth + 1)
                obj[key] = val
                pos = skip_ws(pos)
                if pos >= n:
                    raise ValueError("Unterminated JSON object")
                if raw[pos] == "}":
                    return obj, pos + 1
                if raw[pos] != ",":
                    raise ValueError("Expected ',' or '}' in JSON object")
                pos += 1
        if ch == "[":
            arr: list[object] = []
            pos = skip_ws(pos + 1)
            if pos < n and raw[pos] == "]":
                return arr, pos + 1
            while True:
                val, pos = parse_val(pos, depth + 1)
                arr.append(val)
                pos = skip_ws(pos)
                if pos >= n:
                    raise ValueError("Unterminated JSON array")
                if raw[pos] == "]":
                    return arr, pos + 1
                if raw[pos] != ",":
                    raise ValueError("Expected ',' or ']' in JSON array")
                pos += 1
        if ch == "t" and raw.startswith("true", pos):
            return True, pos + 4
        if ch == "f" and raw.startswith("false", pos):
            return False, pos + 5
        if ch == "n" and raw.startswith("null", pos):
            return None, pos + 4
        if ch == "-" or ch.isdigit():
            return parse_num(pos)
        raise ValueError(f"Unexpected JSON token at position {pos}")

    value, end = parse_val(0, 0)
    end = skip_ws(end)
    if end != n:
        raise ValueError(f"Unexpected trailing JSON content at position {end}")
    return value


def _ensure_import_paths() -> None:
    """Ensures physical script dir, repo root, and module aliases are registered."""
    real_script_dir = os.path.dirname(os.path.realpath(__file__))
    if real_script_dir not in sys.path:
        sys.path.insert(0, real_script_dir)
    parent_dir = os.path.dirname(real_script_dir)
    if parent_dir not in sys.path:
        sys.path.insert(0, parent_dir)

    curr_mod = sys.modules.get(__name__)
    if curr_mod is not None:
        sys.modules.setdefault("agy_switch", curr_mod)
        sys.modules.setdefault("scripts.agy_switch", curr_mod)


def _resolve_symbol(symbol_name: str, fallback_factory: object) -> object:
    """Resolves symbol from sys.modules['agy_switch'], 'scripts.agy_switch', or caller module if mocked/present; falls back to sub-package default."""
    for mod_name in ("agy_switch", "scripts.agy_switch", __name__):
        mod = sys.modules.get(mod_name)
        if mod is not None and symbol_name in mod.__dict__:
            return mod.__dict__[symbol_name]
    for mod_name in ("agy_switch", "scripts.agy_switch", __name__):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, symbol_name):
            return getattr(mod, symbol_name)
    if callable(fallback_factory):
        return fallback_factory()
    return None


def hook_pre_invocation_dispatch(
    argv: list[str] | None = None,
    engine: object = None,
) -> int:
    """Fast-path dispatch for Antigravity PreInvocation hook (<40ms cold start).

    Defers eager imports of heavy modules (doctor, telemetry, formatters, urllib, argparse)
    until Tier 2 or Tier 3 failover is required.
    """
    # 1. Determine environment / vault configuration
    if engine is not None:
        vault_dir_str: str | None = str(getattr(engine, "_vault_dir", ""))
        engine_cache_file = getattr(engine, "cache_file", None)
        if not vault_dir_str and engine_cache_file:
            vault_dir_str = os.path.dirname(str(engine_cache_file))
    else:
        env_vault = os.environ.get("AGY_VAULT_DIR")
        if env_vault is not None and env_vault.strip():
            vault_dir_str = os.path.expanduser(env_vault.strip())
        else:
            vault_dir_str = os.path.expanduser("~/.antigravity-vault")

    # 2. Check auto-switch toggle & config
    auto_switch = False
    threshold = 0.25
    default_model = "gemini"

    get_auto_switch_fn = getattr(engine, "get_auto_switch", None) if engine is not None else None
    if callable(get_auto_switch_fn):
        auto_switch = bool(get_auto_switch_fn())
        get_quota_threshold_fn = getattr(engine, "get_quota_threshold", None)
        if callable(get_quota_threshold_fn):
            try:
                threshold = float(get_quota_threshold_fn())
            except (ValueError, TypeError):
                threshold = 0.25
        get_default_model_fn = getattr(engine, "get_default_model", None)
        if callable(get_default_model_fn):
            try:
                default_model = str(get_default_model_fn())
            except Exception:
                default_model = "gemini"
    elif vault_dir_str:
        config_path = os.path.join(vault_dir_str, "config.json")
        if os.path.isfile(config_path):
            try:
                with open(config_path, "r", encoding="utf-8") as fp:
                    raw_cfg = fp.read()
                cfg_obj = _fast_json_loads(raw_cfg)
                if isinstance(cfg_obj, dict):
                    auto_switch = bool(cfg_obj.get("auto_switch", False))
                    raw_thresh = cfg_obj.get("quota_threshold")
                    if raw_thresh is not None:
                        threshold = float(raw_thresh)
                    raw_model = cfg_obj.get("default_model")
                    if raw_model and isinstance(raw_model, str):
                        default_model = raw_model.strip()
            except Exception:
                auto_switch = False
                threshold = 0.25
                default_model = "gemini"

    if not auto_switch:
        sys.stdout.write("{}\n")
        sys.stdout.flush()
        return 0

    # 3. Read and parse stdin payload
    try:
        raw_stdin = sys.stdin.read()
    except Exception:
        raw_stdin = ""

    try:
        stdin_payload = _fast_json_loads(raw_stdin) if raw_stdin and raw_stdin.strip() else {}
    except Exception:
        stdin_payload = {}

    if not isinstance(stdin_payload, dict):
        stdin_payload = {}

    raw_model_name = stdin_payload.get("modelName")
    if isinstance(raw_model_name, str) and raw_model_name.strip():
        model_name = raw_model_name.strip()
    else:
        model_name = "auto"

    if model_name.lower() in ("auto", ""):
        if default_model and default_model.lower() not in ("auto", "gemini", ""):
            model_name = default_model
        else:
            model_name = "gemini"

    model_key = "claude" if "claude" in model_name.lower() else "gemini"

    # 4. Determine active account name
    active_name: str | None = None
    get_active_name_fn = getattr(engine, "get_active_name", None) if engine is not None else None
    if callable(get_active_name_fn):
        raw_active = get_active_name_fn()
        active_name = str(raw_active) if raw_active is not None else None
    elif vault_dir_str:
        active_path = os.path.join(vault_dir_str, "active")
        if os.path.isfile(active_path):
            try:
                with open(active_path, "r", encoding="utf-8") as fp:
                    active_name = fp.read().strip()
            except Exception:
                active_name = None

    # 5. Fast-path Tier 1 evaluation
    tier1_threshold = min(1.0, threshold + 0.10)
    tier1_passed = False
    corrupted_cache_warning: str | None = None

    cache_candidates: list[str] = []
    engine_cache_file = getattr(engine, "cache_file", None) if engine is not None else None
    if engine_cache_file:
        cache_candidates.append(str(engine_cache_file))
    if vault_dir_str:
        cache_candidates.extend([
            os.path.join(vault_dir_str, "quota_summary.json"),
            os.path.join(vault_dir_str, "cache", "last_known_quota.json"),
            os.path.join(vault_dir_str, "last_known_quota.json"),
        ])

    target_cache: str | None = None
    for candidate in cache_candidates:
        if os.path.isfile(candidate):
            target_cache = candidate
            break

    if target_cache is not None:
        try:
            with open(target_cache, "r", encoding="utf-8") as fp:
                cache_raw = fp.read()
            if not cache_raw.strip():
                raise ValueError("Cache file is empty")
            cached_data = _fast_json_loads(cache_raw)
            if not isinstance(cached_data, dict):
                raise ValueError(f"Cache root must be an object, got {type(cached_data).__name__}")

            # Validate accounts container schema
            accounts_val = cached_data.get("accounts")
            if accounts_val is not None and not isinstance(accounts_val, dict):
                raise ValueError(f"Cache 'accounts' must be an object, got {type(accounts_val).__name__}")

            accounts_cache = accounts_val if isinstance(accounts_val, dict) else cached_data

            if active_name:
                active_val = accounts_cache.get(active_name)
                if active_val is not None and not isinstance(active_val, dict):
                    raise ValueError(f"Cache entry for '{active_name}' must be an object, got {type(active_val).__name__}")
                active_cache = active_val

                if isinstance(active_cache, dict):
                    raw_cached_at = active_cache.get("cached_at")
                    if raw_cached_at is None or isinstance(raw_cached_at, (bool, str, list, dict)):
                        raise ValueError(f"Invalid 'cached_at' timestamp: {raw_cached_at!r}")
                    try:
                        cached_at_val = float(raw_cached_at)
                    except (ValueError, TypeError, OverflowError) as exc:
                        raise ValueError(f"Unparseable 'cached_at' timestamp: {exc}") from exc

                    if not math.isfinite(cached_at_val) or cached_at_val <= 0:
                        raise ValueError(f"Non-finite or non-positive 'cached_at' timestamp: {cached_at_val}")

                    candidate_m = active_cache.get(model_key)
                    if candidate_m is not None and not isinstance(candidate_m, dict):
                        raise ValueError(f"Model entry for '{model_key}' must be an object, got {type(candidate_m).__name__}")
                    if isinstance(candidate_m, dict):
                        raw_q = candidate_m.get("quota") if candidate_m.get("quota") is not None else candidate_m.get("fraction")
                        if raw_q is not None and not isinstance(raw_q, (bool, int, float, str)):
                            raise ValueError(f"Unexpected quota data type in model '{model_key}': {type(raw_q).__name__}")

                    now = time.time()
                    is_fresh = (-5.0 <= (now - cached_at_val) <= 300.0)
                    if is_fresh:
                        target_info: dict[str, object] | None = None
                        if isinstance(candidate_m, dict):
                            target_info = candidate_m
                        elif (
                            ("quota" in active_cache or "fraction" in active_cache)
                            and not isinstance(active_cache.get("quota"), dict)
                            and model_key == "gemini"
                        ):
                            target_info = active_cache

                        if target_info is not None:
                            q_val = target_info.get("quota") if target_info.get("quota") is not None else target_info.get("fraction")
                            fraction = 0.0
                            if isinstance(q_val, bool):
                                fraction = 0.0
                            elif isinstance(q_val, (int, float)):
                                val_f = float(q_val)
                                if not math.isfinite(val_f):
                                    raise ValueError(f"Quota value is not finite: {val_f}")
                                fraction = val_f / 100.0 if val_f > 1.0 else max(0.0, val_f)
                            elif isinstance(q_val, str):
                                try:
                                    s_val = float(q_val.strip().rstrip("%"))
                                    if not math.isfinite(s_val):
                                        raise ValueError(f"Quota string is not finite: {s_val}")
                                    fraction = max(0.0, min(1.0, s_val / 100.0 if s_val > 1.0 else s_val))
                                except ValueError as exc:
                                    raise ValueError(f"Unparseable quota string: {q_val!r}") from exc
                            elif q_val is not None:
                                raise ValueError(f"Unexpected quota data type: {type(q_val).__name__}")

                            if fraction >= tier1_threshold:
                                tier1_passed = True
        except Exception as exc:
            corrupted_cache_warning = (
                f"[agy-switch hook] Warning: Corrupted or unparseable Tier 1 quota cache file '{target_cache}': {exc}\n"
            )
            tier1_passed = False

    if tier1_passed:
        # Tier 1 Cache Hit: 0ms overhead, strictly sub-40ms execution
        sys.stdout.write("{}\n")
        sys.stdout.flush()
        return 0

    # 6. Fallback to Tier 2 / 3 failover
    if corrupted_cache_warning:
        sys.stderr.write(corrupted_cache_warning)
        sys.stderr.flush()

    _ensure_import_paths()
    import importlib
    import io
    sys.stdin = io.StringIO(raw_stdin)

    engine_cls = _resolve_symbol(
        "AgySwitchEngine",
        lambda: importlib.import_module("agy_switcher.vault").AgySwitchEngine,
    )
    hook_fn = _resolve_symbol(
        "handle_pre_invocation_hook",
        lambda: importlib.import_module("agy_switcher.hook").handle_pre_invocation_hook,
    )
    try:
        if not callable(engine_cls) or not callable(hook_fn):
            raise TypeError("Failed to resolve hook failover handlers")
        engine_inst = engine if engine is not None else engine_cls()
        return int(hook_fn(engine_inst))
    except Exception as exc:
        sys.stderr.write(f"[agy-switch hook] Error during hook failover execution: {exc}\n")
        sys.stderr.flush()
        sys.stdout.write("{}\n")
        sys.stdout.flush()
        return 0


if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "hook-pre-invocation":
    sys.exit(hook_pre_invocation_dispatch(sys.argv[1:]))

_ensure_import_paths()


_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    # Non-exported domain helpers in agy_switcher
    "InvalidThresholdError": ("agy_switcher.exceptions", "InvalidThresholdError"),
    "_format_bucket_countdown": ("agy_switcher.formatters", "_format_bucket_countdown"),
    "_format_gemini_quota_summary": ("agy_switcher.formatters", "_format_gemini_quota_summary"),
    "_format_model_quota_summary": ("agy_switcher.formatters", "_format_model_quota_summary"),
    "_has_auth_indicator": ("agy_switcher.telemetry", "_has_auth_indicator"),
    # Standard library re-exports
    "argparse": ("argparse", None),
    "base64": ("base64", None),
    "dataclass": ("dataclasses", "dataclass"),
    "datetime": ("datetime", "datetime"),
    "timedelta": ("datetime", "timedelta"),
    "timezone": ("datetime", "timezone"),
    "json": ("json", None),
    "re": ("re", None),
    "shlex": ("shlex", None),
    "shutil": ("shutil", None),
    "signal": ("signal", None),
    "stat": ("stat", None),
    "subprocess": ("subprocess", None),
    "tempfile": ("tempfile", None),
    "threading": ("threading", None),
    "urllib": ("urllib", None),
    "Path": ("pathlib", "Path"),
    "Any": ("typing", "Any"),
    "Callable": ("typing", "Callable"),
    "Optional": ("typing", "Optional"),
}

__all__ = [
    # Layer 0
    "DEFAULT_PENDING_RELOAD_TTL_SECONDS",
    "VALIDATION_REQUIRED_REASON",
    "ALLOWED_VALIDATION_HOST",
    "AgySwitchError",
    "InvalidTokenError",
    "AccountNotFoundError",
    "ActiveTurnRunningError",
    "DaemonError",
    "DaemonAlreadyRunningError",
    "InvalidThresholdError",
    "AccountAuthError",
    "DiagnosticItem",
    "DiagnosticReport",
    "QuotaStatus",
    "EvaluationCandidate",
    "AccountInfo",
    "RotationResult",
    "FleetQuotaSummary",
    "PendingReloadPayload",
    "TokenIdentity",
    "TargetSyncSnapshot",
    "TokenSyncStatus",
    "parse_pending_reload_payload",
    "read_latest_jsonl_record",
    # Layer 1
    "ProcessSupervisor",
    "format_countdown",
    "format_relative_age",
    "format_accounts_listicle",
    "format_accounts_table",
    "format_status_report",
    "format_diagnostic_report",
    "_format_bucket_countdown",
    "_format_gemini_quota_summary",
    "_format_model_quota_summary",
    "DEFAULT_CLOUDCODE_ENDPOINT",
    "DEFAULT_FALLBACK_CLOUDCODE_ENDPOINT",
    "QUOTA_SUMMARY_PATH",
    "DEFAULT_QUOTA_ENDPOINT",
    "DEFAULT_FALLBACK_QUOTA_ENDPOINT",
    "DEFAULT_QUOTA_USER_AGENT",
    "resolve_quota_endpoint",
    "resolve_fallback_quota_endpoint",
    "resolve_quota_user_agent",
    "QuotaClient",
    "probe_account_auth",
    "fetch_account_quota",
    "fetch_all_accounts_quota",
    "sort_accounts_by_quota",
    "normalize_model_name",
    "run_quota_pipeline",
    "AUTH_PHRASES",
    "AUTH_ERROR_CODE_PATTERN",
    "HTTP_SERVER_ERROR_PATTERN",
    "QUOTA_REGEX",
    "_has_auth_indicator",
    "_is_auth_error",
    "_is_network_error",
    "_is_stale_exhausted_cache",
    "_parse_timestamp_defensive",
    "_parse_quota_defensive",
    "_sanitize_expires_in",
    # Layer 2
    "AgySwitchEngine",
    "DEFAULT_VAULT_DIR",
    "DEFAULT_GEMINI_DIR",
    "DEFAULT_LEGACY_ROOT",
    "_atomic_write_file",
    "_atomic_write_json",
    "extract_email_from_jwt",
    "resolve_token_email",
    "extract_token_identity",
    "token_credentials_match",
    "validate_token_dict",
    "validate_token_file",
    "check_token_dict",
    "check_token_file",
    "normalize_validation_url",
    "RotationEngine",
    "DoctorEngine",
    "run_doctor",
    "auto_heal",
    "PresenceDetector",
    "CooldownManager",
    "LogWatcher",
    "DaemonManager",
    "_open_secure_log_file",
    "_resolve_vault_log_path",
    "append_secure_log_entry",
    # Layer 3
    "handle_pre_invocation_hook",
    # Layer 4
    "get_active_account",
    "auto_rotate_on_exhaustion",
    "switch_account",
    "get_fleet_quota_summary",
    "format_fleet_exhaustion_message",
    "format_fleet_exhaustion_notice",
    "build_parser",
    "handle_vault",
    "main",
    # Standard library re-exports for backward-compatibility with tests
    "argparse",
    "base64",
    "dataclass",
    "datetime",
    "json",
    "math",
    "os",
    "re",
    "shlex",
    "shutil",
    "signal",
    "stat",
    "subprocess",
    "sys",
    "tempfile",
    "threading",
    "time",
    "timedelta",
    "timezone",
    "urllib",
    "Path",
    "Any",
    "Callable",
    "Optional",
    # Fast-path seam
    "hook_pre_invocation_dispatch",
]


def __getattr__(name: str) -> object:
    import importlib

    val: object = None
    resolved = False

    if name in _LAZY_EXPORTS:
        mod_name, attr_name = _LAZY_EXPORTS[name]
        mod = importlib.import_module(mod_name)
        val = getattr(mod, attr_name) if attr_name else mod
        resolved = True

    if not resolved:
        try:
            import agy_switcher
            if hasattr(agy_switcher, name):
                val = getattr(agy_switcher, name)
                resolved = True
        except Exception:
            pass

    if not resolved:
        try:
            mod = importlib.import_module("agy_switcher.exceptions")
            if hasattr(mod, name):
                val = getattr(mod, name)
                resolved = True
        except Exception:
            pass

    if not resolved:
        for submod in (
            "agy_switcher.models",
            "agy_switcher.security",
            "agy_switcher.supervisor",
            "agy_switcher.formatters",
            "agy_switcher.telemetry",
            "agy_switcher.vault",
            "agy_switcher.rotation",
            "agy_switcher.doctor",
            "agy_switcher.watcher",
            "agy_switcher.hook",
            "agy_switcher.api",
            "agy_switcher.cli",
        ):
            try:
                mod = importlib.import_module(submod)
                if hasattr(mod, name):
                    val = getattr(mod, name)
                    resolved = True
                    break
            except Exception:
                pass

    if not resolved:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    globals()[name] = val
    for alias_name in ("agy_switch", "scripts.agy_switch"):
        alias_mod = sys.modules.get(alias_name)
        if alias_mod is not None:
            alias_mod.__dict__[name] = val
    return val


def __dir__() -> list[str]:
    return sorted(set(list(globals().keys()) + __all__))


if __name__ == "__main__":
    import agy_switcher
    sys.exit(agy_switcher.main())
