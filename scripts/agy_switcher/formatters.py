"""Terminal output formatters and status reporting for agy-switch.

Layer 1 Core Services module: Depends only on Layer 0 (models, security) and standard library.
Pure Python 3.10+ standard library. Zero external dependencies.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
import math
import re
import time
from typing import Any, Mapping

from agy_switcher.models import VALIDATION_REQUIRED_REASON, DiagnosticReport
from agy_switcher.security import normalize_validation_url


@dataclass(frozen=True)
class _ParsedSyncStatus:
    """Normalized representation of local Vault-Authoritative sync metadata."""

    in_sync: bool
    surface_summary: str


def _parse_sync_status(raw_sync: object) -> _ParsedSyncStatus | None:
    """Validates sync_status metadata, returning None when absent or malformed."""
    if not isinstance(raw_sync, dict):
        return None

    raw_in_sync = raw_sync.get("in_sync")
    if not isinstance(raw_in_sync, bool):
        return None

    drifted_tokens: list[str] = []
    if "drifted_targets" in raw_sync and raw_sync.get("drifted_targets") is not None:
        raw_drifted = raw_sync.get("drifted_targets")
        if not isinstance(raw_drifted, (list, tuple)):
            return None
        for item in raw_drifted:
            if isinstance(item, str) and item.strip():
                norm = item.strip().lower()
                if norm not in drifted_tokens:
                    drifted_tokens.append(norm)

    desktop_synced = raw_sync.get("desktop_synced")
    cli_synced = raw_sync.get("cli_synced")
    if desktop_synced is not None and not isinstance(desktop_synced, bool):
        return None
    if cli_synced is not None and not isinstance(cli_synced, bool):
        return None

    drifted_surfaces: list[str] = []
    if "desktop" in drifted_tokens or desktop_synced is False:
        drifted_surfaces.append("desktop")
    if "cli" in drifted_tokens or cli_synced is False:
        drifted_surfaces.append("cli")
    for extra in drifted_tokens:
        if extra not in ("desktop", "cli"):
            drifted_surfaces.append(extra)

    if raw_in_sync:
        if drifted_surfaces:
            return None
        return _ParsedSyncStatus(in_sync=True, surface_summary="Desktop & CLI")

    if not drifted_surfaces:
        return None

    raw_desktop_email = raw_sync.get("desktop_email")
    desktop_email = (
        raw_desktop_email.strip()
        if isinstance(raw_desktop_email, str) and raw_desktop_email.strip()
        else None
    )
    raw_cli_email = raw_sync.get("cli_email")
    cli_email = (
        raw_cli_email.strip()
        if isinstance(raw_cli_email, str) and raw_cli_email.strip()
        else None
    )

    parts: list[str] = []
    for surface in drifted_surfaces:
        if surface == "desktop":
            parts.append(f"Desktop ({desktop_email})" if desktop_email else "Desktop")
        elif surface == "cli":
            parts.append(f"CLI ({cli_email})" if cli_email else "CLI")
        else:
            parts.append(surface)

    if len(parts) == 1:
        summary = parts[0]
    elif len(parts) == 2:
        summary = f"{parts[0]} and {parts[1]}"
    else:
        summary = f"{', '.join(parts[:-1])}, and {parts[-1]}"

    return _ParsedSyncStatus(in_sync=False, surface_summary=summary)


def _format_pending_reload_detail(raw_pending: object) -> str | None:
    """Formats unexpired pending_reload metadata, or returns None when absent or malformed."""
    if not isinstance(raw_pending, dict):
        return None
    raw_target = raw_pending.get("target_account")
    if not isinstance(raw_target, str) or not raw_target.strip():
        return None
    target_acc = raw_target.strip()
    raw_ttl = raw_pending.get("ttl_seconds")
    ttl_part = ""
    if (
        isinstance(raw_ttl, (int, float))
        and not isinstance(raw_ttl, bool)
        and math.isfinite(raw_ttl)
        and raw_ttl > 0
    ):
        ttl_part = f", TTL: {int(round(raw_ttl))}s"
    return f"{target_acc} (awaiting safe-turn server reload{ttl_part})"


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


def _resolve_current_timestamp(current_timestamp: float | None) -> float:
    """Returns a valid finite current epoch timestamp, falling back to time.time()."""
    curr = current_timestamp if current_timestamp is not None else time.time()
    if isinstance(curr, bool) or not isinstance(curr, (int, float)) or not math.isfinite(curr):
        return time.time()
    return float(curr)


def _format_duration_compact(delta_seconds: int) -> str:
    """Formats a duration >= 60s into compact d/h/m units matching countdown granularity."""
    if delta_seconds < 3600:
        return f"{delta_seconds // 60}m"
    if delta_seconds < 86400:
        h = delta_seconds // 3600
        m = (delta_seconds % 3600) // 60
        return f"{h}h {m}m" if m > 0 else f"{h}h"
    d = delta_seconds // 86400
    h = (delta_seconds % 86400) // 3600
    return f"{d}d {h}h" if h > 0 else f"{d}d"


def format_countdown(reset_timestamp: int | float | str | None, current_timestamp: float | None = None) -> str:
    """Converts a UNIX epoch reset timestamp into a relative human-readable countdown string.

    Rules:
    - If reset_timestamp is None, non-numeric/unparseable, or <= 0: returns "-"
    - If delta <= 0: returns "expired"
    - If delta < 3600: returns f"{max(1, delta // 60)}m" (e.g. "45m", "1m")
    - If 3600 <= delta < 86400: returns f"{h}h {m}m" if m > 0 else f"{h}h" (e.g. "2h 15m", "2h")
    - If delta >= 86400: returns f"{d}d {h}h" if h > 0 else f"{d}d" (e.g. "4d 2h", "3d")
    """
    ts = _parse_timestamp_defensive(reset_timestamp)
    if math.isinf(ts) or ts <= 0:
        return "-"

    curr = _resolve_current_timestamp(current_timestamp)
    delta = int(ts - curr)

    if delta <= 0:
        return "expired"
    if delta < 60:
        return "1m"
    return _format_duration_compact(delta)


def format_relative_age(
    cached_at: int | float | str | None,
    current_timestamp: float | None = None,
) -> str:
    """Converts a UNIX epoch cache timestamp into a concise relative age string."""
    ts = _parse_timestamp_defensive(cached_at)
    if math.isinf(ts) or ts <= 0:
        return ""

    curr = _resolve_current_timestamp(current_timestamp)
    delta_raw = curr - ts
    if delta_raw < -5:
        return ""
    if delta_raw < 60:
        return "<1m ago"

    return f"{_format_duration_compact(int(delta_raw))} ago"


def _format_bucket_countdown(reset_ts: Any, current_timestamp: float | None = None) -> str:
    """Helper to format countdown badge for bucket summaries without broken strings."""
    cd = format_countdown(reset_ts, current_timestamp=current_timestamp)
    if cd == "-":
        return ""
    if cd == "expired":
        return " (expired)"
    return f" (in {cd})"


def _normalize_target_model(target_model: str | None) -> str:
    """Normalizes target model identifier to lowercase standard string."""
    if not isinstance(target_model, str) or not target_model.strip():
        return "gemini"
    return target_model.strip().lower()


def _resolve_cached_at(
    model_data: Mapping[str, object],
    q_root: Mapping[str, object],
    acc: Mapping[str, object],
) -> int | float | str | None:
    """Resolves cached_at from model_data, falling back to quota root then account."""
    for source in (model_data, q_root, acc):
        candidate = source.get("cached_at")
        if candidate is not None:
            return candidate if isinstance(candidate, (int, float, str)) else None
    return None


def _is_validation_required_reason(value: object) -> bool:
    """Returns True when value matches the canonical VALIDATION_REQUIRED reason token."""
    return isinstance(value, str) and value.strip() == VALIDATION_REQUIRED_REASON


def _is_live_validation_required(acc: Mapping[str, Any], model: str = "gemini") -> bool:
    """Returns True when an account's live quota payload carries error_reason == VALIDATION_REQUIRED."""
    raw_quota = acc.get("quota")
    if not isinstance(raw_quota, dict):
        return False
    if _is_validation_required_reason(raw_quota.get("error_reason")):
        return True
    model_data = raw_quota.get(_normalize_target_model(model))
    if isinstance(model_data, dict) and _is_validation_required_reason(model_data.get("error_reason")):
        return True
    return False


