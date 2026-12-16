"""Telemetry engine, CloudCode QuotaClient, thread-safe cache, and defensive parsers.

Layer 1 Core Services module: Depends strictly on Layer 0 (exceptions, models)
and Python standard library. Zero external dependencies.
"""

from __future__ import annotations

import concurrent.futures
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import os
from pathlib import Path
import re
import ssl
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Literal, Mapping, Protocol, Sequence, cast
import urllib.error
import urllib.parse
import urllib.request

from agy_switcher.exceptions import AgySwitchError
from agy_switcher.models import (
    ALLOWED_VALIDATION_HOST as ALLOWED_VALIDATION_HOST,
    AuthProbeResult,
    VALIDATION_REQUIRED_REASON as VALIDATION_REQUIRED_REASON,
    is_validation_required_reason,
)
from agy_switcher.security import (
    is_safe_account_alias,
    normalize_validation_url as normalize_validation_url,
    read_json_dict_safe,
    resolve_token_email,
)


def _resolve_symbol(symbol_name: str, fallback_factory: Callable[[], Any]) -> Any:
    """Resolves symbol from sys.modules['agy_switch'] if mocked/present; falls back to sub-package default."""
    mod = sys.modules.get("agy_switch")
    if mod and hasattr(mod, symbol_name):
        return getattr(mod, symbol_name)
    return fallback_factory()


def _get_datetime() -> Any:
    mod = sys.modules.get("agy_switch")
    if mod and hasattr(mod, "datetime"):
        return getattr(mod, "datetime")
    return datetime


def _get_quota_client_class() -> Any:
    return _resolve_symbol("QuotaClient", lambda: QuotaClient)


def _get_fetch_all_accounts_quota() -> Any:
    return _resolve_symbol("fetch_all_accounts_quota", lambda: fetch_all_accounts_quota)


def _get_fetch_account_quota() -> Any:
    return _resolve_symbol("fetch_account_quota", lambda: fetch_account_quota)

# Default OAuth Client Credentials for CloudCode
DEFAULT_CLIENT_ID = "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com"
DEFAULT_CLIENT_SECRET = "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"


DEFAULT_CLOUDCODE_ENDPOINT = "https://daily-cloudcode-pa.googleapis.com"
DEFAULT_FALLBACK_CLOUDCODE_ENDPOINT = "https://cloudcode-pa.googleapis.com"
QUOTA_SUMMARY_PATH = "/v1internal:retrieveUserQuotaSummary"
DEFAULT_QUOTA_ENDPOINT = f"{DEFAULT_CLOUDCODE_ENDPOINT}{QUOTA_SUMMARY_PATH}"
DEFAULT_FALLBACK_QUOTA_ENDPOINT = f"{DEFAULT_FALLBACK_CLOUDCODE_ENDPOINT}{QUOTA_SUMMARY_PATH}"
DEFAULT_QUOTA_USER_AGENT = "antigravity/hub/2.24.0"
MAX_HTTP_ERROR_BODY_BYTES: int = 8192

ErrorCategory = Literal["auth", "network", "http", "schema", "parse", "validation", "general"]
HttpErrorCategory = Literal["auth", "network", "http"]

_HOST_PORT_AUTHORITY_PATTERN = re.compile(r"^(?:\[[0-9a-fA-F:]+\]|[^/:?#\s@]+):[0-9]+$")


def _normalize_error_type(raw_type: object) -> str:
    """Normalizes an error_type value to a trimmed lowercase string."""
    return raw_type.strip().lower() if isinstance(raw_type, str) else ""

# Error classification patterns and phrases
AUTH_ERROR_CODE_PATTERN = re.compile(r"\b(401|403)\b")
HTTP_SERVER_ERROR_PATTERN = re.compile(r"\b(500|502|503|504)\b")
HTTP_STATUS_CODE_PATTERN = re.compile(r"\bHTTP(?:/[\d.]+|\s+Error)?\s+(\d{3})\b", re.IGNORECASE)
HTTP_5XX_ERROR_PATTERN = re.compile(r"\bHTTP(?:/[\d.]+|\s+Error)?\s+5\d{2}\b", re.IGNORECASE)
QUOTA_REGEX = re.compile(
    r"^(Gemini Models|Claude and GPT models)\s+"
    r"(Weekly Limit Remaining|Five Hour Limit Remaining)\s+"
    r"(\d+)%\s*"
    r"([0-9T:\-Z.]+)?",
    re.MULTILINE,
)
AUTH_PHRASES = (
    "no token",
    "token refresh rejected",
    "invalid_grant",
    "unauthorized",
    "revoked",
    "forbidden",
    "access_denied",
    "invalid_client",
)

# Global re-entrant lock protecting cache read-merge-write operations across threads
_CACHE_LOCK = threading.RLock()


def _sanitize_expires_in(raw_exp: Any, default: int = 3600) -> int:
    """Sanitizes an expires_in value to a positive integer, falling back to default."""
    if isinstance(raw_exp, bool):
        return default
    try:
        val = float(raw_exp)
        return int(val) if math.isfinite(val) and 0 < val <= 31536000 else default
    except (ValueError, TypeError, OverflowError):
        return default


def _has_auth_indicator(text: Any) -> bool:
    """Checks whether an error message contains auth/token corruption keywords or HTTP 401/403 status codes."""
    if text is None:
        return False
    lower = str(text).lower()
    if any(phrase in lower for phrase in AUTH_PHRASES):
        return True
    if AUTH_ERROR_CODE_PATTERN.search(lower):
        return True
    return False


def _classify_http_error_message(err_msg: str) -> HttpErrorCategory:
    """Classifies an HTTP error message into 'auth', 'network', or 'http' with 401/403 precedence."""
    status_match = HTTP_STATUS_CODE_PATTERN.search(err_msg)
    if status_match:
        status_code = int(status_match.group(1))
        if status_code in (401, 403):
            return "auth"
        if 500 <= status_code <= 599 or status_code in (408, 429):
            return "network"
        if _has_auth_indicator(err_msg):
            return "auth"
        return "http"

    if _has_auth_indicator(err_msg):
        return "auth"
    if HTTP_SERVER_ERROR_PATTERN.search(err_msg):
        return "network"
    return "http"


def _parse_timestamp_defensive(val: Any) -> float:
    """Safely extracts a positive float UNIX epoch timestamp in UTC or returns float('inf')."""
    if val is None or isinstance(val, bool):
        return float("inf")
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(val) and val > 0 else float("inf")
    if isinstance(val, str):
        cleaned = val.strip()
        try:
            num = float(cleaned)
            if math.isfinite(num) and num > 0:
                return num
            return float("inf")
        except ValueError:
            pass
        try:
            iso_str = cleaned.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts = dt.timestamp()
            return ts if math.isfinite(ts) and ts > 0 else float("inf")
        except Exception:
            pass
    return float("inf")


def _parse_quota_defensive(val: Any) -> int | float:
    """Safely extracts a non-negative quota percentage or returns -1."""
    if val is None or isinstance(val, bool):
        return -1
    if isinstance(val, (int, float)):
        return val if math.isfinite(val) and val >= 0 else -1
    if isinstance(val, str):
        try:
            num = float(val.strip().rstrip("%"))
            if math.isfinite(num) and num >= 0:
                return num
        except ValueError:
            pass
    return -1


def normalize_model_name(model: str) -> str:
    """Validates and normalizes model name strictly to 'gemini'.

    Tolerant of specific slugs like 'gemini-3.8-pro' or 'gemini-2.5-flash'.
    Raises AgySwitchError for non-Gemini models (allowed model is strictly 'gemini').
    """
    if not model or not isinstance(model, str):
        raise AgySwitchError(f"Unsupported model '{model}'. Allowed model is strictly 'gemini'.")
    m = model.strip().lower()
    if m.startswith("gemini") and "claude" not in m and "anthropic" not in m:
        return "gemini"
    raise AgySwitchError(
        f"Unsupported model '{model}'. Allowed model is strictly 'gemini'. Non-Gemini models are retired and unsupported."
    )


def _is_auth_error(error_val: Any, client: Any = None) -> bool:
    """Classifies whether an error represents auth/token corruption (401/403, revoked, no token)."""
    if error_val is None:
        return False
    if isinstance(error_val, dict):
        raw_type = error_val.get("error_type")
        if raw_type == "auth":
            return True
        code = error_val.get("code") or error_val.get("status_code")
        if isinstance(code, str) and code.isdigit():
            code = int(code)
        if isinstance(code, int):
            if code in (401, 403):
                return True
            if 500 <= code <= 599:
                return False
        err_str = str(error_val.get("error", "")).lower()
        if raw_type == "http" and _classify_http_error_message(err_str) == "auth":
            return True
        if isinstance(raw_type, str) and raw_type.strip() and raw_type.strip() != "auth":
            return False
    elif isinstance(error_val, Exception):
        if isinstance(error_val, urllib.error.HTTPError):
            if error_val.code in (401, 403):
                return True
            if 500 <= error_val.code <= 599:
                return False
        if isinstance(error_val, (TimeoutError, ConnectionError, ssl.SSLError)) or type(error_val).__module__ == "http.client":
            return False
        if isinstance(error_val, urllib.error.URLError) and not isinstance(error_val, urllib.error.HTTPError):
            return False
        err_str = str(error_val).lower()
    elif isinstance(error_val, str):
        err_str = error_val.lower()
    else:
        err_str = str(error_val).lower()

    if _has_auth_indicator(err_str):
        return True

    if client is not None:
        clean_c_type = _normalize_error_type(getattr(client, "last_error_type", None))
        if clean_c_type == "auth":
            return True
        if clean_c_type in ("schema", "parse", "validation"):
            return False
        c_err = getattr(client, "last_error", None)
        if isinstance(c_err, str) and _has_auth_indicator(c_err):
            return True

    return False


