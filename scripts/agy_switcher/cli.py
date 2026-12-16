"""Layer 4 Presentation & Dispatch module: CLI argument parser and command router.

Zero external dependencies. Pure Python 3.10+ standard library.
Implements Dynamic Module Proxy Bridge for transparent test mock interception.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from typing import Any, Callable, cast

from agy_switcher.exceptions import (
    AccountNotFoundError,
    ActiveTurnRunningError,
    AgySwitchError,
    DaemonAlreadyRunningError,
    DaemonError,
    InvalidTokenError,
)
from agy_switcher.formatters import (
    format_accounts_listicle,
    format_accounts_table,
    format_diagnostic_report,
    format_status_report,
)
from agy_switcher.models import (
    VALIDATION_REQUIRED_REASON,
    DiagnosticItem,
    DiagnosticReport,
    QuotaStatus,
)
from agy_switcher.security import normalize_validation_url
from agy_switcher.telemetry import (
    QuotaClient,
    fetch_all_accounts_quota,
    normalize_model_name,
    run_quota_pipeline,
)
from agy_switcher.vault import AgySwitchEngine
from agy_switcher.rotation import RotationEngine
from agy_switcher.watcher import DaemonManager, LogWatcher
from agy_switcher.hook import handle_pre_invocation_hook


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
    return _resolve_symbol(
        "QuotaClient",
        lambda: QuotaClient,
    )


def _get_rotation_engine_class() -> Any:
    return _resolve_symbol(
        "RotationEngine",
        lambda: RotationEngine,
    )


def _get_fetch_all_accounts_quota() -> Any:
    return _resolve_symbol(
        "fetch_all_accounts_quota",
        lambda: fetch_all_accounts_quota,
    )


def _get_run_quota_pipeline() -> Any:
    return _resolve_symbol(
        "run_quota_pipeline",
        lambda: run_quota_pipeline,
    )


def _get_engine_class() -> Any:
    return _resolve_symbol(
        "AgySwitchEngine",
        lambda: AgySwitchEngine,
    )


def _get_daemon_manager_class() -> type[DaemonManager]:
    mod = sys.modules.get("agy_switch")
    if mod is not None and "DaemonManager" in mod.__dict__:
        return cast(type[DaemonManager], mod.__dict__["DaemonManager"])
    from agy_switcher import watcher as watch_mod
    if DaemonManager is not watch_mod.DaemonManager:
        if hasattr(DaemonManager, "assert_called") or hasattr(DaemonManager, "mock_calls"):
            return DaemonManager
        return watch_mod.DaemonManager
    return DaemonManager


def _is_log_watcher_active(engine: AgySwitchEngine) -> bool:
    """Checks whether LogWatcher is active via PID file or user systemd unit."""
    dm_cls = _get_daemon_manager_class()
    vault_dir = getattr(engine, "vault_dir", None)
    proc_dir = getattr(engine, "proc_dir", None)
    gemini_dir = getattr(engine, "gemini_dir", None)
    dm = dm_cls(
        vault_dir=vault_dir if isinstance(vault_dir, (str, Path)) else None,
        proc_dir=proc_dir if isinstance(proc_dir, (str, Path)) else None,
        gemini_dir=gemini_dir if isinstance(gemini_dir, (str, Path)) else None,
    )
    try:
        if dm.get_running_pid() is not None:
            return True
    except Exception:
        pass
    try:
        return bool(dm.is_systemd_active())
    except Exception:
        return False


def _get_format_accounts_listicle() -> Callable[..., str]:
    return cast(
        Callable[..., str],
        _resolve_symbol(
            "format_accounts_listicle",
            lambda: format_accounts_listicle,
        ),
    )


def _get_format_accounts_table() -> Callable[..., str]:
    return cast(
        Callable[..., str],
        _resolve_symbol(
            "format_accounts_table",
            lambda: format_accounts_table,
        ),
    )


def build_parser() -> argparse.ArgumentParser:
    """Builds and returns the comprehensive argparse CLI parser."""
    parser = argparse.ArgumentParser(
        prog="agy-switch",
        description="High-reliability account switcher for Antigravity 2.0 & CLI",
    )
    subparsers = parser.add_subparsers(dest="command")

    # Command: list
    list_parser = subparsers.add_parser("list", help="List registered accounts and show active account")
    list_parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    list_parser.add_argument(
        "--format",
        choices=["table", "list"],
        default="table",
        help="Output format: table (default) or list (listicle)",
    )
    list_parser.add_argument("--quota", action="store_true", help="Fetch and display quota concurrently")
    list_parser.add_argument(
        "--model",
        type=str,
        default=None,
        help="Target model family for quota sorting (strictly gemini)",
    )

    # Command: quota
    quota_parser = subparsers.add_parser(
        "quota", help="Fetch and display current quota rankings across all accounts"
    )
    quota_parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    quota_parser.add_argument(
        "--format",
        choices=["table", "list"],
        default="table",
        help="Output format: table (default) or list (listicle)",
    )
    quota_parser.add_argument(
        "--model",
        type=str,
        default="gemini",
        help="Target model family for quota sorting (strictly gemini)",
    )

    # Command: status
    subparsers.add_parser("status", help="Show system status, active account, and server health")

    # Command: doctor
    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Run 5-layer self-healing diagnostics on vault, credentials, and processes",
    )
    doctor_parser.add_argument("--fix", action="store_true", help="Automatically repair fixable anomalies")
    doctor_parser.add_argument(
        "--json", action="store_true", help="Output pure JSON report for automated ingestion"
    )

    # Command: switch
    switch_parser = subparsers.add_parser(
        "switch", help="Switch active account across Antigravity 2.0 and CLI"
    )
    switch_parser.add_argument("account", nargs="?", help="Name of the account to switch to")
    switch_parser.add_argument(
        "--no-restart", action="store_true", help="Do not restart language_server process"
    )
    switch_parser.add_argument(
        "--force", action="store_true", help="Force switch even if active turns are detected"
    )
    switch_parser.add_argument(
        "--force-restart-now",
        action="store_true",
        help="Emergency override: bypass in-turn deferred reload and restart language_server immediately",
    )
    switch_parser.add_argument(
        "--skip-auth-check",
        action="store_true",
        help="Skip pre-flight CloudCode auth check before switching",
    )
    switch_parser.add_argument("--auto", action="store_true", help="Auto-switch to optimal account")
    switch_parser.add_argument(
        "--model", type=str, default=None, help="Target model for auto-switch (strictly gemini)"
    )

    # Command: add
    add_parser = subparsers.add_parser("add", help="Register a new account from token JSON file")
    add_parser.add_argument("name", help="Account name/alias to register")
    add_parser.add_argument("--token-file", required=True, type=Path, help="Path to token JSON file")

    # Command: remove
    remove_parser = subparsers.add_parser("remove", help="Remove an account from vault")
    remove_parser.add_argument("name", help="Account name to remove")
    remove_parser.add_argument("--force", action="store_true", help="Force removal even if active")

    # Command: rename
    rename_parser = subparsers.add_parser(
        "rename",
        help="Rename an account alias across vault, active pointer, and cache",
    )
    rename_parser.add_argument("old_alias", help="Current account alias to rename")
    rename_parser.add_argument("new_alias", help="New account alias")
    rename_parser.add_argument(
        "--force",
        action="store_true",
        help="Force rename even if language_server is busy on an active turn",
    )

    # Command: migrate
    subparsers.add_parser("migrate", help="Import legacy accounts from ~/.agy-cli-manager")

    # Command: login
    login_parser = subparsers.add_parser(
        "login", help="Interactive Google OAuth login in an isolated sandbox"
    )
    login_parser.add_argument("name", help="Account name/alias to assign in the vault")
    login_parser.add_argument("--agy-binary", help="Path to agy binary (default: auto-detected)")
    login_parser.add_argument(
        "--timeout", type=int, default=600, help="Timeout in seconds (default: 600)"
    )
    login_parser.add_argument(
        "--force", action="store_true", help="Overwrite existing account without confirmation prompt"
    )

    # Command: config
    config_parser = subparsers.add_parser("config", help="Manage vault configuration")
    config_subparsers = config_parser.add_subparsers(dest="config_command")
    auto_switch_parser = config_subparsers.add_parser(
        "auto-switch", help="Configure auto-switch toggle (on/off)"
    )
    auto_switch_parser.add_argument("state", nargs="?", choices=["on", "off"], help="State (on/off)")
    default_model_parser = config_subparsers.add_parser(
        "default-model", help="Configure persistent default model (strictly gemini)"
    )
    default_model_parser.add_argument(
        "model", nargs="?", help="Default model family (strictly gemini)"
    )
    threshold_parser = config_subparsers.add_parser(
        "threshold", help="Configure quota threshold percentage (1-100)"
    )
    threshold_parser.add_argument("value", nargs="?", help="Threshold percentage (1-100)")

    # Command: hook
    hook_parser = subparsers.add_parser("hook", help="Manage Antigravity lifecycle hooks")
    hook_parser.set_defaults(_subparser=hook_parser)
    hook_subparsers = hook_parser.add_subparsers(dest="hook_command")
    hook_subparsers.add_parser("install", help="Install PreInvocation lifecycle hook into hooks.json")

    # Command: hook-pre-invocation
    subparsers.add_parser("hook-pre-invocation", help="Antigravity PreInvocation lifecycle hook handler")

    # Command: watch
    watch_parser = subparsers.add_parser(
        "watch",
        help="Manage background daemon to tail logs and auto-switch on quota exhaustion",
    )
    watch_parser.add_argument(
        "watch_action",
        nargs="?",
        choices=["run", "start", "stop", "status"],
        default="run",
        help="Action to perform: run (default foreground), start (background daemon), stop, status",
    )
    watch_parser.add_argument(
        "--generate-systemd",
        action="store_true",
        help="Output systemd user service unit definition",
    )
    watch_parser.add_argument(
        "--install-systemd",
        action="store_true",
        help="Install systemd user service unit to ~/.config/systemd/user/agy-switch-watcher.service",
    )
    watch_parser.add_argument(
        "--cooldown",
        type=int,
        default=60,
        help="Default cooldown minutes for exhausted accounts (default: 60)",
    )

    # Command: vault
    vault_parser = subparsers.add_parser("vault", help="Export and import cryptographic vault archives")
    vault_parser.set_defaults(_subparser=vault_parser)
    vault_subparsers = vault_parser.add_subparsers(dest="vault_command")

    export_parser = vault_subparsers.add_parser("export", help="Export vault archive to bundle tar.gz")
    export_parser.add_argument("bundle", nargs="?", default=None, help="Destination path for vault bundle (.tar.gz)")
    export_parser.add_argument("--bundle", dest="bundle_flag", default=None, help="Destination path for vault bundle (.tar.gz)")
    export_parser.add_argument("--force", action="store_true", help="Overwrite existing destination bundle file")

    import_parser = vault_subparsers.add_parser("import", help="Import vault archive from bundle tar.gz")
    import_parser.add_argument("bundle", nargs="?", default=None, help="Source path of vault bundle (.tar.gz)")
    import_parser.add_argument("--bundle", dest="bundle_flag", default=None, help="Source path of vault bundle (.tar.gz)")
    import_parser.add_argument(
        "--force",
        action="store_true",
        help="Force overwrite of existing active account pointer and existing files",
    )

    # Command: internal-probe
    subparsers.add_parser("internal-probe", help=argparse.SUPPRESS)

    return parser


def _account_exists(engine: AgySwitchEngine, alias: str) -> bool:
    """Checks whether an account alias already exists in the vault."""
    return bool(engine.has_account(alias))


def handle_login(args: argparse.Namespace, engine: AgySwitchEngine) -> int:
    """Dispatches interactive TTY Google OAuth login command to engine.login_account()."""
    alias = getattr(args, "name", "")
    force = getattr(args, "force", False)

    try:
        res = engine.login_account(
            alias,
            agy_binary=args.agy_binary,
            timeout=args.timeout,
            force=force,
        )
        account_name = str(res["name"])
        raw_email = res.get("email")
        account_email = raw_email.strip() if isinstance(raw_email, str) and raw_email.strip() else None
        email_info = f" ({account_email})" if account_email else ""
        print(
            f"[agy-switch] Account '{account_name}'{email_info} successfully logged in and saved to vault."
        )
        print(f"  - Status: Standby (Run 'agy-switch switch {account_name}' to activate)")
        print(f"  - Vault : {engine.accounts_dir / account_name / 'token.json'}")
        if res.get("verification_required"):
            _print_login_verification_warning(
                account_name=account_name,
                account_email=account_email,
                raw_validation_url=res.get("validation_url"),
            )
        return 0
    except KeyboardInterrupt:
        print("Error: Login process interrupted by user.", file=sys.stderr)
        return 1
    except AgySwitchError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


def _print_login_verification_warning(
    account_name: str,
    account_email: str | None,
    raw_validation_url: object,
) -> None:
    """Prints interactive verification guidance when post-login probe detects VALIDATION_REQUIRED."""
    safe_url = (
        normalize_validation_url(raw_validation_url, email=account_email)
        if isinstance(raw_validation_url, str)
        else None
    )
    print(
        f"Warning: Account '{account_name}' requires Google account verification "
        f"(403 {VALIDATION_REQUIRED_REASON})."
    )
    if safe_url is not None:
        print(f"  - Verify at: {safe_url}")
        if account_email is not None:
            print(
                f"  - Action   : Open this URL in the browser profile for {account_email} "
                "(or an Incognito/Private Window), complete Google verification, then retry."
            )
        else:
            print(
                "  - Action   : Email identity is absent; open this URL in an "
                "Incognito/Private Window and sign in to the target Google account, "
                "complete Google verification, then retry."
            )
        return

    if account_email is not None:
        print(
            "  - Action   : Run 'agy-switch list --quota' to obtain a fresh verification link, "
            f"open it in the browser profile for {account_email} (or an Incognito/Private Window), "
            "complete Google verification, then retry."
        )
    else:
        print(
            "  - Action   : Run 'agy-switch list --quota' to obtain a fresh verification link, "
            "open it in an Incognito/Private Window and sign in to the target Google account, "
            "complete Google verification, then retry."
        )


def _format_cli_error(msg: str) -> str:
    clean_msg = str(msg).strip()
    while clean_msg.startswith("Error:") or clean_msg.startswith("[agy-switch]"):
        if clean_msg.startswith("Error:"):
            clean_msg = clean_msg[len("Error:"):].strip()
        elif clean_msg.startswith("[agy-switch]"):
            clean_msg = clean_msg[len("[agy-switch]"):].strip()
    return f"Error: [agy-switch] {clean_msg}"


def handle_vault(args: argparse.Namespace, engine: AgySwitchEngine) -> int:
    """Dispatches vault subcommands (export, import) with integrity handling."""
    action = getattr(args, "vault_command", None)
    if not action:
        subparser = getattr(args, "_subparser", None)
        if subparser is not None:
            subparser.print_help()
        return 0

    if action not in ("export", "import"):
        print(
            f"Error: [agy-switch] Unknown vault subcommand: '{action}'. Allowed subcommands: export, import.",
            file=sys.stderr,
        )
        return 1

    pos_bundle = getattr(args, "bundle", None)
    flag_bundle = getattr(args, "bundle_flag", None)
    if pos_bundle and flag_bundle and pos_bundle != flag_bundle:
        print(
            f"Error: [agy-switch] Conflicting bundle paths provided: '{pos_bundle}' and '{flag_bundle}'.",
            file=sys.stderr,
        )
        return 1

    bundle_path = flag_bundle or pos_bundle
    if not bundle_path or not str(bundle_path).strip():
        print("Error: [agy-switch] Bundle path must be provided via positional argument or --bundle.", file=sys.stderr)
        return 1

    bundle_str = str(bundle_path).strip()
    target = Path(bundle_str).expanduser()
    if target.is_dir():
        print(
            _format_cli_error(f"Bundle path is a directory, not a bundle archive file: {bundle_str}"),
            file=sys.stderr,
        )
        return 1

    force = getattr(args, "force", False)

    try:
        if action == "export":
            success, msg = engine.export_vault_bundle(bundle_str, force=force)
        else:
            success, msg = engine.import_vault_bundle(bundle_str, force=force)

        if success:
            print(f"[agy-switch] {msg}")
            return 0

        print(_format_cli_error(msg), file=sys.stderr)
        return 1
    except AgySwitchError as exc:
        print(_format_cli_error(str(exc)), file=sys.stderr)
        return 1
    except Exception as exc:
        print(_format_cli_error(str(exc)), file=sys.stderr)
        return 1


def main(argv: list[str] | None = None, engine: AgySwitchEngine | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])

    if engine is None:
        engine_cls = _get_engine_class()
        engine = engine_cls()

    # Perform auto-migration if needed on startup
    migrated = engine.auto_migrate_if_needed()
    if migrated and len(migrated) > 0 and args.command != "migrate":
        if (
            args.command == "hook-pre-invocation"
            or getattr(args, "json", False)
            or getattr(args, "generate_systemd", False)
            or getattr(args, "install_systemd", False)
        ):
            print(
                f"[agy-switch] Auto-migrated {len(migrated)} account(s) from agy-cli-manager: {', '.join(migrated)}",
                file=sys.stderr,
            )
        else:
            print(
                f"[agy-switch] Auto-migrated {len(migrated)} account(s) from agy-cli-manager: {', '.join(migrated)}"
            )

    if args.command in ("quota", "list") or not args.command:
        data = engine.list_accounts()
        show_quota = True if args.command == "quota" else getattr(args, "quota", False)
        target_model = "gemini"
        cli_model = getattr(args, "model", None)
        if cli_model is not None:
            try:
                target_model = normalize_model_name(cli_model)
            except AgySwitchError:
                print(
                    f"[agy-switch] Unsupported model '{cli_model}'. Allowed model is strictly 'gemini'.",
                    file=sys.stderr,
                )
                return 1

        if show_quota:
            qc_cls = _get_quota_client_class()
            client = qc_cls(timeout=2.0, engine=engine)
            pipeline_func = _get_run_quota_pipeline()
            data = pipeline_func(engine, data, client=client, target_model=target_model)

        if getattr(args, "json", False):
            print(json.dumps(data, indent=2))
        elif getattr(args, "format", "table") == "list":
            listicle_fn = _get_format_accounts_listicle()
            print(listicle_fn(data, show_quota=show_quota, target_model=target_model))
        else:
            table_fn = _get_format_accounts_table()
            print(table_fn(data, show_quota=show_quota, target_model=target_model))
        return 0

    if args.command == "status":
        status_info = engine.get_status()

        qc_cls = _get_quota_client_class()
        client = qc_cls(timeout=2.0, engine=engine)
        cache_data = client.load_cache()

        dt_mod = _get_datetime()
        now = dt_mod.now(timezone.utc).timestamp()
        cache_age = now - cache_data.get("timestamp", 0)

        if cache_age > 60:
            launcher_env = os.environ.get("AGY_SWITCH_LAUNCHER")
            if launcher_env:
                script_abs_path = launcher_env
            else:
                candidate = Path(__file__).resolve().parent.parent / "agy_switch.py"
                if candidate.is_file():
                    script_abs_path = str(candidate)
                else:
                    script_abs_path = str(Path(__file__).resolve())
            subprocess.Popen(
                [sys.executable, script_abs_path, "internal-probe"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        if "accounts" in cache_data and status_info.get("active"):
            active_name = status_info["active"]
            q_data = cache_data["accounts"].get(active_name, {})
            status_info["cached_quota"] = q_data

        print(format_status_report(status_info))
        return 0

    if args.command == "doctor":
        is_json = getattr(args, "json", False)
        do_fix = getattr(args, "fix", False)

        report = engine.run_diagnostics()

        if do_fix:
            has_fixable = any(item.can_fix and not item.fixed for item in report.items)
            fixes = engine.fix_diagnostics(report) if has_fixable else []

            if not is_json:
                if fixes:
                    print(f"[agy-switch doctor] Applied {len(fixes)} automatic repair(s):")
                    for fix_desc in fixes:
                        print(f"  • {fix_desc}")
                    print()
                elif has_fixable:
                    print("[agy-switch doctor] No repairs were applied.\n")
                else:
                    if report.overall_status == "PASS":
                        print("[agy-switch doctor] All diagnostics healthy. No repairs needed.\n")
                    else:
                        print(
                            "[agy-switch doctor] No automatic repairs available for detected issues.\n"
                        )
            else:
                if fixes:
                    for fix_desc in fixes:
                        print(f"[agy-switch doctor] Applied repair: {fix_desc}", file=sys.stderr)

            # Re-run diagnostics to get clean post-repair report
            report = engine.run_diagnostics()

        if is_json:
            print(json.dumps(report.to_dict(), indent=2))
        else:
            print(format_diagnostic_report(report))

        return int(report.exit_code) if report.exit_code is not None else 0

    if args.command == "internal-probe":
        accounts_data = engine.list_accounts().get("accounts", [])
        qc_cls = _get_quota_client_class()
        client = qc_cls(timeout=2.0, engine=engine)
        fetch_all_fn = _get_fetch_all_accounts_quota()
        raw_quotas = fetch_all_fn(engine, accounts_data, client=client)
        valid_quotas = {k: v for k, v in raw_quotas.items() if "error" not in v and v}

        dt_mod = _get_datetime()
        client.save_cache(
            {"timestamp": dt_mod.now(timezone.utc).timestamp(), "accounts": valid_quotas}
        )
        return 0

    if args.command == "switch":
        cli_model = getattr(args, "model", None)
        if cli_model is not None:
            try:
                target_model = normalize_model_name(cli_model)
            except AgySwitchError:
                print(
                    f"[agy-switch] Unsupported model '{cli_model}'. Allowed model is strictly 'gemini'.",
                    file=sys.stderr,
                )
                return 1
        else:
            target_model = engine.get_default_model()

        if getattr(args, "auto", False):
            active_name = engine.get_active_name()
            accounts_data = engine.list_accounts().get("accounts", [])

            qc_cls = _get_quota_client_class()
            client = qc_cls(timeout=2.0, engine=engine)
            fetch_all_fn = _get_fetch_all_accounts_quota()
            raw_quotas = fetch_all_fn(engine, accounts_data, client=client)
            valid_quotas = {k: v for k, v in raw_quotas.items() if "error" not in v and v}

            if not valid_quotas:
                print("[agy-switch] No valid quota info available to auto-switch.", file=sys.stderr)
                return 1

            dt_mod = _get_datetime()
            client.save_cache(
                {"timestamp": dt_mod.now(timezone.utc).timestamp(), "accounts": valid_quotas}
            )

            for acc in accounts_data:
                acc["quota"] = valid_quotas.get(acc["name"], {})

            re_cls = _get_rotation_engine_class()
            threshold = engine.get_quota_threshold()
            rot_engine = re_cls(model_name=target_model, active_account_id=active_name, threshold=threshold)

            # Quota telemetry presence check for target_model
            accounts_with_telemetry = []
            for acc in accounts_data:
                q_data = acc.get("quota", {})
                status = rot_engine.get_quota_status(q_data, model_key=target_model)
                if status is not None:
                    accounts_with_telemetry.append((acc, status))

            if not accounts_with_telemetry:
                print(
                    f"[agy-switch] No accounts found with available quota telemetry for model '{target_model}'.",
                    file=sys.stderr,
                )
                return 1

            # Strict quota isolation: check if all accounts have verified 0% quota
            def _is_zero(st: Any) -> bool:
                try:
                    f = getattr(st, "fraction", 1.0)
                    return float(f) <= 0.0
                except (TypeError, ValueError):
                    return False

            if all(_is_zero(status) for _, status in accounts_with_telemetry):
                print(
                    f"[agy-switch] All accounts exhausted for model '{target_model}'. Cannot auto-switch.",
                    file=sys.stderr,
                )
                return 1

            cooldowns = engine.get_cooldowns()
            target_account = rot_engine.evaluate(
                accounts_data,
                current_active=active_name,
                target_model=target_model,
                cooldowns=cooldowns,
            )

            if target_account is None or target_account == active_name:
                active_status = None
                for acc, status in accounts_with_telemetry:
                    if acc.get("name") == active_name:
                        active_status = status
                        break

                active_fraction = 1.0
                try:
                    if active_status is not None:
                        active_fraction = float(getattr(active_status, "fraction", 1.0))
                except (TypeError, ValueError):
                    active_fraction = 1.0

                is_active_in_cooldown = bool(cooldowns and active_name in cooldowns)
                if is_active_in_cooldown and active_status is not None:
                    rec = cooldowns[active_name]
                    q_data = valid_quotas.get(active_name, {})
                    is_active_in_cooldown = rot_engine.is_cooldown_penalized_for_model(
                        target_model, active_fraction, rec, q_data
                    )

                if active_status is not None and active_fraction > 0.0 and not is_active_in_cooldown:
                    print(f"[agy-switch] Active account '{active_name}' is optimal. No switch needed.")
                    return 0

                print(
                    f"[agy-switch] All accounts exhausted for model '{target_model}'. Cannot auto-switch.",
                    file=sys.stderr,
                )
                return 1

            args.account = target_account

        elif getattr(args, "account", None) is None:
            print(
                "[agy-switch] Error: account name must be provided if --auto is not used.",
                file=sys.stderr,
            )
            return 1

        is_auto = getattr(args, "auto", False)
        # switch --auto automatically defaults force=True under ADR 0010; manual switch strictly requires --force
        force_flag = True if is_auto else getattr(args, "force", False)
        restart_flag = not getattr(args, "no_restart", False)
        verify_auth_flag = not getattr(args, "skip_auth_check", False)
        force_restart_now_flag = bool(getattr(args, "force_restart_now", False))

        switch_kwargs: dict[str, Any] = {
            "restart_server": restart_flag,
            "force": force_flag,
        }
        if not is_auto:
            switch_kwargs["verify_auth"] = verify_auth_flag
        if force_restart_now_flag:
            switch_kwargs["force_restart_now"] = True

        try:
            res = engine.switch_tokens(args.account, **switch_kwargs)
            print(
                f"[agy-switch] Successfully switched active account to '{res['active']}' ({res.get('email') or 'unknown'})."
            )
            print("  - Updated: ~/.gemini/jetski-standalone-oauth-token (Antigravity 2.0)")
            print("  - Updated: ~/.gemini/antigravity-cli/antigravity-oauth-token (Antigravity CLI)")
            if res.get("restart_deferred") is True:
                print(
                    "  - Server : Deferred safe-turn reload queued (cache/pending_reload.json, TTL 1800s (30m)); active agent turn uninterrupted"
                )
                if not _is_log_watcher_active(engine):
                    print(
                        "  - Note   : LogWatcher is inactive. Reload the Desktop server or run `agy-switch watch start` after the turn completes to apply credentials."
                    )
            elif res.get("server_restarted"):
                print("  - Server : Restarted language_server (new credentials loaded)")
            elif restart_flag:
                print("  - Server : language_server not running or no restart needed")
            return 0
        except ActiveTurnRunningError as e:
            print(f"[agy-switch] Warning: {e}", file=sys.stderr)
            return 2
        except AgySwitchError as e:
            err_msg = str(e)
            if err_msg.startswith("[agy-switch]"):
                print(err_msg, file=sys.stderr)
            else:
                print(f"[agy-switch] Error: {err_msg}", file=sys.stderr)
            return 1

    if args.command == "add":
        try:
            res = engine.add_account(args.name, args.token_file)
            print(f"[agy-switch] Account '{res['name']}' registered successfully.")
            if res.get("email"):
                print(f"  - Email: {res['email']}")
            print(f"  - Vault: {engine.accounts_dir / res['name'] / 'token.json'}")
            return 0
        except AgySwitchError as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1

    if args.command == "login":
        return handle_login(args, engine)

    if args.command == "vault":
        vault_fn = _resolve_symbol(
            "handle_vault",
            lambda: handle_vault,
        )
        return int(vault_fn(args, engine))

    if args.command == "remove":
        try:
            engine.remove_account(args.name, force=args.force)
            print(f"[agy-switch] Account '{args.name}' removed successfully from vault.")
            return 0
        except AgySwitchError as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1

    if args.command == "rename":
        try:
            res = engine.rename_account(args.old_alias, args.new_alias, force=args.force)
            print(
                f"[agy-switch] Successfully renamed account '{res['old_alias']}' to '{res['new_alias']}'."
            )
            if res.get("is_active"):
                print(f"  - Active Pointer: Updated to '{res['new_alias']}'")
            if res.get("cache_migrated"):
                print(f"  - Telemetry Cache: Migrated quota keys to '{res['new_alias']}'")
            if res.get("cooldown_migrated"):
                print(f"  - Cooldown Cache: Migrated cooldown keys to '{res['new_alias']}'")
            return 0
        except ActiveTurnRunningError as e:
            print(f"Warning: {e}", file=sys.stderr)
            return 2
        except AgySwitchError as e:
            err_msg = str(e)
            if err_msg.startswith("[agy-switch]"):
                print(err_msg, file=sys.stderr)
            else:
                print(f"[agy-switch] {err_msg}", file=sys.stderr)
            return 1

    if args.command == "migrate":
        if migrated:
            print(
                f"[agy-switch] Successfully migrated {len(migrated)} account(s): {', '.join(migrated)}"
            )
        else:
            print("[agy-switch] No new accounts to migrate from legacy ~/.agy-cli-manager.")
        return 0

    if args.command == "config":
        if getattr(args, "config_command", None) == "auto-switch":
            state = getattr(args, "state", None)
            if state == "on":
                engine.set_auto_switch(True)
                print("[agy-switch] auto-switch enabled.")
            elif state == "off":
                engine.set_auto_switch(False)
                print("[agy-switch] auto-switch disabled.")
            else:
                current = engine.get_auto_switch()
                print(f"[agy-switch] auto-switch is currently {'on' if current else 'off'}.")
            return 0
        if getattr(args, "config_command", None) == "default-model":
            model_arg = getattr(args, "model", None)
            if model_arg is None:
                current = engine.get_default_model()
                print(f"[agy-switch] default-model is currently '{current}'.")
                return 0
            try:
                normalized = normalize_model_name(model_arg)
                engine.set_default_model(normalized)
                print(f"[agy-switch] default-model set to '{normalized}'.")
                return 0
            except AgySwitchError:
                print(
                    f"[agy-switch] Unsupported model '{model_arg}'. Allowed model is strictly 'gemini'.",
                    file=sys.stderr,
                )
                return 1
        if getattr(args, "config_command", None) == "threshold":
            val_arg = getattr(args, "value", None)
            if val_arg is None:
                current = engine.get_quota_threshold()
                pct = int(current * 100) if (current * 100).is_integer() else round(current * 100, 1)
                print(f"[agy-switch] quota threshold is currently {pct}%.")
                return 0
            try:
                val = float(val_arg)
                engine.set_quota_threshold(val)
                pct = int(val) if val.is_integer() else val
                print(f"[agy-switch] quota threshold set to {pct}%.")
                return 0
            except Exception as exc:
                print(f"[agy-switch] Error setting threshold: {exc}", file=sys.stderr)
                return 1
        cfg = engine.load_config()
        print(json.dumps(cfg, indent=2))
        return 0

    if args.command == "hook":
        if getattr(args, "hook_command", None) == "install":
            hooks_path = engine.install_hook()
            print(f"[agy-switch] PreInvocation hook registered successfully in {hooks_path}.")
            return 0
        subparser = getattr(args, "_subparser", parser)
        subparser.print_help()
        return 0

    if args.command == "watch":
        w_mod = sys.modules.get("watch") or sys.modules.get("scripts.watch")
        watch = w_mod if w_mod else DaemonManager.__module__
        from agy_switcher import watcher as watch_mod
        if w_mod:
            watch_mod = w_mod

        dm = watch_mod.DaemonManager(
            vault_dir=engine.vault_dir,
            proc_dir=getattr(engine, "proc_dir", None),
            gemini_dir=getattr(engine, "gemini_dir", None),
        )

        if getattr(args, "generate_systemd", False) or getattr(args, "install_systemd", False):
            target = (
                Path.home() / ".config" / "systemd" / "user" / "agy-switch-watcher.service"
                if getattr(args, "install_systemd", False)
                else None
            )
            if getattr(args, "install_systemd", False):
                unit_content = dm.install_systemd(target_path=target)
                sys.stdout.write(unit_content)
                sys.stdout.flush()
                if target:
                    print(f"[agy-switch watch] Installed systemd unit to {target}", file=sys.stderr)
            else:
                unit_content = dm.generate_systemd(target_path=target)
                sys.stdout.write(unit_content)
                sys.stdout.flush()
            return 0

        action = getattr(args, "watch_action", None) or "run"

        if action == "start":
            try:
                cooldown = getattr(args, "cooldown", 60)
                pid = dm.start(cooldown=cooldown)
                print(f"[agy-switch watch] Daemon started in background (PID: {pid}).")
                print(f"  - Log: {dm.log_file}")
                print(f"  - PID: {dm.pid_file}")
                return 0
            except getattr(watch_mod, "DaemonAlreadyRunningError", DaemonAlreadyRunningError) as e:
                print(f"Error: {e}", file=sys.stderr)
                return 1
            except Exception as e:
                print(f"Error starting daemon: {e}", file=sys.stderr)
                return 1

        elif action == "stop":
            try:
                stopped = dm.stop()
                if stopped:
                    print("[agy-switch watch] Daemon stopped successfully.")
                else:
                    print("[agy-switch watch] No active daemon was running.")
                return 0
            except Exception as e:
                print(f"Error stopping daemon: {e}", file=sys.stderr)
                return 1

        elif action == "status":
            try:
                st = dm.status()
                if st["running"]:
                    print(f"[agy-switch watch] Daemon is running (PID: {st['pid']}).")
                    print(f"  - Log: {st['log_file']}")
                    if st.get("targets"):
                        print("  - Monitored targets:")
                        for t in st["targets"]:
                            print(f"    * {t}")
                else:
                    print("[agy-switch watch] Daemon is stopped.")
                    print(f"  - Log: {st['log_file']}")
                return 0
            except Exception as e:
                print(f"Error checking daemon status: {e}", file=sys.stderr)
                return 1

        elif action == "run":
            cooldown_mins = getattr(args, "cooldown", 60)
            try:
                signal.signal(signal.SIGTERM, lambda s, f: sys.exit(0))
            except Exception:
                pass
            try:
                watcher_cls = getattr(watch_mod, "LogWatcher", LogWatcher)
                watcher = watcher_cls(engine, cooldown_minutes=cooldown_mins)
                watcher.watch_loop()
                return 0
            except KeyboardInterrupt:
                return 0

    if args.command == "hook-pre-invocation":
        hook_fn = _resolve_symbol(
            "handle_pre_invocation_hook",
            lambda: handle_pre_invocation_hook,
        )
        return int(hook_fn(engine))

    return 0


if __name__ == "__main__":
    sys.exit(main())