def _extract_account_email(acc: Mapping[str, Any]) -> str | None:
    """Extracts a trimmed non-empty account email or returns None."""
    raw_email = acc.get("email")
    if isinstance(raw_email, str) and raw_email.strip():
        return raw_email.strip()
    return None


def _extract_live_validation_url(acc: Mapping[str, Any], model: str = "gemini") -> str | None:
    """Re-validates and returns the allowlisted Targeted Verification URL from live quota payload."""
    raw_quota = acc.get("quota")
    if not isinstance(raw_quota, dict):
        return None
    raw_url: object = raw_quota.get("validation_url")
    if raw_url is None:
        model_data = raw_quota.get(_normalize_target_model(model))
        if isinstance(model_data, dict):
            raw_url = model_data.get("validation_url")
    return normalize_validation_url(
        raw_url if isinstance(raw_url, str) else None,
        email=_extract_account_email(acc),
    )


def _is_auth_error_validation_required(acc: Mapping[str, Any]) -> bool:
    """Returns True when persisted auth_error metadata carries error_reason == VALIDATION_REQUIRED."""
    raw_auth_err = acc.get("auth_error")
    return isinstance(raw_auth_err, dict) and _is_validation_required_reason(raw_auth_err.get("error_reason"))


def _format_model_quota_summary(
    acc: dict[str, Any],
    model: str = "gemini",
    current_timestamp: float | None = None,
) -> str:
    """Extracts and formats model quota summary for display across table and listicle views."""
    if not isinstance(acc, dict):
        return "Error / Unreachable"

    model_key = _normalize_target_model(model)
    raw_quota_val = acc.get("quota")
    q_root: dict[str, Any] = raw_quota_val if isinstance(raw_quota_val, dict) else {}
    raw_model_data = q_root.get(model_key)
    model_data: dict[str, Any] | None = raw_model_data if isinstance(raw_model_data, dict) else None

    if _is_live_validation_required(acc, model=model_key):
        return "Verification Required (403)"

    if q_root.get("error") or model_data is None or model_data.get("error"):
        return "Error / Unreachable"

    if not isinstance(model_data, dict):
        return "Error / Unreachable"

    raw_cached = model_data.get("cached")
    is_cached = (
        raw_cached.strip().lower() in ("true", "1")
        if isinstance(raw_cached, str)
        else bool(raw_cached)
    )

    raw_quota = model_data.get("quota")
    parsed_q = _parse_quota_defensive(raw_quota)
    if parsed_q < 0:
        return "Error / Unreachable"
    quota = int(round(parsed_q))

    raw_buckets = model_data.get("buckets")
    buckets: dict[str, Any] = raw_buckets if isinstance(raw_buckets, dict) else {}
    raw_b_5h = buckets.get("5h")
    b_5h: dict[str, Any] = raw_b_5h if isinstance(raw_b_5h, dict) else {}
    raw_b_wk = buckets.get("weekly")
    if not isinstance(raw_b_wk, dict):
        raw_b_wk = buckets.get("wk")
    b_wk: dict[str, Any] = raw_b_wk if isinstance(raw_b_wk, dict) else {}

    def _render_bucket(tag: str, b_data: dict[str, Any]) -> str:
        raw_b = b_data.get("quota")
        parsed_b = _parse_quota_defensive(raw_b)
        q_b = int(round(parsed_b)) if parsed_b >= 0 else quota
        ts_b = b_data.get("reset_time")
        cd_b = _format_bucket_countdown(ts_b, current_timestamp=current_timestamp)
        return f"{tag}: {q_b}%{cd_b}"

    parts: list[str] = []
    if b_5h:
        parts.append(_render_bucket("5h", b_5h))
    if b_wk:
        parts.append(_render_bucket("wk", b_wk))

    summary = f"{quota}% [{' | '.join(parts)}]" if parts else f"{quota}%"
    if not is_cached:
        return summary

    cached_at = _resolve_cached_at(model_data, q_root, acc)
    age = format_relative_age(cached_at, current_timestamp=current_timestamp)
    cached_suffix = f"(Cached, {age})" if age else "(Cached)"
    return f"{summary} {cached_suffix}"


