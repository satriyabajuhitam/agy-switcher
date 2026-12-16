#!/usr/bin/env python3
"""Tests for Ticket 03: 5-Layer Self-Healing Diagnostics Core Engine (agy-switch)."""

import base64
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import time
from typing import Any, Callable
import unittest

# Ensure scripts directory is in sys.path
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from agy_switch import (
    AgySwitchEngine,
    DiagnosticItem,
    DiagnosticReport,
    format_diagnostic_report,
    main,
)


def create_sample_token(
    email: str = "test@example.com",
    expiry_offset_hours: int = 24,
    access_token: str | None = None,
    refresh_token: str | None = None,
) -> dict:
    payload = json.dumps({"email": email, "sub": "12345", "aud": "test_aud"}).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload).decode("utf-8").rstrip("=")
    exp_dt = datetime.now(timezone.utc) + timedelta(hours=expiry_offset_hours)
    exp_str = exp_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    return {
        "token": {
            "access_token": access_token or f"ya29.sample_access_token_for_{email}",
            "token_type": "Bearer",
            "refresh_token": refresh_token or f"1//sample_refresh_token_for_{email}",
            "expiry": exp_str,
        },
        "auth_method": "oauth",
        "id_token": f"header.{payload_b64}.signature",
    }


class TestDiagnosticsCoreEngine(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.temp_dir.name)
        self.vault_dir = self.base_path / ".antigravity-vault"
        self.gemini_dir = self.base_path / ".gemini"
        self.legacy_root = self.base_path / ".agy-cli-manager"
        self.proc_dir = self.base_path / "proc"
        self.proc_dir.mkdir(parents=True, exist_ok=True)

        self.engine = AgySwitchEngine(
            vault_dir=self.vault_dir,
            gemini_dir=self.gemini_dir,
            legacy_root=self.legacy_root,
            proc_dir=self.proc_dir,
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def _setup_pristine_environment(self) -> str:
        """Sets up a completely healthy, pristine 5-layer environment."""
        # 1. Accounts in vault
        acc_name = "acc_primary"
        acc_dir = self.vault_dir / "accounts" / acc_name
        acc_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(acc_dir, 0o700)

        token_data = create_sample_token(email="primary@example.com")
        token_path = acc_dir / "token.json"
        token_path.write_text(json.dumps(token_data, indent=2), encoding="utf-8")
        os.chmod(token_path, 0o600)

        # Set active account
        self.engine.set_active_name(acc_name)
        os.chmod(self.engine.active_file, 0o600)

        # Cache file
        self.engine.cache_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.engine.cache_dir, 0o700)
        self.engine.cache_file.write_text("{}", encoding="utf-8")
        os.chmod(self.engine.cache_file, 0o600)

        # 2. Dual destination sync
        desktop_token = self.gemini_dir / "jetski-standalone-oauth-token"
        desktop_token.parent.mkdir(parents=True, exist_ok=True)
        desktop_token.write_text(json.dumps(token_data), encoding="utf-8")
        os.chmod(desktop_token, 0o600)

        cli_token = self.gemini_dir / "antigravity-cli" / "antigravity-oauth-token"
        cli_token.parent.mkdir(parents=True, exist_ok=True)
        cli_token.write_text(json.dumps(token_data, indent=4), encoding="utf-8")
        os.chmod(cli_token, 0o600)

        # 3. Lifecycle hook
        self.engine.install_hook()

        # 4. Mock process: language_server
        ls_pid_dir = self.proc_dir / "101"
        ls_pid_dir.mkdir(parents=True, exist_ok=True)
        (ls_pid_dir / "cmdline").write_bytes(b"/usr/bin/language_server\x00--standalone\x00")
        (ls_pid_dir / "stat").write_text("101 (language_server) S 1 101 101 0 0 0 0 0 0 0 0 0")

        # 5. Mock process: watch daemon
        watch_pid_dir = self.proc_dir / "202"
        watch_pid_dir.mkdir(parents=True, exist_ok=True)
        (watch_pid_dir / "cmdline").write_bytes(b"python3\x00scripts/watch.py\x00run\x00")
        (watch_pid_dir / "stat").write_text("202 (python3) S 1 202 202 0 0 0 0 0 0 0 0 0")

        watch_pid_file = self.vault_dir / "watch.pid"
        watch_pid_file.write_text("202\n", encoding="utf-8")
        os.chmod(watch_pid_file, 0o600)

        # Enforce all permissions
        os.chmod(self.vault_dir, 0o700)
        os.chmod(self.vault_dir / "accounts", 0o700)

        return acc_name

    # ---------------------------------------------------------
    # Dataclasses & Data Structures Tests
    # ---------------------------------------------------------
    def test_diagnostic_item_and_report_dataclasses(self):
        """Validates DiagnosticItem and DiagnosticReport schema and to_dict()."""
        item = DiagnosticItem(
            category="permissions",
            name="Vault File & Directory Permissions",
            status="PASS",
            message="All secure.",
            can_fix=False,
        )
        self.assertFalse(item.fixed)
        self.assertIsNone(item.fix_action)

        item_dict = item.to_dict()
        self.assertEqual(item_dict["category"], "permissions")
        self.assertEqual(item_dict["name"], "Vault File & Directory Permissions")
        self.assertEqual(item_dict["status"], "PASS")
        self.assertEqual(item_dict["message"], "All secure.")
        self.assertFalse(item_dict["can_fix"])
        self.assertFalse(item_dict["fixed"])
        self.assertIsNone(item_dict["fix_action"])

        report = DiagnosticReport(
            items=[item],
            overall_status="PASS",
            exit_code=0,
        )
        rep_dict = report.to_dict()
        self.assertEqual(rep_dict["overall_status"], "PASS")
        self.assertEqual(rep_dict["exit_code"], 0)
        self.assertEqual(rep_dict["summary"]["total"], 1)
        self.assertEqual(rep_dict["summary"]["passed"], 1)
        self.assertEqual(rep_dict["summary"]["warned"], 0)
        self.assertEqual(rep_dict["summary"]["failed"], 0)
        self.assertEqual(len(rep_dict["checks"]), 1)

    def test_ingestion_seam_proc_dir(self):
        """Validates that AgySwitchEngine accepts proc_dir and defaults to /proc."""
        engine_default = AgySwitchEngine(vault_dir=self.vault_dir)
        self.assertEqual(engine_default.proc_dir, Path("/proc"))

        mock_proc = self.base_path / "custom_proc"
        engine_custom = AgySwitchEngine(vault_dir=self.vault_dir, proc_dir=mock_proc)
        self.assertEqual(engine_custom.proc_dir, mock_proc)

    # ---------------------------------------------------------
    # Pristine 5-Layer Integration Test
    # ---------------------------------------------------------
    def test_run_diagnostics_pristine_environment(self):
        """Verifies that all 5 layers PASS under pristine conditions."""
        self._setup_pristine_environment()

        report = self.engine.run_diagnostics()

        self.assertEqual(report.overall_status, "PASS")
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(len(report.items), 5)
        categories = [item.category for item in report.items]
        self.assertEqual(
            categories,
            ["permissions", "token_integrity", "dual_sync", "hooks", "process"],
        )
        for item in report.items:
            self.assertEqual(item.status, "PASS", f"Item {item.category} did not pass: {item.message}")
            self.assertFalse(item.can_fix)

    # ---------------------------------------------------------
    # Layer 1: Permissions
    # ---------------------------------------------------------
    def test_layer1_permissions_leak_detection_and_fix(self):
        """Detects 0777/0666 permission leaks across files/dirs and repairs with fix_diagnostics."""
        self._setup_pristine_environment()

        # Corrupt permissions
        os.chmod(self.vault_dir, 0o777)
        acc_dir = self.vault_dir / "accounts" / "acc_primary"
        os.chmod(acc_dir, 0o755)
        os.chmod(acc_dir / "token.json", 0o666)
        os.chmod(self.engine.active_file, 0o644)
        os.chmod(self.engine.cache_file, 0o666)
        os.chmod(self.vault_dir / "watch.pid", 0o644)
        watch_log = self.vault_dir / "watch.log"
        watch_log.write_text("test log\n", encoding="utf-8")
        os.chmod(watch_log, 0o644)

        report = self.engine.run_diagnostics()
        perm_item = next(it for it in report.items if it.category == "permissions")
        self.assertEqual(perm_item.status, "FAIL")
        self.assertTrue(perm_item.can_fix)
        self.assertIn("Insecure permissions", perm_item.message)
        self.assertIn("watch.log", perm_item.message)

        # Fix diagnostics
        fixes = self.engine.fix_diagnostics(report)
        self.assertTrue(len(fixes) > 0)
        self.assertTrue(perm_item.fixed)
        self.assertIsNotNone(perm_item.fix_action)

        # Verify permissions restored
        self.assertEqual(stat.S_IMODE(self.vault_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(acc_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((acc_dir / "token.json").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.engine.active_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.engine.cache_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.vault_dir / "watch.pid").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(watch_log.stat().st_mode), 0o600)

        # Post-fix report should be PASS
        post_report = self.engine.run_diagnostics()
        post_perm = next(it for it in post_report.items if it.category == "permissions")
        self.assertEqual(post_perm.status, "PASS")


    # ---------------------------------------------------------
    # Layer 2: Token & Identity Integrity
    # ---------------------------------------------------------
    def test_layer2_missing_or_corrupt_token_json(self):
        """Detects corrupt/malformed token.json as FAIL and can_fix=False."""
        self._setup_pristine_environment()
        acc_token = self.vault_dir / "accounts" / "acc_primary" / "token.json"
        acc_token.write_text("{not valid json", encoding="utf-8")

        report = self.engine.run_diagnostics()
        token_item = next(it for it in report.items if it.category == "token_integrity")
        self.assertEqual(token_item.status, "FAIL")
        self.assertFalse(token_item.can_fix)
        self.assertIn("corrupt or invalid", token_item.message.lower())

    def test_layer2_missing_schema_keys(self):
        """Detects missing required schema keys (e.g. refresh_token) as FAIL and can_fix=False."""
        self._setup_pristine_environment()
        token_data = create_sample_token()
        del token_data["token"]["refresh_token"]
        acc_token = self.vault_dir / "accounts" / "acc_primary" / "token.json"
        acc_token.write_text(json.dumps(token_data), encoding="utf-8")

        report = self.engine.run_diagnostics()
        token_item = next(it for it in report.items if it.category == "token_integrity")
        self.assertEqual(token_item.status, "FAIL")
        self.assertFalse(token_item.can_fix)

    def test_layer2_corrupt_jwt_id_token(self):
        """Detects unparseable JWT id_token (no email) as FAIL and can_fix=False."""
        self._setup_pristine_environment()
        token_data = create_sample_token()
        token_data["id_token"] = "invalid.jwt.token"
        acc_token = self.vault_dir / "accounts" / "acc_primary" / "token.json"
        acc_token.write_text(json.dumps(token_data), encoding="utf-8")

        report = self.engine.run_diagnostics()
        token_item = next(it for it in report.items if it.category == "token_integrity")
        self.assertEqual(token_item.status, "FAIL")
        self.assertFalse(token_item.can_fix)
        self.assertIn("id_token", token_item.message)

    def test_layer2_expired_active_token(self):
        """Expired active account token triggers FAIL with can_fix=False."""
        self._setup_pristine_environment()
        token_data = create_sample_token(expiry_offset_hours=-2)
        acc_token = self.vault_dir / "accounts" / "acc_primary" / "token.json"
        acc_token.write_text(json.dumps(token_data), encoding="utf-8")

        report = self.engine.run_diagnostics()
        token_item = next(it for it in report.items if it.category == "token_integrity")
        self.assertEqual(token_item.status, "FAIL")
        self.assertFalse(token_item.can_fix)
        self.assertIn("expired", token_item.message.lower())

    def test_DOCTOR_REFRESH_001_standby_expired_with_valid_refresh_token_passes(self):
        """[DOCTOR-REFRESH-001] Standby accounts with expired access token but valid refresh token pass Layer 2 diagnosis."""
        self._setup_pristine_environment()
        # Active account is unexpired in pristine environment
        standby_dir = self.vault_dir / "accounts" / "standby-1"
        standby_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(standby_dir, 0o700)
        standby_token = create_sample_token(
            email="standby1@example.com",
            expiry_offset_hours=-2,
            refresh_token="1//valid_refresh_token_for_standby",
        )
        (standby_dir / "token.json").write_text(json.dumps(standby_token), encoding="utf-8")
        os.chmod(standby_dir / "token.json", 0o600)

        # Test seam directly
        direct_item = self.engine.doctor._check_token_integrity()
        self.assertEqual(direct_item.status, "PASS")
        self.assertFalse(direct_item.can_fix)

        # Test full diagnostics
        report = self.engine.run_diagnostics()
        token_item = next(it for it in report.items if it.category == "token_integrity")
        self.assertEqual(token_item.status, "PASS")
        self.assertFalse(token_item.can_fix)

    def test_DOCTOR_REFRESH_002_active_account_expired_token_fails(self):
        """[DOCTOR-REFRESH-002] Active account with expired access token is flagged as [FAIL] and requires refresh."""
        self._setup_pristine_environment()
        token_data = create_sample_token(expiry_offset_hours=-2)
        acc_token = self.vault_dir / "accounts" / "acc_primary" / "token.json"
        acc_token.write_text(json.dumps(token_data), encoding="utf-8")

        # Test seam directly
        direct_item = self.engine.doctor._check_token_integrity()
        self.assertEqual(direct_item.status, "FAIL")
        self.assertFalse(direct_item.can_fix)
        self.assertIn("expired", direct_item.message.lower())
        self.assertIn("requires refresh", direct_item.message.lower())

        # Test full diagnostics
        report = self.engine.run_diagnostics()
        token_item = next(it for it in report.items if it.category == "token_integrity")
        self.assertEqual(token_item.status, "FAIL")
        self.assertFalse(token_item.can_fix)
        self.assertIn("expired", token_item.message.lower())
        self.assertIn("requires refresh", token_item.message.lower())

    def _run_doctor_refresh_001_and_002(self) -> None:
        self.test_DOCTOR_REFRESH_001_standby_expired_with_valid_refresh_token_passes()
        self.test_DOCTOR_REFRESH_002_active_account_expired_token_fails()

    locals()["test_DOCTOR_REFRESH_001|DOCTOR_REFRESH_002"] = _run_doctor_refresh_001_and_002

    def test_DOCTOR_ERR_001_secondary_account_missing_refresh_token_flagged_warn(self) -> None:
        """[DOCTOR-ERR-001] Secondary account missing refresh_token or corrupt JSON flagged as [WARN]."""
        for case, token_mod in [
            ("missing_key", lambda tok: tok["token"].pop("refresh_token", None)),
            ("none_val", lambda tok: tok["token"].__setitem__("refresh_token", None)),
            ("empty_str", lambda tok: tok["token"].__setitem__("refresh_token", "")),
        ]:
            with self.subTest(case=case):
                self._setup_pristine_environment()
                standby_dir = self.vault_dir / "accounts" / "standby-broken"
                standby_dir.mkdir(parents=True, exist_ok=True)
                os.chmod(standby_dir, 0o700)
                standby_token = create_sample_token(
                    email="broken@example.com",
                    expiry_offset_hours=-2,
                    refresh_token="sample",
                )
                token_mod(standby_token)
                (standby_dir / "token.json").write_text(json.dumps(standby_token), encoding="utf-8")
                os.chmod(standby_dir / "token.json", 0o600)

                # Test seam directly
                direct_item = self.engine.doctor._check_token_integrity()
                self.assertEqual(direct_item.status, "WARN")
                self.assertFalse(direct_item.can_fix)
                self.assertIn("standby-broken", direct_item.message)
                self.assertTrue(
                    "expired without a valid refresh token" in direct_item.message.lower()
                    or "no renewable refresh token" in direct_item.message.lower()
                )

                # Test full diagnostics
                report = self.engine.run_diagnostics()
                token_item = next(it for it in report.items if it.category == "token_integrity")
                self.assertEqual(token_item.status, "WARN")
                self.assertFalse(token_item.can_fix)
                self.assertIn("standby-broken", token_item.message)

        # Corrupt JSON scenario on secondary standby account
        with self.subTest(case="corrupt_json"):
            self._setup_pristine_environment()
            standby_dir = self.vault_dir / "accounts" / "standby-broken"
            standby_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(standby_dir, 0o700)
            (standby_dir / "token.json").write_text("{corrupt json payload", encoding="utf-8")
            os.chmod(standby_dir / "token.json", 0o600)

            direct_item = self.engine.doctor._check_token_integrity()
            self.assertEqual(direct_item.status, "WARN")
            self.assertFalse(direct_item.can_fix)
            self.assertIn("standby-broken", direct_item.message)

            report = self.engine.run_diagnostics()
            token_item = next(it for it in report.items if it.category == "token_integrity")
            self.assertEqual(token_item.status, "WARN")
            self.assertFalse(token_item.can_fix)

    def test_DOCTOR_ERR_002_whitespace_only_or_non_string_refresh_token_flagged_warn(self) -> None:
        """[DOCTOR-ERR-002] Whitespace-only or non-string refresh token on expired secondary account flagged as [WARN]."""
        invalid_tokens: list[tuple[str, object]] = [
            ("whitespace_spaces", "   "),
            ("whitespace_tabs_newlines", " \t \n "),
            ("empty_string", ""),
            ("integer_scalar", 12345),
            ("boolean_true_scalar", True),
            ("boolean_false_scalar", False),
        ]
        for label, val in invalid_tokens:
            with self.subTest(label=label):
                self._setup_pristine_environment()
                standby_dir = self.vault_dir / "accounts" / "standby-broken"
                standby_dir.mkdir(parents=True, exist_ok=True)
                os.chmod(standby_dir, 0o700)
                standby_token = create_sample_token(
                    email="broken@example.com",
                    expiry_offset_hours=-2,
                    refresh_token="sample",
                )
                standby_token["token"]["refresh_token"] = val
                (standby_dir / "token.json").write_text(json.dumps(standby_token), encoding="utf-8")
                os.chmod(standby_dir / "token.json", 0o600)

                # Test seam directly
                direct_item = self.engine.doctor._check_token_integrity()
                self.assertEqual(direct_item.status, "WARN")
                self.assertFalse(direct_item.can_fix)
                self.assertIn("standby-broken", direct_item.message)
                self.assertTrue(
                    "expired without a valid refresh token" in direct_item.message.lower()
                    or "non-renewable" in direct_item.message.lower()
                    or "no renewable refresh token" in direct_item.message.lower()
                )

                # Test full diagnostics
                report = self.engine.run_diagnostics()
                token_item = next(it for it in report.items if it.category == "token_integrity")
                self.assertEqual(token_item.status, "WARN")
                self.assertFalse(token_item.can_fix)
                self.assertIn("standby-broken", token_item.message)

    def _run_doctor_err_001_and_002(self) -> None:
        self.test_DOCTOR_ERR_001_secondary_account_missing_refresh_token_flagged_warn()
        self.test_DOCTOR_ERR_002_whitespace_only_or_non_string_refresh_token_flagged_warn()

    locals()["test_DOCTOR_ERR_001|DOCTOR_ERR_002"] = _run_doctor_err_001_and_002

    def test_DOCTOR_ERR_003_unreadable_account_directory_handled_gracefully(self) -> None:
        """[DOCTOR-ERR-003] Unreadable account directory or permission error in vault handled gracefully."""
        self._setup_pristine_environment()
        restricted_dir = self.vault_dir / "accounts" / "standby-restricted"
        restricted_dir.mkdir(parents=True, exist_ok=True)
        token_path = restricted_dir / "token.json"
        sample_token = create_sample_token(
            email="restricted@example.com",
            expiry_offset_hours=-2,
            refresh_token="1//sample_refresh_token",
        )
        token_path.write_text(json.dumps(sample_token), encoding="utf-8")

        # Test Case 1: Directory itself has 0000 permissions
        try:
            os.chmod(restricted_dir, 0o000)
            direct_item = self.engine.doctor._check_token_integrity()
            self.assertEqual(direct_item.status, "FAIL")
            self.assertFalse(direct_item.can_fix)
            self.assertIn("standby-restricted", direct_item.message)
            self.assertIn("permission", direct_item.message.lower())

            report = self.engine.run_diagnostics()
            token_item = next(it for it in report.items if it.category == "token_integrity")
            self.assertEqual(token_item.status, "FAIL")
            self.assertFalse(token_item.can_fix)
            self.assertIn("standby-restricted", token_item.message)
        finally:
            os.chmod(restricted_dir, 0o700)

        # Test Case 2: Directory is 0700 but token.json has 0000 permissions
        try:
            os.chmod(token_path, 0o000)
            direct_item = self.engine.doctor._check_token_integrity()
            self.assertEqual(direct_item.status, "FAIL")
            self.assertFalse(direct_item.can_fix)
            self.assertIn("standby-restricted", direct_item.message)
            self.assertIn("permission", direct_item.message.lower())

            report = self.engine.run_diagnostics()
            token_item = next(it for it in report.items if it.category == "token_integrity")
            self.assertEqual(token_item.status, "FAIL")
            self.assertFalse(token_item.can_fix)
            self.assertIn("standby-restricted", token_item.message)
        finally:
            os.chmod(token_path, 0o600)

    def test_DOCTOR_EDGE_001_non_standard_refresh_token_payload_schema_handled_gracefully(self) -> None:
        """[DOCTOR-EDGE-001] Account with non-standard refresh token payload schema handled gracefully."""
        def mod_whitespace(tok: dict[str, Any]) -> None:
            tok["token"]["refresh_token"] = "  \n\t  1//valid_refresh_token  \r\n "

        def mod_extra(tok: dict[str, Any]) -> None:
            tok["token"]["extra_field"] = "custom_metadata"
            tok["extra_root_prop"] = {"nested": True, "count": 42}

        def mod_nested_token(tok: dict[str, Any]) -> None:
            tok["token"]["refresh_token"] = {"token": "  1//valid_nested_token  "}

        def mod_nested_value(tok: dict[str, Any]) -> None:
            tok["token"]["refresh_token"] = {"value": "  1//valid_nested_value  "}

        def mod_nested_refresh(tok: dict[str, Any]) -> None:
            tok["token"]["refresh_token"] = {"refresh_token": "1//valid_nested_refresh"}

        def mod_nested_secret(tok: dict[str, Any]) -> None:
            tok["token"]["refresh_token"] = {"secret": "1//valid_nested_secret"}

        def mod_root_level(tok: dict[str, Any]) -> None:
            tok["refresh_token"] = "1//valid_root_token"
            tok["token"].pop("refresh_token", None)

        cases: list[tuple[str, Callable[[dict[str, Any]], None]]] = [
            ("whitespace_padding", mod_whitespace),
            ("extra_attributes", mod_extra),
            ("nested_dict_token_key", mod_nested_token),
            ("nested_dict_value_key", mod_nested_value),
            ("nested_dict_refresh_token_key", mod_nested_refresh),
            ("nested_dict_secret_key", mod_nested_secret),
            ("root_level_refresh_token", mod_root_level),
        ]

        for case_name, modifier in cases:
            with self.subTest(case=case_name):
                self._setup_pristine_environment()
                sec_dir = self.vault_dir / "accounts" / "acc_standby_nonstandard"
                sec_dir.mkdir(parents=True, exist_ok=True)
                os.chmod(sec_dir, 0o700)
                sec_token = create_sample_token(
                    email="nonstandard@example.com",
                    expiry_offset_hours=-2,
                    refresh_token="1//initial_refresh_token",
                )
                modifier(sec_token)
                (sec_dir / "token.json").write_text(json.dumps(sec_token), encoding="utf-8")
                os.chmod(sec_dir / "token.json", 0o600)

                # Direct seam verification
                direct_item = self.engine.doctor._check_token_integrity()
                self.assertEqual(
                    direct_item.status,
                    "PASS",
                    f"Expected PASS for case '{case_name}', got {direct_item.status}: {direct_item.message}",
                )
                self.assertFalse(direct_item.can_fix)
                self.assertIn("standby ready", direct_item.message)

                # Full diagnostic engine report
                report = self.engine.run_diagnostics()
                token_item = next(it for it in report.items if it.category == "token_integrity")
                self.assertEqual(
                    token_item.status,
                    "PASS",
                    f"Expected token_integrity item PASS for case '{case_name}', got {token_item.status}: {token_item.message}",
                )
                self.assertFalse(token_item.can_fix)
                self.assertIn("standby ready", token_item.message)

    def _run_doctor_err_003_and_edge_001(self) -> None:
        self.test_DOCTOR_ERR_003_unreadable_account_directory_handled_gracefully()
        self.test_DOCTOR_EDGE_001_non_standard_refresh_token_payload_schema_handled_gracefully()

    locals()["test_DOCTOR_ERR_003|DOCTOR_EDGE_001"] = _run_doctor_err_003_and_edge_001

    def test_DOCTOR_EDGE_002_active_account_pointer_missing_from_vault_fails(self) -> None:
        """[DOCTOR-EDGE-002] Active account pointer referencing non-existent account directory flagged as [FAIL]."""
        self._setup_pristine_environment()
        missing_alias = "missing-acc"
        (self.vault_dir / "active").write_text(f"{missing_alias}\n", encoding="utf-8")
        self.assertFalse((self.vault_dir / "accounts" / missing_alias).exists())

        # Direct seam verification
        direct_item = self.engine.doctor._check_token_integrity()
        self.assertEqual(direct_item.status, "FAIL")
        self.assertFalse(direct_item.can_fix)
        self.assertIn(missing_alias, direct_item.message)
        self.assertIn("missing", direct_item.message.lower())
        self.assertTrue(
            "switch" in direct_item.message.lower() or "select" in direct_item.message.lower(),
            f"Expected remediation advice to select/switch account, got: {direct_item.message}",
        )

        # Full diagnostic report verification
        report = self.engine.run_diagnostics()
        token_item = next(it for it in report.items if it.category == "token_integrity")
        self.assertEqual(token_item.status, "FAIL")
        self.assertFalse(token_item.can_fix)
        self.assertIn(missing_alias, token_item.message)
        self.assertIn("missing", token_item.message.lower())

        # Edge case: accounts directory is completely empty and active pointer specifies missing alias
        shutil.rmtree(self.vault_dir / "accounts")
        (self.vault_dir / "accounts").mkdir(parents=True, exist_ok=True)
        direct_empty = self.engine.doctor._check_token_integrity()
        self.assertEqual(direct_empty.status, "FAIL")
        self.assertFalse(direct_empty.can_fix)
        self.assertIn(missing_alias, direct_empty.message)

    def test_DOCTOR_ID_001_id_token_email_without_id_token_passes(self) -> None:
        """[DOCTOR-ID-001] Accounts with id_token_email and omitted id_token resolve identity cleanly as [PASS]."""
        for standby_expiry_hours, id_token_mode in [
            (24, "omitted"),
            (-2, "omitted"),
            (-2, "none"),
            (-2, "empty"),
        ]:
            with self.subTest(standby_expiry_hours=standby_expiry_hours, id_token_mode=id_token_mode):
                self._setup_pristine_environment()
                shutil.rmtree(self.vault_dir / "accounts" / "acc_primary")

                def _make_1510_token(email: str, expiry_hours: int) -> dict[str, Any]:
                    tok = create_sample_token(email=email, expiry_offset_hours=expiry_hours)
                    if id_token_mode == "omitted":
                        tok.pop("id_token", None)
                    elif id_token_mode == "none":
                        tok["id_token"] = None
                    else:
                        tok["id_token"] = ""
                    tok["id_token_email"] = email
                    return tok

                primary_dir = self.vault_dir / "accounts" / "primary-acc"
                primary_dir.mkdir(parents=True, exist_ok=True)
                os.chmod(primary_dir, 0o700)
                primary_tok = _make_1510_token("user@example.com", 24)
                (primary_dir / "token.json").write_text(json.dumps(primary_tok), encoding="utf-8")
                os.chmod(primary_dir / "token.json", 0o600)
                self.engine.set_active_name("primary-acc")
                os.chmod(self.engine.active_file, 0o600)

                standby_dir = self.vault_dir / "accounts" / "standby-1510"
                standby_dir.mkdir(parents=True, exist_ok=True)
                os.chmod(standby_dir, 0o700)
                standby_tok = _make_1510_token("user@example.com", standby_expiry_hours)
                (standby_dir / "token.json").write_text(json.dumps(standby_tok), encoding="utf-8")
                os.chmod(standby_dir / "token.json", 0o600)

                direct_item = self.engine.doctor._check_token_integrity()
                self.assertEqual(direct_item.status, "PASS", f"Expected PASS, got {direct_item.status}: {direct_item.message}")
                self.assertFalse(direct_item.can_fix)

                report = self.engine.run_diagnostics()
                token_item = next(it for it in report.items if it.category == "token_integrity")
                self.assertEqual(token_item.status, "PASS", f"Expected PASS, got {token_item.status}: {token_item.message}")
                self.assertFalse(token_item.can_fix)

    def test_DOCTOR_ID_002_missing_email_identity_emits_non_fatal_warn(self) -> None:
        """[DOCTOR-ID-002] Valid OAuth account lacking both id_token and id_token_email emits non-fatal [WARN]."""
        no_email_payload = base64.urlsafe_b64encode(
            json.dumps({"sub": "12345", "aud": "test_aud"}).encode("utf-8")
        ).decode("utf-8").rstrip("=")
        jwt_without_email = f"header.{no_email_payload}.signature"

        cases: list[tuple[str, bool, Callable[[dict[str, Any]], None]]] = [
            ("active_both_absent", True, lambda t: t.pop("id_token", None)),
            ("active_both_none", True, lambda t: t.update({"id_token": None, "id_token_email": None})),
            ("active_both_empty", True, lambda t: t.update({"id_token": "", "id_token_email": ""})),
            ("active_jwt_no_email_claim", True, lambda t: t.update({"id_token": jwt_without_email})),
            ("standby_both_absent", False, lambda t: t.pop("id_token", None)),
            ("standby_both_none", False, lambda t: t.update({"id_token": None, "id_token_email": None})),
            ("standby_both_empty", False, lambda t: t.update({"id_token": "", "id_token_email": ""})),
            ("standby_jwt_no_email_claim", False, lambda t: t.update({"id_token": jwt_without_email})),
        ]

        for label, is_active_target, mutator in cases:
            with self.subTest(label=label):
                self._setup_pristine_environment()
                if is_active_target:
                    tok = create_sample_token(email="active@example.com", expiry_offset_hours=24)
                    mutator(tok)
                    acc_path = self.vault_dir / "accounts" / "acc_primary" / "token.json"
                    acc_path.write_text(json.dumps(tok), encoding="utf-8")
                    target_alias = "acc_primary"
                else:
                    standby_dir = self.vault_dir / "accounts" / "standby-no-id"
                    standby_dir.mkdir(parents=True, exist_ok=True)
                    os.chmod(standby_dir, 0o700)
                    tok = create_sample_token(email="standby@example.com", expiry_offset_hours=-2)
                    mutator(tok)
                    (standby_dir / "token.json").write_text(json.dumps(tok), encoding="utf-8")
                    os.chmod(standby_dir / "token.json", 0o600)
                    target_alias = "standby-no-id"

                direct_item = self.engine.doctor._check_token_integrity()
                self.assertEqual(direct_item.status, "WARN", f"Expected WARN for {label}, got {direct_item.status}: {direct_item.message}")
                self.assertFalse(direct_item.can_fix)
                self.assertIn(target_alias, direct_item.message)
                self.assertIn("email", direct_item.message.lower())
                self.assertIn("unavailable", direct_item.message.lower())
                self.assertNotIn("corrupt", direct_item.message.lower())

                report = self.engine.run_diagnostics()
                token_item = next(it for it in report.items if it.category == "token_integrity")
                self.assertEqual(token_item.status, "WARN")
                self.assertFalse(token_item.can_fix)
                self.assertIn(target_alias, token_item.message)
                self.assertIn("unavailable", token_item.message.lower())
                self.assertNotIn("corrupt", token_item.message.lower())

        with self.subTest(label="expired_active_supersedes_missing_email_warn"):
            self._setup_pristine_environment()
            tok = create_sample_token(email="active@example.com", expiry_offset_hours=-2)
            tok.pop("id_token", None)
            acc_path = self.vault_dir / "accounts" / "acc_primary" / "token.json"
            acc_path.write_text(json.dumps(tok), encoding="utf-8")

            direct_item = self.engine.doctor._check_token_integrity()
            self.assertEqual(direct_item.status, "FAIL")
            self.assertIn("expired", direct_item.message.lower())

    def test_DOCTOR_ID_ERR_001_and_EDGE_001_malformed_jwt_and_invalid_email_fallback(self) -> None:
        """[DOCTOR-ID-ERR-001] & [DOCTOR-ID-EDGE-001] Malformed id_token remains corrupt; invalid id_token_email emits WARN."""
        with self.subTest(case="active_malformed_id_token_fails"):
            self._setup_pristine_environment()
            tok = create_sample_token(email="active@example.com")
            tok["id_token"] = "malformed-not-jwt"
            (self.vault_dir / "accounts" / "acc_primary" / "token.json").write_text(json.dumps(tok), encoding="utf-8")

            direct_item = self.engine.doctor._check_token_integrity()
            self.assertEqual(direct_item.status, "FAIL")
            self.assertIn("id_token", direct_item.message)

        with self.subTest(case="secondary_malformed_id_token_warns_corrupt"):
            shutil.rmtree(self.vault_dir, ignore_errors=True)
            self._setup_pristine_environment()
            sec_dir = self.vault_dir / "accounts" / "standby-bad-jwt"
            sec_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(sec_dir, 0o700)
            tok = create_sample_token(email="sec@example.com")
            tok["id_token"] = "malformed-not-jwt"
            (sec_dir / "token.json").write_text(json.dumps(tok), encoding="utf-8")
            os.chmod(sec_dir / "token.json", 0o600)

            direct_item = self.engine.doctor._check_token_integrity()
            self.assertEqual(direct_item.status, "WARN")
            self.assertIn("standby-bad-jwt", direct_item.message)
            self.assertIn("id_token", direct_item.message)

        for label, bad_email in [
            ("whitespace_only", "   "),
            ("non_string_int", 12345),
            ("non_string_bool", True),
            ("non_string_list", []),
        ]:
            for is_active_target in (True, False):
                target_role = "active" if is_active_target else "standby"
                with self.subTest(case=f"edge_invalid_id_token_email_{target_role}_{label}"):
                    shutil.rmtree(self.vault_dir, ignore_errors=True)
                    self._setup_pristine_environment()
                    if is_active_target:
                        tok = create_sample_token(email="active@example.com")
                        tok.pop("id_token", None)
                        tok["id_token_email"] = bad_email
                        (self.vault_dir / "accounts" / "acc_primary" / "token.json").write_text(
                            json.dumps(tok), encoding="utf-8"
                        )
                    else:
                        sec_dir = self.vault_dir / "accounts" / "standby-bad-email"
                        sec_dir.mkdir(parents=True, exist_ok=True)
                        os.chmod(sec_dir, 0o700)
                        tok = create_sample_token(email="sec@example.com", expiry_offset_hours=-2)
                        tok.pop("id_token", None)
                        tok["id_token_email"] = bad_email
                        (sec_dir / "token.json").write_text(json.dumps(tok), encoding="utf-8")
                        os.chmod(sec_dir / "token.json", 0o600)

                    direct_item = self.engine.doctor._check_token_integrity()
                    self.assertEqual(direct_item.status, "WARN")
                    self.assertFalse(direct_item.can_fix)
                    self.assertIn("email", direct_item.message.lower())

        for target_role in ("active", "standby"):
            with self.subTest(case=f"malformed_id_token_with_valid_id_token_email_{target_role}"):
                shutil.rmtree(self.vault_dir, ignore_errors=True)
                self._setup_pristine_environment()
                if target_role == "active":
                    tok = create_sample_token(email="active@example.com")
                    tok["id_token"] = "malformed-not-jwt"
                    tok["id_token_email"] = "fallback@example.com"
                    (self.vault_dir / "accounts" / "acc_primary" / "token.json").write_text(
                        json.dumps(tok), encoding="utf-8"
                    )
                else:
                    sec_dir = self.vault_dir / "accounts" / "standby-fallback"
                    sec_dir.mkdir(parents=True, exist_ok=True)
                    os.chmod(sec_dir, 0o700)
                    tok = create_sample_token(email="sec@example.com", expiry_offset_hours=-2)
                    tok["id_token"] = "malformed-not-jwt"
                    tok["id_token_email"] = "fallback@example.com"
                    (sec_dir / "token.json").write_text(json.dumps(tok), encoding="utf-8")
                    os.chmod(sec_dir / "token.json", 0o600)

                direct_item = self.engine.doctor._check_token_integrity()
                self.assertEqual(
                    direct_item.status,
                    "PASS",
                    f"Expected PASS for {target_role} with valid id_token_email fallback, got {direct_item.status}: {direct_item.message}",
                )
                self.assertFalse(direct_item.can_fix)

        with self.subTest(case="unexpired_standby_missing_identity_warns"):
            shutil.rmtree(self.vault_dir, ignore_errors=True)
            self._setup_pristine_environment()
            sec_dir = self.vault_dir / "accounts" / "standby-unexpired-no-id"
            sec_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(sec_dir, 0o700)
            tok = create_sample_token(email="sec@example.com", expiry_offset_hours=24)
            tok.pop("id_token", None)
            (sec_dir / "token.json").write_text(json.dumps(tok), encoding="utf-8")
            os.chmod(sec_dir / "token.json", 0o600)

            direct_item = self.engine.doctor._check_token_integrity()
            self.assertEqual(direct_item.status, "WARN")
            self.assertFalse(direct_item.can_fix)
            self.assertIn("standby-unexpired-no-id", direct_item.message)
            self.assertIn("unavailable", direct_item.message.lower())

    def test_DOCTOR_ID_ERR_001_corrupt_jwt_id_token_via_run_diagnostics_and_cli(self) -> None:
        """[DOCTOR-ID-ERR-001] Malformed non-empty id_token without valid id_token_email flags corrupt via run_diagnostics() and CLI."""
        email_variants: list[tuple[str, object | None]] = [
            ("omitted", None),
            ("whitespace_only", "   "),
            ("non_string_int", 12345),
        ]
        for target_role in ("active", "secondary"):
            for email_label, bad_email in email_variants:
                with self.subTest(role=target_role, id_token_email=email_label):
                    shutil.rmtree(self.vault_dir, ignore_errors=True)
                    self._setup_pristine_environment()
                    tok = create_sample_token(
                        email="primary@example.com" if target_role == "active" else f"{target_role}@example.com"
                    )
                    tok["id_token"] = "malformed-not-jwt"
                    if bad_email is None:
                        tok.pop("id_token_email", None)
                    else:
                        tok["id_token_email"] = bad_email

                    if target_role == "active":
                        target_file = self.vault_dir / "accounts" / "acc_primary" / "token.json"
                    else:
                        sec_dir = self.vault_dir / "accounts" / "standby-bad-jwt"
                        sec_dir.mkdir(parents=True, exist_ok=True)
                        os.chmod(sec_dir, 0o700)
                        target_file = sec_dir / "token.json"

                    target_file.write_text(json.dumps(tok), encoding="utf-8")
                    os.chmod(target_file, 0o600)

                    report = self.engine.run_diagnostics()
                    token_item = next(it for it in report.items if it.category == "token_integrity")
                    expected_status = "FAIL" if target_role == "active" else "WARN"
                    expected_code = 2 if target_role == "active" else 1
                    self.assertEqual(token_item.status, expected_status)
                    self.assertFalse(token_item.can_fix)
                    self.assertIn("id_token", token_item.message)
                    if target_role == "secondary":
                        self.assertIn("standby-bad-jwt", token_item.message)
                    self.assertEqual(report.exit_code, expected_code)

                    stdout = io.StringIO()
                    stderr = io.StringIO()
                    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                        cli_code = main(["doctor"], engine=self.engine)
                    self.assertEqual(cli_code, expected_code)
                    cli_out = stdout.getvalue()
                    self.assertIn(f"[{expected_status}]", cli_out)
                    self.assertIn("id_token", cli_out)

    def test_DOCTOR_ID_EDGE_001_invalid_id_token_email_without_id_token_warns(self) -> None:
        """[DOCTOR-ID-EDGE-001] Unexpired active account with omitted id_token and invalid id_token_email emits WARN via run_diagnostics()."""
        for label, bad_email in [
            ("whitespace_only", "   "),
            ("non_string_int", 12345),
        ]:
            with self.subTest(id_token_email=label):
                shutil.rmtree(self.vault_dir, ignore_errors=True)
                self._setup_pristine_environment()
                tok = create_sample_token(email="primary@example.com", expiry_offset_hours=24)
                tok.pop("id_token", None)
                tok["id_token_email"] = bad_email
                (self.vault_dir / "accounts" / "acc_primary" / "token.json").write_text(
                    json.dumps(tok), encoding="utf-8"
                )

                report = self.engine.run_diagnostics()
                token_item = next(it for it in report.items if it.category == "token_integrity")
                self.assertEqual(token_item.status, "WARN")
                self.assertNotIn(token_item.status, ("FAIL", "PASS"))
                self.assertFalse(token_item.can_fix)
                self.assertIn("unavailable", token_item.message.lower())
                self.assertEqual(report.overall_status, "WARN")
                self.assertEqual(report.exit_code, 1)

                stdout = io.StringIO()
                stderr = io.StringIO()
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    cli_code = main(["doctor"], engine=self.engine)
                self.assertEqual(cli_code, 1)
                self.assertIn("[WARN]", stdout.getvalue())



    def test_layer2_expired_secondary_token_with_valid_refresh_token(self):
        """Expired non-active secondary account token with valid refresh token passes as Standby Ready."""
        self._setup_pristine_environment()
        # Add secondary account with expired token but valid refresh token
        sec_dir = self.vault_dir / "accounts" / "acc_secondary"
        sec_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(sec_dir, 0o700)
        sec_token = create_sample_token(email="sec@example.com", expiry_offset_hours=-2)
        (sec_dir / "token.json").write_text(json.dumps(sec_token), encoding="utf-8")
        os.chmod(sec_dir / "token.json", 0o600)

        report = self.engine.run_diagnostics()
        token_item = next(it for it in report.items if it.category == "token_integrity")
        self.assertEqual(token_item.status, "PASS")
        self.assertFalse(token_item.can_fix)

    def test_layer2_no_accounts_in_vault(self):
        """Empty vault accounts dir returns WARN with can_fix=False."""
        report = self.engine.run_diagnostics()
        token_item = next(it for it in report.items if it.category == "token_integrity")
        self.assertEqual(token_item.status, "WARN")
        self.assertFalse(token_item.can_fix)

    # ---------------------------------------------------------
    # Layer 3: Semantic Dual-Destination Sync
    # ---------------------------------------------------------
    def test_layer3_semantic_equality_formatting_differences(self):
        """Different whitespace and key ordering between desktop/cli and vault token does NOT trigger failure."""
        self._setup_pristine_environment()
        vault_token = self.vault_dir / "accounts" / "acc_primary" / "token.json"
        data = json.loads(vault_token.read_text(encoding="utf-8"))

        desktop_token = self.gemini_dir / "jetski-standalone-oauth-token"
        cli_token = self.gemini_dir / "antigravity-cli" / "antigravity-oauth-token"

        # Re-order keys and change formatting
        desktop_data = {
            "auth_method": data["auth_method"],
            "id_token": data["id_token"],
            "token": {
                "expiry": data["token"]["expiry"],
                "refresh_token": data["token"]["refresh_token"],
                "token_type": data["token"]["token_type"],
                "access_token": data["token"]["access_token"],
            },
        }
        desktop_token.write_text(json.dumps(desktop_data, indent=8) + "\n\n", encoding="utf-8")
        cli_token.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")

        report = self.engine.run_diagnostics()
        sync_item = next(it for it in report.items if it.category == "dual_sync")
        self.assertEqual(sync_item.status, "PASS")

    def test_layer3_missing_target_file_warn_and_fix(self):
        """Missing desktop or CLI token file triggers WARN (can_fix=True) and fixes safely."""
        self._setup_pristine_environment()
        desktop_token = self.gemini_dir / "jetski-standalone-oauth-token"
        desktop_token.unlink()

        report = self.engine.run_diagnostics()
        sync_item = next(it for it in report.items if it.category == "dual_sync")
        self.assertEqual(sync_item.status, "WARN")
        self.assertTrue(sync_item.can_fix)

        fixes = self.engine.fix_diagnostics(report)
        self.assertTrue(len(fixes) > 0)
        self.assertTrue(desktop_token.is_file())
        self.assertTrue(sync_item.fixed)

    def test_layer3_token_payload_mismatch_and_atomic_fix(self):
        """Drifted identity (refresh_token/email/auth_method) triggers FAIL and heals atomically; access_token-only refresh passes."""
        self._setup_pristine_environment()
        vault_token_path = self.vault_dir / "accounts" / "acc_primary" / "token.json"
        vault_data = json.loads(vault_token_path.read_text(encoding="utf-8"))
        desktop_token = self.gemini_dir / "jetski-standalone-oauth-token"
        cli_token = self.gemini_dir / "antigravity-cli" / "antigravity-oauth-token"

        # Same-account access_token refresh with Go runtime metadata passes Layer 3
        refreshed_desktop = json.loads(json.dumps(vault_data))
        refreshed_desktop["token"]["access_token"] = "ya29.same_account_refreshed_access_token"
        refreshed_desktop["token"]["expiry"] = "2027-01-01T00:00:00.123456789Z"
        refreshed_desktop["writer_id"] = "go-ls-refresh"
        desktop_token.write_text(json.dumps(refreshed_desktop), encoding="utf-8")

        pass_report = self.engine.run_diagnostics()
        pass_sync = next(it for it in pass_report.items if it.category == "dual_sync")
        self.assertEqual(pass_sync.status, "PASS")
        self.assertFalse(pass_sync.can_fix)

        # Restore desktop to exact vault payload, then drift CLI credential identity
        desktop_token.write_text(json.dumps(vault_data), encoding="utf-8")
        bad_token = create_sample_token(
            email="drifted@example.com",
            refresh_token="1//drifted_refresh_token",
            access_token="ya29.old_desynced_token",
        )
        cli_token.write_text(json.dumps(bad_token), encoding="utf-8")

        report = self.engine.run_diagnostics()
        sync_item = next(it for it in report.items if it.category == "dual_sync")
        self.assertEqual(sync_item.status, "FAIL")
        self.assertTrue(sync_item.can_fix)
        self.assertIn("CLI", sync_item.message)

        from unittest.mock import patch

        with patch.object(
            self.engine.supervisor,
            "restart_language_server",
            side_effect=AssertionError("fix_diagnostics must never synchronously restart language_server"),
        ):
            fixes = self.engine.fix_diagnostics(report)
        self.assertTrue(len(fixes) > 0)
        self.assertTrue(sync_item.fixed)

        # Verify CLI token updated to match active vault account without queueing Desktop reload
        fixed_cli_data = json.loads(cli_token.read_text(encoding="utf-8"))
        self.assertEqual(fixed_cli_data["token"]["refresh_token"], vault_data["token"]["refresh_token"])
        self.assertEqual(fixed_cli_data["token"]["access_token"], vault_data["token"]["access_token"])
        self.assertFalse((self.vault_dir / "cache" / "pending_reload.json").exists())

    def test_VAULT_SYNC_003_and_EDGE_005_desktop_identity_sync_and_deferred_reload(self) -> None:
        """[VAULT-SYNC-003] & [VAULT-SYNC-EDGE-005] Same-account refresh passes; Desktop drift repairs atomically and queues pending_reload.json without restarting language_server."""
        from unittest.mock import patch

        def _setup_work_acc(busy: bool = False) -> dict[str, Any]:
            shutil.rmtree(self.vault_dir, ignore_errors=True)
            shutil.rmtree(self.gemini_dir, ignore_errors=True)
            shutil.rmtree(self.proc_dir, ignore_errors=True)
            self.proc_dir.mkdir(parents=True, exist_ok=True)
            self._setup_pristine_environment()

            acc_dir = self.vault_dir / "accounts" / "work-acc"
            acc_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(acc_dir, 0o700)
            work_tok = create_sample_token(
                email="work@example.com",
                refresh_token="rt-work",
                access_token="ya29.work-vault",
            )
            (acc_dir / "token.json").write_text(json.dumps(work_tok, indent=2), encoding="utf-8")
            os.chmod(acc_dir / "token.json", 0o600)
            self.engine.set_active_name("work-acc")
            os.chmod(self.engine.active_file, 0o600)

            desktop_file = self.gemini_dir / "jetski-standalone-oauth-token"
            cli_file = self.gemini_dir / "antigravity-cli" / "antigravity-oauth-token"
            desktop_file.write_text(json.dumps(work_tok), encoding="utf-8")
            os.chmod(desktop_file, 0o600)
            cli_file.write_text(json.dumps(work_tok), encoding="utf-8")
            os.chmod(cli_file, 0o600)

            if busy:
                # Non-sidecar child process under language_server PID 101 marks server busy
                child_dir = self.proc_dir / "303"
                child_dir.mkdir(parents=True, exist_ok=True)
                (child_dir / "cmdline").write_bytes(b"/bin/bash\x00-c\x00sleep 10\x00")
                (child_dir / "stat").write_text("303 (bash) S 101 101 101 0 0 0 0 0 0 0 0 0")
                (child_dir / "status").write_text("Name:\tbash\nState:\tS (sleeping)\nPPid:\t101\n")

            return work_tok

        # Case 1 ([VAULT-SYNC-EDGE-005]): Same-account Desktop access_token refresh + writer_id passes
        work_tok = _setup_work_acc(busy=False)
        desktop_file = self.gemini_dir / "jetski-standalone-oauth-token"
        refreshed = json.loads(json.dumps(work_tok))
        refreshed["token"]["access_token"] = "ya29.refreshed-by-go"
        refreshed["token"]["expiry"] = "2027-01-01T00:00:00.987654321Z"
        refreshed["writer_id"] = "go-ls"
        desktop_file.write_text(json.dumps(refreshed), encoding="utf-8")

        pass_report = self.engine.run_diagnostics()
        pass_item = next(it for it in pass_report.items if it.category == "dual_sync")
        self.assertEqual(pass_item.status, "PASS")
        self.assertFalse(pass_item.can_fix)

        # Case 2 ([VAULT-SYNC-003] & [VAULT-SYNC-EDGE-005]): Drifted Desktop token while running (idle and busy)
        for is_busy in (False, True):
            with self.subTest(server_busy=is_busy):
                work_tok = _setup_work_acc(busy=is_busy)
                self.assertEqual(self.engine.supervisor.is_server_busy(101), is_busy)

                desktop_file = self.gemini_dir / "jetski-standalone-oauth-token"
                cli_file = self.gemini_dir / "antigravity-cli" / "antigravity-oauth-token"
                stale_tok = create_sample_token(
                    email="old@example.com",
                    refresh_token="rt-old",
                    access_token="ya29.old-zombie",
                )
                stale_tok["writer_id"] = "go-ls"
                desktop_file.write_text(json.dumps(stale_tok), encoding="utf-8")

                report = self.engine.run_diagnostics()
                sync_item = next(it for it in report.items if it.category == "dual_sync")
                self.assertEqual(sync_item.status, "FAIL")
                self.assertTrue(sync_item.can_fix)
                self.assertIn("Desktop", sync_item.message)

                with (
                    patch.object(
                        self.engine.supervisor,
                        "restart_language_server",
                        side_effect=AssertionError("restart_language_server must not be called"),
                    ),
                    patch.object(
                        self.engine,
                        "restart_language_server",
                        side_effect=AssertionError("engine.restart_language_server must not be called"),
                    ),
                ):
                    fixes = self.engine.fix_diagnostics(report)

                self.assertTrue(len(fixes) > 0)
                self.assertTrue(sync_item.fixed)
                self.assertEqual(sync_item.status, "PASS")

                fixed_desktop = json.loads(desktop_file.read_text(encoding="utf-8"))
                fixed_cli = json.loads(cli_file.read_text(encoding="utf-8"))
                self.assertEqual(fixed_desktop["token"]["refresh_token"], "rt-work")
                self.assertEqual(fixed_desktop["token"]["access_token"], "ya29.work-vault")
                self.assertEqual(fixed_cli["token"]["refresh_token"], "rt-work")
                self.assertEqual(stat.S_IMODE(desktop_file.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(cli_file.stat().st_mode), 0o600)

                pending_file = self.vault_dir / "cache" / "pending_reload.json"
                self.assertTrue(pending_file.is_file())
                self.assertEqual(stat.S_IMODE(pending_file.stat().st_mode), 0o600)
                pending_data = json.loads(pending_file.read_text(encoding="utf-8"))
                self.assertEqual(pending_data["target_account"], "work-acc")
                self.assertEqual(pending_data["ttl_seconds"], 1800)
                self.assertEqual(pending_data["reason"], "doctor_dual_sync_repair")
                self.assertIsInstance(pending_data["requested_at"], (int, float))
                self.assertGreater(pending_data["requested_at"], 0)

                post_report = self.engine.run_diagnostics()
                self.assertEqual(post_report.overall_status, "PASS")

    def test_VAULT_SYNC_EDGE_001_cli_only_drift_omits_pending_reload(self) -> None:
        """[VAULT-SYNC-EDGE-001] CLI-only drift repaired by fix_diagnostics() does not create pending_reload.json."""
        self._setup_pristine_environment()
        acc_dir = self.vault_dir / "accounts" / "work-acc"
        acc_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(acc_dir, 0o700)
        work_tok = create_sample_token(
            email="work@example.com",
            refresh_token="rt-work",
            access_token="ya29.work-vault",
        )
        (acc_dir / "token.json").write_text(json.dumps(work_tok, indent=2), encoding="utf-8")
        os.chmod(acc_dir / "token.json", 0o600)
        self.engine.set_active_name("work-acc")
        os.chmod(self.engine.active_file, 0o600)

        # Desktop matches work-acc (even with a refreshed access_token & writer_id)
        desktop_tok = json.loads(json.dumps(work_tok))
        desktop_tok["token"]["access_token"] = "ya29.work-desktop-fresh"
        desktop_tok["writer_id"] = "go-ls"
        desktop_file = self.gemini_dir / "jetski-standalone-oauth-token"
        desktop_file.write_text(json.dumps(desktop_tok), encoding="utf-8")
        os.chmod(desktop_file, 0o600)

        # Only CLI drifted to old-acc
        cli_file = self.gemini_dir / "antigravity-cli" / "antigravity-oauth-token"
        old_tok = create_sample_token(email="old@example.com", refresh_token="rt-old")
        cli_file.write_text(json.dumps(old_tok), encoding="utf-8")
        os.chmod(cli_file, 0o600)

        report = self.engine.run_diagnostics()
        sync_item = next(it for it in report.items if it.category == "dual_sync")
        self.assertEqual(sync_item.status, "FAIL")
        self.assertTrue(sync_item.can_fix)
        self.assertIn("CLI", sync_item.message)
        self.assertNotIn("Desktop", sync_item.message)

        fixes = self.engine.fix_diagnostics(report)
        self.assertTrue(len(fixes) > 0)
        self.assertTrue(sync_item.fixed)

        fixed_cli = json.loads(cli_file.read_text(encoding="utf-8"))
        self.assertEqual(fixed_cli["token"]["refresh_token"], "rt-work")
        self.assertEqual(stat.S_IMODE(cli_file.stat().st_mode), 0o600)
        self.assertFalse((self.vault_dir / "cache" / "pending_reload.json").exists())

    def test_VAULT_SYNC_EDGE_002_desktop_drift_with_stopped_server_omits_pending_reload(self) -> None:
        """[VAULT-SYNC-EDGE-002] Desktop drift repaired while language_server is stopped omits pending_reload.json."""
        self._setup_pristine_environment()
        # Stop language_server in mock proc_dir
        shutil.rmtree(self.proc_dir / "101")
        self.assertIsNone(self.engine.locate_language_server_pid())

        acc_dir = self.vault_dir / "accounts" / "work-acc"
        acc_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(acc_dir, 0o700)
        work_tok = create_sample_token(
            email="work@example.com",
            refresh_token="rt-work",
            access_token="ya29.work-vault",
        )
        (acc_dir / "token.json").write_text(json.dumps(work_tok, indent=2), encoding="utf-8")
        os.chmod(acc_dir / "token.json", 0o600)
        self.engine.set_active_name("work-acc")
        os.chmod(self.engine.active_file, 0o600)

        desktop_file = self.gemini_dir / "jetski-standalone-oauth-token"
        cli_file = self.gemini_dir / "antigravity-cli" / "antigravity-oauth-token"
        old_tok = create_sample_token(email="old@example.com", refresh_token="rt-old")
        desktop_file.write_text(json.dumps(old_tok), encoding="utf-8")
        cli_file.write_text(json.dumps(work_tok), encoding="utf-8")

        report = self.engine.run_diagnostics()
        sync_item = next(it for it in report.items if it.category == "dual_sync")
        self.assertEqual(sync_item.status, "FAIL")
        self.assertTrue(sync_item.can_fix)

        fixes = self.engine.fix_diagnostics(report)
        self.assertTrue(len(fixes) > 0)
        self.assertTrue(sync_item.fixed)

        fixed_desktop = json.loads(desktop_file.read_text(encoding="utf-8"))
        fixed_cli = json.loads(cli_file.read_text(encoding="utf-8"))
        self.assertEqual(fixed_desktop["token"]["refresh_token"], "rt-work")
        self.assertEqual(fixed_cli["token"]["refresh_token"], "rt-work")
        self.assertEqual(stat.S_IMODE(desktop_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(cli_file.stat().st_mode), 0o600)
        self.assertFalse((self.vault_dir / "cache" / "pending_reload.json").exists())

    def test_VAULT_SYNC_003_desktop_missing_corrupt_symlink_identity_variants_and_standalone_doctor(self) -> None:
        """Desktop missing/corrupt/symlinked repairs enqueue pending_reload.json; auth_method/email drift caught; standalone DoctorEngine supported."""
        from agy_switcher.doctor import DoctorEngine

        # 1. auth_method and email-only drift detected by Layer 3
        self._setup_pristine_environment()
        vault_data = json.loads((self.vault_dir / "accounts" / "acc_primary" / "token.json").read_text(encoding="utf-8"))
        desktop_file = self.gemini_dir / "jetski-standalone-oauth-token"

        bad_auth = json.loads(json.dumps(vault_data))
        bad_auth["auth_method"] = "apikey"
        desktop_file.write_text(json.dumps(bad_auth), encoding="utf-8")
        rep_auth = self.engine.run_diagnostics()
        self.assertEqual(next(it for it in rep_auth.items if it.category == "dual_sync").status, "FAIL")

        bad_email = create_sample_token(
            email="other@example.com",
            refresh_token=vault_data["token"]["refresh_token"],
            access_token=vault_data["token"]["access_token"],
        )
        desktop_file.write_text(json.dumps(bad_email), encoding="utf-8")
        rep_email = self.engine.run_diagnostics()
        self.assertEqual(next(it for it in rep_email.items if it.category == "dual_sync").status, "FAIL")

        # 2. Missing, corrupt, and symlinked Desktop token while language_server is running -> enqueues pending_reload.json
        external_secret = self.base_path / "external_secret.json"
        external_secret.write_text(json.dumps({"secret": "do-not-touch"}), encoding="utf-8")

        for mode_case in ("missing", "corrupt", "symlink"):
            with self.subTest(desktop_anomaly=mode_case):
                pending_file = self.vault_dir / "cache" / "pending_reload.json"
                if pending_file.exists():
                    pending_file.unlink()
                if desktop_file.is_symlink() or desktop_file.exists():
                    desktop_file.unlink()

                if mode_case == "corrupt":
                    desktop_file.write_text('{"token":', encoding="utf-8")
                elif mode_case == "symlink":
                    desktop_file.symlink_to(external_secret)

                report = self.engine.run_diagnostics()
                sync_item = next(it for it in report.items if it.category == "dual_sync")
                self.assertIn(sync_item.status, ("WARN", "FAIL"))
                self.assertTrue(sync_item.can_fix)

                self.engine.fix_diagnostics(report)
                self.assertTrue(sync_item.fixed)
                self.assertFalse(desktop_file.is_symlink())
                self.assertEqual(json.loads(external_secret.read_text(encoding="utf-8")), {"secret": "do-not-touch"})
                self.assertTrue(pending_file.is_file())
                pending_data = json.loads(pending_file.read_text(encoding="utf-8"))
                self.assertEqual(pending_data["target_account"], "acc_primary")
                self.assertEqual(pending_data["ttl_seconds"], 1800)
                self.assertEqual(pending_data["reason"], "doctor_dual_sync_repair")

        # 3. Standalone DoctorEngine with custom cache_dir enqueues pending_reload.json directly
        custom_cache = self.base_path / "custom_doctor_cache"
        custom_cache.mkdir(parents=True, exist_ok=True)
        os.chmod(custom_cache, 0o700)
        desktop_file.write_text(
            json.dumps(create_sample_token(email="drifted@example.com", refresh_token="rt-drifted")),
            encoding="utf-8",
        )
        standalone = DoctorEngine(
            vault_dir=self.vault_dir,
            cache_dir=custom_cache,
            gemini_dir=self.gemini_dir,
            proc_dir=self.proc_dir,
        )
        rep = standalone.run_diagnostics()
        sync_item = next(it for it in rep.items if it.category == "dual_sync")
        self.assertEqual(sync_item.status, "FAIL")
        standalone.fix_diagnostics(rep)
        self.assertTrue(sync_item.fixed)
        custom_pending = custom_cache / "pending_reload.json"
        self.assertTrue(custom_pending.is_file())
        self.assertEqual(stat.S_IMODE(custom_pending.stat().st_mode), 0o600)
        custom_pending_data = json.loads(custom_pending.read_text(encoding="utf-8"))
        self.assertEqual(custom_pending_data["target_account"], "acc_primary")
        self.assertEqual(custom_pending_data["ttl_seconds"], 1800)
        self.assertEqual(custom_pending_data["reason"], "doctor_dual_sync_repair")

    def test_VAULT_SYNC_ERR_failed_sync_omits_pending_reload_and_reports_failure(self) -> None:
        """Failed sync (sync_active_tokens_from_vault() -> False or OSError) must not write pending_reload.json and reports failure."""
        from unittest.mock import patch
        from agy_switcher.doctor import DoctorEngine

        # 1. AgySwitchEngine.sync_active_tokens_from_vault() returning False
        self._setup_pristine_environment()
        desktop_file = self.gemini_dir / "jetski-standalone-oauth-token"
        desktop_file.write_text(
            json.dumps(create_sample_token(email="drifted@example.com", refresh_token="rt-drifted")),
            encoding="utf-8",
        )
        report = self.engine.run_diagnostics()
        sync_item = next(it for it in report.items if it.category == "dual_sync")
        self.assertEqual(sync_item.status, "FAIL")
        self.assertTrue(sync_item.can_fix)

        with patch.object(self.engine, "sync_active_tokens_from_vault", return_value=False) as mock_sync:
            fixes = self.engine.fix_diagnostics(report)

        mock_sync.assert_called_once()
        self.assertEqual(fixes, [])
        self.assertFalse(sync_item.fixed)
        self.assertEqual(sync_item.status, "FAIL")
        self.assertIsNotNone(sync_item.fix_action)
        self.assertIn("Failed", str(sync_item.fix_action))
        self.assertEqual(report.overall_status, "FAIL")
        self.assertEqual(report.exit_code, 2)
        self.assertFalse((self.vault_dir / "cache" / "pending_reload.json").exists())

        # 2. Standalone DoctorEngine encountering OSError on sync when Desktop is missing (WARN -> FAIL)
        desktop_file.unlink()
        standalone = DoctorEngine(
            vault_dir=self.vault_dir,
            gemini_dir=self.gemini_dir,
            proc_dir=self.proc_dir,
        )
        standalone_report = standalone.run_diagnostics()
        standalone_item = next(it for it in standalone_report.items if it.category == "dual_sync")
        self.assertEqual(standalone_item.status, "WARN")
        self.assertTrue(standalone_item.can_fix)

        with patch.object(standalone, "_sync_tokens_to_targets", side_effect=OSError("ENOSPC: disk full")):
            standalone_fixes = standalone.fix_diagnostics(standalone_report)

        self.assertEqual(standalone_fixes, [])
        self.assertFalse(standalone_item.fixed)
        self.assertEqual(standalone_item.status, "FAIL")
        self.assertIn("ENOSPC", str(standalone_item.fix_action))
        self.assertEqual(standalone_report.overall_status, "FAIL")
        self.assertEqual(standalone_report.exit_code, 2)
        self.assertFalse((self.vault_dir / "cache" / "pending_reload.json").exists())

    def test_VAULT_SYNC_EDGE_mixed_missing_and_drifted_targets_and_unsafe_active_alias(self) -> None:
        """Missing one target while the other drifted flags FAIL; unsafe active alias or symlinked vault fails safely."""
        from agy_switcher.doctor import DoctorEngine

        # Case A: Desktop drifted + CLI missing -> FAIL (not WARN) and fix queues pending_reload.json
        self._setup_pristine_environment()
        desktop_file = self.gemini_dir / "jetski-standalone-oauth-token"
        cli_file = self.gemini_dir / "antigravity-cli" / "antigravity-oauth-token"
        desktop_file.write_text(
            json.dumps(create_sample_token(email="old@example.com", refresh_token="rt-old")),
            encoding="utf-8",
        )
        cli_file.unlink()

        rep_a = self.engine.run_diagnostics()
        item_a = next(it for it in rep_a.items if it.category == "dual_sync")
        self.assertEqual(item_a.status, "FAIL")
        self.assertTrue(item_a.can_fix)
        self.assertIn("Desktop", item_a.message)
        self.assertIn("CLI", item_a.message)

        self.engine.fix_diagnostics(rep_a)
        self.assertTrue(item_a.fixed)
        self.assertTrue((self.vault_dir / "cache" / "pending_reload.json").is_file())

        # Case B: CLI drifted + Desktop missing -> FAIL and fix queues pending_reload.json
        shutil.rmtree(self.vault_dir, ignore_errors=True)
        self._setup_pristine_environment()
        desktop_file.unlink()
        cli_file.write_text(
            json.dumps(create_sample_token(email="old@example.com", refresh_token="rt-old")),
            encoding="utf-8",
        )
        rep_b = self.engine.run_diagnostics()
        item_b = next(it for it in rep_b.items if it.category == "dual_sync")
        self.assertEqual(item_b.status, "FAIL")
        self.assertTrue(item_b.can_fix)
        self.engine.fix_diagnostics(rep_b)
        self.assertTrue(item_b.fixed)
        self.assertTrue((self.vault_dir / "cache" / "pending_reload.json").is_file())

        # Case C: Unsafe traversal active alias rejected cleanly
        doc_traversal = DoctorEngine(
            vault_dir=self.vault_dir,
            gemini_dir=self.gemini_dir,
            proc_dir=self.proc_dir,
            get_active_account_callback=lambda: "../outside",
        )
        rep_c = doc_traversal.run_diagnostics()
        item_c = next(it for it in rep_c.items if it.category == "dual_sync")
        self.assertEqual(item_c.status, "FAIL")
        self.assertFalse(item_c.can_fix)

    def test_VAULT_SYNC_003_cli_doctor_fix_repairs_desktop_drift_with_deferred_reload(self) -> None:
        """CLI 'doctor --fix' repairs Desktop drift, writes pending_reload.json, and exits 0 without restarting server."""
        from unittest.mock import patch

        self._setup_pristine_environment()
        desktop_file = self.gemini_dir / "jetski-standalone-oauth-token"
        desktop_file.write_text(
            json.dumps(create_sample_token(email="zombie@example.com", refresh_token="rt-zombie")),
            encoding="utf-8",
        )

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(
                self.engine.supervisor,
                "restart_language_server",
                side_effect=AssertionError("restart_language_server must not be called"),
            ),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            exit_code = main(["doctor", "--fix"], engine=self.engine)

        self.assertEqual(exit_code, 0)
        pending_file = self.vault_dir / "cache" / "pending_reload.json"
        self.assertTrue(pending_file.is_file())
        pending_data = json.loads(pending_file.read_text(encoding="utf-8"))
        self.assertEqual(pending_data["target_account"], "acc_primary")
        self.assertEqual(pending_data["reason"], "doctor_dual_sync_repair")
        self.assertEqual(pending_data["ttl_seconds"], 1800)

    # ---------------------------------------------------------
    # Layer 4: Lifecycle Hook
    # ---------------------------------------------------------
    def test_layer4_missing_hooks_json(self):
        """Missing hooks.json triggers WARN with can_fix=True and installs hook on fix."""
        self._setup_pristine_environment()
        hooks_file = self.gemini_dir / "config" / "hooks.json"
        hooks_file.unlink()

        report = self.engine.run_diagnostics()
        hook_item = next(it for it in report.items if it.category == "hooks")
        self.assertEqual(hook_item.status, "WARN")
        self.assertTrue(hook_item.can_fix)

        fixes = self.engine.fix_diagnostics(report)
        self.assertTrue(len(fixes) > 0)
        self.assertTrue(hooks_file.is_file())
        self.assertTrue(hook_item.fixed)

    def test_layer4_malformed_0byte_hooks_json_and_backup_fix(self):
        """0-byte hooks.json triggers FAIL (can_fix=True), creates .bak and writes clean hooks.json."""
        self._setup_pristine_environment()
        hooks_file = self.gemini_dir / "config" / "hooks.json"
        hooks_file.write_text("", encoding="utf-8")

        report = self.engine.run_diagnostics()
        hook_item = next(it for it in report.items if it.category == "hooks")
        self.assertEqual(hook_item.status, "FAIL")
        self.assertTrue(hook_item.can_fix)
        self.assertIn("Malformed hooks.json", hook_item.message)

        fixes = self.engine.fix_diagnostics(report)
        self.assertTrue(len(fixes) > 0)
        self.assertTrue(hook_item.fixed)

        # Check .bak file created
        bak_files = list(hooks_file.parent.glob("hooks.json.corrupt.*.bak"))
        self.assertEqual(len(bak_files), 1)

        # Check clean hooks.json has PreInvocation
        data = json.loads(hooks_file.read_text(encoding="utf-8"))
        self.assertIn("agy-switch-auto-rotate", data)

    def test_layer4_corrupted_json_hooks_file(self):
        """Corrupted JSON syntax triggers FAIL and creates .bak on fix."""
        self._setup_pristine_environment()
        hooks_file = self.gemini_dir / "config" / "hooks.json"
        hooks_file.write_text("{ corrupt json: [", encoding="utf-8")

        report = self.engine.run_diagnostics()
        hook_item = next(it for it in report.items if it.category == "hooks")
        self.assertEqual(hook_item.status, "FAIL")
        self.assertTrue(hook_item.can_fix)

        self.engine.fix_diagnostics(report)
        bak_files = list(hooks_file.parent.glob("hooks.json.corrupt.*.bak"))
        self.assertEqual(len(bak_files), 1)
        self.assertEqual(bak_files[0].read_text(encoding="utf-8"), "{ corrupt json: [")

    def test_layer4_hook_missing_preinvocation_entry(self):
        """hooks.json without agy-switch-auto-rotate triggers WARN with can_fix=True."""
        self._setup_pristine_environment()
        hooks_file = self.gemini_dir / "config" / "hooks.json"
        hooks_file.write_text(json.dumps({"other-tool": {"enabled": True}}), encoding="utf-8")

        report = self.engine.run_diagnostics()
        hook_item = next(it for it in report.items if it.category == "hooks")
        self.assertEqual(hook_item.status, "WARN")
        self.assertTrue(hook_item.can_fix)

        self.engine.fix_diagnostics(report)
        data = json.loads(hooks_file.read_text(encoding="utf-8"))
        self.assertIn("agy-switch-auto-rotate", data)
        self.assertIn("other-tool", data)

    # ---------------------------------------------------------
    # Layer 5: Process Health & PID Verification
    # ---------------------------------------------------------
    def test_layer5_language_server_idle_and_busy(self):
        """Detects language_server PID and distinguishes idle vs busy status."""
        self._setup_pristine_environment()

        # Pristine setup has idle language server (PID 101)
        report = self.engine.run_diagnostics()
        proc_item = next(it for it in report.items if it.category == "process")
        self.assertEqual(proc_item.status, "PASS")
        self.assertIn("PID 101", proc_item.message)
        self.assertIn("idle", proc_item.message)

        # Simulate presence lock in ~/.gemini/antigravity/presence
        presence_dir = self.gemini_dir / "antigravity" / "presence"
        presence_dir.mkdir(parents=True, exist_ok=True)
        turn_lock = presence_dir / "turn.lock"
        turn_lock.write_text("lock", encoding="utf-8")
        fd_dir = self.proc_dir / "101" / "fd"
        fd_dir.mkdir(parents=True, exist_ok=True)
        (fd_dir / "10").symlink_to(turn_lock)

        report_busy = self.engine.run_diagnostics()
        proc_busy = next(it for it in report_busy.items if it.category == "process")
        self.assertEqual(proc_busy.status, "PASS")
        self.assertIn("busy", proc_busy.message)

    def test_layer5_language_server_not_running(self):
        """Missing language_server process triggers WARN with can_fix=False."""
        self._setup_pristine_environment()
        # Remove language_server from mock proc_dir
        shutil.rmtree(self.proc_dir / "101")

        report = self.engine.run_diagnostics()
        proc_item = next(it for it in report.items if it.category == "process")
        self.assertEqual(proc_item.status, "WARN")
        self.assertFalse(proc_item.can_fix)
        self.assertIn("language_server not running", proc_item.message.lower())

    def test_layer5_stale_watch_pid_dead_process(self):
        """watch.pid referencing a dead PID is marked WARN with can_fix=True, unlinked on fix."""
        self._setup_pristine_environment()
        # Remove watch process dir 202
        shutil.rmtree(self.proc_dir / "202")

        report = self.engine.run_diagnostics()
        proc_item = next(it for it in report.items if it.category == "process")
        self.assertEqual(proc_item.status, "WARN")
        self.assertTrue(proc_item.can_fix)
        self.assertIn("stale", proc_item.message.lower())

        fixes = self.engine.fix_diagnostics(report)
        self.assertTrue(len(fixes) > 0)
        self.assertFalse((self.vault_dir / "watch.pid").exists())
        self.assertTrue(proc_item.fixed)

    def test_layer5_recycled_watch_pid_unrelated_process(self):
        """watch.pid referencing a recycled PID (unrelated cmdline) is marked stale and unlinked on fix."""
        self._setup_pristine_environment()
        # Change PID 202 cmdline to unrelated binary
        (self.proc_dir / "202" / "cmdline").write_bytes(b"/bin/sleep\x001000\x00")

        report = self.engine.run_diagnostics()
        proc_item = next(it for it in report.items if it.category == "process")
        self.assertEqual(proc_item.status, "WARN")
        self.assertTrue(proc_item.can_fix)
        self.assertIn("stale", proc_item.message.lower())

        self.engine.fix_diagnostics(report)
        self.assertFalse((self.vault_dir / "watch.pid").exists())

    def test_layer2_token_integrity_ignores_dotfiles_and_temp_dirs(self):
        """Hidden directories starting with '.' (like .tmp-rename-*) are ignored in _check_token_integrity."""
        self._setup_pristine_environment()
        tmp_dir = self.vault_dir / "accounts" / ".tmp-rename-12345"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(tmp_dir, 0o700)

        report = self.engine.run_diagnostics()
        token_item = next(it for it in report.items if it.category == "token_integrity")
        self.assertEqual(token_item.status, "PASS")
        self.assertNotIn(".tmp-rename", token_item.message)

    def test_layer4_hook_command_with_shlex_quotes_and_spaces(self):
        """Hook commands with quoted paths containing spaces are safely parsed via shlex."""
        self._setup_pristine_environment()
        custom_dir = self.base_path / "custom path with spaces"
        custom_dir.mkdir(parents=True, exist_ok=True)
        custom_script = custom_dir / "my_hook.py"
        custom_script.write_text("#!/usr/bin/env python3\nprint('hook')\n", encoding="utf-8")
        os.chmod(custom_script, 0o755)

        hooks_file = self.gemini_dir / "config" / "hooks.json"
        hooks_data = {
            "agy-switch-auto-rotate": {
                "enabled": True,
                "PreInvocation": [
                    {
                        "type": "command",
                        "command": f'python3 "{custom_script}" hook-pre-invocation',
                        "timeout": 5,
                    }
                ],
            }
        }
        hooks_file.write_text(json.dumps(hooks_data), encoding="utf-8")

        report = self.engine.run_diagnostics()
        hook_item = next(it for it in report.items if it.category == "hooks")
        self.assertEqual(hook_item.status, "PASS")

    def test_layer4_hook_executable_wrapper_without_py_extension(self):
        """Executable wrapper without .py extension is recognized and validated."""
        self._setup_pristine_environment()
        bin_dir = self.base_path / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        wrapper = bin_dir / "hook-wrapper"
        wrapper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(wrapper, 0o755)

        hooks_file = self.gemini_dir / "config" / "hooks.json"
        hooks_data = {
            "agy-switch-auto-rotate": {
                "enabled": True,
                "PreInvocation": [
                    {
                        "type": "command",
                        "command": f'"{wrapper}" hook-pre-invocation',
                        "timeout": 5,
                    }
                ],
            }
        }
        hooks_file.write_text(json.dumps(hooks_data), encoding="utf-8")

        report = self.engine.run_diagnostics()
        hook_item = next(it for it in report.items if it.category == "hooks")
        self.assertEqual(hook_item.status, "PASS")

        # Negative test 1: wrapper exists but is not executable (0644)
        os.chmod(wrapper, 0o644)
        rep_unexec = self.engine.run_diagnostics()
        item_unexec = next(it for it in rep_unexec.items if it.category == "hooks")
        self.assertEqual(item_unexec.status, "WARN")
        self.assertIn("not executable", item_unexec.message)

        # Negative test 2: wrapper does not exist
        wrapper.unlink()
        rep_missing = self.engine.run_diagnostics()
        item_missing = next(it for it in rep_missing.items if it.category == "hooks")
        self.assertEqual(item_missing.status, "WARN")
        self.assertIn("does not exist", item_missing.message)

    def test_layer1_chmod_failure_records_error_and_does_not_mark_fixed(self):
        """If os.chmod raises OSError during fix_diagnostics, item.fixed remains False."""
        self._setup_pristine_environment()
        os.chmod(self.vault_dir, 0o777)

        report = self.engine.run_diagnostics()
        perm_item = next(it for it in report.items if it.category == "permissions")
        self.assertEqual(perm_item.status, "FAIL")
        self.assertTrue(perm_item.can_fix)

        def mock_chmod(path, mode):
            raise OSError("Simulated permission denied error")

        from unittest.mock import patch
        with patch("os.chmod", side_effect=mock_chmod):
            fixes = self.engine.fix_diagnostics(report)

        self.assertFalse(perm_item.fixed)
        self.assertNotEqual(perm_item.status, "PASS")
        self.assertIn("Failed", str(perm_item.fix_action))
        self.assertEqual(len(fixes), 0)

    def test_is_valid_expiry_boolean_typeguard(self):
        """Explicitly verifies that boolean values are rejected as valid expiry."""
        self.assertFalse(self.engine._is_valid_expiry(True))
        self.assertFalse(self.engine._is_valid_expiry(False))
        self.assertTrue(self.engine._is_valid_expiry(1700000000))
        self.assertTrue(self.engine._is_valid_expiry("2026-10-14T00:00:00Z"))

    # ---------------------------------------------------------
    # Overall Status & Auto-Healing Integration
    # ---------------------------------------------------------
    def test_overall_status_and_exit_code_calculation(self):
        """Validates overall_status and exit_code calculation for PASS (0), WARN (1), FAIL (2)."""
        self._setup_pristine_environment()

        # 1. Pristine -> PASS (0)
        rep_pass = self.engine.run_diagnostics()
        self.assertEqual(rep_pass.overall_status, "PASS")
        self.assertEqual(rep_pass.exit_code, 0)

        # 2. Only warning (e.g. language server not running) -> WARN (1)
        shutil.rmtree(self.proc_dir / "101")
        rep_warn = self.engine.run_diagnostics()
        self.assertEqual(rep_warn.overall_status, "WARN")
        self.assertEqual(rep_warn.exit_code, 1)

        # 3. Critical failure (e.g. permissions leak) -> FAIL (2)
        os.chmod(self.vault_dir, 0o777)
        rep_fail = self.engine.run_diagnostics()
        self.assertEqual(rep_fail.overall_status, "FAIL")
        self.assertEqual(rep_fail.exit_code, 2)

    def test_fix_diagnostics_with_unfixable_item_retains_status(self):
        """If an unfixable issue exists (e.g. corrupt token), report retains FAIL exit_code 2 after fix."""
        self._setup_pristine_environment()
        # Permissions leak (fixable) + Corrupt token (unfixable)
        os.chmod(self.vault_dir, 0o777)
        acc_token = self.vault_dir / "accounts" / "acc_primary" / "token.json"
        acc_token.write_text("{corrupt", encoding="utf-8")

        report = self.engine.run_diagnostics()
        self.assertEqual(report.overall_status, "FAIL")
        self.assertEqual(report.exit_code, 2)

        fixes = self.engine.fix_diagnostics(report)
        self.assertTrue(len(fixes) > 0)
        # Permissions should be fixed
        self.assertEqual(stat.S_IMODE(self.vault_dir.stat().st_mode), 0o700)
        # Token is still unfixable, overall status must remain FAIL
        self.assertEqual(report.overall_status, "FAIL")
        self.assertEqual(report.exit_code, 2)

    def test_layer5_recycled_watch_pid_with_run_in_cmdline(self):
        """watch.pid referencing a recycled PID running commands like 'cargo run' or 'npm run' must be rejected as stale."""
        self._setup_pristine_environment()
        # Set cmdline of PID 202 to cargo run
        (self.proc_dir / "202" / "cmdline").write_bytes(b"cargo\x00run\x00")

        report = self.engine.run_diagnostics()
        proc_item = next(it for it in report.items if it.category == "process")
        self.assertEqual(proc_item.status, "WARN")
        self.assertTrue(proc_item.can_fix)
        self.assertIn("recycled pid", proc_item.message.lower())

        fixes = self.engine.fix_diagnostics(report)
        self.assertTrue(len(fixes) > 0)
        self.assertFalse((self.vault_dir / "watch.pid").exists())

    def test_layer5_child_process_stat_with_spaces_in_comm(self):
        """is_server_busy handles Linux /proc/<pid>/stat with spaces in comm name (e.g. 'Web Content')."""
        self._setup_pristine_environment()
        # Mock child process 303 whose comm is '(Web Content)' and ppid is 101 (language_server)
        child_dir = self.proc_dir / "303"
        child_dir.mkdir(parents=True, exist_ok=True)
        (child_dir / "cmdline").write_bytes(b"web_content\x00")
        (child_dir / "stat").write_text("303 (Web Content) S 101 303 0 0 0 0 0 0 0 0 0")

        self.assertTrue(self.engine.is_server_busy(101))

    def test_layer4_corrupt_non_dict_hooks_json_backed_up_on_fix(self):
        """hooks.json containing a non-dict JSON array [1, 2, 3] is marked FAIL and backed up to .bak on fix."""
        self._setup_pristine_environment()
        hooks_file = self.gemini_dir / "config" / "hooks.json"
        hooks_file.write_text("[1, 2, 3]", encoding="utf-8")

        report = self.engine.run_diagnostics()
        hook_item = next(it for it in report.items if it.category == "hooks")
        self.assertEqual(hook_item.status, "FAIL")
        self.assertTrue(hook_item.can_fix)

        fixes = self.engine.fix_diagnostics(report)
        self.assertTrue(len(fixes) > 0)
        bak_files = list(hooks_file.parent.glob("hooks.json.corrupt.*.bak"))
        self.assertEqual(len(bak_files), 1)
        self.assertEqual(bak_files[0].read_text(encoding="utf-8"), "[1, 2, 3]")

    def test_layer4_invalid_preinv_command_definition(self):
        """PreInvocation entry in hooks.json that is not a dict or has empty command is flagged WARN."""
        self._setup_pristine_environment()
        hooks_file = self.gemini_dir / "config" / "hooks.json"
        hooks_file.write_text(json.dumps({
            "agy-switch-auto-rotate": {
                "enabled": True,
                "PreInvocation": ["not-a-dict"],
            }
        }), encoding="utf-8")

        report = self.engine.run_diagnostics()
        hook_item = next(it for it in report.items if it.category == "hooks")
        self.assertEqual(hook_item.status, "WARN")
        self.assertTrue(hook_item.can_fix)

        fixes = self.engine.fix_diagnostics(report)
        self.assertTrue(len(fixes) > 0)
        self.assertTrue(hook_item.fixed)

    def test_layer3_malformed_non_dict_json_tokens(self):
        """Desktop or CLI token containing non-dict JSON (e.g. [1, 2]) is marked FAIL without AttributeError and fixed."""
        self._setup_pristine_environment()
        desktop_token = self.gemini_dir / "jetski-standalone-oauth-token"
        desktop_token.write_text("[1, 2, 3]", encoding="utf-8")

        report = self.engine.run_diagnostics()
        sync_item = next(it for it in report.items if it.category == "dual_sync")
        self.assertEqual(sync_item.status, "FAIL")
        self.assertTrue(sync_item.can_fix)

        fixes = self.engine.fix_diagnostics(report)
        self.assertTrue(len(fixes) > 0)
        fixed_data = json.loads(desktop_token.read_text(encoding="utf-8"))
        self.assertIsInstance(fixed_data, dict)

    def test_layer3_active_token_missing_credentials_fails(self):
        """Active vault account token missing access_token or refresh_token is marked FAIL with can_fix=False."""
        self._setup_pristine_environment()
        token_path = self.vault_dir / "accounts" / "acc_primary" / "token.json"
        token_path.write_text(json.dumps({"token": {}, "auth_method": "oauth"}), encoding="utf-8")

        report = self.engine.run_diagnostics()
        sync_item = next(it for it in report.items if it.category == "dual_sync")
        self.assertEqual(sync_item.status, "FAIL")
        self.assertFalse(sync_item.can_fix)

    def test_layer1_missing_vault_directory(self):
        """Missing vault directory is flagged as FAIL with can_fix=True and restored by fix_diagnostics."""
        shutil.rmtree(self.vault_dir)

        report = self.engine.run_diagnostics()
        perm_item = next(it for it in report.items if it.category == "permissions")
        self.assertEqual(perm_item.status, "FAIL")
        self.assertTrue(perm_item.can_fix)

        fixes = self.engine.fix_diagnostics(report)
        self.assertTrue(len(fixes) > 0)
        self.assertTrue(self.vault_dir.is_dir())
        self.assertEqual(stat.S_IMODE(self.vault_dir.stat().st_mode), 0o700)

    def test_layer2_invalid_unparseable_expiry(self):
        """Token with unparseable garbage expiry is marked FAIL (can_fix=False)."""
        self._setup_pristine_environment()
        token_data = create_sample_token()
        token_data["token"]["expiry"] = "garbage_not_a_date_or_timestamp"
        token_path = self.vault_dir / "accounts" / "acc_primary" / "token.json"
        token_path.write_text(json.dumps(token_data), encoding="utf-8")

        report = self.engine.run_diagnostics()
        token_item = next(it for it in report.items if it.category == "token_integrity")
        self.assertEqual(token_item.status, "FAIL")
        self.assertFalse(token_item.can_fix)

    def test_layer5_broken_symlink_watch_pid(self):
        """watch.pid that is a broken symlink is detected as stale (can_fix=True) and unlinked on fix."""
        self._setup_pristine_environment()
        watch_pid_file = self.vault_dir / "watch.pid"
        watch_pid_file.unlink()
        watch_pid_file.symlink_to(self.base_path / "nonexistent_target")

        report = self.engine.run_diagnostics()
        proc_item = next(it for it in report.items if it.category == "process")
        self.assertEqual(proc_item.status, "WARN")
        self.assertTrue(proc_item.can_fix)

        fixes = self.engine.fix_diagnostics(report)
        self.assertTrue(len(fixes) > 0)
        self.assertFalse(watch_pid_file.exists() or watch_pid_file.is_symlink())

    def test_post_fix_to_dict_summary_consistency(self):
        """After fix_diagnostics repairs items, report.to_dict() summary is consistent with overall_status PASS."""
        self._setup_pristine_environment()
        # Corrupt permissions
        os.chmod(self.vault_dir, 0o777)

        report = self.engine.run_diagnostics()
        self.assertEqual(report.overall_status, "FAIL")
        self.assertEqual(report.exit_code, 2)

        self.engine.fix_diagnostics(report)
        rep_dict = report.to_dict()
        self.assertEqual(rep_dict["overall_status"], "PASS")
        self.assertEqual(rep_dict["exit_code"], 0)
        self.assertEqual(rep_dict["summary"]["failed"], 0)
        self.assertEqual(rep_dict["summary"]["warned"], 0)
        self.assertEqual(rep_dict["summary"]["passed"], rep_dict["summary"]["total"])



class TestDoctorCLIIntegration(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.temp_dir.name)
        self.vault_dir = self.base_path / ".antigravity-vault"
        self.gemini_dir = self.base_path / ".gemini"
        self.legacy_root = self.base_path / ".agy-cli-manager"
        self.proc_dir = self.base_path / "proc"
        self.proc_dir.mkdir(parents=True, exist_ok=True)

        self.engine = AgySwitchEngine(
            vault_dir=self.vault_dir,
            gemini_dir=self.gemini_dir,
            legacy_root=self.legacy_root,
            proc_dir=self.proc_dir,
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def _setup_pristine_environment(self) -> str:
        acc_name = "acc_primary"
        acc_dir = self.vault_dir / "accounts" / acc_name
        acc_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(acc_dir, 0o700)

        token_data = create_sample_token(email="primary@example.com")
        token_path = acc_dir / "token.json"
        token_path.write_text(json.dumps(token_data, indent=2), encoding="utf-8")
        os.chmod(token_path, 0o600)

        self.engine.set_active_name(acc_name)
        os.chmod(self.engine.active_file, 0o600)

        self.engine.cache_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.engine.cache_dir, 0o700)
        self.engine.cache_file.write_text("{}", encoding="utf-8")
        os.chmod(self.engine.cache_file, 0o600)

        desktop_token = self.gemini_dir / "jetski-standalone-oauth-token"
        desktop_token.parent.mkdir(parents=True, exist_ok=True)
        desktop_token.write_text(json.dumps(token_data), encoding="utf-8")
        os.chmod(desktop_token, 0o600)

        cli_token = self.gemini_dir / "antigravity-cli" / "antigravity-oauth-token"
        cli_token.parent.mkdir(parents=True, exist_ok=True)
        cli_token.write_text(json.dumps(token_data, indent=4), encoding="utf-8")
        os.chmod(cli_token, 0o600)

        self.engine.install_hook()

        ls_pid_dir = self.proc_dir / "101"
        ls_pid_dir.mkdir(parents=True, exist_ok=True)
        (ls_pid_dir / "cmdline").write_bytes(b"/usr/bin/language_server\x00--standalone\x00")
        (ls_pid_dir / "stat").write_text("101 (language_server) S 1 101 101 0 0 0 0 0 0 0 0 0")

        watch_pid_dir = self.proc_dir / "202"
        watch_pid_dir.mkdir(parents=True, exist_ok=True)
        (watch_pid_dir / "cmdline").write_bytes(b"python3\x00scripts/watch.py\x00run\x00")
        (watch_pid_dir / "stat").write_text("202 (python3) S 1 202 202 0 0 0 0 0 0 0 0 0")

        watch_pid_file = self.vault_dir / "watch.pid"
        watch_pid_file.write_text("202\n", encoding="utf-8")
        os.chmod(watch_pid_file, 0o600)

        os.chmod(self.vault_dir, 0o700)
        os.chmod(self.vault_dir / "accounts", 0o700)

        return acc_name

    def test_cli_doctor_registered_with_flags(self):
        """Verifies subcommand 'doctor' is registered and accepts --fix and --json flags."""
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                main(["doctor", "--help"], engine=self.engine)
            except SystemExit:
                pass
        help_text = stdout.getvalue()
        self.assertIn("--fix", help_text)
        self.assertIn("--json", help_text)

    def test_cli_doctor_pristine_terminal_listicle(self):
        """Verifies pristine environment returns exit code 0 and renders numbered listicle with [PASS]."""
        self._setup_pristine_environment()
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["doctor"], engine=self.engine)

        self.assertEqual(code, 0)
        out = stdout.getvalue()
        self.assertIn("1. [PASS]", out)
        self.assertIn("2. [PASS]", out)
        self.assertIn("3. [PASS]", out)
        self.assertIn("4. [PASS]", out)
        self.assertIn("5. [PASS]", out)
        self.assertIn("Diagnostic Summary", out)
        self.assertIn("PASS", out)
        self.assertEqual(stderr.getvalue(), "")

    def test_cli_doctor_pure_json_stdout_pristine(self):
        """Verifies pure JSON stdout guarantee: valid JSON conforming to schema on stdout, exit code 0."""
        self._setup_pristine_environment()
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["doctor", "--json"], engine=self.engine)

        self.assertEqual(code, 0)
        out = stdout.getvalue().strip()
        data = json.loads(out)
        self.assertEqual(data["overall_status"], "PASS")
        self.assertEqual(data["exit_code"], 0)
        self.assertEqual(data["summary"]["total"], 5)
        self.assertEqual(data["summary"]["passed"], 5)
        self.assertEqual(data["summary"]["warned"], 0)
        self.assertEqual(data["summary"]["failed"], 0)
        self.assertEqual(len(data["checks"]), 5)
        self.assertEqual(stderr.getvalue(), "")

    def test_cli_doctor_exit_code_warn(self):
        """Verifies non-critical warning (e.g. language_server stopped) exits with code 1."""
        self._setup_pristine_environment()
        shutil.rmtree(self.proc_dir / "101")

        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["doctor"], engine=self.engine)

        self.assertEqual(code, 1)
        out = stdout.getvalue()
        self.assertIn("[WARN]", out)
        self.assertIn("WARN", out)

    def test_cli_doctor_exit_code_fail(self):
        """Verifies critical failure (e.g. permissions leak) exits with code 2."""
        self._setup_pristine_environment()
        os.chmod(self.vault_dir, 0o777)

        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["doctor"], engine=self.engine)

        self.assertEqual(code, 2)
        out = stdout.getvalue()
        self.assertIn("[FAIL]", out)
        self.assertIn("FAIL", out)

    def test_cli_doctor_fix_workflow_terminal(self):
        """Verifies --fix workflow: runs repairs, reports applied fixes, re-runs diagnostics, exits with code 0."""
        self._setup_pristine_environment()
        os.chmod(self.vault_dir, 0o777)
        acc_dir = self.vault_dir / "accounts" / "acc_primary"
        os.chmod(acc_dir, 0o755)

        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["doctor", "--fix"], engine=self.engine)

        self.assertEqual(code, 0)
        out = stdout.getvalue()
        self.assertIn("Applied", out)
        self.assertIn("Restored POSIX permissions", out)
        self.assertIn("[PASS]", out)
        self.assertEqual(stat.S_IMODE(self.vault_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(acc_dir.stat().st_mode), 0o700)

    def test_cli_doctor_fix_workflow_json(self):
        """Verifies --fix with --json emits pure JSON on stdout with post-repair status and exit code 0."""
        self._setup_pristine_environment()
        os.chmod(self.vault_dir, 0o777)

        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["doctor", "--fix", "--json"], engine=self.engine)

        self.assertEqual(code, 0)
        out = stdout.getvalue().strip()
        data = json.loads(out)
        self.assertEqual(data["overall_status"], "PASS")
        self.assertEqual(data["exit_code"], 0)
        self.assertEqual(data["summary"]["passed"], 5)
        self.assertEqual(stat.S_IMODE(self.vault_dir.stat().st_mode), 0o700)

    def test_cli_doctor_unfixable_item_notifies_login(self):
        """Verifies unfixable items (corrupt token) explicitly notify user to execute agy-switch login <alias>."""
        self._setup_pristine_environment()
        token_path = self.vault_dir / "accounts" / "acc_primary" / "token.json"
        token_path.write_text("{bad json", encoding="utf-8")

        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["doctor"], engine=self.engine)

        self.assertEqual(code, 2)
        out = stdout.getvalue()
        self.assertIn("[FAIL]", out)
        self.assertIn("agy-switch login", out)

        stdout_fix = io.StringIO()
        stderr_fix = io.StringIO()
        with contextlib.redirect_stdout(stdout_fix), contextlib.redirect_stderr(stderr_fix):
            code_fix = main(["doctor", "--fix"], engine=self.engine)

        self.assertEqual(code_fix, 2)
        out_fix = stdout_fix.getvalue()
        self.assertIn("agy-switch login", out_fix)

    def test_cli_doctor_pure_json_stdout_isolation_with_auto_migration(self):
        """Verifies auto-migration notices are routed to stderr when --json is passed to doctor."""
        legacy_acc = self.legacy_root / "accounts" / "legacy_user"
        legacy_token_dir = legacy_acc / ".gemini" / "antigravity-cli"
        legacy_token_dir.mkdir(parents=True, exist_ok=True)
        leg_tok = create_sample_token(email="legacy@example.com")
        (legacy_token_dir / "antigravity-oauth-token").write_text(json.dumps(leg_tok), encoding="utf-8")
        (self.legacy_root / "active").write_text("legacy_user\n", encoding="utf-8")

        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["doctor", "--json"], engine=self.engine)

        self.assertIn(code, (0, 1, 2))
        out = stdout.getvalue().strip()
        data = json.loads(out)
        self.assertIsInstance(data, dict)
        err = stderr.getvalue()
        self.assertIn("Auto-migrated", err)

    def test_process_health_ignores_unrelated_watch_command(self):
        """Unrelated processes with 'watch' and 'run' in cmdline (like 'npm run watch') do not report active watcher."""
        self._setup_pristine_environment()
        watch_pid_dir = self.proc_dir / "202"
        # Overwrite cmdline with third-party command
        (watch_pid_dir / "cmdline").write_bytes(b"node\x00/usr/bin/npm\x00run\x00watch\x00")
        (watch_pid_dir / "stat").write_text("202 (npm) S 1 202 202 0 0 0 0 0 0 0 0 0")

        report = self.engine.run_diagnostics()
        proc_item = next(it for it in report.items if it.category == "process")
        self.assertEqual(proc_item.status, "WARN")
        self.assertTrue(proc_item.can_fix)
        self.assertIn("recycled PID", proc_item.message)
        self.assertNotIn("watcher active", proc_item.message)

    def test_is_server_busy_ignores_zombie_processes(self):
        """Defunct zombie child processes (state == 'Z') are ignored in is_server_busy."""
        self._setup_pristine_environment()
        # Add zombie child process of language_server (PID 101)
        zombie_pid_dir = self.proc_dir / "303"
        zombie_pid_dir.mkdir(parents=True, exist_ok=True)
        # stat format: pid (comm) state ppid ...
        (zombie_pid_dir / "stat").write_text("303 (defunct_worker) Z 101 303 0 0 0 0 0 0 0 0 0")

        # language_server has only zombie child -> busy must be False
        self.assertFalse(self.engine.is_server_busy(101))

        # Add active child process
        active_pid_dir = self.proc_dir / "304"
        active_pid_dir.mkdir(parents=True, exist_ok=True)
        (active_pid_dir / "stat").write_text("304 (active_worker) S 101 304 0 0 0 0 0 0 0 0 0")

        # Now busy must be True
        self.assertTrue(self.engine.is_server_busy(101))

    # ---------------------------------------------------------
    # Layer 2 Auth Quarantine Diagnostics Tests (Ticket 14)
    # ---------------------------------------------------------
    def test_quarantine_token_integrity_active_fail(self) -> None:
        """[DOCTOR-QUARANTINE-001] Active account in failover_state.json['auth_errors'] returns [FAIL] with login remediation."""
        self._setup_pristine_environment()
        # Register "automator" as active account with valid local token.json
        acc_dir = self.vault_dir / "accounts" / "automator"
        acc_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(acc_dir, 0o700)
        tok = create_sample_token(email="automator@example.com")
        tok_path = acc_dir / "token.json"
        tok_path.write_text(json.dumps(tok), encoding="utf-8")
        os.chmod(tok_path, 0o600)
        self.engine.set_active_name("automator")

        failover_file = self.vault_dir / "cache" / "failover_state.json"
        failover_file.write_text(
            json.dumps(
                {
                    "last_failover": None,
                    "auth_errors": {
                        "automator": {
                            "timestamp": 1791201000.0,
                            "error": "HTTP 403 Forbidden",
                            "error_type": "auth",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        os.chmod(failover_file, 0o600)

        direct_item = self.engine.doctor._check_token_integrity()
        self.assertEqual(direct_item.category, "token_integrity")
        self.assertEqual(direct_item.status, "FAIL")
        self.assertFalse(direct_item.can_fix)
        self.assertIn("automator", direct_item.message)
        self.assertIn("agy-switch login automator", direct_item.message)

    def test_quarantine_token_integrity_standby_warn(self) -> None:
        """[DOCTOR-QUARANTINE-002] Standby account in failover_state.json['auth_errors'] returns [WARN] with login remediation."""
        self._setup_pristine_environment()
        # Set up healthy active account "honey" and standby account "automator"
        honey_dir = self.vault_dir / "accounts" / "honey"
        honey_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(honey_dir, 0o700)
        honey_tok = create_sample_token(email="honey@example.com")
        (honey_dir / "token.json").write_text(json.dumps(honey_tok), encoding="utf-8")
        os.chmod(honey_dir / "token.json", 0o600)
        self.engine.set_active_name("honey")

        automator_dir = self.vault_dir / "accounts" / "automator"
        automator_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(automator_dir, 0o700)
        automator_tok = create_sample_token(email="automator@example.com")
        (automator_dir / "token.json").write_text(json.dumps(automator_tok), encoding="utf-8")
        os.chmod(automator_dir / "token.json", 0o600)

        failover_file = self.vault_dir / "cache" / "failover_state.json"
        failover_file.write_text(
            json.dumps(
                {
                    "last_failover": None,
                    "auth_errors": {
                        "automator": {
                            "timestamp": 1791201000.0,
                            "error": "invalid_grant",
                            "error_type": "auth",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        os.chmod(failover_file, 0o600)

        direct_item = self.engine.doctor._check_token_integrity()
        self.assertEqual(direct_item.category, "token_integrity")
        self.assertEqual(direct_item.status, "WARN")
        self.assertFalse(direct_item.can_fix)
        self.assertIn("automator", direct_item.message)
        self.assertIn("agy-switch login automator", direct_item.message)

    def test_quarantine_token_integrity_corrupt_and_edge_cases(self) -> None:
        """[DOCTOR-QUARANTINE-ERR-001] Corrupt/unreadable failover_state.json, malformed auth_errors, and precedence edge cases."""
        failover_file = self.vault_dir / "cache" / "failover_state.json"

        # 1. Corrupt JSON, non-dict payloads, and malformed auth_errors must be ignored safely
        malformed_payloads = [
            "{bad json",
            "[]",
            '"string-payload"',
            "123",
            json.dumps({"auth_errors": ["acc_primary"]}),
            json.dumps({"auth_errors": "acc_primary"}),
            json.dumps({"auth_errors": {"": {"error": "bad"}}}),
            json.dumps({"auth_errors": {"acc_primary": "not-a-dict"}}),
            json.dumps({"auth_errors": {"acc_primary": None}}),
        ]
        for idx, payload in enumerate(malformed_payloads):
            with self.subTest(case=f"malformed_payload_{idx}"):
                shutil.rmtree(self.vault_dir, ignore_errors=True)
                self._setup_pristine_environment()
                failover_file.write_text(payload, encoding="utf-8")
                os.chmod(failover_file, 0o600)

                direct_item = self.engine.doctor._check_token_integrity()
                self.assertEqual(direct_item.status, "PASS", f"Expected PASS for payload {payload!r}, got {direct_item}")
                self.assertFalse(direct_item.can_fix)

        # 2. Symlink failover_state.json must not be followed
        with self.subTest(case="symlink_ignored"):
            shutil.rmtree(self.vault_dir, ignore_errors=True)
            self._setup_pristine_environment()
            victim = self.base_path / "external_failover.json"
            victim.write_text(json.dumps({"auth_errors": {"acc_primary": {"error": "leak"}}}), encoding="utf-8")
            failover_file.unlink(missing_ok=True)
            failover_file.symlink_to(victim)

            direct_item = self.engine.doctor._check_token_integrity()
            self.assertEqual(direct_item.status, "PASS")

        # 3. Unreadable failover_state.json (chmod 0000) ignored safely when non-root
        if os.geteuid() != 0:
            with self.subTest(case="unreadable_failover_state_ignored"):
                shutil.rmtree(self.vault_dir, ignore_errors=True)
                self._setup_pristine_environment()
                failover_file.write_text(
                    json.dumps({"auth_errors": {"acc_primary": {"error": "HTTP 403"}}}),
                    encoding="utf-8",
                )
                os.chmod(failover_file, 0o000)
                try:
                    direct_item = self.engine.doctor._check_token_integrity()
                    self.assertEqual(direct_item.status, "PASS")
                finally:
                    os.chmod(failover_file, 0o600)

        # 4. Active quarantine takes [FAIL] precedence over standby quarantine / warnings
        with self.subTest(case="active_fail_precedence_over_standby"):
            shutil.rmtree(self.vault_dir, ignore_errors=True)
            self._setup_pristine_environment()
            standby_dir = self.vault_dir / "accounts" / "standby_q"
            standby_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(standby_dir, 0o700)
            standby_tok = create_sample_token(email="standby@example.com")
            (standby_dir / "token.json").write_text(json.dumps(standby_tok), encoding="utf-8")
            os.chmod(standby_dir / "token.json", 0o600)

            failover_file.write_text(
                json.dumps(
                    {
                        "auth_errors": {
                            "acc_primary": {"error": "HTTP 403"},
                            "standby_q": {"error": "HTTP 401"},
                        }
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(failover_file, 0o600)

            direct_item = self.engine.doctor._check_token_integrity()
            self.assertEqual(direct_item.status, "FAIL")
            self.assertFalse(direct_item.can_fix)
            self.assertIn("acc_primary", direct_item.message)
            self.assertIn("agy-switch login acc_primary", direct_item.message)

        # 5. Standby with expired access token + valid refresh_token that is ALSO quarantined returns [WARN]
        with self.subTest(case="expired_refreshable_standby_quarantined_warns"):
            shutil.rmtree(self.vault_dir, ignore_errors=True)
            self._setup_pristine_environment()
            standby_dir = self.vault_dir / "accounts" / "automator"
            standby_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(standby_dir, 0o700)
            standby_tok = create_sample_token(email="automator@example.com", expiry_offset_hours=-3)
            (standby_dir / "token.json").write_text(json.dumps(standby_tok), encoding="utf-8")
            os.chmod(standby_dir / "token.json", 0o600)

            failover_file.write_text(
                json.dumps({"auth_errors": {"automator": {"error": "invalid_grant"}}}),
                encoding="utf-8",
            )
            os.chmod(failover_file, 0o600)

            direct_item = self.engine.doctor._check_token_integrity()
            self.assertEqual(direct_item.status, "WARN")
            self.assertFalse(direct_item.can_fix)
            self.assertIn("automator", direct_item.message)
            self.assertIn("agy-switch login automator", direct_item.message)

    def test_quarantine_token_integrity_multi_standby_and_interactions(self) -> None:
        """Verifies multi-standby quarantine formatting, Layer 2 interactions, stale/whitespace aliases, and custom cache_dir."""
        from agy_switcher.doctor import DoctorEngine

        failover_file = self.vault_dir / "cache" / "failover_state.json"

        # 1. Multi-standby simultaneous quarantine (len > 1): sorted deterministic aliases & remediations
        with self.subTest(case="multi_standby_sorted"):
            shutil.rmtree(self.vault_dir, ignore_errors=True)
            self._setup_pristine_environment()
            for alias in ("zeta", "alpha", "mid"):
                acc_dir = self.vault_dir / "accounts" / alias
                acc_dir.mkdir(parents=True, exist_ok=True)
                os.chmod(acc_dir, 0o700)
                tok = create_sample_token(email=f"{alias}@example.com")
                (acc_dir / "token.json").write_text(json.dumps(tok), encoding="utf-8")
                os.chmod(acc_dir / "token.json", 0o600)

            failover_file.write_text(
                json.dumps(
                    {
                        "auth_errors": {
                            "zeta": {"error": "HTTP 403"},
                            "alpha": {"error": "HTTP 401"},
                        }
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(failover_file, 0o600)

            direct_item = self.engine.doctor._check_token_integrity()
            self.assertEqual(direct_item.status, "WARN")
            self.assertFalse(direct_item.can_fix)
            self.assertIn("Standby accounts 'alpha', 'zeta' are quarantined", direct_item.message)
            self.assertIn("'agy-switch login alpha', 'agy-switch login zeta'", direct_item.message)
            self.assertNotIn("mid", direct_item.message)

            report = self.engine.run_diagnostics()
            self.assertEqual(report.exit_code, 1)
            token_item = next(it for it in report.items if it.category == "token_integrity")
            self.assertEqual(token_item.status, "WARN")

        # 2. Quarantined active account that ALSO has missing email identity and expired token -> [FAIL]
        with self.subTest(case="quarantined_active_missing_email_and_expired_fails"):
            shutil.rmtree(self.vault_dir, ignore_errors=True)
            self._setup_pristine_environment()
            tok = create_sample_token(email="primary@example.com", expiry_offset_hours=-2)
            tok.pop("id_token", None)
            (self.vault_dir / "accounts" / "acc_primary" / "token.json").write_text(
                json.dumps(tok), encoding="utf-8"
            )
            failover_file.write_text(
                json.dumps({"auth_errors": {"acc_primary": {"error": "invalid_grant"}}}),
                encoding="utf-8",
            )
            os.chmod(failover_file, 0o600)

            direct_item = self.engine.doctor._check_token_integrity()
            self.assertEqual(direct_item.status, "FAIL")
            self.assertFalse(direct_item.can_fix)
            self.assertIn("acc_primary", direct_item.message)
            self.assertIn("agy-switch login acc_primary", direct_item.message)

        # 3. Active missing email (WARN) + standby quarantined (WARN) surfaces both in [WARN]
        with self.subTest(case="active_missing_email_plus_standby_quarantined"):
            shutil.rmtree(self.vault_dir, ignore_errors=True)
            self._setup_pristine_environment()
            active_tok = create_sample_token(email="primary@example.com")
            active_tok.pop("id_token", None)
            (self.vault_dir / "accounts" / "acc_primary" / "token.json").write_text(
                json.dumps(active_tok), encoding="utf-8"
            )

            standby_dir = self.vault_dir / "accounts" / "automator"
            standby_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(standby_dir, 0o700)
            standby_tok = create_sample_token(email="automator@example.com")
            (standby_dir / "token.json").write_text(json.dumps(standby_tok), encoding="utf-8")
            os.chmod(standby_dir / "token.json", 0o600)

            failover_file.write_text(
                json.dumps({"auth_errors": {"automator": {"error": "HTTP 403"}}}),
                encoding="utf-8",
            )
            os.chmod(failover_file, 0o600)

            direct_item = self.engine.doctor._check_token_integrity()
            self.assertEqual(direct_item.status, "WARN")
            self.assertFalse(direct_item.can_fix)
            self.assertIn("automator", direct_item.message)
            self.assertIn("agy-switch login automator", direct_item.message)
            self.assertIn("acc_primary", direct_item.message)

        # 4. Stale alias in auth_errors (deleted from accounts/) is ignored safely
        with self.subTest(case="stale_alias_in_auth_errors_ignored"):
            shutil.rmtree(self.vault_dir, ignore_errors=True)
            self._setup_pristine_environment()
            failover_file.write_text(
                json.dumps({"auth_errors": {"deleted-account": {"error": "HTTP 403"}}}),
                encoding="utf-8",
            )
            os.chmod(failover_file, 0o600)

            direct_item = self.engine.doctor._check_token_integrity()
            self.assertEqual(direct_item.status, "PASS")
            self.assertFalse(direct_item.can_fix)

        # 5. Whitespace-padded alias matches; whitespace-only alias, binary garbage, and dir are ignored
        with self.subTest(case="whitespace_alias_and_non_regular_failover_state"):
            shutil.rmtree(self.vault_dir, ignore_errors=True)
            self._setup_pristine_environment()
            standby_dir = self.vault_dir / "accounts" / "automator"
            standby_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(standby_dir, 0o700)
            (standby_dir / "token.json").write_text(
                json.dumps(create_sample_token(email="automator@example.com")), encoding="utf-8"
            )
            os.chmod(standby_dir / "token.json", 0o600)

            failover_file.write_text(
                json.dumps(
                    {
                        "auth_errors": {
                            "  automator  ": {"error": "HTTP 401"},
                            "   ": {"error": "ignored"},
                            "acc_primary": [],
                        }
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(failover_file, 0o600)

            direct_item = self.engine.doctor._check_token_integrity()
            self.assertEqual(direct_item.status, "WARN")
            self.assertIn("agy-switch login automator", direct_item.message)

            # Non-UTF-8 binary payload
            failover_file.write_bytes(b"\xff\xfe\x00\x80invalid")
            self.assertEqual(self.engine.doctor._check_token_integrity().status, "PASS")

            # Directory instead of regular file
            failover_file.unlink()
            failover_file.mkdir()
            self.assertEqual(self.engine.doctor._check_token_integrity().status, "PASS")

        # 6. Standalone DoctorEngine respects custom cache_dir for failover_state.json
        with self.subTest(case="standalone_doctor_custom_cache_dir"):
            shutil.rmtree(self.vault_dir, ignore_errors=True)
            self._setup_pristine_environment()
            custom_cache = self.base_path / "custom_cache"
            custom_cache.mkdir(parents=True, exist_ok=True)
            custom_failover = custom_cache / "failover_state.json"
            custom_failover.write_text(
                json.dumps({"auth_errors": {"acc_primary": {"error": "HTTP 403"}}}),
                encoding="utf-8",
            )
            os.chmod(custom_failover, 0o600)

            standalone = DoctorEngine(
                vault_dir=self.vault_dir,
                cache_dir=custom_cache,
                gemini_dir=self.gemini_dir,
                proc_dir=self.proc_dir,
            )
            direct_item = standalone._check_token_integrity()
            self.assertEqual(direct_item.status, "FAIL")
            self.assertFalse(direct_item.can_fix)
            self.assertIn("agy-switch login acc_primary", direct_item.message)

    # ---------------------------------------------------------
    # Ticket 15: Cache File 0600 Permissions & Corrupt State Resilience
    # ---------------------------------------------------------
    def test_quarantine_permissions_and_corrupt_state_0600_audit_and_fix(self) -> None:
        """[DOCTOR-QUARANTINE-003] Audits and repairs 0600 permissions on cache/failover_state.json and cache/pending_reload.json."""
        from agy_switcher.doctor import DoctorEngine

        failover_file = self.vault_dir / "cache" / "failover_state.json"
        pending_file = self.vault_dir / "cache" / "pending_reload.json"

        # 1. Single permissive cache/failover_state.json (0644)
        with self.subTest(case="failover_state_0644"):
            shutil.rmtree(self.vault_dir, ignore_errors=True)
            self._setup_pristine_environment()
            failover_file.write_text(json.dumps({"last_failover": None, "auth_errors": {}}), encoding="utf-8")
            os.chmod(failover_file, 0o644)

            perm_direct = self.engine.doctor._check_permissions()
            self.assertEqual(perm_direct.status, "FAIL")
            self.assertTrue(perm_direct.can_fix)
            self.assertIn("failover_state.json", perm_direct.message)

            report = self.engine.run_diagnostics()
            perm_item = next(it for it in report.items if it.category == "permissions")
            self.assertEqual(perm_item.status, "FAIL")
            self.assertTrue(perm_item.can_fix)

            fixes = self.engine.fix_diagnostics(report)
            self.assertTrue(len(fixes) > 0)
            self.assertTrue(perm_item.fixed)
            self.assertEqual(stat.S_IMODE(failover_file.stat().st_mode), 0o600)

            post_report = self.engine.run_diagnostics()
            post_perm = next(it for it in post_report.items if it.category == "permissions")
            self.assertEqual(post_perm.status, "PASS")
            self.assertEqual(post_report.overall_status, "PASS")

        # 2. Single permissive cache/pending_reload.json (0644)
        with self.subTest(case="pending_reload_0644"):
            shutil.rmtree(self.vault_dir, ignore_errors=True)
            self._setup_pristine_environment()
            pending_file.write_text(json.dumps({"alias": "acc_primary", "timestamp": 1791201000.0}), encoding="utf-8")
            os.chmod(pending_file, 0o644)

            perm_direct = self.engine.doctor._check_permissions()
            self.assertEqual(perm_direct.status, "FAIL")
            self.assertTrue(perm_direct.can_fix)
            self.assertIn("pending_reload.json", perm_direct.message)

            report = self.engine.run_diagnostics()
            fixes = self.engine.fix_diagnostics(report)
            self.assertTrue(len(fixes) > 0)
            self.assertEqual(stat.S_IMODE(pending_file.stat().st_mode), 0o600)

            post_report = self.engine.run_diagnostics()
            post_perm = next(it for it in post_report.items if it.category == "permissions")
            self.assertEqual(post_perm.status, "PASS")
            self.assertEqual(post_report.overall_status, "PASS")

        # 3. Both cache/failover_state.json and cache/pending_reload.json at 0644
        with self.subTest(case="both_cache_files_0644"):
            shutil.rmtree(self.vault_dir, ignore_errors=True)
            self._setup_pristine_environment()
            failover_file.write_text(json.dumps({"last_failover": None, "auth_errors": {}}), encoding="utf-8")
            pending_file.write_text(json.dumps({"alias": "acc_primary", "timestamp": 1791201000.0}), encoding="utf-8")
            os.chmod(failover_file, 0o644)
            os.chmod(pending_file, 0o644)

            perm_direct = self.engine.doctor._check_permissions()
            self.assertEqual(perm_direct.status, "FAIL")
            self.assertTrue(perm_direct.can_fix)
            self.assertIn("failover_state.json", perm_direct.message)
            self.assertIn("pending_reload.json", perm_direct.message)

            report = self.engine.run_diagnostics()
            fixes = self.engine.fix_diagnostics(report)
            self.assertTrue(len(fixes) > 0)
            self.assertEqual(stat.S_IMODE(failover_file.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(pending_file.stat().st_mode), 0o600)

            post_report = self.engine.run_diagnostics()
            post_perm = next(it for it in post_report.items if it.category == "permissions")
            self.assertEqual(post_perm.status, "PASS")
            self.assertEqual(post_report.overall_status, "PASS")

        # 4. Standalone DoctorEngine with custom cache_dir repairs both files to 0600
        with self.subTest(case="standalone_custom_cache_dir_0644"):
            shutil.rmtree(self.vault_dir, ignore_errors=True)
            self._setup_pristine_environment()
            custom_cache = self.base_path / "custom_cache_perm"
            custom_cache.mkdir(parents=True, exist_ok=True)
            os.chmod(custom_cache, 0o700)
            c_failover = custom_cache / "failover_state.json"
            c_pending = custom_cache / "pending_reload.json"
            c_failover.write_text("{}", encoding="utf-8")
            c_pending.write_text("{}", encoding="utf-8")
            os.chmod(c_failover, 0o644)
            os.chmod(c_pending, 0o644)

            standalone = DoctorEngine(
                vault_dir=self.vault_dir,
                cache_dir=custom_cache,
                gemini_dir=self.gemini_dir,
                proc_dir=self.proc_dir,
            )
            perm_direct = standalone._check_permissions()
            self.assertEqual(perm_direct.status, "FAIL")
            self.assertTrue(perm_direct.can_fix)
            self.assertIn("failover_state.json", perm_direct.message)
            self.assertIn("pending_reload.json", perm_direct.message)

            rep = standalone.run_diagnostics()
            standalone.fix_diagnostics(rep)
            self.assertEqual(stat.S_IMODE(c_failover.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(c_pending.stat().st_mode), 0o600)
            self.assertEqual(standalone._check_permissions().status, "PASS")

        # 5. Symlink in cache_dir must not follow symlink target on chmod
        with self.subTest(case="cache_symlink_not_followed_by_chmod"):
            shutil.rmtree(self.vault_dir, ignore_errors=True)
            self._setup_pristine_environment()
            external_target = self.base_path / "external_secret.json"
            external_target.write_text("{}", encoding="utf-8")
            os.chmod(external_target, 0o644)
            failover_file.unlink(missing_ok=True)
            failover_file.symlink_to(external_target)

            report = self.engine.run_diagnostics()
            self.engine.fix_diagnostics(report)
            self.assertEqual(stat.S_IMODE(external_target.stat().st_mode), 0o644)

        # 6. Restrictive cache_dir (0000) and read-only cache_dir (0400) do not crash _check_permissions() and are repaired by fix_diagnostics()
        if os.geteuid() != 0:
            for dir_mode in (0o000, 0o400):
                with self.subTest(case=f"restricted_cache_dir_{oct(dir_mode)}"):
                    shutil.rmtree(self.vault_dir, ignore_errors=True)
                    self._setup_pristine_environment()
                    failover_file.write_text("{}", encoding="utf-8")
                    pending_file.write_text("{}", encoding="utf-8")
                    os.chmod(failover_file, 0o644)
                    os.chmod(pending_file, 0o755)
                    cache_dir = self.vault_dir / "cache"
                    os.chmod(cache_dir, dir_mode)
                    try:
                        perm_direct = self.engine.doctor._check_permissions()
                        self.assertEqual(perm_direct.status, "FAIL")
                        self.assertTrue(perm_direct.can_fix)

                        report = self.engine.run_diagnostics()
                        self.engine.fix_diagnostics(report)
                        self.assertEqual(stat.S_IMODE(cache_dir.stat().st_mode), 0o700)
                        self.assertEqual(stat.S_IMODE(failover_file.stat().st_mode), 0o600)
                        self.assertEqual(stat.S_IMODE(pending_file.stat().st_mode), 0o600)
                        self.assertEqual(self.engine.doctor._check_permissions().status, "PASS")
                    finally:
                        if cache_dir.exists():
                            os.chmod(cache_dir, 0o700)

        # 7. Broken symlink, unreadable-target symlink, and subdirectory in cache_dir do not block auditing/repairing real cache files
        with self.subTest(case="cache_broken_symlink_subdir_and_0666_0755"):
            shutil.rmtree(self.vault_dir, ignore_errors=True)
            self._setup_pristine_environment()
            cache_dir = self.vault_dir / "cache"
            restricted_target_dir = self.base_path / "restricted_target_dir"
            restricted_target_dir.mkdir(parents=True, exist_ok=True)
            (restricted_target_dir / "secret.json").write_text("{}", encoding="utf-8")
            os.chmod(restricted_target_dir, 0o000)
            try:
                (cache_dir / "aaa_unreadable_link").symlink_to(restricted_target_dir / "secret.json")
                (cache_dir / "bbb_broken_link").symlink_to(self.base_path / "does_not_exist.json")
                (cache_dir / "ccc_nested_dir").mkdir(exist_ok=True)
                failover_file.write_text("{}", encoding="utf-8")
                pending_file.write_text("{}", encoding="utf-8")
                os.chmod(failover_file, 0o666)
                os.chmod(pending_file, 0o755)

                perm_direct = self.engine.doctor._check_permissions()
                self.assertEqual(perm_direct.status, "FAIL")
                self.assertTrue(perm_direct.can_fix)
                self.assertIn("failover_state.json", perm_direct.message)
                self.assertIn("pending_reload.json", perm_direct.message)

                report = self.engine.run_diagnostics()
                fixes = self.engine.fix_diagnostics(report)
                self.assertTrue(len(fixes) > 0)
                self.assertEqual(stat.S_IMODE(failover_file.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(pending_file.stat().st_mode), 0o600)
                self.assertEqual(self.engine.doctor._check_permissions().status, "PASS")
            finally:
                os.chmod(restricted_target_dir, 0o700)

        # 8. Unreadable cache/failover_state.json (0000) is audited as FAIL and repaired to 0600
        if os.geteuid() != 0:
            with self.subTest(case="unreadable_failover_file_0000"):
                shutil.rmtree(self.vault_dir, ignore_errors=True)
                self._setup_pristine_environment()
                failover_file.write_text("{}", encoding="utf-8")
                os.chmod(failover_file, 0o000)
                try:
                    perm_direct = self.engine.doctor._check_permissions()
                    self.assertEqual(perm_direct.status, "FAIL")
                    self.assertTrue(perm_direct.can_fix)
                    self.assertIn("failover_state.json", perm_direct.message)

                    report = self.engine.run_diagnostics()
                    self.engine.fix_diagnostics(report)
                    self.assertEqual(stat.S_IMODE(failover_file.stat().st_mode), 0o600)
                    self.assertEqual(self.engine.doctor._check_permissions().status, "PASS")
                finally:
                    if failover_file.exists():
                        os.chmod(failover_file, 0o600)

    def test_quarantine_permissions_and_corrupt_state_corrupt_failover_resilience(self) -> None:
        """[DOCTOR-QUARANTINE-ERR-001] Corrupt or non-dict cache/failover_state.json is ignored safely while evaluating token integrity normally."""
        failover_file = self.vault_dir / "cache" / "failover_state.json"

        corrupt_payloads: list[bytes] = [
            b"{invalid json",
            b"",
            b"[]",
            b"null",
            b"123",
            b'"not-a-dict"',
            b"true",
            b"\xff\xfe\x00\x80",
        ]

        for idx, raw_payload in enumerate(corrupt_payloads):
            with self.subTest(case=f"healthy_vault_corrupt_failover_{idx}"):
                shutil.rmtree(self.vault_dir, ignore_errors=True)
                self._setup_pristine_environment()
                standby_dir = self.vault_dir / "accounts" / "standby_ok"
                standby_dir.mkdir(parents=True, exist_ok=True)
                os.chmod(standby_dir, 0o700)
                standby_tok = create_sample_token(email="standby@example.com", expiry_offset_hours=-2)
                (standby_dir / "token.json").write_text(json.dumps(standby_tok), encoding="utf-8")
                os.chmod(standby_dir / "token.json", 0o600)

                failover_file.write_bytes(raw_payload)
                os.chmod(failover_file, 0o600)

                item = self.engine.doctor._check_token_integrity()
                self.assertEqual(item.category, "token_integrity")
                self.assertEqual(item.status, "PASS")
                self.assertIn("standby ready", item.message)

            with self.subTest(case=f"expired_active_corrupt_failover_{idx}"):
                shutil.rmtree(self.vault_dir, ignore_errors=True)
                self._setup_pristine_environment()
                expired_tok = create_sample_token(email="primary@example.com", expiry_offset_hours=-2)
                (self.vault_dir / "accounts" / "acc_primary" / "token.json").write_text(
                    json.dumps(expired_tok), encoding="utf-8"
                )
                failover_file.write_bytes(raw_payload)
                os.chmod(failover_file, 0o600)

                item = self.engine.doctor._check_token_integrity()
                self.assertEqual(item.category, "token_integrity")
                self.assertEqual(item.status, "FAIL")
                self.assertIn("expired", item.message)

        with self.subTest(case="failover_state_is_directory_ignored"):
            shutil.rmtree(self.vault_dir, ignore_errors=True)
            self._setup_pristine_environment()
            failover_file.mkdir(parents=True, exist_ok=True)

            item = self.engine.doctor._check_token_integrity()
            self.assertEqual(item.category, "token_integrity")
            self.assertEqual(item.status, "PASS")


class TestDoctorVerifyQuarantine(unittest.TestCase):
    """Layer 2 VALIDATION_REQUIRED quarantine diagnostics (Ticket 07)."""

    setUp = TestDoctorCLIIntegration.setUp
    tearDown = TestDoctorCLIIntegration.tearDown
    _setup_pristine_environment = TestDoctorCLIIntegration._setup_pristine_environment

    def _add_account(self, name: str) -> None:
        acc_dir = self.vault_dir / "accounts" / name
        acc_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(acc_dir, 0o700)
        tok_path = acc_dir / "token.json"
        tok_path.write_text(json.dumps(create_sample_token(email=f"{name}@example.com")), encoding="utf-8")
        os.chmod(tok_path, 0o600)

    def _quarantine(self, errors: dict) -> None:
        f = self.vault_dir / "cache" / "failover_state.json"
        f.write_text(json.dumps({"last_failover": None, "auth_errors": errors}), encoding="utf-8")
        os.chmod(f, 0o600)

    @staticmethod
    def _err(reason: object) -> dict:
        return {"timestamp": 1791201000.0, "error": "HTTP 403", "error_type": "auth", "error_reason": reason}

    def _token_item(self, report):
        return next(i for i in report.items if i.category == "token_integrity")

    def test_verify_active_fail(self) -> None:
        """[DOCTOR-VERIFY-001] Active VALIDATION_REQUIRED quarantine fails with list --quota advice."""
        self._setup_pristine_environment()
        self._add_account("verify-acc")
        self.engine.set_active_name("verify-acc")
        self._quarantine({"verify-acc": self._err("VALIDATION_REQUIRED")})
        report = self.engine.run_diagnostics()
        item = self._token_item(report)
        self.assertEqual(item.status, "FAIL")
        self.assertFalse(item.can_fix)
        self.assertEqual(report.exit_code, 2)
        self.assertIn("'verify-acc'", item.message)
        self.assertIn("VALIDATION_REQUIRED", item.message)
        self.assertIn("'agy-switch list --quota'", item.message)
        self.assertNotIn("agy-switch login verify-acc", item.message)
        out = format_diagnostic_report(report)
        self.assertNotIn("agy-switch login verify-acc", out)
        self.assertNotIn("agy-switch login <alias>", out)
        self.assertIn("agy-switch list --quota", out)

    def test_verify_standby_warn(self) -> None:
        """[DOCTOR-VERIFY-002] Standby VALIDATION_REQUIRED quarantine warns with list --quota advice."""
        self._setup_pristine_environment()
        self._add_account("verify-acc")
        self._quarantine({"verify-acc": self._err("VALIDATION_REQUIRED")})
        report = self.engine.run_diagnostics()
        item = self._token_item(report)
        self.assertEqual(item.status, "WARN")
        self.assertFalse(item.can_fix)
        self.assertEqual(report.exit_code, 1)
        self.assertIn("'verify-acc'", item.message)
        self.assertIn("VALIDATION_REQUIRED", item.message)
        self.assertIn("'agy-switch list --quota'", item.message)
        self.assertNotIn("agy-switch login", item.message)
        out = format_diagnostic_report(report)
        self.assertNotIn("agy-switch login", out)

    def test_verify_unexpected_reason_falls_back_to_login(self) -> None:
        """[DOCTOR-VERIFY-ERR-001] Non-string/unexpected error_reason falls back to login advice."""
        for reason in (12345, None, "OTHER"):
            with self.subTest(reason=reason):
                shutil.rmtree(self.vault_dir, ignore_errors=True)
                self._setup_pristine_environment()
                self._add_account("standby-acc")
                self._quarantine({"standby-acc": self._err(reason)})
                report = self.engine.run_diagnostics()
                item = self._token_item(report)
                self.assertEqual(item.status, "WARN")
                self.assertIn("'agy-switch login standby-acc'", item.message)
                self.assertNotIn("list --quota", item.message)
                self.assertIn("agy-switch login standby-acc", format_diagnostic_report(report))

    def test_verify_mixed_standby_separates_advice(self) -> None:
        """[DOCTOR-VERIFY-EDGE-001] Mixed standby quarantine separates verify and login advice."""
        self._setup_pristine_environment()
        self._add_account("verify-acc")
        self._add_account("revoked-acc")
        self._quarantine(
            {
                "verify-acc": self._err("VALIDATION_REQUIRED"),
                "revoked-acc": {"timestamp": 1.0, "error": "invalid_grant", "error_type": "auth"},
            }
        )
        report = self.engine.run_diagnostics()
        item = self._token_item(report)
        self.assertEqual(item.status, "WARN")
        self.assertEqual(report.exit_code, 1)
        self.assertIn("'agy-switch list --quota'", item.message)
        self.assertIn("'agy-switch login revoked-acc'", item.message)
        self.assertNotIn("agy-switch login verify-acc", item.message)
        out = format_diagnostic_report(report)
        self.assertIn("agy-switch list --quota", out)
        self.assertIn("agy-switch login revoked-acc", out)
        self.assertNotIn("agy-switch login verify-acc", out)
        self.assertNotIn("agy-switch login <alias>", out)


if __name__ == "__main__":
    unittest.main()