def _is_network_error(error_val: Any, client: Any = None) -> bool:
    """Classifies whether an error represents a transient network transport failure."""
    if error_val is None:
        return False
    if isinstance(error_val, urllib.error.HTTPError):
        # Only classify 5xx server errors as transient network/transport errors
        return 500 <= error_val.code <= 599
    if isinstance(error_val, (urllib.error.URLError, TimeoutError, ConnectionError, ssl.SSLError)) or (
        isinstance(error_val, Exception) and type(error_val).__module__ == "http.client"
    ):
        return True
    if isinstance(error_val, dict):
        raw_type = error_val.get("error_type")
        clean_raw_type = _normalize_error_type(raw_type)
        if clean_raw_type == "network":
            return True
        if clean_raw_type in ("auth", "schema", "parse", "validation"):
            return False
        if clean_raw_type == "http":
            code = error_val.get("code") or error_val.get("status_code")
            if isinstance(code, str) and code.isdigit():
                code = int(code)
            if isinstance(code, int):
                return 500 <= code <= 599
            err_str = str(error_val.get("error", "")).lower()
            return _classify_http_error_message(err_str) == "network"
        err_str = str(error_val.get("error", "")).lower()
    elif isinstance(error_val, Exception):
        err_str = str(error_val).lower()
    elif isinstance(error_val, str):
        err_str = error_val.lower()
    else:
        err_str = str(error_val).lower()

    net_keywords = [
        "timeout", "timed out", "urlerror", "network", "unreachable",
        "connection", "reset by peer", "failed to connect", "socket",
        "dns", "authoritative",
    ]
    is_net_error = any(k in err_str for k in net_keywords) or bool(HTTP_SERVER_ERROR_PATTERN.search(err_str))
    if is_net_error:
        if not _has_auth_indicator(err_str):
            return True

    if client is not None:
        clean_c_type = _normalize_error_type(getattr(client, "last_error_type", None))
        if clean_c_type in ("auth", "schema", "parse", "validation"):
            return False
        if clean_c_type == "network":
            return True
        if clean_c_type == "http":
            c_err = getattr(client, "last_error", None)
            if isinstance(c_err, str) and _classify_http_error_message(c_err) == "network":
                return True
        c_err = getattr(client, "last_error", None)
        if isinstance(c_err, str):
            c_err_lower = c_err.lower()
            c_is_net = any(k in c_err_lower for k in net_keywords) or bool(HTTP_SERVER_ERROR_PATTERN.search(c_err_lower))
            if c_is_net and not _has_auth_indicator(c_err_lower):
                return True

    return False


def _is_stale_exhausted_cache(
    cached_entry: Any,
    rot_engine: Any,
    model_key: str,
    now: float,
    ttl_seconds: float = 300.0,
    clock_skew_tolerance: float = 5.0,
) -> bool:
    """Returns True if cached_entry is non-dict, unparseable, or holds a 0% quota that is stale/expired."""
    if not isinstance(cached_entry, dict):
        return True
    if rot_engine is None or not hasattr(rot_engine, "get_quota_status"):
        return True
    status = rot_engine.get_quota_status(cached_entry, model_key=model_key)
    if status is None:
        return True
    if status.fraction > 0.0:
        return False
    cached_at_val = cached_entry.get("cached_at")
    c_at = 0.0
    if cached_at_val is not None and not isinstance(cached_at_val, bool):
        try:
            c_at = float(cached_at_val)
            if not math.isfinite(c_at) or c_at <= 0:
                c_at = 0.0
        except (ValueError, TypeError, OverflowError):
            c_at = 0.0

    is_expired = (c_at <= 0.0) or (now - c_at > ttl_seconds) or (now - c_at < -clock_skew_tolerance)
    try:
        curr_dt = datetime.fromtimestamp(now, tz=timezone.utc)
        is_reset_elapsed = status.reset_time <= curr_dt
    except (ValueError, TypeError, OverflowError, OSError):
        is_reset_elapsed = False

    return is_expired or is_reset_elapsed


def _sanitize_user_agent_candidate(candidate: object) -> str | None:
    """Validates a User-Agent candidate, rejecting non-strings, empty values, and CR/LF injection."""
    if not isinstance(candidate, str):
        return None
    if "\r" in candidate or "\n" in candidate:
        return None
    cleaned = candidate.strip()
    return cleaned if cleaned else None


def resolve_quota_user_agent(custom_user_agent: str | None = None) -> str:
    """Resolves the outbound CloudCode User-Agent strictly in-process with zero subprocess or disk I/O.

    Priority:
    1. Trimmed non-empty custom_user_agent argument.
    2. Trimmed non-empty AGY_QUOTA_USER_AGENT environment variable.
    3. DEFAULT_QUOTA_USER_AGENT ("antigravity/hub/2.24.0").
    """
    explicit = _sanitize_user_agent_candidate(custom_user_agent)
    if explicit is not None:
        return explicit
    from_env = _sanitize_user_agent_candidate(os.environ.get("AGY_QUOTA_USER_AGENT"))
    if from_env is not None:
        return from_env
    return DEFAULT_QUOTA_USER_AGENT


def _validate_http_url(url: str) -> urllib.parse.SplitResult:
    """Validates that a URL uses http/https with a non-empty netloc and hostname."""
    if any(ord(ch) < 32 for ch in url):
        raise ValueError("Invalid URL containing control characters.")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ValueError(
            f"Invalid URL scheme '{parsed.scheme}'. Only http:// and https:// are permitted."
        )
    _ = parsed.port
    return parsed


def _normalize_quota_endpoint_url(candidate: str) -> str:
    """Normalizes and validates a CloudCode base or full URL to the quota summary endpoint path."""
    cleaned = candidate.strip().rstrip("/")
    if not cleaned:
        raise ValueError("Invalid URL: endpoint cannot be empty.")
    if any(ord(ch) < 32 for ch in cleaned):
        raise ValueError("Invalid URL containing control characters.")

    if "://" in cleaned or cleaned.startswith("/"):
        _validate_http_url(cleaned)
    else:
        authority = cleaned.split("/", 1)[0]
        if ":" in authority and not _HOST_PORT_AUTHORITY_PATTERN.match(authority):
            _validate_http_url(cleaned)
        cleaned = f"https://{cleaned}"
        _validate_http_url(cleaned)

    if cleaned.endswith(QUOTA_SUMMARY_PATH):
        return cleaned
    return f"{cleaned}{QUOTA_SUMMARY_PATH}"


def resolve_fallback_quota_endpoint(custom_fallback: str | None = None) -> str | None:
    """Resolves the opt-in fallback CloudCode quota endpoint enforcing same-environment affinity.

    Returns None by default when AGY_FALLBACK_CLOUD_CODE_ENDPOINT is unset.
    Explicit empty or whitespace-only custom_fallback suppresses environment fallback.
    """
    candidate: str | None = None
    if custom_fallback is not None:
        if not isinstance(custom_fallback, str):
            return None
        stripped = custom_fallback.strip()
        if not stripped:
            return None
        candidate = stripped
    else:
        env_raw = os.environ.get("AGY_FALLBACK_CLOUD_CODE_ENDPOINT", "")
        if not isinstance(env_raw, str):
            return None
        stripped = env_raw.strip()
        if not stripped:
            return None
        candidate = stripped

    if not candidate.rstrip("/"):
        return None
    return _normalize_quota_endpoint_url(candidate)


def resolve_quota_endpoint(
    custom_endpoint: str | None = None,
    supervisor: Any | None = None,
) -> str:
    """Resolves the CloudCode quota summary endpoint URL.

    Resolution order:
    1. custom_endpoint if provided.
    2. Environment variable AGY_CLOUD_CODE_ENDPOINT or CLOUD_CODE_ENDPOINT.
    3. Dynamic detection from running language_server process via supervisor.
    4. Default: DEFAULT_QUOTA_ENDPOINT (https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary).
    """
    candidate: str | None = None

    if custom_endpoint and isinstance(custom_endpoint, str) and custom_endpoint.strip():
        candidate = custom_endpoint.strip()
    elif os.environ.get("AGY_CLOUD_CODE_ENDPOINT", "").strip():
        candidate = os.environ.get("AGY_CLOUD_CODE_ENDPOINT", "").strip()
    elif os.environ.get("CLOUD_CODE_ENDPOINT", "").strip():
        candidate = os.environ.get("CLOUD_CODE_ENDPOINT", "").strip()
    elif supervisor is not None and hasattr(supervisor, "get_cloud_code_endpoint"):
        try:
            detected = supervisor.get_cloud_code_endpoint()
            if isinstance(detected, str) and detected.strip():
                candidate = detected.strip()
        except Exception:
            pass
    else:
        try:
            from agy_switcher.supervisor import ProcessSupervisor
            ps = ProcessSupervisor()
            detected = ps.get_cloud_code_endpoint()
            if isinstance(detected, str) and detected.strip():
                candidate = detected.strip()
        except Exception:
            pass

    if not candidate:
        return DEFAULT_QUOTA_ENDPOINT

    return _normalize_quota_endpoint_url(candidate)


def _is_claude_key(key: object) -> bool:
    """Returns True if a dict key represents a retired Claude/Anthropic model entry."""
    if not isinstance(key, str):
        return False
    lowered = key.strip().lower()
    return "claude" in lowered or "anthropic" in lowered


def _is_stripped_cache_key(key: object) -> bool:
    """Returns True if a cache dict key is a retired Claude key or ephemeral validation_url."""
    return _is_claude_key(key) or (isinstance(key, str) and key.strip().lower() == "validation_url")


@dataclass(slots=True)
class _StripFrame:
    obj: object
    obj_id: int
    is_dict: bool
    pending_dict: list[tuple[object, object]]
    pending_list: list[object]
    result_dict: dict[object, object]
    result_list: list[object]
    modified: bool = False
    pending_key: object = None


def _make_strip_frame(node: dict[object, object] | list[object]) -> _StripFrame:
    if isinstance(node, dict):
        return _StripFrame(
            obj=node,
            obj_id=id(node),
            is_dict=True,
            pending_dict=list(reversed(node.items())),
            pending_list=[],
            result_dict={},
            result_list=[],
        )
    return _StripFrame(
        obj=node,
        obj_id=id(node),
        is_dict=False,
        pending_dict=[],
        pending_list=list(reversed(node)),
        result_dict={},
        result_list=[],
    )