def _format_gemini_quota_summary(acc: dict[str, Any], current_timestamp: float | None = None) -> str:
    """Extracts and formats Gemini quota summary for display across table and listicle views."""
    return _format_model_quota_summary(acc, model="gemini", current_timestamp=current_timestamp)


def _has_auth_error(acc: dict[str, Any]) -> bool:
    """Returns True when an account dict carries non-empty auth_error metadata."""
    val = acc.get("auth_error")
    if isinstance(val, str):
        return bool(val.strip())
    return bool(val)


def _format_auth_badge(acc: dict[str, Any]) -> str:
    """Formats the quarantine status badge, distinguishing Verification Required from generic Auth Error."""
    if _is_auth_error_validation_required(acc):
        return " (Verification Required)"
    if _has_auth_error(acc):
        return " (Auth Error)"
    return ""


def _format_account_status_label(acc: dict[str, Any]) -> str:
    """Formats the base status label with optional validity and auth quarantine badges."""
    status = "Active" if acc.get("is_active") else "Standby"
    if not acc.get("valid", True):
        status += " (Invalid)"
    status += _format_auth_badge(acc)
    return status


def format_accounts_listicle(
    result: dict[str, Any] | None,
    show_quota: bool = True,
    current_timestamp: float | None = None,
    target_model: str = "gemini",
) -> str:
    """Formats accounts list as a compact, single-line bulleted listicle for LLMs and narrow terminals."""
    if not isinstance(result, dict):
        return "No accounts registered in vault (~/.antigravity-vault/accounts)."

    accounts = result.get("accounts", [])
    if not isinstance(accounts, list) or not accounts:
        return "No accounts registered in vault (~/.antigravity-vault/accounts)."

    model_clean = _normalize_target_model(target_model)
    model_label = model_clean.capitalize()

    lines: list[str] = []
    for acc in accounts:
        if not isinstance(acc, dict):
            continue
        marker = "• [*]" if acc.get("is_active") else "• [ ]"
        email_str = str(acc.get("email") or "").strip() or "-"
        name = str(acc.get("name") or "").strip()
        prefix = f"{marker} {name} ({email_str})"

        if show_quota:
            quota_summary = _format_model_quota_summary(acc, model=model_clean, current_timestamp=current_timestamp)
            auth_badge = _format_auth_badge(acc)
            lines.append(f"{prefix}{auth_badge} — {model_label}: {quota_summary}")
        else:
            status = _format_account_status_label(acc)
            lines.append(f"{prefix} [{status}]")

    _append_accounts_footer(lines, result, show_quota=show_quota, target_model=model_clean)
    return "\n".join(lines)


