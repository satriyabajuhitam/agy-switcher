"""Data models and dataclasses for agy-switch.

Layer 0 Foundation module: Zero internal dependencies.
Pure Python 3.10+ standard library.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, TypedDict

_LAYER_TO_CATEGORY: dict[int, str] = {
    1: "permissions",
    2: "token_integrity",
    3: "dual_sync",
    4: "hooks",
    5: "process",
}

_CATEGORY_TO_LAYER: dict[str, int] = {
    "permissions": 1,
    "token_integrity": 2,
    "dual_sync": 3,
    "hooks": 4,
    "process": 5,
}

DEFAULT_PENDING_RELOAD_TTL_SECONDS: int = 1800
VALIDATION_REQUIRED_REASON: str = "VALIDATION_REQUIRED"
ALLOWED_VALIDATION_HOST: str = "accounts.google.com"


def is_validation_required_reason(value: object) -> bool:
    """Returns True when value matches the canonical VALIDATION_REQUIRED reason token."""
    return isinstance(value, str) and value.strip() == VALIDATION_REQUIRED_REASON


@dataclass
class DiagnosticItem:
    """Represents a single diagnostic inspection finding across the 5 doctor layers."""

    category: str = ""                  # "permissions", "token_integrity", "dual_sync", "hooks", "process"
    name: str = ""                      # Human-readable check title
    status: str = "PASS"                # "PASS", "WARN", "FAIL"
    message: str = ""                   # Detailed finding
    can_fix: bool = False               # True if --fix can automatically resolve
    fixed: bool = False                 # True if repaired during this execution
    fix_action: str | None = None       # Human-readable description of repair performed
    layer: int = 0                      # Layer index (1-5)
    title: str = ""                     # Canonical check title (alias for name)

    def __post_init__(self) -> None:
        # Reconcile name and title
        if self.title and not self.name:
            self.name = self.title
        elif self.name and not self.title:
            self.title = self.name

        # Reconcile category and layer
        if self.layer and not self.category:
            self.category = _LAYER_TO_CATEGORY.get(self.layer, "")
        elif self.category and not self.layer:
            self.layer = _CATEGORY_TO_LAYER.get(self.category, 0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "name": self.name,
            "status": self.status,
            "message": self.message,
            "can_fix": self.can_fix,
            "fixed": self.fixed,
            "fix_action": self.fix_action,
            "layer": self.layer,
            "title": self.title,
        }


@dataclass
class DiagnosticReport:
    """Represents the complete aggregation of diagnostic inspection items."""

    items: list[DiagnosticItem]
    overall_status: str | None = None   # "PASS", "WARN", "FAIL"
    exit_code: int | None = None        # 0 (PASS), 1 (WARN), 2 (FAIL)

    def __post_init__(self) -> None:
        if self.overall_status is None or self.exit_code is None:
            if any(item.status == "FAIL" for item in self.items):
                calc_status = "FAIL"
                calc_code = 2
            elif any(item.status == "WARN" for item in self.items):
                calc_status = "WARN"
                calc_code = 1
            else:
                calc_status = "PASS"
                calc_code = 0

            if self.overall_status is None:
                self.overall_status = calc_status
            if self.exit_code is None:
                self.exit_code = calc_code

    def to_dict(self) -> dict[str, Any]:
        total = len(self.items)
        passed = sum(1 for item in self.items if item.status == "PASS")
        warned = sum(1 for item in self.items if item.status == "WARN")
        failed = sum(1 for item in self.items if item.status == "FAIL")
        return {
            "overall_status": self.overall_status,
            "exit_code": self.exit_code,
            "summary": {
                "total": total,
                "passed": passed,
                "warned": warned,
                "failed": failed,
            },
            "checks": [item.to_dict() for item in self.items],
        }


@dataclass
class QuotaStatus:
    """Encapsulates account quota fraction and reset calculation."""

    fraction: float
    reset_time: datetime

    def get_reset_delta_minutes(self, current_time: datetime) -> float:
        """Calculates reset delta in minutes relative to current_time."""
        return (self.reset_time - current_time).total_seconds() / 60.0

    def is_exhausted(self) -> bool:
        """Returns True if the quota is exhausted (<= 0% remaining)."""
        return self.fraction <= 0.0

    def has_available_quota(self) -> bool:
        """Returns True if there is positive quota remaining (> 0%)."""
        return self.fraction > 0.0

    def remaining_percentage(self) -> int:
        """Returns remaining quota as an integer percentage (0-100)."""
        return int(self.fraction * 100)


@dataclass
class EvaluationCandidate:
    """Candidate account evaluation record for intelligent rotation."""

    account_id: str
    status: QuotaStatus
    reset_delta: float


@dataclass
class AccountInfo:
    """Represents public metadata and status for a registered vault account."""

    name: str
    email: str | None = None
    is_active: bool = False
    token_path: Path | str | None = None
    status: str = "standby"  # "active", "standby", "exhausted", "corrupt", "none"

    def to_dict(self) -> dict[str, object]:
        str_token_path = str(self.token_path).strip() if self.token_path is not None else None
        if str_token_path in ("", "."):
            str_token_path = None
        return {
            "name": self.name,
            "email": self.email,
            "is_active": self.is_active,
            "token_path": str_token_path,
            "status": self.status,
        }


@dataclass
class RotationResult:
    """Represents the outcome of an automated or programmatic account rotation."""

    success: bool
    previous_account: str | None = None
    new_account: str | None = None
    model: str = ""
    message: str = ""
    quota_remaining: float | None = None
    reloaded_server: bool = False
    active_account: str | None = None

    def __post_init__(self) -> None:
        if self.active_account is None and self.new_account is not None:
            self.active_account = self.new_account
        elif self.new_account is None and self.active_account is not None and self.success:
            self.new_account = self.active_account

    def to_dict(self) -> dict[str, object]:
        return {
            "success": self.success,
            "previous_account": self.previous_account,
            "new_account": self.new_account,
            "model": self.model,
            "message": self.message,
            "quota_remaining": self.quota_remaining,
            "reloaded_server": self.reloaded_server,
            "active_account": self.active_account,
        }


@dataclass
class FleetQuotaSummary:
    """Represents aggregated fleet-wide quota status across all accounts."""

    total_accounts: int
    active_account: str | None
    accounts: dict[str, dict[str, object]]
    model: str
    timestamp: float

    def to_dict(self) -> dict[str, object]:
        return {
            "total_accounts": self.total_accounts,
            "active_account": self.active_account,
            "accounts": dict(self.accounts),
            "model": self.model,
            "timestamp": self.timestamp,
        }


class AuthErrorEntry(TypedDict, total=False):
    """Auth failure quarantine metadata persisted under cache/failover_state.json['auth_errors']."""

    timestamp: float
    error: str
    error_type: str
    error_reason: str


class LastFailoverEntry(TypedDict, total=False):
    """Most recent automated hook failover event recorded in cache/failover_state.json."""

    timestamp: float
    from_account: str
    to_account: str
    trigger: str
    reason: str


class FailoverStateDict(TypedDict):
    """Normalized schema for cache/failover_state.json."""

    last_failover: LastFailoverEntry | None
    auth_errors: dict[str, AuthErrorEntry]


class PendingReloadPayload(TypedDict):
    """Normalized schema for cache/pending_reload.json."""

    target_account: str
    requested_at: float
    ttl_seconds: float | int
    reason: str


class _AuthProbeResultBase(TypedDict):
    ok: bool
    account: str
    refreshed: bool
    fail_open: bool


class AuthProbeResult(_AuthProbeResultBase, total=False):
    """Structured verdict returned by probe_account_auth()."""

    error: str
    error_type: str
    error_reason: str
    validation_url: str
    quota: dict[str, object]


class TokenIdentity(TypedDict):
    """Normalized credential identity extracted from a token JSON payload."""

    refresh_token: str
    auth_method: str
    email: str | None


class _TargetSyncSnapshotBase(TypedDict):
    synced: bool
    status: str
    email: str | None


class TargetSyncSnapshot(_TargetSyncSnapshotBase, total=False):
    """Sync verification snapshot for an individual live token target (desktop or cli)."""

    path: str
    drifted: bool


class _TokenSyncStatusBase(TypedDict):
    in_sync: bool
    desktop_synced: bool
    cli_synced: bool
    drifted_targets: list[str]
    desktop_email: str | None
    cli_email: str | None


class TokenSyncStatus(_TokenSyncStatusBase, total=False):
    """Aggregated local-only Vault-Authoritative Sync status across Desktop and CLI targets."""

    active_account: str | None
    desktop: TargetSyncSnapshot
    cli: TargetSyncSnapshot
    targets: dict[str, TargetSyncSnapshot]


__all__ = [
    "DEFAULT_PENDING_RELOAD_TTL_SECONDS",
    "VALIDATION_REQUIRED_REASON",
    "ALLOWED_VALIDATION_HOST",
    "is_validation_required_reason",
    "DiagnosticItem",
    "DiagnosticReport",
    "QuotaStatus",
    "EvaluationCandidate",
    "AccountInfo",
    "RotationResult",
    "FleetQuotaSummary",
    "AuthErrorEntry",
    "LastFailoverEntry",
    "FailoverStateDict",
    "PendingReloadPayload",
    "AuthProbeResult",
    "TokenIdentity",
    "TargetSyncSnapshot",
    "TokenSyncStatus",
]