def _strip_claude_keys_recursive(
    value: object,
    _seen: set[int] | None = None,
) -> tuple[object, bool]:
    """Iteratively strips retired Claude/Anthropic keys from nested dicts and lists.

    Callers iterate the top-level 'accounts' mapping separately so account aliases
    containing 'claude' are not mistakenly deleted.
    """
    if not isinstance(value, (dict, list)):
        return value, False

    seen = _seen if _seen is not None else set()
    root_id = id(value)
    if root_id in seen:
        return ({} if isinstance(value, dict) else []), True

    seen.add(root_id)
    stack: list[_StripFrame] = [_make_strip_frame(value)]
    try:
        while stack:
            top = stack[-1]
            if top.is_dict:
                if top.pending_dict:
                    k, v = top.pending_dict.pop()
                    if _is_stripped_cache_key(k):
                        top.modified = True
                        continue
                    if not isinstance(v, (dict, list)):
                        top.result_dict[k] = v
                        continue
                    v_id = id(v)
                    if v_id in seen:
                        top.modified = True
                        top.result_dict[k] = {} if isinstance(v, dict) else []
                        continue
                    top.pending_key = k
                    seen.add(v_id)
                    stack.append(_make_strip_frame(v))
                    continue
            else:
                if top.pending_list:
                    v = top.pending_list.pop()
                    if not isinstance(v, (dict, list)):
                        top.result_list.append(v)
                        continue
                    v_id = id(v)
                    if v_id in seen:
                        top.modified = True
                        top.result_list.append({} if isinstance(v, dict) else [])
                        continue
                    seen.add(v_id)
                    stack.append(_make_strip_frame(v))
                    continue

            finished = stack.pop()
            seen.discard(finished.obj_id)
            finished_val: object = finished.result_dict if finished.is_dict else finished.result_list
            if not stack:
                return finished_val, finished.modified
            parent = stack[-1]
            if parent.is_dict:
                parent.result_dict[parent.pending_key] = finished_val
            else:
                parent.result_list.append(finished_val)
            if finished.modified:
                parent.modified = True
    finally:
        for frame in stack:
            seen.discard(frame.obj_id)

    return ({} if isinstance(value, dict) else []), False


def _coerce_positive_finite_float(raw_val: object) -> float | None:
    """Coerces a numeric or string timestamp candidate to a positive finite float, or None."""
    if raw_val is None or isinstance(raw_val, bool):
        return None
    if isinstance(raw_val, (int, float, str, bytes)):
        try:
            parsed = float(raw_val)
            return parsed if math.isfinite(parsed) and parsed > 0 else None
        except (ValueError, TypeError, OverflowError):
            return None
    return None


def _normalize_root_timestamp(raw_ts: object, fallback: float) -> float:
    """Normalizes a top-level cache timestamp to a positive finite float."""
    parsed = _coerce_positive_finite_float(raw_ts)
    return parsed if parsed is not None else fallback


def _normalize_cached_at(raw_val: object, fallback: float) -> int | float:
    """Normalizes an account-level cached_at timestamp, preserving valid int/float types."""
    parsed = _coerce_positive_finite_float(raw_val)
    if parsed is None:
        return fallback
    if isinstance(raw_val, int) and not isinstance(raw_val, bool):
        return raw_val
    return parsed


def _sanitize_groups_list(raw_groups: object) -> tuple[list[object] | None, bool]:
    """Filters legacy Claude/Anthropic groups from a legacy 'groups' payload."""
    if not isinstance(raw_groups, list):
        return None, True
    filtered: list[object] = []
    modified = False
    for group in raw_groups:
        if isinstance(group, dict):
            display_name = group.get("displayName")
            group_id = group.get("group")
            g_name = (
                display_name
                if isinstance(display_name, str) and display_name.strip()
                else (group_id if isinstance(group_id, str) else "")
            )
            g_lower = g_name.lower()
            if "claude" in g_lower or "anthropic" in g_lower:
                modified = True
                continue
        filtered.append(group)
    if not filtered:
        return None, True
    return filtered, modified


def _sanitize_account_entry(
    acc_val: object,
    *,
    root_ts: float | None = None,
) -> tuple[dict[str, object] | None, bool]:
    """Sanitizes a single account quota entry, stripping legacy Claude keys and errors."""
    if not isinstance(acc_val, dict) or not acc_val or acc_val.get("error") or acc_val.get("error_reason"):
        return None, True

    stripped_obj, modified = _strip_claude_keys_recursive(acc_val)
    if not isinstance(stripped_obj, dict):
        return None, True

    entry: dict[str, object] = {k: v for k, v in stripped_obj.items() if isinstance(k, str)}
    if len(entry) != len(stripped_obj):
        modified = True

    if "gemini" in entry:
        m_val = entry["gemini"]
        if isinstance(m_val, dict) and "buckets" in m_val:
            buckets_val = m_val["buckets"]
            if isinstance(buckets_val, dict) and not buckets_val and "quota" not in m_val:
                m_val = {k: v for k, v in m_val.items() if k != "buckets"}
                entry["gemini"] = m_val
                modified = True
        if not isinstance(m_val, dict) or not m_val or m_val.get("error") or m_val.get("error_reason"):
            del entry["gemini"]
            modified = True

    for k in list(entry.keys()):
        if k not in ("cached_at", "timestamp"):
            v = entry[k]
            if isinstance(v, dict) and (v.get("error") or v.get("error_reason")):
                del entry[k]
                modified = True

    if "groups" in entry:
        clean_groups, groups_modified = _sanitize_groups_list(entry["groups"])
        if clean_groups is None:
            del entry["groups"]
            modified = True
        elif groups_modified:
            entry["groups"] = clean_groups
            modified = True

    gemini_val = entry.get("gemini")
    quota_val = entry.get("quota")
    groups_val = entry.get("groups")
    has_model = isinstance(gemini_val, dict) and bool(gemini_val)
    has_legacy_quota = (
        "quota" in entry
        and quota_val is not None
        and not isinstance(quota_val, bool)
    )
    has_legacy_groups = isinstance(groups_val, list) and len(groups_val) > 0
    if not (has_model or has_legacy_quota or has_legacy_groups):
        return None, True

    if root_ts is not None:
        entry["cached_at"] = _normalize_cached_at(entry.get("cached_at"), root_ts)

    return entry, modified


def _sanitize_accounts_map(
    accounts_map: object,
    *,
    root_ts: float | None = None,
) -> tuple[dict[str, dict[str, object]], bool]:
    """Sanitizes the 'accounts' mapping, removing invalid keys, non-dicts, and Claude data."""
    if not isinstance(accounts_map, dict):
        return {}, True

    sanitized_accounts: dict[str, dict[str, object]] = {}
    modified = False
    for raw_key, raw_entry in accounts_map.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            modified = True
            continue
        clean_key = raw_key.strip()
        if clean_key != raw_key:
            modified = True

        clean_entry, entry_modified = _sanitize_account_entry(raw_entry, root_ts=root_ts)
        if entry_modified:
            modified = True
        if clean_entry is None:
            continue

        if clean_key in sanitized_accounts:
            merged = dict(sanitized_accounts[clean_key])
            merged.update(clean_entry)
            sanitized_accounts[clean_key] = merged
            modified = True
        else:
            sanitized_accounts[clean_key] = clean_entry

    return sanitized_accounts, modified


def _sanitize_cache_payload(
    data: object,
    *,
    normalize_timestamps: bool = False,
    fallback_ts: float | None = None,
) -> tuple[dict[str, object], bool]:
    """Sanitizes a full quota cache dict to conform to the Gemini-Exclusive schema."""
    ts_fallback = fallback_ts if fallback_ts is not None else time.time()
    if not isinstance(data, dict):
        if normalize_timestamps:
            return {"timestamp": ts_fallback, "accounts": {}}, True
        return {}, False

    root_ts = _normalize_root_timestamp(data.get("timestamp"), ts_fallback) if normalize_timestamps else None
    sanitized: dict[str, object] = {}
    modified = False

    for raw_k, raw_v in data.items():
        if not isinstance(raw_k, str):
            modified = True
            continue
        if raw_k == "accounts":
            clean_accounts, acc_mod = _sanitize_accounts_map(raw_v, root_ts=root_ts)
            sanitized["accounts"] = clean_accounts
            if acc_mod:
                modified = True
        elif _is_stripped_cache_key(raw_k):
            modified = True
        else:
            clean_v, child_mod = _strip_claude_keys_recursive(raw_v)
            sanitized[raw_k] = clean_v
            if child_mod:
                modified = True

    if normalize_timestamps:
        sanitized["timestamp"] = root_ts
        if "accounts" not in sanitized:
            sanitized["accounts"] = {}

    return sanitized, modified


def _read_bounded_http_error_body(
    exc: urllib.error.HTTPError,
    max_bytes: int = MAX_HTTP_ERROR_BODY_BYTES,
) -> bytes:
    """Reads at most max_bytes from an HTTPError response stream without raising."""
    read_fn = getattr(exc, "read", None)
    if not callable(read_fn):
        return b""
    try:
        raw = read_fn(max_bytes)
    except (OSError, ValueError, AttributeError):
        return b""
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw[:max_bytes])
    if isinstance(raw, str):
        return raw.encode("utf-8", errors="replace")[:max_bytes]
    return b""


def _extract_help_validation_url(details: list[Any]) -> str | None:
    """Extracts the first allowlisted validation URL from google.rpc.Help links."""
    for item in details:
        if not isinstance(item, dict):
            continue
        type_val = item.get("@type")
        if not (isinstance(type_val, str) and type_val.endswith("google.rpc.Help")):
            continue
        links = item.get("links")
        if not isinstance(links, list):
            continue
        for link in links:
            if not isinstance(link, dict):
                continue
            raw_link_url = link.get("url")
            candidate = normalize_validation_url(
                raw_link_url if isinstance(raw_link_url, str) else None,
                email=None,
            )
            if candidate is not None:
                return candidate
    return None