def _append_accounts_footer(
    lines: list[str],
    result: dict[str, Any],
    *,
    show_quota: bool = False,
    target_model: str = "gemini",
) -> None:
    """Appends active account, local desync warning, pending reload, and verification footer lines."""
    raw_active = result.get("active")
    active_acc = raw_active.strip() if isinstance(raw_active, str) else ""
    if active_acc:
        lines.append(f"Active Account: {active_acc}")
        sync_info = _parse_sync_status(result.get("sync_status"))
        if sync_info is not None and not sync_info.in_sync:
            lines.append(
                f"Warning: {sync_info.surface_summary} out of sync with Vault active account "
                f"'{active_acc}'. Run 'agy-switch doctor --fix' or 'agy-switch switch {active_acc}'."
            )
    else:
        lines.append("No account currently active. Run: agy-switch switch <account>")

    pending_detail = _format_pending_reload_detail(result.get("pending_reload"))
    if pending_detail is not None:
        lines.append(f"Pending Reload: {pending_detail}")

    raw_accounts = result.get("accounts")
    if not isinstance(raw_accounts, list):
        return

    if show_quota:
        blocked_accounts = [
            acc
            for acc in raw_accounts
            if isinstance(acc, dict) and _is_live_validation_required(acc, model=target_model)
        ]
        if blocked_accounts:
            lines.append("Verification Required:")
            for acc in blocked_accounts:
                acc_name = str(acc.get("name") or "").strip() or "<unknown>"
                acc_email = _extract_account_email(acc)
                safe_url = _extract_live_validation_url(acc, model=target_model)
                if safe_url is not None:
                    if acc_email is not None:
                        lines.append(
                            f"  • {acc_name}: Open in the target Google account profile ({acc_email}) "
                            f"or an Incognito/Private Window: {safe_url}"
                        )
                    else:
                        lines.append(
                            f"  • {acc_name}: Email identity is absent; open in an Incognito/Private Window "
                            f"and sign in to the target Google account: {safe_url}"
                        )
                else:
                    if acc_email is not None:
                        lines.append(
                            f"  • {acc_name}: Verify the Google account directly in the target Google account "
                            f"profile ({acc_email}) or an Incognito/Private Window, then re-run "
                            "'agy-switch list --quota'."
                        )
                    else:
                        lines.append(
                            f"  • {acc_name}: Email identity is absent; verify the Google account directly in an "
                            "Incognito/Private Window, then re-run 'agy-switch list --quota'."
                        )
    else:
        has_quarantined_verification = any(
            isinstance(acc, dict) and _is_auth_error_validation_required(acc)
            for acc in raw_accounts
        )
        if has_quarantined_verification:
            lines.append(
                "Verification Required: Run 'agy-switch list --quota' to obtain a fresh verification link."
            )


def format_accounts_table(
    result: dict[str, Any] | None,
    show_quota: bool = False,
    current_timestamp: float | None = None,
    target_model: str = "gemini",
) -> str:
    """Formats accounts list as a clean, human-readable terminal table."""
    if not isinstance(result, dict):
        return "No accounts registered in vault (~/.antigravity-vault/accounts)."

    accounts = result.get("accounts", [])
    if not isinstance(accounts, list) or not accounts:
        return "No accounts registered in vault (~/.antigravity-vault/accounts)."

    model_clean = _normalize_target_model(target_model)
    header = f"{'':2} {'ACCOUNT':<20} {'EMAIL':<30} {'STATUS':<15}"
    if show_quota:
        header += f" {model_clean.upper()} QUOTA"

    lines = [
        "Antigravity Accounts (~/.antigravity-vault):",
        "-" * len(header),
        header,
        "-" * len(header),
    ]

    for acc in accounts:
        if not isinstance(acc, dict):
            continue
        marker = "* " if acc.get("is_active") else "  "
        status = _format_account_status_label(acc)
        email_str = str(acc.get("email") or "").strip() or "-"
        line = f"{marker}{str(acc.get('name') or ''):<20} {email_str:<30} {status:<15}"

        if show_quota:
            quota_summary = _format_model_quota_summary(acc, model=model_clean, current_timestamp=current_timestamp)
            line += f" {quota_summary}"

        lines.append(line)

    lines.append("-" * len(header))
    _append_accounts_footer(lines, result, show_quota=show_quota, target_model=model_clean)
    return "\n".join(lines)


def format_status_report(status: dict[str, Any] | None) -> str:
    """Formats system and server status into a clean terminal report."""
    payload: dict[str, Any] = status if isinstance(status, dict) else {}
    lines = [
        "Antigravity System Status:",
        "-------------------------------------------------------------",
    ]
    raw_active = payload.get("active")
    active = raw_active.strip() if isinstance(raw_active, str) else ""
    raw_email = payload.get("email")
    email = raw_email.strip() if isinstance(raw_email, str) and raw_email.strip() else "unknown"
    if active:
        lines.append(f"Active Account    : {active} ({email})")
        if "cached_quota" in payload and isinstance(payload["cached_quota"], dict):
            q_data = payload["cached_quota"]
            if isinstance(q_data.get("gemini"), dict):
                lines.append(f"Cached Quota      : {q_data['gemini'].get('quota', 0)}% (Gemini)")
            elif isinstance(q_data.get("claude"), dict):
                lines.append(f"Cached Quota      : {q_data['claude'].get('quota', 0)}% (Claude)")

        sync_info = _parse_sync_status(payload.get("sync_status"))
        if sync_info is not None:
            if sync_info.in_sync:
                lines.append(f"Credential Sync   : Synced ({sync_info.surface_summary})")
            else:
                lines.append(
                    f"Credential Sync   : WARNING - Out of sync with Vault '{active}' on {sync_info.surface_summary}"
                )
                lines.append(
                    f"Remediation       : Run 'agy-switch doctor --fix' or 'agy-switch switch {active}'"
                )
    else:
        lines.append("Active Account    : None (No account active)")

    if payload.get("server_running"):
        pid = payload.get("server_pid")
        lines.append(f"Language Server   : Running (PID: {pid})")
        if payload.get("server_busy"):
            lines.append("Server State      : Busy (Active task running - requires --force to restart)")
        else:
            lines.append("Server State      : Idle (Safe to restart)")
    else:
        lines.append("Language Server   : Stopped / Not Found")

    last_failover = payload.get("last_failover")
    if isinstance(last_failover, dict):
        from_acc = str(last_failover.get("from_account") or "").strip()
        to_acc = str(last_failover.get("to_account") or "").strip()
        trigger = str(last_failover.get("trigger") or "").strip()
        if from_acc or to_acc:
            route = f"{from_acc or '?'} -> {to_acc or '?'}"
            trigger_suffix = f" (trigger: {trigger})" if trigger else ""
            lines.append(f"Last Failover     : {route}{trigger_suffix}")

    pending_detail = _format_pending_reload_detail(payload.get("pending_reload"))
    if pending_detail is not None:
        lines.append(f"Pending Reload    : {pending_detail}")

    lines.append("-------------------------------------------------------------")
    return "\n".join(lines)


_QUOTED_ALIAS_RE = re.compile(r"'([a-zA-Z0-9._-]+)'")
_LOGIN_CMD_ALIAS_RE = re.compile(r"'agy-switch login ([a-zA-Z0-9._-]+)'")
_CLAUSE_SPLIT_RE = re.compile(r"(?:\.\s+|\s*;\s*|\n+)")