def _parse_validation_required_error(raw_body: bytes) -> tuple[str | None, str | None]:
    """Parses Google RPC ErrorInfo/Help details from an HTTP 403 body for VALIDATION_REQUIRED."""
    if not raw_body:
        return None, None
    try:
        payload = json.loads(raw_body.decode("utf-8", errors="replace"))
    except (json.JSONDecodeError, ValueError, RecursionError):
        return None, None

    if not isinstance(payload, dict):
        return None, None
    error_obj = payload.get("error")
    if not isinstance(error_obj, dict):
        return None, None
    details = error_obj.get("details")
    if not isinstance(details, list):
        return None, None

    matched_error_info: dict[str, Any] | None = None
    for item in details:
        if not isinstance(item, dict):
            continue
        type_val = item.get("@type")
        reason_val = item.get("reason")
        if (
            isinstance(type_val, str)
            and type_val.endswith("google.rpc.ErrorInfo")
            and isinstance(reason_val, str)
            and reason_val.strip() == VALIDATION_REQUIRED_REASON
        ):
            matched_error_info = item
            break

    if matched_error_info is None:
        return None, None

    extracted_url: str | None = None
    metadata = matched_error_info.get("metadata")
    if isinstance(metadata, dict):
        raw_url = metadata.get("validation_url")
        extracted_url = normalize_validation_url(
            raw_url if isinstance(raw_url, str) else None,
            email=None,
        )

    if extracted_url is None:
        extracted_url = _extract_help_validation_url(details)

    return VALIDATION_REQUIRED_REASON, extracted_url