def _parse_diagnostic_remediation_clauses(
    message: str,
) -> tuple[list[str], bool, list[str], bool]:
    """Separates VALIDATION_REQUIRED clauses from standard auth/token-failure login clauses.

    Returns (verification_accounts, has_generic_verification, login_accounts, has_generic_login).
    """
    verification_accounts: list[str] = []
    has_generic_verification = False
    raw_login_accounts: list[str] = []
    saw_explicit_generic_login = False

    clauses = [part.strip() for part in _CLAUSE_SPLIT_RE.split(message.strip()) if part.strip()]
    for clause in clauses:
        is_verify_clause = VALIDATION_REQUIRED_REASON in clause or (
            "agy-switch list --quota" in clause and "agy-switch login" not in clause
        )
        if is_verify_clause:
            matches = [m for m in _QUOTED_ALIAS_RE.findall(clause) if m != VALIDATION_REQUIRED_REASON]
            if matches:
                for acc in matches:
                    if acc not in verification_accounts:
                        verification_accounts.append(acc)
            elif VALIDATION_REQUIRED_REASON in clause:
                has_generic_verification = True
        else:
            matches = [m for m in _QUOTED_ALIAS_RE.findall(clause) if m != VALIDATION_REQUIRED_REASON]
            cmd_matches = [m for m in _LOGIN_CMD_ALIAS_RE.findall(clause) if m != VALIDATION_REQUIRED_REASON]
            for acc in (*matches, *cmd_matches):
                if acc not in raw_login_accounts:
                    raw_login_accounts.append(acc)
            if "agy-switch login <alias>" in clause:
                saw_explicit_generic_login = True

    verification_set = set(verification_accounts)
    login_accounts = [acc for acc in raw_login_accounts if acc not in verification_set]
    has_generic_login = (
        not login_accounts
        and (
            saw_explicit_generic_login
            or (not verification_accounts and not has_generic_verification)
        )
    )
    return verification_accounts, has_generic_verification, login_accounts, has_generic_login


def format_diagnostic_report(report: DiagnosticReport) -> str:
    """Formats 5-layer diagnostic report as a numbered terminal listicle with visual status indicators."""
    lines: list[str] = [
        "Antigravity System Diagnostics:",
        "-------------------------------------------------------------",
    ]

    unfixable_accounts: list[str] = []
    unfixable_verification_accounts: list[str] = []
    has_generic_verification_action = False

    for idx, item in enumerate(report.items, start=1):
        check_name = item.title or item.name
        lines.append(f"{idx}. [{item.status}] {check_name}: {item.message}")
        if item.status in ("WARN", "FAIL") and not item.can_fix:
            if item.category in ("token_integrity", "dual_sync") or item.layer in (2, 3):
                (
                    verify_accs,
                    has_generic_verify,
                    login_accs,
                    has_generic_login,
                ) = _parse_diagnostic_remediation_clauses(item.message)

                if verify_accs or has_generic_verify:
                    lines.append(
                        "   -> Action required: Run 'agy-switch list --quota' to obtain a fresh verification link."
                    )
                    for acc in verify_accs:
                        if acc not in unfixable_verification_accounts:
                            unfixable_verification_accounts.append(acc)
                    if has_generic_verify and not verify_accs:
                        has_generic_verification_action = True

                for acc in login_accs:
                    lines.append(f"   -> Action required: Run 'agy-switch login {acc}' to re-authenticate.")
                    if acc not in unfixable_accounts:
                        unfixable_accounts.append(acc)

                if has_generic_login:
                    lines.append("   -> Action required: Run 'agy-switch login <alias>' to re-authenticate.")
                    if "<alias>" not in unfixable_accounts:
                        unfixable_accounts.append("<alias>")

    lines.append("-------------------------------------------------------------")

    rep_dict = report.to_dict()
    summary = rep_dict.get("summary", {})
    lines.append("Diagnostic Summary:")
    lines.append(f"  • Total Checks : {summary.get('total', len(report.items))}")
    lines.append(f"  • Passed       : {summary.get('passed', 0)}")
    lines.append(f"  • Warnings     : {summary.get('warned', 0)}")
    lines.append(f"  • Failures     : {summary.get('failed', 0)}")
    lines.append(f"  • Overall      : {report.overall_status}")

    if unfixable_accounts or unfixable_verification_accounts or has_generic_verification_action:
        lines.append("-------------------------------------------------------------")
        lines.append("Action Required for Unfixable Items:")
        for acc in unfixable_verification_accounts:
            lines.append(
                f"  • Run 'agy-switch list --quota' to obtain a fresh verification link for '{acc}'."
            )
        if has_generic_verification_action and not unfixable_verification_accounts:
            lines.append("  • Run 'agy-switch list --quota' to obtain a fresh verification link.")
        for acc in unfixable_accounts:
            lines.append(f"  • Run 'agy-switch login {acc}' to re-authenticate or restore credentials.")

    return "\n".join(lines)