class QuotaClient:
    """Client for fetching and caching quota telemetry from Google CloudCode API."""

    def __init__(
        self,
        engine_or_client_id: Any = DEFAULT_CLIENT_ID,
        client_secret: str = DEFAULT_CLIENT_SECRET,
        timeout: float = 2.0,
        cache_dir: Path | None = None,
        engine: Any | None = None,
        quota_endpoint: str | None = None,
        fallback_quota_endpoint: str | None = None,
        user_agent: str | None = None,
    ) -> None:
        target_engine = engine if engine is not None else (
            engine_or_client_id if hasattr(engine_or_client_id, "cache_dir") else None
        )
        if target_engine is not None:
            self.engine = target_engine
            self.cache_dir = cache_dir or getattr(target_engine, "cache_dir", None) or (Path.home() / ".antigravity-vault" / "cache")
            self.client_id = DEFAULT_CLIENT_ID
        else:
            self.engine = None
            self.client_id = engine_or_client_id
            self.cache_dir = cache_dir or (Path.home() / ".antigravity-vault" / "cache")
        self.client_secret = client_secret
        self.timeout = timeout
        self.token_endpoint = "https://oauth2.googleapis.com/token"
        self.user_agent = resolve_quota_user_agent(user_agent)

        supervisor = getattr(target_engine, "supervisor", None)
        self.quota_endpoint = resolve_quota_endpoint(quota_endpoint, supervisor=supervisor)
        resolved_fallback = resolve_fallback_quota_endpoint(fallback_quota_endpoint)
        self.fallback_quota_endpoint = (
            resolved_fallback if resolved_fallback != self.quota_endpoint else None
        )
        self.cache_file = getattr(target_engine, "cache_file", None) or (self.cache_dir / "last_known_quota.json")
        self._local = threading.local()

    @property
    def last_error(self) -> str | None:
        return getattr(self._local, "last_error", None)

    @last_error.setter
    def last_error(self, val: str | None) -> None:
        self._local.last_error = val

    @property
    def last_error_type(self) -> str | None:
        return getattr(self._local, "last_error_type", None)

    @last_error_type.setter
    def last_error_type(self, val: str | None) -> None:
        self._local.last_error_type = val

    @property
    def last_error_reason(self) -> str | None:
        return getattr(self._local, "last_error_reason", None)

    @last_error_reason.setter
    def last_error_reason(self, val: str | None) -> None:
        self._local.last_error_reason = val

    @property
    def last_validation_url(self) -> str | None:
        return getattr(self._local, "last_validation_url", None)

    @last_validation_url.setter
    def last_validation_url(self, val: str | None) -> None:
        self._local.last_validation_url = val

    def refresh_access_token(self, refresh_token: str) -> dict[str, Any] | None:
        """Refreshes the OAuth access token."""
        self.last_error = None
        self.last_error_type = None
        self.last_error_reason = None
        self.last_validation_url = None
        if not refresh_token or not isinstance(refresh_token, str) or not refresh_token.strip():
            self.last_error = "Missing refresh token"
            self.last_error_type = "auth"
            return None
        data = urllib.parse.urlencode({
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "refresh_token": refresh_token.strip(),
            "grant_type": "refresh_token",
        }).encode("utf-8")

        _validate_http_url(self.token_endpoint)
        req = urllib.request.Request(self.token_endpoint, data=data, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8")
                token_data = json.loads(body)
                if not isinstance(token_data, dict):
                    self.last_error = "Token refresh response invalid"
                    self.last_error_type = "auth"
                    return None
                if "error" in token_data:
                    oauth_err = str(token_data.get("error") or "").strip()
                    self.last_error = (
                        f"Token refresh rejected: {oauth_err}" if oauth_err else "Token refresh rejected"
                    )
                    self.last_error_type = "auth"
                    return None
                raw_token = token_data.get("access_token")
                if not isinstance(raw_token, str) or not raw_token.strip():
                    self.last_error = "Token refresh response missing access_token"
                    self.last_error_type = "auth"
                    return None
                raw_exp = token_data.get("expires_in", 3600)
                expires_in = _sanitize_expires_in(raw_exp, default=3600)
                return {
                    "access_token": raw_token.strip(),
                    "expires_in": expires_in,
                }
        except urllib.error.HTTPError as e:
            err_detail = f"HTTP Error {e.code}: {e.reason}"
            body_text = ""
            try:
                if getattr(e, "fp", None) is not None:
                    raw_body = e.read()
                    if isinstance(raw_body, (bytes, bytearray)):
                        body_text = bytes(raw_body).decode("utf-8", errors="replace")
            except Exception:
                body_text = ""
            finally:
                try:
                    e.close()
                except Exception:
                    pass
            if body_text:
                try:
                    err_json = json.loads(body_text)
                    if isinstance(err_json, dict) and err_json.get("error"):
                        oauth_err = str(err_json.get("error", "")).strip()
                        err_detail = f"{err_detail} ({oauth_err})"
                except Exception:
                    if "invalid_grant" in body_text.lower():
                        err_detail = f"{err_detail} (invalid_grant)"
            if e.code in (400, 401, 403):
                self.last_error = f"Token refresh rejected: {err_detail}"
                self.last_error_type = "auth"
            elif e.code >= 500 or e.code in (408, 429):
                self.last_error = f"Token refresh network error: {err_detail}"
                self.last_error_type = "network"
            elif _has_auth_indicator(err_detail):
                self.last_error = f"Token refresh rejected: {err_detail}"
                self.last_error_type = "auth"
            else:
                self.last_error = f"Token refresh failed: {err_detail}"
                self.last_error_type = "http"
            print(f"[QuotaClient] Failed to refresh token: {err_detail}", file=sys.stderr)
            return None
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            self.last_error = f"Token refresh parse error: {e}"
            self.last_error_type = "parse"
            print(f"[QuotaClient] Failed to refresh token: {e}", file=sys.stderr)
            return None
        except Exception as e:
            if not isinstance(e, (urllib.error.URLError, TimeoutError, OSError)) and type(e).__module__ != "http.client":
                raise
            self.last_error = f"Token refresh network error: {e}"
            self.last_error_type = "network"
            print(f"[QuotaClient] Failed to refresh token: {e}", file=sys.stderr)
            return None

    def parse_quota_response(self, raw_resp: object) -> dict[str, Any]:
        """Parses CloudCode response into the standardized Gemini Quota Schema.

        Extracts weekly and five-hour quota metrics exclusively for Gemini Models
        under the 'gemini' key, completely ignoring any third-party or Claude models.
        """
        if not isinstance(raw_resp, dict):
            return {}
        groups = raw_resp.get("groups")
        if not isinstance(groups, list) or not groups:
            return {}

        result: dict[str, Any] = {}
        for group in groups:
            if not isinstance(group, dict):
                continue
            display_name = group.get("displayName")
            group_id = group.get("group")
            if isinstance(display_name, str) and display_name.strip():
                group_name = display_name
            elif isinstance(group_id, str) and group_id.strip():
                group_name = group_id
            else:
                continue

            group_name_lower = group_name.lower()
            if "gemini" in group_name_lower and "claude" not in group_name_lower and "anthropic" not in group_name_lower:
                key = "gemini"
            else:
                continue

            buckets_raw = group.get("buckets", [])
            if not isinstance(buckets_raw, list) or not buckets_raw:
                continue

            buckets: dict[str, dict[str, Any]] = {}
            parsed_buckets_list: list[tuple[int, float, int, dict[str, Any]]] = []

            for b in buckets_raw:
                if not isinstance(b, dict):
                    continue
                raw_bucket_obj = b.get("bucketId")
                if not isinstance(raw_bucket_obj, str):
                    continue
                raw_bucket_id = raw_bucket_obj.strip().lower()
                if any(x in raw_bucket_id for x in ("five_hour", "five_hours", "5h", "rolling_5h", "5_hour", "5-hour")):
                    norm_id = "5h"
                elif any(x in raw_bucket_id for x in ("weekly", "week", "7d")):
                    norm_id = "weekly"
                else:
                    norm_id = re.sub(r"[^a-z0-9_]", "", raw_bucket_id)

                if not norm_id:
                    continue

                frac = b.get("remainingFraction")
                if frac is None or isinstance(frac, bool):
                    frac_val = 0.0
                else:
                    try:
                        frac_val = float(frac)
                        if not math.isfinite(frac_val):
                            frac_val = 0.0
                    except (ValueError, TypeError, OverflowError):
                        frac_val = 0.0
                frac_val = max(0.0, min(1.0, frac_val))

                quota_pct = int(round(frac_val * 100))

                reset_time_val = b.get("resetTime")
                reset_time = 0
                if isinstance(reset_time_val, bool):
                    reset_time = 0
                elif isinstance(reset_time_val, (int, float)):
                    if math.isfinite(reset_time_val):
                        reset_time = max(0, int(reset_time_val))
                elif isinstance(reset_time_val, str) and reset_time_val.strip():
                    cleaned_rt = reset_time_val.strip()
                    if cleaned_rt.isdigit():
                        reset_time = max(0, int(cleaned_rt))
                    else:
                        try:
                            rt = cleaned_rt.replace("Z", "+00:00")
                            dt = datetime.fromisoformat(rt)
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=timezone.utc)
                            ts = dt.timestamp()
                            if math.isfinite(ts):
                                reset_time = max(0, int(ts))
                        except Exception:
                            reset_time = 0

                bucket_info = {
                    "quota": quota_pct,
                    "reset_time": reset_time,
                }
                buckets[norm_id] = bucket_info
                parsed_buckets_list.append((quota_pct, frac_val, reset_time, bucket_info))

            if not parsed_buckets_list:
                continue

            # Deterministic 2-tier comparison for top-level worst-case values:
            # Primary: lowest remainingFraction ascending (raw unrounded float)
            # Secondary: earliest reset_time ascending (break ties by earliest reset timestamp)
            def _worst_key(item: tuple[int, float, int, dict[str, Any]]) -> tuple[float, float]:
                pct, _f_val, r_time, _ = item
                r_key = float(r_time) if r_time > 0 else float("inf")
                return (_f_val, r_key)

            worst_pct, worst_frac, worst_reset, _ = min(parsed_buckets_list, key=_worst_key)

            result[key] = {
                "quota": worst_pct,
                "reset_time": worst_reset,
                "cached": False,
                "buckets": buckets,
            }

        return result

    def _execute_quota_request(self, endpoint: str, access_token: str) -> dict[str, Any]:
        """Sends HTTP POST to a single CloudCode endpoint and parses response."""
        _validate_http_url(endpoint)
        req = urllib.request.Request(
            endpoint,
            data=b'{"project": ""}',
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
                "User-Agent": self.user_agent,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            body = resp.read().decode("utf-8")
            raw_data = json.loads(body)
            return self.parse_quota_response(raw_data)

    def fetch_quota(
        self,
        access_token: str | dict[str, Any],
        refresh_token: str | None = None,
        on_refresh: Any | None = None,
    ) -> dict[str, Any]:
        """Fetches quota from the internal CloudCode API."""
        if isinstance(access_token, dict):
            access_token = str(access_token.get("access_token", "")).strip()
        elif isinstance(access_token, str):
            access_token = access_token.strip()
        else:
            access_token = str(access_token or "").strip()

        self.last_error = None
        self.last_error_type = None
        self.last_error_reason = None
        self.last_validation_url = None

        if not access_token:
            return {}

        endpoints = [self.quota_endpoint]
        if self.fallback_quota_endpoint and self.fallback_quota_endpoint != self.quota_endpoint:
            endpoints.append(self.fallback_quota_endpoint)

        for idx, endpoint in enumerate(endpoints):
            has_fallback = (len(endpoints) > 1 and idx == 0)
            try:
                parsed = self._execute_quota_request(endpoint, access_token)
                if not parsed:
                    drift_msg = (
                        'Quota Gating Drift: CloudCode HTTP 200 response missing "Gemini Models" '
                        "(possible User-Agent or upstream API gating; override via AGY_QUOTA_USER_AGENT)"
                    )
                    self.last_error = drift_msg
                    self.last_error_type = "schema"
                    print(f"[QuotaClient] Warning: {drift_msg}", file=sys.stderr)
                    return {}
                return parsed
            except urllib.error.HTTPError as e:
                raw_error_body = b""
                try:
                    if e.code == 403:
                        raw_error_body = _read_bounded_http_error_body(e, MAX_HTTP_ERROR_BODY_BYTES)
                finally:
                    try:
                        e.close()
                    except Exception:
                        pass
                if e.code == 401 and refresh_token:
                    new_token_data = self.refresh_access_token(refresh_token)
                    if new_token_data:
                        new_tok_str = new_token_data.get("access_token") if isinstance(new_token_data, dict) else str(new_token_data)
                        if new_tok_str and isinstance(new_tok_str, str) and new_tok_str.strip():
                            if on_refresh:
                                try:
                                    on_refresh(new_token_data)
                                except Exception:
                                    pass
                            return self.fetch_quota(new_tok_str.strip(), refresh_token=None)
                    self.last_error = "Token refresh rejected"
                    self.last_error_type = "auth"
                    print(f"[QuotaClient] HTTP Error {e.code}: {e.reason}", file=sys.stderr)
                    return {}
                elif e.code in (401, 403):
                    if e.code == 403:
                        error_reason, validation_url = _parse_validation_required_error(raw_error_body)
                        if error_reason == VALIDATION_REQUIRED_REASON:
                            self.last_error = f"HTTP Error {e.code}: {e.reason} ({VALIDATION_REQUIRED_REASON})"
                            self.last_error_type = "auth"
                            self.last_error_reason = VALIDATION_REQUIRED_REASON
                            self.last_validation_url = validation_url
                            print(f"[QuotaClient] {self.last_error}", file=sys.stderr)
                            return {}
                    self.last_error = f"HTTP Error {e.code}: {e.reason}"
                    self.last_error_type = "auth"
                    print(f"[QuotaClient] HTTP Error {e.code}: {e.reason}", file=sys.stderr)
                    return {}
                elif has_fallback and (e.code >= 500 or e.code in (404, 408, 429)):
                    print(f"[QuotaClient] Primary endpoint HTTP {e.code}. Falling back to {self.fallback_quota_endpoint}", file=sys.stderr)
                    continue
                else:
                    self.last_error = f"HTTP Error {e.code}: {e.reason}"
                    self.last_error_type = "http"
                    print(f"[QuotaClient] HTTP Error {e.code}: {e.reason}", file=sys.stderr)
                    return {}
            except Exception as e:
                if (
                    not isinstance(
                        e,
                        (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, UnicodeDecodeError),
                    )
                    and type(e).__module__ != "http.client"
                ):
                    raise
                if has_fallback:
                    print(f"[QuotaClient] Primary endpoint error ({e}). Falling back to {self.fallback_quota_endpoint}", file=sys.stderr)
                    continue
                self.last_error = f"Network or Parse Error: {e}"
                self.last_error_type = "parse" if isinstance(e, (json.JSONDecodeError, UnicodeDecodeError)) else "network"
                print(f"[QuotaClient] Network or Parse Error: {e}", file=sys.stderr)
                return {}

        return {}

    @staticmethod
    def _sanitize_cache_dict(data: object) -> tuple[dict[str, Any], bool]:
        """Strips legacy 'claude' keys and retains only valid 'gemini' quota records."""
        return _sanitize_cache_payload(data, normalize_timestamps=False)

    def _read_and_sanitize_cache_file(
        self,
        cache_path: Path,
        *,
        persist_sanitized: bool,
    ) -> dict[str, object]:
        """Reads and sanitizes a JSON cache file, returning {} on corruption or I/O errors."""
        try:
            if not cache_path.is_file():
                return {}
            raw_text = cache_path.read_text(encoding="utf-8")
            loaded: object = json.loads(raw_text)
            if not isinstance(loaded, dict):
                return {}
            sanitized, modified = _sanitize_cache_payload(loaded, normalize_timestamps=False)
            if modified and persist_sanitized:
                persisted, _ = _sanitize_cache_payload(
                    sanitized,
                    normalize_timestamps=True,
                    fallback_ts=time.time(),
                )
                try:
                    self.save_cache(persisted, merge=False)
                except (OSError, TypeError, ValueError, RecursionError, OverflowError):
                    pass
                return persisted
            return sanitized
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError, OverflowError):
            return {}

    def load_cache(self) -> dict[str, Any]:
        """Loads cached quota data from vault cache or legacy fallback.

        Automatically sanitizes on-disk cache by stripping legacy 'claude'
        sub-keys and persisting sanitized cache adhering to Gemini-Exclusive schema.
        """
        with _CACHE_LOCK:
            cache_path = Path(self.cache_file)
            try:
                os.lstat(cache_path)
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                return {}
            else:
                return self._read_and_sanitize_cache_file(cache_path, persist_sanitized=True)

            try:
                legacy_cache = Path.home() / ".gemini" / "config" / "skills" / "agy-quota-checker" / "last_known_quota.json"
                os.lstat(legacy_cache)
            except (FileNotFoundError, OSError, ValueError, RuntimeError):
                return {}
            return self._read_and_sanitize_cache_file(legacy_cache, persist_sanitized=False)

    def _prepare_cache_payload_for_save(
        self,
        data: object,
        *,
        merge: bool,
        evict_keys: list[str] | set[str] | None,
    ) -> dict[str, object]:
        """Sanitizes incoming quota cache data and merges with existing cache when requested."""
        if not isinstance(data, dict):
            return {
                "timestamp": time.time(),
                "accounts": {},
            }

        now_ts = time.time()
        incoming_clean, _ = _sanitize_cache_payload(
            data,
            normalize_timestamps=True,
            fallback_ts=now_ts,
        )
        raw_incoming_accounts = incoming_clean.get("accounts")
        incoming_valid: dict[str, dict[str, object]] = (
            raw_incoming_accounts if isinstance(raw_incoming_accounts, dict) else {}
        )
        root_ts = incoming_clean["timestamp"]

        if not merge:
            if evict_keys:
                for ev in evict_keys:
                    if isinstance(ev, str):
                        incoming_valid.pop(ev.strip(), None)
            return incoming_clean

        current = self.load_cache()
        fallback = root_ts if isinstance(root_ts, float) else now_ts
        current_clean, _ = (
            _sanitize_cache_payload(
                current,
                normalize_timestamps=True,
                fallback_ts=fallback,
            )
            if isinstance(current, dict)
            else ({"accounts": {}}, False)
        )
        raw_curr_accounts = current_clean.get("accounts")
        merged_accounts: dict[str, dict[str, object]] = (
            dict(raw_curr_accounts) if isinstance(raw_curr_accounts, dict) else {}
        )
        for acc_name, incoming_acc in incoming_valid.items():
            if acc_name in merged_accounts:
                merged_entry = dict(merged_accounts[acc_name])
                merged_entry.update(incoming_acc)
                merged_accounts[acc_name] = merged_entry
            else:
                merged_accounts[acc_name] = incoming_acc
        if evict_keys:
            for ev in evict_keys:
                if isinstance(ev, str):
                    merged_accounts.pop(ev.strip(), None)

        merged_data: dict[str, object] = {
            k: v for k, v in current_clean.items() if k != "accounts"
        }
        for k, v in incoming_clean.items():
            if k != "accounts":
                merged_data[k] = v
        merged_data["accounts"] = merged_accounts
        merged_data["timestamp"] = root_ts
        return merged_data

    def save_cache(
        self,
        data: dict[str, Any],
        merge: bool = True,
        evict_keys: list[str] | set[str] | None = None,
    ) -> None:
        """Atomically saves quota cache to vault cache directory protected by threading.RLock.

        Guarantees:
        1. Thread-safe execution under concurrent worker threads.
        2. Top-level 'timestamp' field is always present, defaulting to time.time()
           if absent, boolean, non-positive, or invalid in incoming data.
        3. When merge=True and data contains an 'accounts' dict, existing valid
           standby accounts and their respective 'cached_at' timestamps are preserved.
        4. For valid incoming accounts lacking 'cached_at', 'cached_at' is automatically
           set to root_ts, ensuring independent freshness tracking across all callers.
        5. Invalid or error-laden accounts in incoming data are filtered out
           without corrupting existing valid cache entries. Legacy 'claude' keys
           are stripped and only healthy Gemini models are preserved.
        6. Permissions: cache directory is 0700 and cache file is 0600.
        7. Cross-mount resilience: temporary files are created in cache_file.parent,
           preventing EXDEV errors when cache_file is customized.
        """
        with _CACHE_LOCK:
            try:
                cache_target_file = Path(self.cache_file)
                target_dir = cache_target_file.parent
                target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            except (OSError, ValueError) as e:
                print(f"[QuotaClient] Failed to persist quota cache to {self.cache_file}: {e}", file=sys.stderr)
                return
            try:
                os.chmod(target_dir, 0o700)
            except OSError:
                pass
            try:
                cache_dir_path = Path(self.cache_dir)
                if cache_dir_path != target_dir:
                    cache_dir_path.mkdir(parents=True, exist_ok=True, mode=0o700)
                    os.chmod(cache_dir_path, 0o700)
            except (OSError, ValueError):
                pass

            tmp_file: str | None = None
            try:
                data_to_write = self._prepare_cache_payload_for_save(
                    data,
                    merge=merge,
                    evict_keys=evict_keys,
                )
                tmp_fd, tmp_file = tempfile.mkstemp(dir=target_dir, prefix="quota-cache-", suffix=".tmp")
                try:
                    file_handle = os.fdopen(tmp_fd, "w", encoding="utf-8")
                except Exception:
                    try:
                        os.close(tmp_fd)
                    except OSError:
                        pass
                    raise
                with file_handle as f:
                    json.dump(data_to_write, f, indent=2)
                    f.flush()
                os.chmod(tmp_file, 0o600)
                os.replace(tmp_file, cache_target_file)
                try:
                    os.chmod(cache_target_file, 0o600)
                except OSError:
                    pass
                tmp_file = None
            except (OSError, TypeError, ValueError, RecursionError, OverflowError) as e:
                print(f"[QuotaClient] Failed to persist quota cache to {self.cache_file}: {e}", file=sys.stderr)
            finally:
                if tmp_file and os.path.exists(tmp_file):
                    try:
                        os.unlink(tmp_file)
                    except OSError:
                        pass