def format_fleet_exhaustion_message(
    summary: object = None,
    model: str | None = None,
    current_time: float | datetime | None = None,
) -> str:
    """Formats a user-facing failure response displaying earliest reset ETA.

    Adheres to [PANIC-ESC-003], [PANIC-ERR-003], [PANIC-EDGE-001], [PANIC-EDGE-002].
    """
    default_msg = (
        "⚠️ Seluruh kuota akun sedang habis. Silakan coba kembali dalam beberapa saat atau periksa status dengan /quota."
    )

    if summary is None:
        return default_msg

    accounts_map = getattr(summary, "accounts", None)
    if accounts_map is None and isinstance(summary, dict):
        accounts_map = summary.get("accounts")

    if not isinstance(accounts_map, dict) or not accounts_map:
        return default_msg

    curr_dt: datetime
    if current_time is None:
        summary_ts = getattr(summary, "timestamp", None)
        if summary_ts is None and isinstance(summary, dict):
            summary_ts = summary.get("timestamp")
        if isinstance(summary_ts, (int, float)) and not isinstance(summary_ts, bool) and summary_ts > 0:
            try:
                curr_dt = datetime.fromtimestamp(float(summary_ts), tz=timezone.utc)
            except Exception:
                curr_dt = datetime.now(timezone.utc)
        else:
            curr_dt = datetime.now(timezone.utc)
    elif isinstance(current_time, (int, float)) and not isinstance(current_time, bool):
        try:
            curr_dt = datetime.fromtimestamp(float(current_time), tz=timezone.utc)
        except Exception:
            curr_dt = datetime.now(timezone.utc)
    elif isinstance(current_time, datetime):
        curr_dt = current_time.astimezone(timezone.utc) if current_time.tzinfo else current_time.replace(tzinfo=timezone.utc)
    else:
        curr_dt = datetime.now(timezone.utc)

    norm_target = model.strip().lower() if (isinstance(model, str) and model.strip()) else "gemini"
    family = "claude" if "claude" in norm_target else ("gemini" if "gemini" in norm_target else norm_target)

    earliest_candidate: tuple[float, str, int] | None = None

    for acc_name, acc_data in accounts_map.items():
        if not isinstance(acc_data, dict):
            continue

        source_dict = acc_data
        if family and family in acc_data and isinstance(acc_data[family], dict):
            source_dict = acc_data[family]
        elif norm_target and norm_target in acc_data and isinstance(acc_data[norm_target], dict):
            source_dict = acc_data[norm_target]

        raw_val = (
            source_dict.get("reset_time")
            or source_dict.get("resetTime")
            or source_dict.get("resets_at")
            or source_dict.get("reset_eta")
            or source_dict.get("reset")
            or acc_data.get("reset_time")
            or acc_data.get("resetTime")
            or acc_data.get("resets_at")
            or acc_data.get("reset_eta")
            or acc_data.get("reset")
        )

        if raw_val is None or raw_val == "" or str(raw_val).strip().lower() in ("none", "null", "-", "undefined"):
            continue

        explicit_minutes: int | None = None
        for k in ("remaining_minutes", "remaining", "reset_delta", "delta_minutes", "minutes_remaining"):
            val = source_dict.get(k) if k in source_dict else acc_data.get(k)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                if math.isfinite(val) and val > 0:
                    explicit_minutes = max(1, int(round(val)))
                    break
            elif isinstance(val, str) and val.strip():
                m = re.search(r"(\d+)", val)
                if m:
                    parsed_m = int(m.group(1))
                    if parsed_m > 0:
                        explicit_minutes = parsed_m
                        break

        time_str: str | None = None
        sort_key: float | None = None
        delta_minutes: int | None = explicit_minutes

        if isinstance(raw_val, datetime):
            try:
                dt = raw_val.astimezone(timezone.utc) if raw_val.tzinfo else raw_val.replace(tzinfo=timezone.utc)
                if dt.year < 9000:
                    delta_seconds = dt.timestamp() - curr_dt.timestamp()
                    if delta_seconds > 0 or (delta_minutes is not None and delta_minutes > 0):
                        sort_key = dt.timestamp()
                        time_str = dt.strftime("%H:%M")
                        if delta_minutes is None:
                            delta_minutes = max(1, int(round(delta_seconds / 60)))
            except Exception:
                pass
        elif isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
            try:
                val_f = float(raw_val)
                if math.isfinite(val_f) and 0 < val_f < 32503680000.0:
                    delta_seconds = val_f - curr_dt.timestamp()
                    if delta_seconds > 0 or (delta_minutes is not None and delta_minutes > 0):
                        sort_key = val_f
                        dt = datetime.fromtimestamp(val_f, tz=timezone.utc)
                        time_str = dt.strftime("%H:%M")
                        if delta_minutes is None:
                            delta_minutes = max(1, int(round(delta_seconds / 60)))
            except Exception:
                pass
        elif isinstance(raw_val, str) and raw_val.strip():
            clean_str = raw_val.strip()
            if "t" in clean_str.lower():
                try:
                    dt = datetime.fromisoformat(clean_str.replace("Z", "+00:00")).astimezone(timezone.utc)
                    if dt.year < 9000:
                        delta_seconds = dt.timestamp() - curr_dt.timestamp()
                        if delta_seconds > 0 or (delta_minutes is not None and delta_minutes > 0):
                            sort_key = dt.timestamp()
                            time_str = dt.strftime("%H:%M")
                            if delta_minutes is None:
                                delta_minutes = max(1, int(round(delta_seconds / 60)))
                except Exception:
                    pass
            elif clean_str.replace(".", "", 1).isdigit():
                try:
                    val_f = float(clean_str)
                    if math.isfinite(val_f) and 0 < val_f < 32503680000.0:
                        delta_seconds = val_f - curr_dt.timestamp()
                        if delta_seconds > 0 or (delta_minutes is not None and delta_minutes > 0):
                            sort_key = val_f
                            dt = datetime.fromtimestamp(val_f, tz=timezone.utc)
                            time_str = dt.strftime("%H:%M")
                            if delta_minutes is None:
                                delta_minutes = max(1, int(round(delta_seconds / 60)))
                except Exception:
                    pass

            if time_str is None:
                time_match = re.search(r"\b(\d{1,2}):(\d{2})\b", clean_str)
                if time_match:
                    try:
                        th = int(time_match.group(1))
                        tm = int(time_match.group(2))
                        if 0 <= th <= 23 and 0 <= tm <= 59:
                            time_str = f"{th:02d}:{tm:02d}"
                            reset_dt = curr_dt.replace(hour=th, minute=tm, second=0, microsecond=0)
                            if delta_minutes is None:
                                if reset_dt < curr_dt:
                                    reset_dt += timedelta(days=1)
                                delta_seconds = (reset_dt - curr_dt).total_seconds()
                                if delta_seconds > 0:
                                    delta_minutes = max(1, int(round(delta_seconds / 60)))
                            if delta_minutes is not None and delta_minutes > 0:
                                sort_key = curr_dt.timestamp() + delta_minutes * 60
                    except Exception:
                        pass

        if time_str is not None and sort_key is not None and delta_minutes is not None and delta_minutes > 0:
            candidate = (sort_key, time_str, delta_minutes)
            if earliest_candidate is None or candidate[0] < earliest_candidate[0]:
                earliest_candidate = candidate

    if earliest_candidate is None:
        return default_msg

    _, time_str, delta_minutes = earliest_candidate

    if delta_minutes < 60:
        countdown_str = f"{delta_minutes} menit lagi"
    else:
        h = delta_minutes // 60
        rem_minutes = delta_minutes % 60
        countdown_str = f"{h} jam {rem_minutes} menit lagi" if rem_minutes > 0 else f"{h} jam lagi"

    return f"⚠️ Seluruh kuota akun sedang dalam masa tunggu. Kuota diperkirakan pulih pada pk {time_str} ({countdown_str})."


format_fleet_exhaustion_notice = format_fleet_exhaustion_message


__all__ = [
    "format_countdown",
    "format_relative_age",
    "format_accounts_listicle",
    "format_accounts_table",
    "format_status_report",
    "format_diagnostic_report",
    "format_fleet_exhaustion_message",
    "format_fleet_exhaustion_notice",
    "_format_bucket_countdown",
    "_format_gemini_quota_summary",
    "_format_model_quota_summary",
    "_parse_timestamp_defensive",
    "_parse_quota_defensive",
]