class AuthProbeEngine(Protocol):
    """Structural interface required from a vault engine during pre-flight auth probing."""

    @property
    def accounts_dir(self) -> Path: ...
    def get_account_tokens(self, name: str) -> dict[str, str | None] | None: ...
    def update_account_access_token(
        self, name: str, access_token: str, expiry: str | None = None
    ) -> bool: ...


def dispatch_http_post(
    url: str,
    data: bytes,
    label: str,
    log: logging.Logger | None = None,
) -> threading.Thread | None:
    """Dispatches a non-blocking HTTP JSON POST on a daemon thread, catching SSL/network errors."""
    def _send() -> None:
        try:
            req = urllib.request.Request(
                url,
                data=data,
                headers={"Content-Type": "application/json", "User-Agent": "agy-switcher-watcher/1.0"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                resp.read()
        except (ssl.SSLError, urllib.error.URLError, ValueError, ConnectionError, OSError, Exception) as e:
            getattr(e, "close", lambda: None)()
            if log is not None:
                log.warning("[watch] %s alert dispatch failed: %s", label, e)
            print(f"[watch] {label} alert dispatch failed: {e}", file=sys.stderr)

    try:
        t = threading.Thread(target=_send, name=f"watcher-{label.lower()}-alert", daemon=True)
        t.start()
        return t
    except Exception as e:
        if log is not None:
            log.warning("[watch] Failed to spawn %s alert thread: %s", label, e)
        print(f"[watch] Failed to spawn {label} alert thread: {e}", file=sys.stderr)
        return None


def _persist_refreshed_token(
    engine: object,
    acc_name: str,
    new_token_data: dict[str, Any] | str,
) -> str:
    """Persists a refreshed access token via engine.update_account_access_token and returns the token string."""
    update_fn = getattr(engine, "update_account_access_token", None)
    if isinstance(new_token_data, dict):
        raw_tok = new_token_data.get("access_token")
        access_tok = raw_tok.strip() if isinstance(raw_tok, str) else ""
        if not access_tok:
            return ""
        raw_exp = new_token_data.get("expires_in", 3600)
        exp_sec = _sanitize_expires_in(raw_exp, default=3600)
        dt_cls = _get_datetime()
        expiry_iso = (dt_cls.now(timezone.utc) + timedelta(seconds=exp_sec)).strftime("%Y-%m-%dT%H:%M:%SZ")
        if callable(update_fn):
            try:
                update_fn(acc_name, access_tok, expiry=expiry_iso)
            except OSError as exc:
                print(
                    f"[agy-switch] Warning: Failed to persist refreshed token for '{acc_name}': {exc}",
                    file=sys.stderr,
                )
        return access_tok

    access_tok = new_token_data.strip() if isinstance(new_token_data, str) else ""
    if access_tok and callable(update_fn):
        try:
            update_fn(acc_name, access_tok)
        except OSError as exc:
            print(
                f"[agy-switch] Warning: Failed to persist refreshed token for '{acc_name}': {exc}",
                file=sys.stderr,
            )
    return access_tok


def _classify_probe_failure(client: Any, exc: Exception | None = None) -> tuple[str, str]:
    """Classifies a quota probe failure into (error_message, error_type)."""
    if exc is not None:
        if isinstance(exc, urllib.error.HTTPError):
            try:
                exc.close()
            except Exception:
                pass
            if exc.code in (401, 403):
                return str(exc), "auth"
            if 500 <= exc.code <= 599 or exc.code in (408, 429):
                return str(exc), "network"
        err_str = str(exc)
        err_type = "network" if _is_network_error(exc) else ("auth" if _is_auth_error(exc) else "general")
        return err_str, err_type

    raw_err = getattr(client, "last_error", None)
    err_msg = raw_err if isinstance(raw_err, str) and raw_err else "Fetch failed"
    raw_reason = getattr(client, "last_error_reason", None)
    clean_type = _normalize_error_type(getattr(client, "last_error_type", None))
    if is_validation_required_reason(raw_reason):
        err_type = "auth"
    elif clean_type == "http":
        err_type = _classify_http_error_message(err_msg)
    elif clean_type:
        err_type = clean_type
    else:
        http_class = _classify_http_error_message(err_msg)
        if http_class in ("auth", "network"):
            err_type = http_class
        else:
            err_type = "auth" if _has_auth_indicator(err_msg) else "network"
    return err_msg, err_type


def _extract_account_tokens_for_probe(engine: object, acc_name: str) -> tuple[str, str]:
    """Extracts (access_token, refresh_token) for auth probing, tolerating missing refresh_token on disk."""
    if not is_safe_account_alias(acc_name):
        return "", ""
    clean_name = acc_name.strip()

    tokens: object = None
    get_tokens_fn = getattr(engine, "get_account_tokens", None)
    if callable(get_tokens_fn):
        try:
            tokens = get_tokens_fn(clean_name)
        except (AgySwitchError, OSError):
            tokens = None
    if isinstance(tokens, dict):
        raw_access = tokens.get("access_token")
        raw_refresh = tokens.get("refresh_token")
        access_tok = raw_access.strip() if isinstance(raw_access, str) else ""
        refresh_tok = raw_refresh.strip() if isinstance(raw_refresh, str) else ""
        return access_tok, refresh_tok

    accounts_dir = getattr(engine, "accounts_dir", None)
    if isinstance(accounts_dir, (Path, str)):
        raw_data, _ = read_json_dict_safe(Path(accounts_dir) / clean_name / "token.json")
        if raw_data is not None:
            token_obj = raw_data.get("token")
            if isinstance(token_obj, dict):
                raw_access = token_obj.get("access_token")
                raw_refresh = token_obj.get("refresh_token")
                access_tok = raw_access.strip() if isinstance(raw_access, str) else ""
                refresh_tok = raw_refresh.strip() if isinstance(raw_refresh, str) else ""
                return access_tok, refresh_tok
    return "", ""


def _probe_quota_once(
    client: object,
    access_token: str,
) -> tuple[dict[str, object] | None, str, str]:
    """Executes a single quota probe without internal refresh and classifies any failure."""
    fetch_fn = getattr(client, "fetch_quota", None)
    if not callable(fetch_fn):
        return None, "Quota client missing fetch_quota", "general"
    try:
        quota_res = fetch_fn(access_token)
    except Exception as exc:
        err_msg, err_type = _classify_probe_failure(client, exc=exc)
        return None, err_msg, err_type

    if isinstance(quota_res, dict) and quota_res:
        return cast(dict[str, object], quota_res), "", ""

    err_msg, err_type = _classify_probe_failure(client, exc=None)
    return None, err_msg, err_type


def _refresh_failure_verdict(acc_name: str, err_msg: str, err_type: str | None) -> AuthProbeResult:
    """Builds the probe verdict after a failed refresh_access_token attempt."""
    resolved_type = _classify_http_error_message(err_msg) if err_type == "http" else err_type
    is_transient = resolved_type in ("network", "parse", "general") or (
        resolved_type == "http" and not _has_auth_indicator(err_msg)
    )
    if is_transient:
        print(
            f"[agy-switch] Warning: Pre-flight token refresh encountered transient error for '{acc_name}' ({err_msg}); failing open.",
            file=sys.stderr,
        )
        return {
            "ok": True,
            "account": acc_name,
            "error": err_msg,
            "error_type": resolved_type or "network",
            "refreshed": False,
            "fail_open": True,
        }
    return {
        "ok": False,
        "account": acc_name,
        "error": err_msg,
        "error_type": "auth",
        "refreshed": False,
        "fail_open": False,
    }


def _build_fail_open_probe_verdict(
    acc_name: str,
    err_msg: str,
    err_type: str,
    *,
    refreshed: bool,
    stage_label: str,
) -> AuthProbeResult:
    """Emits a stderr warning and returns a fail-open AuthProbeResult for schema drift or transient failures."""
    if err_type == "schema":
        print(
            f"[agy-switch] Warning: Pre-flight auth {stage_label} detected Quota Gating Drift for '{acc_name}' "
            f"({err_msg}); failing open (override User-Agent via AGY_QUOTA_USER_AGENT if needed).",
            file=sys.stderr,
        )
    else:
        print(
            f"[agy-switch] Warning: Pre-flight auth {stage_label} encountered transient failure for '{acc_name}' "
            f"({err_msg}); failing open.",
            file=sys.stderr,
        )
    return {
        "ok": True,
        "account": acc_name,
        "error": err_msg,
        "error_type": err_type,
        "refreshed": refreshed,
        "fail_open": True,
    }


def _is_validation_required_client(client: object) -> bool:
    """Returns True when client's thread-local last_error_reason is VALIDATION_REQUIRED."""
    return is_validation_required_reason(getattr(client, "last_error_reason", None))


def _resolve_normalized_validation_url(
    engine: object,
    account: Mapping[str, object] | str,
    acc_name: str,
    raw_url: object,
) -> str | None:
    """Resolves Token Identity email and normalizes a raw validation URL if allowlisted."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None
    acc_email = _resolve_account_email_for_validation(engine, account, acc_name)
    return normalize_validation_url(raw_url, email=acc_email)


def _build_validation_required_probe_verdict(
    engine: object,
    acc_name: str,
    client: object,
    err_msg: str,
    *,
    refreshed: bool,
) -> AuthProbeResult:
    """Builds a fail-closed AuthProbeResult for HTTP 403 VALIDATION_REQUIRED with ephemeral URL."""
    verdict: AuthProbeResult = {
        "ok": False,
        "account": acc_name,
        "error": err_msg,
        "error_type": "auth",
        "error_reason": VALIDATION_REQUIRED_REASON,
        "refreshed": refreshed,
        "fail_open": False,
    }
    normalized_url = _resolve_normalized_validation_url(
        engine,
        acc_name,
        acc_name,
        getattr(client, "last_validation_url", None),
    )
    if normalized_url is not None:
        verdict["validation_url"] = normalized_url
    return verdict


def probe_account_auth(
    engine: AuthProbeEngine,
    account_name: str,
    client: QuotaClient | None = None,
) -> AuthProbeResult:
    """Probes account credentials against CloudCode without mutating cached quota.

    On HTTP 401/403, executes 1x best-effort QuotaClient.refresh_access_token() when a
    non-empty refresh_token is available, persists the refreshed access token, and re-probes.
    Confirmed authentication failures return ok=False with error_type='auth'; Quota Gating
    Drift ('schema') and transient network/5xx failures emit a stderr warning and fail open
    (ok=True, fail_open=True).
    """
    acc_name = account_name.strip() if isinstance(account_name, str) else ""
    if not is_safe_account_alias(acc_name):
        return {
            "ok": False,
            "account": "" if not acc_name else acc_name,
            "error": "Invalid account name",
            "error_type": "validation",
            "refreshed": False,
            "fail_open": False,
        }

    access_token, refresh_token = _extract_account_tokens_for_probe(engine, acc_name)
    if not access_token:
        return {
            "ok": False,
            "account": acc_name,
            "error": "No token",
            "error_type": "auth",
            "refreshed": False,
            "fail_open": False,
        }

    if client is None:
        client = _get_quota_client_class()(timeout=2.0, engine=engine)

    quota_res, err_msg, err_type = _probe_quota_once(client, access_token)
    if quota_res is not None:
        return {
            "ok": True,
            "account": acc_name,
            "refreshed": False,
            "fail_open": False,
            "quota": quota_res,
        }

    if err_type != "auth":
        return _build_fail_open_probe_verdict(
            acc_name,
            err_msg,
            err_type,
            refreshed=False,
            stage_label="probe",
        )

    if _is_validation_required_client(client):
        return _build_validation_required_probe_verdict(
            engine,
            acc_name,
            client,
            err_msg,
            refreshed=False,
        )

    if not refresh_token:
        return {
            "ok": False,
            "account": acc_name,
            "error": err_msg,
            "error_type": "auth",
            "refreshed": False,
            "fail_open": False,
        }

    try:
        new_token_data = client.refresh_access_token(refresh_token)
    except Exception as exc:
        if isinstance(exc, urllib.error.HTTPError) and exc.code in (400, 401, 403):
            try:
                exc.close()
            except Exception:
                pass
            return _refresh_failure_verdict(acc_name, str(exc), "auth")
        ref_err_msg, ref_err_type = _classify_probe_failure(client, exc=exc)
        return _refresh_failure_verdict(acc_name, ref_err_msg, ref_err_type)

    if not new_token_data:
        ref_err_raw = getattr(client, "last_error", None)
        ref_type_raw = getattr(client, "last_error_type", None)
        refresh_err_msg = ref_err_raw if isinstance(ref_err_raw, str) and ref_err_raw else err_msg
        refresh_err_type: str | None = ref_type_raw if isinstance(ref_type_raw, str) and ref_type_raw else None
        if refresh_err_type is None and isinstance(ref_err_raw, str) and ref_err_raw.strip():
            _, refresh_err_type = _classify_probe_failure(client, exc=None)
        return _refresh_failure_verdict(acc_name, refresh_err_msg, refresh_err_type)

    refreshed_access_token = _persist_refreshed_token(engine, acc_name, new_token_data)
    if not refreshed_access_token:
        return {
            "ok": False,
            "account": acc_name,
            "error": err_msg,
            "error_type": "auth",
            "refreshed": False,
            "fail_open": False,
        }

    retry_quota, retry_err_msg, retry_err_type = _probe_quota_once(client, refreshed_access_token)
    if retry_quota is not None:
        return {
            "ok": True,
            "account": acc_name,
            "refreshed": True,
            "fail_open": False,
            "quota": retry_quota,
        }

    if retry_err_type == "auth":
        if _is_validation_required_client(client):
            return _build_validation_required_probe_verdict(
                engine,
                acc_name,
                client,
                retry_err_msg,
                refreshed=True,
            )
        return {
            "ok": False,
            "account": acc_name,
            "error": retry_err_msg,
            "error_type": "auth",
            "refreshed": True,
            "fail_open": False,
        }

    return _build_fail_open_probe_verdict(
        acc_name,
        retry_err_msg,
        retry_err_type,
        refreshed=True,
        stage_label="re-probe",
    )


def _resolve_account_email_for_validation(
    engine: object,
    account: Mapping[str, object] | str,
    acc_name: str,
) -> str | None:
    """Resolves Token Identity email for validation URL authuser binding without network I/O."""
    if isinstance(account, Mapping):
        raw_email = account.get("email")
        if isinstance(raw_email, str) and raw_email.strip():
            return raw_email.strip()

    if is_safe_account_alias(acc_name):
        accounts_dir = getattr(engine, "accounts_dir", None)
        if isinstance(accounts_dir, (Path, str)):
            raw_data, _ = read_json_dict_safe(Path(accounts_dir) / acc_name.strip() / "token.json")
            if raw_data is not None:
                return resolve_token_email(raw_data)
    return None


def fetch_account_quota(
    engine: object,
    account: Mapping[str, object] | str,
    client: QuotaClient | None = None,
) -> tuple[str, dict[str, object]]:
    """Fetches quota for a single account from CloudCode API.

    Returns a tuple of (account_name, quota_dict).
    """
    if isinstance(account, Mapping):
        raw_name = account.get("name", "")
        acc_name = raw_name if isinstance(raw_name, str) else (str(raw_name) if raw_name is not None else "")
    else:
        acc_name = str(account)

    if not acc_name:
        return "", {"error": "Invalid account name", "error_type": "validation"}

    if client is None:
        client = _get_quota_client_class()(timeout=2.0, engine=engine)

    get_tokens = getattr(engine, "get_account_tokens", None)
    tokens = get_tokens(acc_name) if callable(get_tokens) else None
    if not tokens or not tokens.get("access_token"):
        return acc_name, {"error": "No token", "error_type": "auth"}

    def _on_token_refreshed(new_token_data: dict[str, Any] | str) -> None:
        _persist_refreshed_token(engine, acc_name, new_token_data)

    try:
        try:
            quota_res = client.fetch_quota(
                tokens["access_token"],
                refresh_token=tokens.get("refresh_token"),
                on_refresh=_on_token_refreshed,
            )
        except TypeError as te:
            if "on_refresh" in str(te):
                quota_res = client.fetch_quota(
                    tokens["access_token"],
                    refresh_token=tokens.get("refresh_token"),
                )
            else:
                raise
        if quota_res:
            if isinstance(quota_res, dict) and "error" not in quota_res:
                clear_auth_error = getattr(engine, "clear_auth_error", None)
                if callable(clear_auth_error):
                    clear_auth_error(acc_name)
            return acc_name, dict(quota_res)
        err_msg, err_type = _classify_probe_failure(client, exc=None)
        error_payload: dict[str, object] = {"error": err_msg, "error_type": err_type}
        raw_reason = getattr(client, "last_error_reason", None)
        if isinstance(raw_reason, str) and raw_reason.strip():
            error_payload["error_reason"] = raw_reason.strip()
        targeted_url = _resolve_normalized_validation_url(
            engine,
            account,
            acc_name,
            getattr(client, "last_validation_url", None),
        )
        if targeted_url is not None:
            error_payload["validation_url"] = targeted_url
        return acc_name, error_payload
    except Exception as e:
        err_str, err_type = _classify_probe_failure(client, exc=e)
        return acc_name, {"error": err_str, "error_type": err_type}


def fetch_all_accounts_quota(
    engine: object,
    accounts: Sequence[Mapping[str, object] | str],
    client: QuotaClient | None = None,
    max_workers: int = 5,
) -> dict[str, dict[str, object]]:
    """Concurrently fetches quota for multiple accounts using ThreadPoolExecutor."""
    if client is None:
        client = _get_quota_client_class()(timeout=2.0, engine=engine)

    if not accounts:
        return {}

    fetch_one = _get_fetch_account_quota()
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [
            executor.submit(fetch_one, engine, acc, client)
            for acc in accounts
        ]
        return cast(
            dict[str, dict[str, object]],
            dict(f.result() for f in concurrent.futures.as_completed(futures)),
        )


def sort_accounts_by_quota(
    accounts: list[dict[str, Any]] | None,
    target_model: str = "gemini",
) -> list[dict[str, Any]]:
    """Sorts accounts deterministically using a 3-tier tie-breaking key:

    1. Primary: -quota_val (highest available quota percentage first for target_model).
    2. Secondary: reset_time (earliest reset timestamp first; accounts with reset time <= 0 or None map to float("inf")).
    3. Tertiary: account name (alphabetical ascending for stable sorting).

    Defensively handles missing, non-dict, or error quota payloads without crashing.
    """
    if not accounts:
        return []

    try:
        model_key = normalize_model_name(target_model)
    except Exception:
        model_key = "gemini"

    def _sort_key(acc: dict[str, Any]) -> tuple[int | float, float, str]:
        if not isinstance(acc, dict):
            return (1, float("inf"), "")

        q_root_val = acc.get("quota")
        q_root: dict[str, Any] = q_root_val if isinstance(q_root_val, dict) else {}
        q_data_val = q_root.get(model_key)
        q_data: dict[str, Any] = q_data_val if isinstance(q_data_val, dict) else {}

        quota_val: int | float = -1
        reset_time: float = float("inf")

        if isinstance(q_data, dict):
            quota_val = _parse_quota_defensive(q_data.get("quota"))
            reset_time = _parse_timestamp_defensive(q_data.get("reset_time"))

        name = str(acc.get("name") or "")
        return (-quota_val, reset_time, name)

    return sorted(accounts, key=_sort_key)


def _build_cached_gemini_fallback(cached_acc: Mapping[str, object]) -> dict[str, object] | None:
    """Builds an in-memory cached Gemini fallback dict and propagates valid positive finite cached_at."""
    raw_gemini = cached_acc.get("gemini")
    if (
        isinstance(raw_gemini, dict)
        and not raw_gemini.get("error")
        and "quota" in raw_gemini
    ):
        gemini_copy: dict[str, object] = dict(raw_gemini)
        gemini_copy["cached"] = True
    elif "quota" in cached_acc and not cached_acc.get("error"):
        gemini_copy = {
            "quota": cached_acc.get("quota", 0),
            "reset_time": cached_acc.get("reset_time", 0),
            "cached": True,
            "buckets": {},
        }
    else:
        return None

    cached_at = _coerce_positive_finite_float(cached_acc.get("cached_at"))
    if cached_at is not None:
        gemini_copy["cached_at"] = cached_at
    return gemini_copy


def _is_validation_required_payload(payload: object) -> bool:
    """Returns True when a live telemetry payload carries error_reason == VALIDATION_REQUIRED."""
    return isinstance(payload, dict) and is_validation_required_reason(payload.get("error_reason"))


def _build_validation_required_quota_payload(
    engine: object,
    account: dict[str, Any],
    acc_name: str,
    live_q: dict[str, Any],
) -> dict[str, Any]:
    """Builds live VALIDATION_REQUIRED quota metadata without cached fallback or disk persistence."""
    raw_err = live_q.get("error")
    err_msg = (
        raw_err.strip()
        if isinstance(raw_err, str) and raw_err.strip()
        else f"HTTP Error 403: Forbidden ({VALIDATION_REQUIRED_REASON})"
    )
    payload: dict[str, Any] = {
        "gemini": None,
        "claude": None,
        "error": err_msg,
        "error_type": "auth",
        "error_reason": VALIDATION_REQUIRED_REASON,
    }
    normalized_url = _resolve_normalized_validation_url(
        engine,
        account,
        acc_name,
        live_q.get("validation_url"),
    )
    if normalized_url is not None:
        payload["validation_url"] = normalized_url
    return payload


def run_quota_pipeline(
    engine: Any,
    data: dict[str, Any] | None,
    client: QuotaClient | None = None,
    target_model: str = "gemini",
) -> dict[str, Any]:
    """Executes the standard quota telemetry pipeline:

    1. Fetches quotas concurrently for all accounts via fetch_all_accounts_quota.
    2. Enforces Cache Merge Invariant: merges newly fetched valid account data into last_known_quota.json.
    3. For accounts failing network fetch, loads last known cached telemetry if present and marks cached=True.
       Accounts without cache are marked as Error / Unreachable.
    4. Sorts accounts deterministically using sort_accounts_by_quota.
    """
    if not isinstance(data, dict):
        return {"active": None, "accounts": []}

    if client is None:
        client = _get_quota_client_class()(timeout=2.0, engine=engine)

    raw_accounts = data.get("accounts", [])
    if not isinstance(raw_accounts, list) or not raw_accounts:
        return data

    # Defensive copy of accounts to avoid in-place mutation of caller data
    accounts = [dict(acc) for acc in raw_accounts if isinstance(acc, dict)]

    # 1. Concurrently fetch quotas
    fetch_all = _get_fetch_all_accounts_quota()
    raw_quotas = fetch_all(engine, accounts, client=client)

    # 2. Extract valid quotas and merge into cache
    valid_quotas: dict[str, Any] = {}
    for name, q in raw_quotas.items():
        if (
            isinstance(q, dict)
            and not q.get("error")
            and not _is_validation_required_payload(q)
            and q.get("gemini")
        ):
            valid_quotas[name] = q

    if valid_quotas:
        dt_cls = _get_datetime()
        client.save_cache({
            "timestamp": dt_cls.now(timezone.utc).timestamp(),
            "accounts": valid_quotas,
        }, merge=True)

    # Reload merged cache to get all historical + new entries
    cache_data = client.load_cache()
    cached_accounts = (
        cache_data.get("accounts", {})
        if isinstance(cache_data, dict) and isinstance(cache_data.get("accounts"), dict)
        else {}
    )

    # 3. Apply quota / cache fallback per account
    for acc in accounts:
        acc_name = acc.get("name", "")
        live_q = raw_quotas.get(acc_name)
        cached_acc_val = cached_accounts.get(acc_name)
        cached_acc: dict[str, Any] = (
            cached_acc_val
            if isinstance(cached_acc_val, dict)
            else {}
        )

        is_validation_required = _is_validation_required_payload(live_q)
        has_live_models = (
            not is_validation_required
            and isinstance(live_q, dict)
            and not live_q.get("error")
            and bool(live_q.get("gemini"))
        )

        if is_validation_required and isinstance(live_q, dict):
            acc["quota"] = _build_validation_required_quota_payload(
                engine,
                acc,
                acc_name,
                live_q,
            )
        elif has_live_models:
            assert isinstance(live_q, dict)
            # Live telemetry succeeded: retain valid gemini model keys
            new_quota: dict[str, Any] = {}
            if isinstance(live_q.get("gemini"), dict):
                m_copy = dict(live_q["gemini"])
                m_copy["cached"] = False
                new_quota["gemini"] = m_copy
            elif "gemini" in live_q and live_q["gemini"] is not None:
                new_quota["gemini"] = live_q["gemini"]

            # Preserve cached models if missing from partial live response
            if "gemini" not in new_quota:
                cached_gemini = _build_cached_gemini_fallback(cached_acc)
                if cached_gemini is not None:
                    new_quota["gemini"] = cached_gemini

            acc["quota"] = new_quota
        else:
            # Live fetch failed or error returned: check cache
            cached_gemini = _build_cached_gemini_fallback(cached_acc)
            if cached_gemini is not None:
                acc["quota"] = {"gemini": cached_gemini}
            else:
                # No cache available: mark as Unreachable with symmetric model entries
                acc["quota"] = {
                    "gemini": None,
                    "claude": None,
                    "error": "Unreachable",
                }

    # 4. Sort accounts deterministically
    result = dict(data)
    result["accounts"] = sort_accounts_by_quota(accounts, target_model=target_model)
    return result

