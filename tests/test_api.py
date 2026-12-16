"""Unit and integration tests for In-Process SDK Facade (scripts/agy_switcher/api.py).

Contracts & Specifications:
- .scratch/packaging-and-sdk/spec.md#L220-L245
- .scratch/packaging-and-sdk/issues/02-sdk-models-and-active-account-facade.md
"""

from __future__ import annotations

import base64
import errno
import io
import json
import os
from pathlib import Path
import signal
import stat
import sys
import tempfile
from typing import Any
import unittest
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from agy_switcher.exceptions import AccountNotFoundError, ActiveTurnRunningError, AgySwitchError, InvalidTokenError
from agy_switcher.models import AccountInfo, RotationResult, FleetQuotaSummary
from agy_switcher.security import extract_email_from_jwt
from agy_switcher.vault import AgySwitchEngine
import agy_switcher.api as api


def create_sample_token(email: str = "test@example.com") -> dict[str, Any]:
    """Creates a valid sample OAuth token dict for testing."""
    payload = json.dumps({"email": email, "sub": "12345", "aud": "test_aud"}).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload).decode("utf-8").rstrip("=")
    return {
        "token": {
            "access_token": f"ya29.sample_access_token_for_{email}",
            "token_type": "Bearer",
            "refresh_token": f"1//sample_refresh_token_for_{email}",
            "expiry": "2026-09-30T12:00:00Z",
        },
        "auth_method": "oauth",
        "id_token": f"header.{payload_b64}.signature",
    }


class TestSDKFacade(unittest.TestCase):
    """Tests for in-process SDK facade functions and models."""

    def setUp(self) -> None:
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

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_get_active_account_populated(self) -> None:
        """[REQ-2-SCN-001] GIVEN configured active account acc1, get_active_account returns populated AccountInfo."""
        acc1_dir = self.engine.accounts_dir / "acc1"
        acc1_dir.mkdir(parents=True, exist_ok=True)
        acc1_token = acc1_dir / "token.json"
        acc1_token.write_text(json.dumps(create_sample_token("acc1@example.com")), encoding="utf-8")

        acc2_dir = self.engine.accounts_dir / "acc2"
        acc2_dir.mkdir(parents=True, exist_ok=True)
        acc2_token = acc2_dir / "token.json"
        acc2_token.write_text(json.dumps(create_sample_token("acc2@example.com")), encoding="utf-8")

        self.engine.set_active_name("acc1")

        account_info = api.get_active_account(engine=self.engine)

        self.assertIsInstance(account_info, AccountInfo)
        self.assertEqual(account_info.name, "acc1")
        self.assertEqual(account_info.email, "acc1@example.com")
        self.assertTrue(account_info.is_active)
        self.assertEqual(account_info.status, "active")
        self.assertIsNotNone(account_info.token_path)
        assert account_info.token_path is not None
        self.assertEqual(Path(account_info.token_path), acc1_token)

        data = account_info.to_dict()
        self.assertEqual(data["name"], "acc1")
        self.assertEqual(data["email"], "acc1@example.com")
        self.assertTrue(data["is_active"])
        self.assertEqual(data["status"], "active")
        self.assertEqual(data["token_path"], str(acc1_token))

    def test_get_active_account_empty_vault(self) -> None:
        """[REQ-2-SCN-002] GIVEN an empty vault with no active account, get_active_account returns is_active=False."""
        account_info = api.get_active_account(engine=self.engine)

        self.assertIsInstance(account_info, AccountInfo)
        self.assertFalse(account_info.is_active)
        self.assertEqual(account_info.name, "")
        self.assertIsNone(account_info.email)
        self.assertEqual(account_info.status, "none")
        self.assertIsNone(account_info.token_path)

        data = account_info.to_dict()
        self.assertFalse(data["is_active"])
        self.assertEqual(data["name"], "")
        self.assertIsNone(data["email"])
        self.assertEqual(data["status"], "none")

    def test_get_active_account_dangling_pointer(self) -> None:
        """[REQ-2-EDGE-001] Dangling active pointer file resolved safely."""
        self.engine.set_active_name("deleted_acc")

        account_info = api.get_active_account(engine=self.engine)

        self.assertIsInstance(account_info, AccountInfo)
        self.assertFalse(account_info.is_active)
        self.assertEqual(account_info.name, "")
        self.assertIsNone(account_info.email)
        self.assertEqual(account_info.status, "none")

    def test_get_active_account_corrupt_token(self) -> None:
        """[REQ-2-ERR-003] Corrupt token file does not raise unhandled JSONDecodeError."""
        corrupt_dir = self.engine.accounts_dir / "corrupt_acc"
        corrupt_dir.mkdir(parents=True, exist_ok=True)
        corrupt_token = corrupt_dir / "token.json"
        corrupt_token.write_text("{malformed: json invalid binary \x00\xff", encoding="utf-8")

        self.engine.set_active_name("corrupt_acc")

        account_info = api.get_active_account(engine=self.engine)

        self.assertIsInstance(account_info, AccountInfo)
        self.assertEqual(account_info.name, "corrupt_acc")
        self.assertFalse(account_info.is_active)
        self.assertEqual(account_info.status, "corrupt")
        self.assertIsNone(account_info.email)

    def test_get_active_account_default_engine(self) -> None:
        """api.get_active_account uses default AgySwitchEngine when none provided."""
        with patch("agy_switcher.api.AgySwitchEngine", return_value=self.engine):
            self.engine.set_active_name("")
            account_info = api.get_active_account()
            self.assertIsInstance(account_info, AccountInfo)
            self.assertFalse(account_info.is_active)

    def test_get_active_account_whitespace_padding(self) -> None:
        """Active account file with leading/trailing whitespace resolves to trimmed account."""
        acc_dir = self.engine.accounts_dir / "spaced_acc"
        acc_dir.mkdir(parents=True, exist_ok=True)
        token_file = acc_dir / "token.json"
        token_file.write_text(json.dumps(create_sample_token("spaced@example.com")), encoding="utf-8")

        self.engine.active_file.write_text("   spaced_acc \n\t", encoding="utf-8")

        account_info = api.get_active_account(engine=self.engine)
        self.assertEqual(account_info.name, "spaced_acc")
        self.assertEqual(account_info.email, "spaced@example.com")
        self.assertTrue(account_info.is_active)
        self.assertEqual(account_info.status, "active")

    def test_get_active_account_path_traversal_dotdot(self) -> None:
        """Active file containing '..' is rejected as invalid rather than escaping vault."""
        self.engine.active_file.write_text("..\n", encoding="utf-8")

        account_info = api.get_active_account(engine=self.engine)
        self.assertFalse(account_info.is_active)
        self.assertEqual(account_info.name, "")
        self.assertIsNone(account_info.email)
        self.assertEqual(account_info.status, "none")
        self.assertIsNone(account_info.token_path)

    def test_get_active_account_path_traversal_subpath(self) -> None:
        """Active file containing directory separators or relative escape is rejected."""
        self.engine.active_file.write_text("../../etc\n", encoding="utf-8")

        account_info = api.get_active_account(engine=self.engine)
        self.assertFalse(account_info.is_active)
        self.assertEqual(account_info.name, "")
        self.assertIsNone(account_info.email)
        self.assertEqual(account_info.status, "none")

        self.engine.active_file.write_text("acc/sub\n", encoding="utf-8")
        account_info_sub = api.get_active_account(engine=self.engine)
        self.assertFalse(account_info_sub.is_active)
        self.assertEqual(account_info_sub.name, "")

    def test_get_active_account_missing_token_file(self) -> None:
        """Account folder exists in vault but token.json is absent, reporting corrupt."""
        acc_dir = self.engine.accounts_dir / "no_token_acc"
        acc_dir.mkdir(parents=True, exist_ok=True)
        self.engine.set_active_name("no_token_acc")

        account_info = api.get_active_account(engine=self.engine)
        self.assertEqual(account_info.name, "no_token_acc")
        self.assertFalse(account_info.is_active)
        self.assertEqual(account_info.status, "corrupt")
        self.assertIsNone(account_info.email)
        self.assertEqual(Path(account_info.token_path), acc_dir / "token.json")  # type: ignore[arg-type]

    def test_get_active_account_token_is_directory(self) -> None:
        """token.json path is a directory instead of a regular file."""
        acc_dir = self.engine.accounts_dir / "dir_token_acc"
        acc_dir.mkdir(parents=True, exist_ok=True)
        (acc_dir / "token.json").mkdir(parents=True, exist_ok=True)
        self.engine.set_active_name("dir_token_acc")

        account_info = api.get_active_account(engine=self.engine)
        self.assertEqual(account_info.name, "dir_token_acc")
        self.assertFalse(account_info.is_active)
        self.assertEqual(account_info.status, "corrupt")

    def test_get_active_account_token_missing_required_keys(self) -> None:
        """token.json contains valid JSON but fails token schema validation."""
        acc_dir = self.engine.accounts_dir / "partial_acc"
        acc_dir.mkdir(parents=True, exist_ok=True)
        (acc_dir / "token.json").write_text(json.dumps({"token": {"access_token": "foo"}}), encoding="utf-8")
        self.engine.set_active_name("partial_acc")

        account_info = api.get_active_account(engine=self.engine)
        self.assertEqual(account_info.name, "partial_acc")
        self.assertFalse(account_info.is_active)
        self.assertEqual(account_info.status, "corrupt")

    def test_get_active_account_jwt_without_email_claim(self) -> None:
        """Valid token dict and id_token JWT with no email claim yields email=None."""
        acc_dir = self.engine.accounts_dir / "no_email_acc"
        acc_dir.mkdir(parents=True, exist_ok=True)

        payload = json.dumps({"sub": "no_email_user", "aud": "test_aud"}).encode("utf-8")
        payload_b64 = base64.urlsafe_b64encode(payload).decode("utf-8").rstrip("=")
        token_data = {
            "token": {
                "access_token": "ya29.sample_token",
                "token_type": "Bearer",
                "refresh_token": "1//sample_refresh",
                "expiry": "2026-09-30T12:00:00Z",
            },
            "auth_method": "oauth",
            "id_token": f"header.{payload_b64}.signature",
        }
        (acc_dir / "token.json").write_text(json.dumps(token_data), encoding="utf-8")
        self.engine.set_active_name("no_email_acc")

        account_info = api.get_active_account(engine=self.engine)
        self.assertEqual(account_info.name, "no_email_acc")
        self.assertTrue(account_info.is_active)
        self.assertEqual(account_info.status, "active")
        self.assertIsNone(account_info.email)

    def test_get_active_account_list_accounts_and_get_accounts_with_id_token_email(self) -> None:
        """[IDENTITY-EDGE-001] SDK read surfaces resolve id_token_email and report status='active'."""
        work_dir = self.engine.accounts_dir / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        work_token = work_dir / "token.json"
        work_payload: dict[str, Any] = {
            "token": {
                "access_token": "ya29.work_access",
                "token_type": "Bearer",
                "refresh_token": "1//work_refresh",
                "expiry": "2026-09-30T12:00:00Z",
            },
            "auth_method": "oauth",
            "id_token_email": "work@example.com",
        }
        work_token.write_text(json.dumps(work_payload), encoding="utf-8")

        personal_dir = self.engine.accounts_dir / "personal"
        personal_dir.mkdir(parents=True, exist_ok=True)
        personal_token = personal_dir / "token.json"
        personal_payload: dict[str, Any] = {
            "token": {
                "access_token": "ya29.personal_access",
                "token_type": "Bearer",
                "refresh_token": "1//personal_refresh",
                "expiry": "2026-09-30T12:00:00Z",
            },
            "auth_method": "oauth",
            "id_token": "",
            "id_token_email": "  personal@example.com  ",
        }
        personal_token.write_text(json.dumps(personal_payload), encoding="utf-8")

        jwt_dir = self.engine.accounts_dir / "both"
        jwt_dir.mkdir(parents=True, exist_ok=True)
        both_payload = create_sample_token("jwt@example.com")
        both_payload["id_token_email"] = "legacy@example.com"
        (jwt_dir / "token.json").write_text(json.dumps(both_payload), encoding="utf-8")

        self.engine.set_active_name("work")

        active_info = api.get_active_account(engine=self.engine)
        self.assertEqual(active_info.name, "work")
        self.assertEqual(active_info.email, "work@example.com")
        self.assertTrue(active_info.is_active)
        self.assertEqual(active_info.status, "active")
        self.assertEqual(Path(active_info.token_path), work_token)  # type: ignore[arg-type]

        listed = api.list_accounts(engine=self.engine)
        self.assertEqual(listed["active"], "work")
        accounts_list = listed["accounts"]
        assert isinstance(accounts_list, list)
        by_name = {entry["name"]: entry for entry in accounts_list}
        self.assertEqual(by_name["work"]["email"], "work@example.com")
        self.assertTrue(by_name["work"]["valid"])
        self.assertTrue(by_name["work"]["is_active"])
        self.assertEqual(by_name["personal"]["email"], "personal@example.com")
        self.assertTrue(by_name["personal"]["valid"])
        self.assertFalse(by_name["personal"]["is_active"])
        self.assertEqual(by_name["both"]["email"], "jwt@example.com")

        acc_infos = api.get_accounts(engine=self.engine)
        info_by_name = {acc.name: acc for acc in acc_infos}
        self.assertEqual(info_by_name["work"].email, "work@example.com")
        self.assertTrue(info_by_name["work"].is_active)
        self.assertEqual(info_by_name["work"].status, "active")
        self.assertEqual(info_by_name["personal"].email, "personal@example.com")
        self.assertFalse(info_by_name["personal"].is_active)
        self.assertEqual(info_by_name["personal"].status, "standby")
        self.assertEqual(info_by_name["both"].email, "jwt@example.com")

        # Whitespace-only id_token_email with id_token=None keeps status='active' and email=None
        ws_dir = self.engine.accounts_dir / "ws_only"
        ws_dir.mkdir(parents=True, exist_ok=True)
        ws_payload: dict[str, Any] = {
            "token": {
                "access_token": "ya29.ws_access",
                "token_type": "Bearer",
                "refresh_token": "1//ws_refresh",
                "expiry": "2026-09-30T12:00:00Z",
            },
            "auth_method": "oauth",
            "id_token": None,
            "id_token_email": "   ",
        }
        (ws_dir / "token.json").write_text(json.dumps(ws_payload), encoding="utf-8")
        self.engine.set_active_name("ws_only")
        ws_info = api.get_active_account(engine=self.engine)
        self.assertEqual(ws_info.status, "active")
        self.assertTrue(ws_info.is_active)
        self.assertIsNone(ws_info.email)

        # Corrupt entry reported by list_accounts is surfaced as status='corrupt' in get_accounts
        bad_dir = self.engine.accounts_dir / "broken"
        bad_dir.mkdir(parents=True, exist_ok=True)
        (bad_dir / "token.json").write_text("{corrupt", encoding="utf-8")
        self.engine.set_active_name("broken")
        broken_by_name = {acc.name: acc for acc in api.get_accounts(engine=self.engine)}
        self.assertEqual(broken_by_name["broken"].status, "corrupt")
        self.assertFalse(broken_by_name["broken"].is_active)
        self.assertIsNone(broken_by_name["broken"].email)

    def test_get_active_account_list_accounts_and_get_accounts_id_token_email_edge_cases(self) -> None:
        """Edge cases: non-string/whitespace id_token_email, JWT without email, malformed JWT, and switch_account."""
        # 1. Non-string id_token_email without id_token remains valid/active with email=None
        non_str_dir = self.engine.accounts_dir / "non_str"
        non_str_dir.mkdir(parents=True, exist_ok=True)
        non_str_payload: dict[str, Any] = {
            "token": {
                "access_token": "ya29.non_str",
                "token_type": "Bearer",
                "refresh_token": "1//non_str",
                "expiry": "2026-09-30T12:00:00Z",
            },
            "auth_method": "oauth",
            "id_token_email": 12345,
        }
        (non_str_dir / "token.json").write_text(json.dumps(non_str_payload), encoding="utf-8")

        # 2. Standby whitespace-only id_token_email yields valid=True, status='standby', email=None
        ws_standby_dir = self.engine.accounts_dir / "ws_standby"
        ws_standby_dir.mkdir(parents=True, exist_ok=True)
        ws_standby_payload: dict[str, Any] = {
            "token": {
                "access_token": "ya29.ws_standby",
                "token_type": "Bearer",
                "refresh_token": "1//ws_standby",
                "expiry": "2026-09-30T12:00:00Z",
            },
            "auth_method": "oauth",
            "id_token_email": "   ",
        }
        (ws_standby_dir / "token.json").write_text(json.dumps(ws_standby_payload), encoding="utf-8")

        # 3. Valid id_token JWT lacking email claim falls back to id_token_email
        no_claim_b64 = base64.urlsafe_b64encode(json.dumps({"sub": "u1"}).encode("utf-8")).decode("utf-8").rstrip("=")
        jwt_fallback_dir = self.engine.accounts_dir / "jwt_fallback"
        jwt_fallback_dir.mkdir(parents=True, exist_ok=True)
        jwt_fallback_payload: dict[str, Any] = {
            "token": {
                "access_token": "ya29.jwt_fb",
                "token_type": "Bearer",
                "refresh_token": "1//jwt_fb",
                "expiry": "2026-09-30T12:00:00Z",
            },
            "auth_method": "oauth",
            "id_token": f"header.{no_claim_b64}.sig",
            "id_token_email": "fallback@example.com",
        }
        (jwt_fallback_dir / "token.json").write_text(json.dumps(jwt_fallback_payload), encoding="utf-8")

        # 4. Malformed id_token with non-string id_token_email is corrupt across all SDK surfaces
        bad_jwt_dir = self.engine.accounts_dir / "bad_jwt"
        bad_jwt_dir.mkdir(parents=True, exist_ok=True)
        bad_jwt_payload: dict[str, Any] = {
            "token": {
                "access_token": "ya29.bad_jwt",
                "token_type": "Bearer",
                "refresh_token": "1//bad_jwt",
                "expiry": "2026-09-30T12:00:00Z",
            },
            "auth_method": "oauth",
            "id_token": "not.a.valid.jwt",
            "id_token_email": 12345,
        }
        (bad_jwt_dir / "token.json").write_text(json.dumps(bad_jwt_payload), encoding="utf-8")

        self.engine.set_active_name("non_str")
        active_non_str = api.get_active_account(engine=self.engine)
        self.assertEqual(active_non_str.status, "active")
        self.assertTrue(active_non_str.is_active)
        self.assertIsNone(active_non_str.email)

        listed = api.list_accounts(engine=self.engine)
        accounts_list = listed["accounts"]
        assert isinstance(accounts_list, list)
        listed_by_name = {entry["name"]: entry for entry in accounts_list}
        self.assertIsNone(listed_by_name["non_str"]["email"])
        self.assertTrue(listed_by_name["non_str"]["valid"])
        self.assertIsNone(listed_by_name["ws_standby"]["email"])
        self.assertTrue(listed_by_name["ws_standby"]["valid"])
        self.assertEqual(listed_by_name["jwt_fallback"]["email"], "fallback@example.com")
        self.assertFalse(listed_by_name["bad_jwt"]["valid"])
        self.assertIsNone(listed_by_name["bad_jwt"]["email"])

        by_name = {acc.name: acc for acc in api.get_accounts(engine=self.engine)}
        self.assertEqual(by_name["non_str"].status, "active")
        self.assertIsNone(by_name["non_str"].email)
        self.assertEqual(by_name["ws_standby"].status, "standby")
        self.assertIsNone(by_name["ws_standby"].email)
        self.assertEqual(by_name["jwt_fallback"].status, "standby")
        self.assertEqual(by_name["jwt_fallback"].email, "fallback@example.com")
        self.assertEqual(by_name["bad_jwt"].status, "corrupt")
        self.assertFalse(by_name["bad_jwt"].is_active)
        self.assertIsNone(by_name["bad_jwt"].email)

        self.engine.set_active_name("bad_jwt")
        active_bad = api.get_active_account(engine=self.engine)
        self.assertEqual(active_bad.status, "corrupt")
        self.assertFalse(active_bad.is_active)
        self.assertIsNone(active_bad.email)

        # switch_account preserves id_token_email in dual targets and get_active_account resolves fallback
        self.assertTrue(api.switch_account("jwt_fallback", reload_server=False, engine=self.engine))
        active_fb = api.get_active_account(engine=self.engine)
        self.assertEqual(active_fb.status, "active")
        self.assertEqual(active_fb.email, "fallback@example.com")
        for target_file in (self.engine.desktop_token_file, self.engine.cli_token_file):
            loaded = json.loads(target_file.read_text(encoding="utf-8"))
            self.assertEqual(loaded.get("id_token_email"), "fallback@example.com")

        # Mocked corrupt entry with stale id_token_email still returns email=None in get_accounts()
        mock_engine = MagicMock()
        mock_engine.list_accounts.return_value = {
            "active": "stale_corrupt",
            "accounts": [
                {
                    "name": "stale_corrupt",
                    "email": "stale@example.com",
                    "id_token_email": "stale@example.com",
                    "valid": False,
                    "is_active": True,
                }
            ],
        }
        mocked_accounts = api.get_accounts(engine=mock_engine)
        self.assertEqual(len(mocked_accounts), 1)
        self.assertEqual(mocked_accounts[0].status, "corrupt")
        self.assertFalse(mocked_accounts[0].is_active)
        self.assertIsNone(mocked_accounts[0].email)

    def test_get_active_account_engine_exception_leak_protection(self) -> None:
        """Underlying engine failure does not leak unhandled exceptions to caller."""
        with patch.object(self.engine, "get_active_name", side_effect=OSError("Hardware I/O error")):
            account_info = api.get_active_account(engine=self.engine)
            self.assertFalse(account_info.is_active)
            self.assertEqual(account_info.name, "")
            self.assertEqual(account_info.status, "none")

    def test_auto_rotate_on_exhaustion_success_disk_only_swap(self) -> None:
        """[REQ-2-SCN-003] auto_rotate_on_exhaustion executes Disk-Only Swap without restarting server."""
        acc1_dir = self.engine.accounts_dir / "acc1"
        acc1_dir.mkdir(parents=True, exist_ok=True)
        acc1_token = acc1_dir / "token.json"
        acc1_token_data = create_sample_token("acc1@example.com")
        acc1_token.write_text(json.dumps(acc1_token_data), encoding="utf-8")

        acc2_dir = self.engine.accounts_dir / "acc2"
        acc2_dir.mkdir(parents=True, exist_ok=True)
        acc2_token = acc2_dir / "token.json"
        acc2_token_data = create_sample_token("acc2@example.com")
        acc2_token.write_text(json.dumps(acc2_token_data), encoding="utf-8")

        self.engine.set_active_name("acc1")

        presence_lock = self.gemini_dir / "antigravity" / "presence" / "active-turn.lock"
        presence_lock.parent.mkdir(parents=True, exist_ok=True)
        presence_lock.write_text("active-turn-12345\n", encoding="utf-8")

        cache_data = {
            "timestamp": 1700000000,
            "accounts": {
                "acc1": {"gemini": {"quota": 0, "reset_time": 1700003600}},
                "acc2": {"gemini": {"quota": 80, "reset_time": 1700003600}},
            },
        }
        self.engine.cache_file.write_text(json.dumps(cache_data), encoding="utf-8")

        with patch.object(self.engine, "restart_language_server") as mock_restart:
            result = api.auto_rotate_on_exhaustion(model="gemini", reload_server=False, engine=self.engine)
            mock_restart.assert_not_called()

        self.assertTrue(result.success)
        self.assertEqual(result.previous_account, "acc1")
        self.assertEqual(result.new_account, "acc2")
        self.assertEqual(result.active_account, "acc2")
        self.assertEqual(result.model, "gemini")
        self.assertFalse(result.reloaded_server)
        self.assertEqual(result.quota_remaining, 0.8)

        self.assertEqual(self.engine.get_active_name(), "acc2")

        cli_token = json.loads(self.engine.cli_token_file.read_text(encoding="utf-8"))
        self.assertEqual(cli_token["token"]["access_token"], acc2_token_data["token"]["access_token"])

        desktop_token = json.loads(self.engine.desktop_token_file.read_text(encoding="utf-8"))
        self.assertEqual(desktop_token["token"]["access_token"], acc2_token_data["token"]["access_token"])

    def test_auto_rotate_on_exhaustion_all_exhausted(self) -> None:
        """[REQ-2-SCN-004] auto_rotate_on_exhaustion returns success=False when all accounts have 0% quota."""
        acc1_dir = self.engine.accounts_dir / "acc1"
        acc1_dir.mkdir(parents=True, exist_ok=True)
        (acc1_dir / "token.json").write_text(json.dumps(create_sample_token("acc1@example.com")), encoding="utf-8")

        acc2_dir = self.engine.accounts_dir / "acc2"
        acc2_dir.mkdir(parents=True, exist_ok=True)
        (acc2_dir / "token.json").write_text(json.dumps(create_sample_token("acc2@example.com")), encoding="utf-8")

        self.engine.set_active_name("acc1")

        cache_data = {
            "timestamp": 1700000000,
            "accounts": {
                "acc1": {"gemini": {"quota": 0, "reset_time": 1700003600}},
                "acc2": {"gemini": {"quota": 0, "reset_time": 1700003600}},
            },
        }
        self.engine.cache_file.write_text(json.dumps(cache_data), encoding="utf-8")

        result = api.auto_rotate_on_exhaustion(model="gemini", engine=self.engine)

        self.assertFalse(result.success)
        self.assertIsNone(result.new_account)
        self.assertIn("All accounts exhausted for model 'gemini'", result.message)
        self.assertEqual(self.engine.get_active_name(), "acc1")

    def test_auto_rotate_rejects_non_gemini(self) -> None:
        """[FAILOVER-ERR-004] Invoking auto_rotate_on_exhaustion with non-Gemini model raises AgySwitchError."""
        acc1_dir = self.engine.accounts_dir / "acc1"
        acc1_dir.mkdir(parents=True, exist_ok=True)
        acc1_token = acc1_dir / "token.json"
        acc1_token_data = create_sample_token("acc1@example.com")
        acc1_token.write_text(json.dumps(acc1_token_data), encoding="utf-8")
        self.engine.set_active_name("acc1")

        active_before = self.engine.get_active_name()
        token_before = acc1_token.read_text(encoding="utf-8")

        for non_gemini in ["claude", "CLAUDE", "claude-3-5-sonnet", "anthropic", "  claude-3-5-sonnet  "]:
            with self.assertRaises(AgySwitchError) as ctx:
                api.auto_rotate_on_exhaustion(model=non_gemini, engine=self.engine)

            err_msg = str(ctx.exception).lower()
            self.assertTrue("retired" in err_msg or "strictly 'gemini'" in err_msg or "unsupported" in err_msg)
            self.assertEqual(self.engine.get_active_name(), active_before)
            self.assertEqual(acc1_token.read_text(encoding="utf-8"), token_before)

    def test_auto_rotate_on_exhaustion_unsupported_model(self) -> None:
        """[REQ-2-ERR-004] auto_rotate_on_exhaustion handles unsupported model gracefully."""
        result = api.auto_rotate_on_exhaustion(model="unsupported-xyz-99", engine=self.engine)

        self.assertFalse(result.success)
        self.assertIsNone(result.previous_account)
        self.assertIsNone(result.new_account)
        self.assertEqual(result.model, "unsupported-xyz-99")
        self.assertIn("Unsupported model family 'unsupported-xyz-99'", result.message)

    def test_auto_rotate_on_exhaustion_default_parameters(self) -> None:
        """auto_rotate_on_exhaustion defaults to model='gemini' and reload_server=False."""
        acc1_dir = self.engine.accounts_dir / "acc1"
        acc1_dir.mkdir(parents=True, exist_ok=True)
        (acc1_dir / "token.json").write_text(json.dumps(create_sample_token("acc1@example.com")), encoding="utf-8")

        acc2_dir = self.engine.accounts_dir / "acc2"
        acc2_dir.mkdir(parents=True, exist_ok=True)
        (acc2_dir / "token.json").write_text(json.dumps(create_sample_token("acc2@example.com")), encoding="utf-8")

        self.engine.set_active_name("acc1")

        cache_data = {
            "timestamp": 1700000000,
            "accounts": {
                "acc1": {"gemini": {"quota": 0}},
                "acc2": {"gemini": {"quota": 90}},
            },
        }
        self.engine.cache_file.write_text(json.dumps(cache_data), encoding="utf-8")

        with patch.object(self.engine, "restart_language_server") as mock_restart:
            result = api.auto_rotate_on_exhaustion(engine=self.engine)
            mock_restart.assert_not_called()

        self.assertTrue(result.success)
        self.assertEqual(result.model, "gemini")
        self.assertEqual(result.new_account, "acc2")
        self.assertFalse(result.reloaded_server)

    def test_auto_rotate_on_exhaustion_reload_server_busy_preserves_disk_tokens(self) -> None:
        """reload_server=True during active turn aborts safely without mutating disk tokens."""
        acc1_dir = self.engine.accounts_dir / "acc1"
        acc1_dir.mkdir(parents=True, exist_ok=True)
        acc1_token = acc1_dir / "token.json"
        acc1_token_data = create_sample_token("acc1@example.com")
        acc1_token.write_text(json.dumps(acc1_token_data), encoding="utf-8")

        acc2_dir = self.engine.accounts_dir / "acc2"
        acc2_dir.mkdir(parents=True, exist_ok=True)
        (acc2_dir / "token.json").write_text(json.dumps(create_sample_token("acc2@example.com")), encoding="utf-8")

        self.engine.switch_tokens("acc1", restart_server=False)

        cache_data = {
            "timestamp": 1700000000,
            "accounts": {
                "acc1": {"gemini": {"quota": 0}},
                "acc2": {"gemini": {"quota": 90}},
            },
        }
        self.engine.cache_file.write_text(json.dumps(cache_data), encoding="utf-8")

        with patch.object(self.engine, "locate_language_server_pid", return_value=9999), \
             patch.object(self.engine, "is_server_busy", return_value=True), \
             patch.object(self.engine, "restart_language_server") as mock_restart:
            result = api.auto_rotate_on_exhaustion(model="gemini", reload_server=True, engine=self.engine)
            mock_restart.assert_not_called()

        self.assertFalse(result.success)
        self.assertIsNone(result.new_account)
        self.assertIn("busy processing an agent turn", result.message)
        self.assertEqual(self.engine.get_active_name(), "acc1")

        desktop_data = json.loads(self.engine.desktop_token_file.read_text(encoding="utf-8"))
        cli_data = json.loads(self.engine.cli_token_file.read_text(encoding="utf-8"))
        self.assertEqual(extract_email_from_jwt(desktop_data["id_token"]), "acc1@example.com")
        self.assertEqual(extract_email_from_jwt(cli_data["id_token"]), "acc1@example.com")

    def test_auto_rotate_on_exhaustion_reload_server_idle_reloads_successfully(self) -> None:
        """reload_server=True reloads language server when server is idle."""
        acc1_dir = self.engine.accounts_dir / "acc1"
        acc1_dir.mkdir(parents=True, exist_ok=True)
        (acc1_dir / "token.json").write_text(json.dumps(create_sample_token("acc1@example.com")), encoding="utf-8")

        acc2_dir = self.engine.accounts_dir / "acc2"
        acc2_dir.mkdir(parents=True, exist_ok=True)
        (acc2_dir / "token.json").write_text(json.dumps(create_sample_token("acc2@example.com")), encoding="utf-8")

        self.engine.switch_tokens("acc1", restart_server=False)

        cache_data = {
            "timestamp": 1700000000,
            "accounts": {
                "acc1": {"gemini": {"quota": 0}},
                "acc2": {"gemini": {"quota": 90}},
            },
        }
        self.engine.cache_file.write_text(json.dumps(cache_data), encoding="utf-8")

        with patch.object(self.engine, "locate_language_server_pid", return_value=8888), \
             patch.object(self.engine, "is_server_busy", return_value=False), \
             patch.object(self.engine, "restart_language_server", return_value=True) as mock_restart:
            result = api.auto_rotate_on_exhaustion(model="gemini", reload_server=True, engine=self.engine)
            mock_restart.assert_called_once_with(force=False)

        self.assertTrue(result.success)
        self.assertEqual(result.new_account, "acc2")
        self.assertTrue(result.reloaded_server)
        self.assertEqual(self.engine.get_active_name(), "acc2")

    def test_switch_account_default_disk_only_swap(self) -> None:
        """[REQ-2-SCN-006] Disk-Only Swap swaps tokens without checking language server or presence locks."""
        acc1_dir = self.engine.accounts_dir / "acc1"
        acc1_dir.mkdir(parents=True, exist_ok=True)
        acc1_token = acc1_dir / "token.json"
        acc1_token.write_text(json.dumps(create_sample_token("acc1@example.com")), encoding="utf-8")

        acc2_dir = self.engine.accounts_dir / "acc2"
        acc2_dir.mkdir(parents=True, exist_ok=True)
        acc2_token = acc2_dir / "token.json"
        acc2_token.write_text(json.dumps(create_sample_token("acc2@example.com")), encoding="utf-8")

        self.engine.switch_tokens("acc1", restart_server=False)
        self.assertEqual(self.engine.get_active_name(), "acc1")

        with patch.object(self.engine, "locate_language_server_pid") as mock_locate, \
             patch.object(self.engine, "is_server_busy") as mock_busy, \
             patch.object(self.engine, "restart_language_server") as mock_restart:
            res = api.switch_account("acc2", reload_server=False, engine=self.engine)

            self.assertTrue(res)
            self.assertEqual(self.engine.get_active_name(), "acc2")
            mock_locate.assert_not_called()
            mock_busy.assert_not_called()
            mock_restart.assert_not_called()

            desktop_data = json.loads(self.engine.desktop_token_file.read_text(encoding="utf-8"))
            cli_data = json.loads(self.engine.cli_token_file.read_text(encoding="utf-8"))
            self.assertEqual(extract_email_from_jwt(desktop_data["id_token"]), "acc2@example.com")
            self.assertEqual(extract_email_from_jwt(cli_data["id_token"]), "acc2@example.com")

    def test_switch_account_default_reload_server_arg_is_false(self) -> None:
        """switch_account defaults to reload_server=False when omitted."""
        acc1_dir = self.engine.accounts_dir / "acc1"
        acc1_dir.mkdir(parents=True, exist_ok=True)
        (acc1_dir / "token.json").write_text(json.dumps(create_sample_token("acc1@example.com")), encoding="utf-8")
        self.engine.set_active_name("acc1")

        acc2_dir = self.engine.accounts_dir / "acc2"
        acc2_dir.mkdir(parents=True, exist_ok=True)
        (acc2_dir / "token.json").write_text(json.dumps(create_sample_token("acc2@example.com")), encoding="utf-8")

        with patch.object(self.engine, "locate_language_server_pid") as mock_locate, \
             patch.object(self.engine, "is_server_busy") as mock_busy, \
             patch.object(self.engine, "restart_language_server") as mock_restart:
            res = api.switch_account("acc2", engine=self.engine)
            self.assertTrue(res)
            self.assertEqual(self.engine.get_active_name(), "acc2")
            mock_locate.assert_not_called()
            mock_busy.assert_not_called()
            mock_restart.assert_not_called()

    def _setup_idle_language_server(self, server_pid: int) -> None:
        pid_dir = self.proc_dir / str(server_pid)
        fd_dir = pid_dir / "fd"
        fd_dir.mkdir(parents=True, exist_ok=True)
        (pid_dir / "cmdline").write_bytes(b"/opt/antigravity/bin/language_server\x00--standalone\x00")
        (pid_dir / "stat").write_text(
            f"{server_pid} (language_server) S 1 {server_pid} 1 0 -1\n",
            encoding="utf-8",
        )

    def _register_primary_and_standby(self) -> None:
        for alias, email_addr in (
            ("primary-acc", "primary@example.com"),
            ("standby-acc", "standby@example.com"),
        ):
            acc_dir = self.engine.accounts_dir / alias
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(
                json.dumps(create_sample_token(email_addr)), encoding="utf-8"
            )
        self.engine.switch_tokens("primary-acc", restart_server=False)

    def _assert_live_tokens_email(self, expected_email: str) -> None:
        desktop_data = json.loads(self.engine.desktop_token_file.read_text(encoding="utf-8"))
        cli_data = json.loads(self.engine.cli_token_file.read_text(encoding="utf-8"))
        self.assertEqual(extract_email_from_jwt(desktop_data["id_token"]), expected_email)
        self.assertEqual(extract_email_from_jwt(cli_data["id_token"]), expected_email)

    def test_force_auth_decoupling_and_sdk_default_api_switch_account_zero_http_AUTH_GATE_004(self) -> None:
        """[AUTH-GATE-004] api.switch_account() defaults to verify_auth=False across Disk-Only Swap and reload_server=True with zero CloudCode HTTP calls."""
        self._register_primary_and_standby()
        server_pid = 49100
        self._setup_idle_language_server(server_pid)

        for label, call_kwargs, expect_restart in (
            ("explicit_disk_only_swap", {"reload_server": False}, False),
            ("default_reload_server_omitted", {}, False),
            ("explicit_reload_server_idle", {"reload_server": True}, True),
        ):
            with self.subTest(mode=label):
                self.engine.switch_tokens("primary-acc", restart_server=False)
                signals_sent: list[tuple[int, int]] = []
                terminated = False

                def fake_kill(pid: int, sig: int) -> None:
                    nonlocal terminated
                    if sig == 0:
                        if terminated:
                            raise ProcessLookupError()
                        return
                    signals_sent.append((pid, sig))
                    terminated = True

                with patch("urllib.request.urlopen", side_effect=AssertionError("Unexpected CloudCode HTTP request")) as mock_urlopen, \
                     patch("os.kill", side_effect=fake_kill):
                    res = api.switch_account("standby-acc", engine=self.engine, **call_kwargs)

                self.assertTrue(res)
                mock_urlopen.assert_not_called()
                expected_signals = [(server_pid, signal.SIGTERM)] if expect_restart else []
                self.assertEqual(signals_sent, expected_signals)
                self.assertEqual(self.engine.get_active_name(), "standby-acc")
                self._assert_live_tokens_email("standby@example.com")

    def test_force_auth_decoupling_and_sdk_default_engine_switch_tokens_zero_http_AUTH_GATE_004(self) -> None:
        """[AUTH-GATE-004] engine.switch_tokens('standby-acc') without verify_auth=True switches tokens and restarts idle server with zero CloudCode HTTP calls."""
        self._register_primary_and_standby()
        server_pid = 49101
        self._setup_idle_language_server(server_pid)
        signals_sent: list[tuple[int, int]] = []
        terminated = False

        def fake_kill(pid: int, sig: int) -> None:
            nonlocal terminated
            if sig == 0:
                if terminated:
                    raise ProcessLookupError()
                return
            signals_sent.append((pid, sig))
            terminated = True

        with patch("urllib.request.urlopen", side_effect=AssertionError("Unexpected CloudCode HTTP request")) as mock_urlopen, \
             patch("os.kill", side_effect=fake_kill):
            res = self.engine.switch_tokens("standby-acc")

        mock_urlopen.assert_not_called()
        self.assertEqual(res["active"], "standby-acc")
        self.assertEqual(res["email"], "standby@example.com")
        self.assertTrue(res["server_restarted"])
        self.assertEqual(self.engine.get_active_name(), "standby-acc")
        self.assertEqual(signals_sent, [(server_pid, signal.SIGTERM)])
        self._assert_live_tokens_email("standby@example.com")

    def test_switch_account_busy_server_raises_active_turn_running_error(self) -> None:
        """[REQ-2-ERR-001] reload_server=True raises ActiveTurnRunningError during active turn and preserves disk tokens."""
        acc1_dir = self.engine.accounts_dir / "acc1"
        acc1_dir.mkdir(parents=True, exist_ok=True)
        (acc1_dir / "token.json").write_text(json.dumps(create_sample_token("acc1@example.com")), encoding="utf-8")

        acc2_dir = self.engine.accounts_dir / "acc2"
        acc2_dir.mkdir(parents=True, exist_ok=True)
        (acc2_dir / "token.json").write_text(json.dumps(create_sample_token("acc2@example.com")), encoding="utf-8")

        self.engine.switch_tokens("acc1", restart_server=False)
        self.assertEqual(self.engine.get_active_name(), "acc1")

        with patch.object(self.engine, "locate_language_server_pid", return_value=9999), \
             patch.object(self.engine, "is_server_busy", return_value=True):
            with self.assertRaises(ActiveTurnRunningError):
                api.switch_account("acc2", reload_server=True, engine=self.engine)

            self.assertEqual(self.engine.get_active_name(), "acc1")
            desktop_data = json.loads(self.engine.desktop_token_file.read_text(encoding="utf-8"))
            cli_data = json.loads(self.engine.cli_token_file.read_text(encoding="utf-8"))
            self.assertEqual(extract_email_from_jwt(desktop_data["id_token"]), "acc1@example.com")
            self.assertEqual(extract_email_from_jwt(cli_data["id_token"]), "acc1@example.com")

    def test_switch_account_presence_lock_raises_active_turn_running_error(self) -> None:
        """[REQ-2-ERR-001] Open presence lock raises ActiveTurnRunningError when reload_server=True."""
        acc1_dir = self.engine.accounts_dir / "acc1"
        acc1_dir.mkdir(parents=True, exist_ok=True)
        (acc1_dir / "token.json").write_text(json.dumps(create_sample_token("acc1@example.com")), encoding="utf-8")

        acc2_dir = self.engine.accounts_dir / "acc2"
        acc2_dir.mkdir(parents=True, exist_ok=True)
        (acc2_dir / "token.json").write_text(json.dumps(create_sample_token("acc2@example.com")), encoding="utf-8")

        self.engine.switch_tokens("acc1", restart_server=False)

        presence_dir = self.gemini_dir / "antigravity" / "presence"
        presence_dir.mkdir(parents=True, exist_ok=True)
        lock_file = presence_dir / "session.lock"
        lock_file.touch()

        pid_dir = self.proc_dir / "7777" / "fd"
        pid_dir.mkdir(parents=True, exist_ok=True)
        (pid_dir / "1").symlink_to(lock_file)

        with self.assertRaises(ActiveTurnRunningError):
            api.switch_account("acc2", reload_server=True, engine=self.engine)

        self.assertEqual(self.engine.get_active_name(), "acc1")

    def test_switch_account_idle_server_reloads_successfully(self) -> None:
        """reload_server=True reloads language server when server is idle and swaps tokens."""
        acc1_dir = self.engine.accounts_dir / "acc1"
        acc1_dir.mkdir(parents=True, exist_ok=True)
        (acc1_dir / "token.json").write_text(json.dumps(create_sample_token("acc1@example.com")), encoding="utf-8")

        acc2_dir = self.engine.accounts_dir / "acc2"
        acc2_dir.mkdir(parents=True, exist_ok=True)
        (acc2_dir / "token.json").write_text(json.dumps(create_sample_token("acc2@example.com")), encoding="utf-8")

        self.engine.switch_tokens("acc1", restart_server=False)

        with patch.object(self.engine, "locate_language_server_pid", return_value=8888), \
             patch.object(self.engine, "is_server_busy", return_value=False), \
             patch.object(self.engine, "restart_language_server", return_value=True) as mock_restart:
            res = api.switch_account("acc2", reload_server=True, engine=self.engine)
            self.assertTrue(res)
            self.assertEqual(self.engine.get_active_name(), "acc2")
            mock_restart.assert_called_once_with(force=False)

    def test_switch_account_non_existent_account_raises_account_not_found(self) -> None:
        """[REQ-2-ERR-002] Non-existent account raises AccountNotFoundError with expected message."""
        with self.assertRaises(AccountNotFoundError) as ctx:
            api.switch_account("ghost", engine=self.engine)

        self.assertIn("Account 'ghost' not found in vault", str(ctx.exception))

    def test_switch_account_empty_or_invalid_name_raises_account_not_found(self) -> None:
        """Empty or whitespace name raises AccountNotFoundError."""
        with self.assertRaises(AccountNotFoundError):
            api.switch_account("", engine=self.engine)

    def test_switch_account_default_engine(self) -> None:
        """api.switch_account uses default AgySwitchEngine when none provided."""
        acc_dir = self.engine.accounts_dir / "default_eng_acc"
        acc_dir.mkdir(parents=True, exist_ok=True)
        (acc_dir / "token.json").write_text(json.dumps(create_sample_token("eng@example.com")), encoding="utf-8")

        with patch("agy_switcher.api.AgySwitchEngine", return_value=self.engine):
            res = api.switch_account("default_eng_acc")
            self.assertTrue(res)
            self.assertEqual(self.engine.get_active_name(), "default_eng_acc")

    def test_switch_account_non_existent_with_reload_server_true_and_busy_server(self) -> None:
        """Non-existent account raises AccountNotFoundError before turn busy checks."""
        with patch.object(self.engine, "locate_language_server_pid", return_value=9999), \
             patch.object(self.engine, "is_server_busy", return_value=True):
            with self.assertRaises(AccountNotFoundError) as ctx:
                api.switch_account("ghost", reload_server=True, engine=self.engine)
            self.assertIn("Account 'ghost' not found in vault", str(ctx.exception))

    def test_switch_account_path_traversal_rejected(self) -> None:
        """Path traversal target raises AccountNotFoundError without escaping vault."""
        with self.assertRaises(AccountNotFoundError):
            api.switch_account("../etc", engine=self.engine)
        with self.assertRaises(AccountNotFoundError):
            api.switch_account("..", engine=self.engine)

    def test_switch_account_corrupt_token_file(self) -> None:
        """Account folder with corrupt token.json raises InvalidTokenError."""
        bad_dir = self.engine.accounts_dir / "bad_token_acc"
        bad_dir.mkdir(parents=True, exist_ok=True)
        (bad_dir / "token.json").write_text("{malformed: json", encoding="utf-8")

        with self.assertRaises(InvalidTokenError):
            api.switch_account("bad_token_acc", engine=self.engine)

    def test_switch_account_reload_server_when_no_server_running(self) -> None:
        """reload_server=True succeeds and returns True when language server is not running."""
        acc_dir = self.engine.accounts_dir / "no_srv_acc"
        acc_dir.mkdir(parents=True, exist_ok=True)
        (acc_dir / "token.json").write_text(json.dumps(create_sample_token("nosrv@example.com")), encoding="utf-8")

        with patch.object(self.engine, "locate_language_server_pid", return_value=None), \
             patch.object(self.engine, "is_server_busy", return_value=False):
            res = api.switch_account("no_srv_acc", reload_server=True, engine=self.engine)
            self.assertTrue(res)
            self.assertEqual(self.engine.get_active_name(), "no_srv_acc")

    def test_get_fleet_quota_summary_populated(self) -> None:
        """[REQ-2-SCN-008] get_fleet_quota_summary returns populated FleetQuotaSummary with cached telemetry."""
        acc1_dir = self.engine.accounts_dir / "acc1"
        acc1_dir.mkdir(parents=True, exist_ok=True)
        (acc1_dir / "token.json").write_text(json.dumps(create_sample_token("acc1@example.com")), encoding="utf-8")

        acc2_dir = self.engine.accounts_dir / "acc2"
        acc2_dir.mkdir(parents=True, exist_ok=True)
        (acc2_dir / "token.json").write_text(json.dumps(create_sample_token("acc2@example.com")), encoding="utf-8")

        self.engine.set_active_name("acc1")

        cache_ts = 1700000000.0
        cache_data = {
            "timestamp": cache_ts,
            "accounts": {
                "acc1": {
                    "cached_at": cache_ts,
                    "gemini": {"quota": 80, "reset_time": 1700003600},
                    "claude": {"quota": 60, "reset_time": 1700003600},
                },
                "acc2": {
                    "cached_at": cache_ts,
                    "gemini": {"quota": 45, "reset_time": 1700003600},
                    "claude": {"quota": 90, "reset_time": 1700003600},
                },
            },
        }
        self.engine.cache_dir.mkdir(parents=True, exist_ok=True)
        self.engine.cache_file.write_text(json.dumps(cache_data), encoding="utf-8")

        summary = api.get_fleet_quota_summary(model="all", engine=self.engine)

        self.assertIsInstance(summary, FleetQuotaSummary)
        self.assertEqual(summary.total_accounts, 2)
        self.assertEqual(summary.active_account, "acc1")
        self.assertEqual(summary.model, "all")
        self.assertEqual(summary.timestamp, cache_ts)
        self.assertIn("acc1", summary.accounts)
        self.assertIn("acc2", summary.accounts)
        self.assertEqual(summary.accounts["acc1"]["gemini"]["quota"], 80)
        self.assertEqual(summary.accounts["acc2"]["claude"]["quota"], 90)

    def test_get_fleet_quota_summary_model_filtering(self) -> None:
        """[REQ-2-SCN-008] get_fleet_quota_summary with model='gemini' extracts gemini quota details."""
        acc1_dir = self.engine.accounts_dir / "acc1"
        acc1_dir.mkdir(parents=True, exist_ok=True)
        (acc1_dir / "token.json").write_text(json.dumps(create_sample_token("acc1@example.com")), encoding="utf-8")

        self.engine.set_active_name("acc1")

        cache_ts = 1700000500.0
        cache_data = {
            "timestamp": cache_ts,
            "accounts": {
                "acc1": {
                    "cached_at": cache_ts,
                    "gemini": {"quota": 75, "reset_time": 1700003600},
                    "claude": {"quota": 20, "reset_time": 1700003600},
                },
            },
        }
        self.engine.cache_dir.mkdir(parents=True, exist_ok=True)
        self.engine.cache_file.write_text(json.dumps(cache_data), encoding="utf-8")

        summary = api.get_fleet_quota_summary(model="gemini", engine=self.engine)

        self.assertIsInstance(summary, FleetQuotaSummary)
        self.assertEqual(summary.total_accounts, 1)
        self.assertEqual(summary.active_account, "acc1")
        self.assertEqual(summary.model, "gemini")
        self.assertEqual(summary.timestamp, cache_ts)
        self.assertIn("acc1", summary.accounts)
        # Verify both direct quota key and gemini container key are populated
        self.assertEqual(summary.accounts["acc1"]["quota"], 75)
        self.assertEqual(summary.accounts["acc1"]["gemini"]["quota"], 75)

    def test_get_fleet_quota_summary_gemini_exclusive(self) -> None:
        """[QUOTA-GEMINI-EDGE-002] & [QUOTA-GEMINI-EDGE-004] Fleet summary filtering and whitespace normalization.

        - [QUOTA-GEMINI-EDGE-004]: normalize_model_name normalizes '  GeMiNi-3.8-PrO  ' to 'gemini'.
        - [QUOTA-GEMINI-EDGE-002]: get_fleet_quota_summary(model='gemini') filters fleet balances
          strictly to Gemini model family across 3 registered accounts, stripping non-gemini data.
        """
        # [QUOTA-GEMINI-EDGE-004]: Verify normalize_model_name strips whitespace and mixed casing
        self.assertEqual(api.normalize_model_name("  GeMiNi-3.8-PrO  "), "gemini")
        self.assertEqual(api.normalize_model_name("   gemini   "), "gemini")
        self.assertEqual(api.normalize_model_name(" \t gemini-2.5-flash \n "), "gemini")

        # Setup 3 registered accounts in the vault
        for i in range(1, 4):
            acc_dir = self.engine.accounts_dir / f"acc{i}"
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(
                json.dumps(create_sample_token(f"acc{i}@example.com")),
                encoding="utf-8",
            )
        self.engine.set_active_name("acc1")

        # Populate cache with Gemini and legacy Claude entries for all 3 accounts
        cache_ts = 1700000500.0
        cache_data = {
            "timestamp": cache_ts,
            "accounts": {
                "acc1": {
                    "cached_at": cache_ts,
                    "gemini": {"quota": 85, "reset_time": cache_ts + 1800},
                    "claude": {"quota": 10, "reset_time": cache_ts + 3600},
                },
                "acc2": {
                    "cached_at": cache_ts,
                    "gemini": {"quota": 60, "reset_time": cache_ts + 3600},
                    "claude": {"quota": 40, "reset_time": cache_ts + 7200},
                },
                "acc3": {
                    "cached_at": cache_ts,
                    "gemini": {"quota": 100, "reset_time": cache_ts + 5400},
                    "claude": {"quota": 0, "reset_time": cache_ts + 1800},
                },
            },
        }
        self.engine.cache_dir.mkdir(parents=True, exist_ok=True)
        self.engine.cache_file.write_text(json.dumps(cache_data), encoding="utf-8")

        # [QUOTA-GEMINI-EDGE-002]: Invoke get_fleet_quota_summary with model="gemini"
        summary = api.get_fleet_quota_summary(model="gemini", engine=self.engine)

        self.assertIsInstance(summary, FleetQuotaSummary)
        self.assertEqual(summary.total_accounts, 3)
        self.assertEqual(summary.active_account, "acc1")
        self.assertEqual(summary.model, "gemini")
        self.assertEqual(summary.timestamp, cache_ts)
        self.assertEqual(len(summary.accounts), 3)

        expected_quotas = {"acc1": 85, "acc2": 60, "acc3": 100}
        for acc_name, expected_quota in expected_quotas.items():
            acc_data = summary.accounts[acc_name]
            self.assertIn("gemini", acc_data)
            gemini_data = acc_data["gemini"]
            self.assertIsInstance(gemini_data, dict)
            assert isinstance(gemini_data, dict)
            self.assertEqual(acc_data["quota"], expected_quota)
            self.assertEqual(gemini_data["quota"], expected_quota)
            self.assertIsNotNone(gemini_data.get("reset_time"))
            self.assertIsNotNone(gemini_data.get("remaining_minutes"))
            rem_m = gemini_data.get("remaining_minutes")
            self.assertIsInstance(rem_m, int)
            assert isinstance(rem_m, int)
            self.assertGreater(rem_m, 0)
            self.assertNotIn("claude", acc_data)

        # Also verify that whitespace-padded mixed-case model string resolves strictly to gemini
        summary_padded = api.get_fleet_quota_summary(model="  GeMiNi-3.8-PrO  ", engine=self.engine)
        self.assertEqual(summary_padded.model, "gemini")
        self.assertEqual(summary_padded.total_accounts, 3)
        for acc_name, expected_quota in expected_quotas.items():
            acc_data = summary_padded.accounts[acc_name]
            self.assertEqual(acc_data["quota"], expected_quota)
            self.assertNotIn("claude", acc_data)

    def test_get_fleet_quota_summary_network_outage_fallback(self) -> None:
        """[REQ-2-EDGE-002] Telemetry network outage falls back to cached quota with timestamp preserved."""
        acc1_dir = self.engine.accounts_dir / "acc1"
        acc1_dir.mkdir(parents=True, exist_ok=True)
        (acc1_dir / "token.json").write_text(json.dumps(create_sample_token("acc1@example.com")), encoding="utf-8")

        self.engine.set_active_name("acc1")

        cache_ts = 1699999999.0
        cache_data = {
            "timestamp": cache_ts,
            "accounts": {
                "acc1": {
                    "cached_at": cache_ts,
                    "gemini": {"quota": 65, "reset_time": 1700003600},
                },
            },
        }
        self.engine.cache_dir.mkdir(parents=True, exist_ok=True)
        self.engine.cache_file.write_text(json.dumps(cache_data), encoding="utf-8")

        import email.message
        import urllib.error
        hdrs = email.message.Message()
        with patch("urllib.request.urlopen", side_effect=urllib.error.HTTPError("https://daily-cloudcode-pa.googleapis.com", 503, "Service Unavailable", hdrs, None)):
            summary = api.get_fleet_quota_summary(model="gemini", engine=self.engine)

        self.assertIsInstance(summary, FleetQuotaSummary)
        self.assertEqual(summary.total_accounts, 1)
        self.assertEqual(summary.active_account, "acc1")
        self.assertEqual(summary.timestamp, cache_ts)
        self.assertEqual(summary.accounts["acc1"]["quota"], 65)

    def test_get_fleet_quota_summary_empty_vault_and_missing_cache(self) -> None:
        """get_fleet_quota_summary handles empty vault and missing cache file cleanly."""
        summary = api.get_fleet_quota_summary(engine=self.engine)
        self.assertIsInstance(summary, FleetQuotaSummary)
        self.assertEqual(summary.total_accounts, 0)
        self.assertIsNone(summary.active_account)
        self.assertEqual(summary.accounts, {})
        self.assertEqual(summary.model, "all")
        self.assertGreater(summary.timestamp, 0.0)

    def test_get_fleet_quota_summary_corrupted_cache(self) -> None:
        """get_fleet_quota_summary handles corrupted JSON cache without crashing."""
        acc1_dir = self.engine.accounts_dir / "acc1"
        acc1_dir.mkdir(parents=True, exist_ok=True)
        (acc1_dir / "token.json").write_text(json.dumps(create_sample_token("acc1@example.com")), encoding="utf-8")
        self.engine.set_active_name("acc1")

        self.engine.cache_dir.mkdir(parents=True, exist_ok=True)
        self.engine.cache_file.write_text("CORRUPTED NOT JSON {{{", encoding="utf-8")

        summary = api.get_fleet_quota_summary(engine=self.engine)
        self.assertIsInstance(summary, FleetQuotaSummary)
        self.assertEqual(summary.total_accounts, 1)
        self.assertEqual(summary.active_account, "acc1")
        self.assertEqual(summary.accounts, {"acc1": {}})
        self.assertGreater(summary.timestamp, 0.0)

    def test_get_fleet_quota_summary_dangling_active_pointer(self) -> None:
        """Dangling active pointer file resolved safely to active_account=None."""
        acc1_dir = self.engine.accounts_dir / "acc1"
        acc1_dir.mkdir(parents=True, exist_ok=True)
        (acc1_dir / "token.json").write_text(json.dumps(create_sample_token("acc1@example.com")), encoding="utf-8")

        self.engine.active_file.write_text("deleted_acc\n", encoding="utf-8")

        summary = api.get_fleet_quota_summary(engine=self.engine)
        self.assertIsNone(summary.active_account)
        self.assertEqual(summary.total_accounts, 1)

    def test_get_fleet_quota_summary_path_traversal_active_pointer(self) -> None:
        """Path traversal string in active file safely rejected to active_account=None."""
        self.engine.active_file.write_text("../../etc\n", encoding="utf-8")

        summary = api.get_fleet_quota_summary(engine=self.engine)
        self.assertIsNone(summary.active_account)

    def test_get_fleet_quota_summary_model_filtering_excludes_other_models(self) -> None:
        """Model filtering for claude does not leak gemini quota when claude is absent."""
        acc1_dir = self.engine.accounts_dir / "acc1"
        acc1_dir.mkdir(parents=True, exist_ok=True)
        (acc1_dir / "token.json").write_text(json.dumps(create_sample_token("acc1@example.com")), encoding="utf-8")

        cache_data = {
            "timestamp": 1700000000.0,
            "accounts": {
                "acc1": {
                    "cached_at": 1700000000.0,
                    "gemini": {"quota": 80, "reset_time": 1700003600},
                },
            },
        }
        self.engine.cache_dir.mkdir(parents=True, exist_ok=True)
        self.engine.cache_file.write_text(json.dumps(cache_data), encoding="utf-8")

        summary = api.get_fleet_quota_summary(model="claude", engine=self.engine)
        self.assertIn("acc1", summary.accounts)
        self.assertNotIn("gemini", summary.accounts["acc1"])
        self.assertNotIn("quota", summary.accounts["acc1"])
        self.assertEqual(summary.model, "claude")

    def test_get_fleet_quota_summary_per_account_cache_fallback(self) -> None:
        """Per-account directory last_known_quota.json is used when central cache is missing entry."""
        acc1_dir = self.engine.accounts_dir / "acc1"
        acc1_dir.mkdir(parents=True, exist_ok=True)
        (acc1_dir / "token.json").write_text(json.dumps(create_sample_token("acc1@example.com")), encoding="utf-8")

        per_acc_cache = acc1_dir / "last_known_quota.json"
        per_acc_cache.write_text(
            json.dumps({"gemini": {"quota": 95, "reset_time": 1700003600}}),
            encoding="utf-8",
        )

        summary = api.get_fleet_quota_summary(model="gemini", engine=self.engine)
        self.assertIn("acc1", summary.accounts)
        self.assertEqual(summary.accounts["acc1"]["gemini"]["quota"], 95)

    def test_get_fleet_quota_summary_cloudcode_raw_groups(self) -> None:
        """CloudCode raw groups schema parsed properly during model-filtered fleet summary."""
        acc1_dir = self.engine.accounts_dir / "acc1"
        acc1_dir.mkdir(parents=True, exist_ok=True)
        (acc1_dir / "token.json").write_text(json.dumps(create_sample_token("acc1@example.com")), encoding="utf-8")

        cache_data = {
            "timestamp": 1700000000.0,
            "accounts": {
                "acc1": {
                    "cached_at": 1700000000.0,
                    "groups": [
                        {
                            "displayName": "Gemini 1.5 Pro",
                            "buckets": [
                                {
                                    "remainingFraction": 0.65,
                                    "resetTime": "2026-11-06T12:00:00Z",
                                }
                            ],
                        }
                    ],
                },
            },
        }
        self.engine.cache_dir.mkdir(parents=True, exist_ok=True)
        self.engine.cache_file.write_text(json.dumps(cache_data), encoding="utf-8")

        summary = api.get_fleet_quota_summary(model="gemini", engine=self.engine)
        self.assertIn("acc1", summary.accounts)
        self.assertEqual(summary.accounts["acc1"]["quota"], 65)

    def test_get_fleet_quota_summary_empty_or_none_model_defaults_all(self) -> None:
        """None or whitespace model defaults cleanly to 'all'."""
        summary1 = api.get_fleet_quota_summary(model=None, engine=self.engine)  # type: ignore[arg-type]
        self.assertEqual(summary1.model, "all")

        summary2 = api.get_fleet_quota_summary(model="   ", engine=self.engine)
        self.assertEqual(summary2.model, "all")

    def test_get_fleet_quota_summary_nan_or_inf_timestamp_resilience(self) -> None:
        """NaN or infinite cache timestamp gracefully falls back to current POSIX time."""
        import math
        cache_data = {"timestamp": float("nan"), "accounts": {}}
        self.engine.cache_dir.mkdir(parents=True, exist_ok=True)
        self.engine.cache_file.write_text(json.dumps(cache_data), encoding="utf-8")

        summary = api.get_fleet_quota_summary(engine=self.engine)
        self.assertTrue(math.isfinite(summary.timestamp))
        self.assertGreater(summary.timestamp, 0.0)

    def test_top_level_package_exports_and_parity(self) -> None:
        """[REQ-2-SCN-007] Top-level agy_switcher package and agy_switch launcher re-export all api symbols with 100% parity."""
        import agy_switcher

        expected_symbols = [
            "get_active_account",
            "auto_rotate_on_exhaustion",
            "switch_account",
            "get_fleet_quota_summary",
            "AccountInfo",
            "RotationResult",
            "FleetQuotaSummary",
        ]

        # Verify api module has all symbols
        for sym in expected_symbols:
            self.assertTrue(hasattr(api, sym), f"api module missing symbol: {sym}")
            self.assertIn(sym, api.__all__, f"api.__all__ missing symbol: {sym}")

        # Verify agy_switcher package re-exports
        self.assertIs(agy_switcher.AccountInfo, AccountInfo)
        self.assertIs(agy_switcher.RotationResult, RotationResult)
        self.assertIs(agy_switcher.FleetQuotaSummary, FleetQuotaSummary)
        self.assertIs(agy_switcher.get_active_account, api.get_active_account)
        self.assertIs(agy_switcher.auto_rotate_on_exhaustion, api.auto_rotate_on_exhaustion)
        self.assertIs(agy_switcher.switch_account, api.switch_account)
        self.assertIs(agy_switcher.get_fleet_quota_summary, api.get_fleet_quota_summary)
        for sym in expected_symbols:
            self.assertIn(sym, agy_switcher.__all__, f"agy_switcher.__all__ missing symbol: {sym}")

        # Verify agy_switch launcher re-exports
        import agy_switch
        self.assertIs(agy_switch.AccountInfo, AccountInfo)
        self.assertIs(agy_switch.RotationResult, RotationResult)
        self.assertIs(agy_switch.FleetQuotaSummary, FleetQuotaSummary)
        self.assertIs(agy_switch.get_active_account, api.get_active_account)
        self.assertIs(agy_switch.auto_rotate_on_exhaustion, api.auto_rotate_on_exhaustion)
        self.assertIs(agy_switch.switch_account, api.switch_account)
        self.assertIs(agy_switch.get_fleet_quota_summary, api.get_fleet_quota_summary)
        for sym in expected_symbols:
            self.assertIn(sym, agy_switch.__all__, f"agy_switch.__all__ missing symbol: {sym}")

    def test_converge_reload_002_and_003_sdk_disk_only_swap_enqueues_pending_reload(self) -> None:
        """[CONVERGE-RELOAD-002] [CONVERGE-RELOAD-003] SDK Disk-Only Swaps enqueue 1800s pending_reload.json with zero /proc calls."""
        for alias, email_addr in (
            ("primary-acc", "primary@example.com"),
            ("standby-acc", "standby@example.com"),
            ("personal", "personal@example.com"),
        ):
            acc_dir = self.engine.accounts_dir / alias
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(
                json.dumps(create_sample_token(email_addr)), encoding="utf-8"
            )

        self.engine.switch_tokens("primary-acc", restart_server=False)

        presence_lock = self.gemini_dir / "antigravity" / "presence" / "active-turn.lock"
        presence_lock.parent.mkdir(parents=True, exist_ok=True)
        presence_lock.write_text("active-turn-lock-1\n", encoding="utf-8")
        initial_lock_stat = presence_lock.stat()

        cache_data = {
            "timestamp": 1700000000,
            "accounts": {
                "primary-acc": {"gemini": {"quota": 0, "reset_time": 1700003600}},
                "standby-acc": {"gemini": {"quota": 85, "reset_time": 1700003600}},
                "personal": {"gemini": {"quota": 40, "reset_time": 1700003600}},
            },
        }
        self.engine.cache_file.write_text(json.dumps(cache_data), encoding="utf-8")

        pending_file = self.engine.pending_reload_file
        self.assertFalse(pending_file.exists())

        with patch.object(self.engine, "locate_language_server_pid") as mock_locate, \
             patch.object(self.engine, "is_server_busy") as mock_busy, \
             patch.object(self.engine, "restart_language_server") as mock_restart, \
             patch.object(self.engine, "verify_turn_safety") as mock_turn_safety, \
             patch.object(self.engine, "is_invoked_by_language_server") as mock_in_turn:
            rot_res = api.auto_rotate_on_exhaustion(
                model="gemini", reload_server=False, engine=self.engine
            )
            mock_locate.assert_not_called()
            mock_busy.assert_not_called()
            mock_restart.assert_not_called()
            mock_turn_safety.assert_not_called()
            mock_in_turn.assert_not_called()

        self.assertTrue(rot_res.success)
        self.assertEqual(rot_res.new_account, "standby-acc")
        self.assertFalse(rot_res.reloaded_server)
        self.assertTrue(pending_file.is_file())
        self.assertEqual(stat.S_IMODE(os.stat(pending_file).st_mode), 0o600)
        rot_pending = json.loads(pending_file.read_text(encoding="utf-8"))
        self.assertEqual(rot_pending["target_account"], "standby-acc")
        self.assertEqual(rot_pending["ttl_seconds"], 1800)
        self.assertEqual(rot_pending["reason"], "sdk_disk_only_swap")
        self.assertEqual(presence_lock.read_text(encoding="utf-8"), "active-turn-lock-1\n")
        self.assertEqual(presence_lock.stat().st_mtime_ns, initial_lock_stat.st_mtime_ns)

        pending_file.unlink()

        with patch.object(self.engine, "locate_language_server_pid") as mock_locate, \
             patch.object(self.engine, "is_server_busy") as mock_busy, \
             patch.object(self.engine, "restart_language_server") as mock_restart, \
             patch.object(self.engine, "verify_turn_safety") as mock_turn_safety, \
             patch.object(self.engine, "is_invoked_by_language_server") as mock_in_turn:
            switched = api.switch_account(
                "  personal  ", reload_server=False, engine=self.engine
            )
            mock_locate.assert_not_called()
            mock_busy.assert_not_called()
            mock_restart.assert_not_called()
            mock_turn_safety.assert_not_called()
            mock_in_turn.assert_not_called()

        self.assertTrue(switched)
        self.assertEqual(self.engine.get_active_name(), "personal")
        self.assertTrue(pending_file.is_file())
        self.assertEqual(stat.S_IMODE(os.stat(pending_file).st_mode), 0o600)
        switch_pending = json.loads(pending_file.read_text(encoding="utf-8"))
        self.assertEqual(switch_pending["target_account"], "personal")
        self.assertEqual(switch_pending["ttl_seconds"], 1800)
        self.assertEqual(switch_pending["reason"], "sdk_disk_only_swap")
        self.assertEqual(presence_lock.read_text(encoding="utf-8"), "active-turn-lock-1\n")
        self.assertEqual(presence_lock.stat().st_mtime_ns, initial_lock_stat.st_mtime_ns)

    def test_converge_reload_edge_003_and_err_001_no_spurious_marker_and_graceful_write_failure(self) -> None:
        """[CONVERGE-RELOAD-EDGE-003] [CONVERGE-RELOAD-ERR-001] Exhaustion creates no marker; write OSError warns to stderr without failing swap."""
        for alias, email_addr in (
            ("primary-acc", "primary@example.com"),
            ("standby-acc", "standby@example.com"),
            ("personal", "personal@example.com"),
        ):
            acc_dir = self.engine.accounts_dir / alias
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(
                json.dumps(create_sample_token(email_addr)), encoding="utf-8"
            )

        self.engine.switch_tokens("primary-acc", restart_server=False)
        pending_file = self.engine.pending_reload_file

        # 1. [CONVERGE-RELOAD-EDGE-003]: Fleet Exhaustion creates no pending_reload.json
        exhausted_cache = {
            "timestamp": 1700000000,
            "accounts": {
                "primary-acc": {"gemini": {"quota": 0, "reset_time": 1700003600}},
                "standby-acc": {"gemini": {"quota": 0, "reset_time": 1700003600}},
                "personal": {"gemini": {"quota": 0, "reset_time": 1700003600}},
            },
        }
        self.engine.cache_file.write_text(json.dumps(exhausted_cache), encoding="utf-8")

        exhausted_res = api.auto_rotate_on_exhaustion(
            model="gemini", reload_server=False, engine=self.engine
        )
        self.assertFalse(exhausted_res.success)
        self.assertFalse(pending_file.exists())

        with self.assertRaises(AccountNotFoundError):
            api.switch_account("missing-acc", reload_server=False, engine=self.engine)
        self.assertFalse(pending_file.exists())

        # reload_server=True (idle, external caller) must not create sdk_disk_only_swap marker
        with patch.object(self.engine, "locate_language_server_pid", return_value=4242), \
             patch.object(self.engine, "is_server_busy", return_value=False), \
             patch.object(self.engine, "is_invoked_by_language_server", return_value=False), \
             patch.object(self.engine, "restart_language_server", return_value=True):
            self.assertTrue(api.switch_account("personal", reload_server=True, engine=self.engine))
        self.assertFalse(pending_file.exists())

        # reload_server=True busy turn raises ActiveTurnRunningError without creating marker
        with patch.object(self.engine, "locate_language_server_pid", return_value=4242), \
             patch.object(self.engine, "is_server_busy", return_value=True):
            with self.assertRaises(ActiveTurnRunningError):
                api.switch_account("standby-acc", reload_server=True, engine=self.engine)
        self.assertFalse(pending_file.exists())

        # Reset active account and populate standby quota for write-failure & failure-path tests
        self.engine.switch_tokens("primary-acc", restart_server=False)
        healthy_cache = {
            "timestamp": 1700000000,
            "accounts": {
                "primary-acc": {"gemini": {"quota": 0, "reset_time": 1700003600}},
                "standby-acc": {"gemini": {"quota": 90, "reset_time": 1700003600}},
                "personal": {"gemini": {"quota": 50, "reset_time": 1700003600}},
            },
        }
        self.engine.cache_file.write_text(json.dumps(healthy_cache), encoding="utf-8")

        # auto_rotate_on_exhaustion switch failure creates no pending_reload.json
        with patch.object(
            self.engine,
            "switch_tokens",
            side_effect=InvalidTokenError("corrupt standby token"),
        ):
            failed_rot = api.auto_rotate_on_exhaustion(
                model="gemini", reload_server=False, engine=self.engine
            )
        self.assertFalse(failed_rot.success)
        self.assertFalse(pending_file.exists())

        # auto_rotate_on_exhaustion(reload_server=True) busy or idle external creates no marker
        with patch.object(self.engine, "locate_language_server_pid", return_value=4242), \
             patch.object(self.engine, "is_server_busy", return_value=True):
            busy_rot = api.auto_rotate_on_exhaustion(
                model="gemini", reload_server=True, engine=self.engine
            )
        self.assertFalse(busy_rot.success)
        self.assertFalse(pending_file.exists())

        with patch.object(self.engine, "locate_language_server_pid", return_value=4242), \
             patch.object(self.engine, "is_server_busy", return_value=False), \
             patch.object(self.engine, "is_invoked_by_language_server", return_value=False), \
             patch.object(self.engine, "restart_language_server", return_value=True):
            idle_rot = api.auto_rotate_on_exhaustion(
                model="gemini", reload_server=True, engine=self.engine
            )
        self.assertTrue(idle_rot.success)
        self.assertTrue(idle_rot.reloaded_server)
        self.assertFalse(pending_file.exists())

        self.engine.switch_tokens("primary-acc", restart_server=False)

        # 2. [CONVERGE-RELOAD-ERR-001]: write_pending_reload raising PermissionError / ENOSPC degrades gracefully
        stderr_buf = io.StringIO()
        with patch.object(
            self.engine,
            "write_pending_reload",
            side_effect=PermissionError(errno.EACCES, "Permission denied"),
        ), patch("sys.stderr", stderr_buf):
            rot_res = api.auto_rotate_on_exhaustion(
                model="gemini", reload_server=False, engine=self.engine
            )
        self.assertTrue(rot_res.success)
        self.assertEqual(rot_res.new_account, "standby-acc")
        self.assertFalse(rot_res.reloaded_server)
        self.assertEqual(self.engine.get_active_name(), "standby-acc")
        self.assertIn("Warning", stderr_buf.getvalue())

        stderr_buf_switch = io.StringIO()
        with patch.object(
            self.engine,
            "write_pending_reload",
            side_effect=OSError(errno.ENOSPC, "No space left on device"),
        ), patch("sys.stderr", stderr_buf_switch):
            switched = api.switch_account(
                "personal", reload_server=False, engine=self.engine
            )
        self.assertTrue(switched)
        self.assertEqual(self.engine.get_active_name(), "personal")
        self.assertIn("Warning", stderr_buf_switch.getvalue())

        # 3. Real engine.write_pending_reload() encountering disk write PermissionError / ENOSPC degrades gracefully
        self.engine.switch_tokens("primary-acc", restart_server=False)
        stderr_buf_real_rot = io.StringIO()
        with patch(
            "agy_switcher.vault._atomic_write_json",
            side_effect=PermissionError(errno.EACCES, "Permission denied"),
        ), patch("sys.stderr", stderr_buf_real_rot):
            rot_real = api.auto_rotate_on_exhaustion(
                model="gemini", reload_server=False, engine=self.engine
            )
        self.assertTrue(rot_real.success)
        self.assertEqual(rot_real.new_account, "standby-acc")
        self.assertFalse(rot_real.reloaded_server)
        self.assertEqual(self.engine.get_active_name(), "standby-acc")
        self.assertIn("Warning", stderr_buf_real_rot.getvalue())

        self.engine.switch_tokens("primary-acc", restart_server=False)
        stderr_buf_real = io.StringIO()
        with patch(
            "agy_switcher.vault._atomic_write_json",
            side_effect=OSError(errno.ENOSPC, "No space left on device"),
        ), patch("sys.stderr", stderr_buf_real):
            switched_real = api.switch_account(
                "personal", reload_server=False, engine=self.engine
            )
        self.assertTrue(switched_real)
        self.assertEqual(self.engine.get_active_name(), "personal")
        self.assertIn("Warning", stderr_buf_real.getvalue())


class TestSDKModels(unittest.TestCase):
    """Tests for SDK dataclasses in agy_switcher.models."""

    def test_account_info_defaults_and_dict(self) -> None:
        info = AccountInfo(name="my-account")
        self.assertEqual(info.name, "my-account")
        self.assertIsNone(info.email)
        self.assertFalse(info.is_active)
        self.assertEqual(info.status, "standby")
        self.assertIsNone(info.token_path)

        d = info.to_dict()
        self.assertEqual(d["name"], "my-account")
        self.assertEqual(d["status"], "standby")

    def test_rotation_result_model(self) -> None:
        result = RotationResult(
            success=True,
            previous_account="acc1",
            new_account="acc2",
            model="gemini",
            message="Rotation successful",
            quota_remaining=0.85,
            reloaded_server=False,
        )
        self.assertTrue(result.success)
        self.assertEqual(result.previous_account, "acc1")
        self.assertEqual(result.new_account, "acc2")
        self.assertEqual(result.model, "gemini")
        self.assertFalse(result.reloaded_server)

        d = result.to_dict()
        self.assertEqual(d["success"], True)
        self.assertEqual(d["quota_remaining"], 0.85)

    def test_rotation_result_post_init_preserves_none_new_account_on_failure(self) -> None:
        """When success=False, new_account remains None even if active_account is provided."""
        result = RotationResult(
            success=False,
            previous_account="acc1",
            active_account="acc1",
            new_account=None,
            model="gemini",
            message="Exhausted",
        )
        self.assertFalse(result.success)
        self.assertIsNone(result.new_account)
        self.assertEqual(result.active_account, "acc1")
        self.assertEqual(result.previous_account, "acc1")

    def test_rotation_result_post_init_sync_active_account(self) -> None:
        """When success=True and only active_account or new_account is passed, both synchronize."""
        res1 = RotationResult(success=True, active_account="acc2")
        self.assertEqual(res1.active_account, "acc2")
        self.assertEqual(res1.new_account, "acc2")

        res2 = RotationResult(success=True, new_account="acc3")
        self.assertEqual(res2.active_account, "acc3")
        self.assertEqual(res2.new_account, "acc3")

    def test_fleet_quota_summary_model(self) -> None:
        summary = FleetQuotaSummary(
            total_accounts=2,
            active_account="acc1",
            accounts={"acc1": {"quota": 1.0}, "acc2": {"quota": 0.5}},
            model="all",
            timestamp=1700000000.0,
        )
        self.assertEqual(summary.total_accounts, 2)
        self.assertEqual(summary.active_account, "acc1")
        d = summary.to_dict()
        self.assertEqual(d["total_accounts"], 2)
        self.assertEqual(d["model"], "all")
        # Ensure accounts dictionary copy isolation
        d["accounts"]["acc1"]["quota"] = 0.0
        self.assertEqual(summary.accounts["acc1"]["quota"], 0.0)

    def test_account_info_to_dict_token_path_edge_cases(self) -> None:
        """token_path variations (None, empty Path, valid Path, string) serialize cleanly."""
        info_empty_path = AccountInfo(name="acc", token_path=Path(""))
        self.assertIsNone(info_empty_path.to_dict()["token_path"])

        info_none = AccountInfo(name="acc", token_path=None)
        self.assertIsNone(info_none.to_dict()["token_path"])

        info_str = AccountInfo(name="acc", token_path="/var/token.json")
        self.assertEqual(info_str.to_dict()["token_path"], "/var/token.json")

    def test_list_accounts_and_get_accounts(self) -> None:
        """Verifies list_accounts and get_accounts return expected metadata and models."""
        from agy_switcher.api import list_accounts, get_accounts

        mock_engine = MagicMock()
        mock_engine.list_accounts.return_value = {
            "active": "acc1",
            "accounts": [
                {"name": "acc1", "email": "acc1@test.com", "valid": True, "is_active": True},
                {"name": "acc2", "email": "acc2@test.com", "valid": True, "is_active": False},
            ],
        }

        listed = list_accounts(engine=mock_engine)
        self.assertEqual(listed["active"], "acc1")
        self.assertEqual(len(listed["accounts"]), 2)

        acc_objs = get_accounts(engine=mock_engine)
        self.assertEqual(len(acc_objs), 2)
        self.assertEqual(acc_objs[0].name, "acc1")
        self.assertTrue(acc_objs[0].is_active)
        self.assertEqual(acc_objs[0].status, "active")
        self.assertEqual(acc_objs[1].name, "acc2")
        self.assertFalse(acc_objs[1].is_active)
        self.assertEqual(acc_objs[1].status, "standby")

class TestFleetSummaryVerifyEphem(unittest.TestCase):
    """[VERIFY-EPHEM-002/EDGE-001/EDGE-003] Telegram-safe verification_required fleet summary."""

    REMEDIATION = "Run 'agy-switch list --quota' locally to obtain a fresh verification link."

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.temp_dir.name)
        self.engine = AgySwitchEngine(
            vault_dir=self.base_path / ".antigravity-vault",
            gemini_dir=self.base_path / ".gemini",
            legacy_root=self.base_path / ".agy-cli-manager",
            proc_dir=self._mk(self.base_path / "proc"),
        )
        for alias in ("healthy-acc", "verify-acc"):
            acc_dir = self.engine.accounts_dir / alias
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(
                json.dumps(create_sample_token(f"{alias}@example.com")), encoding="utf-8"
            )
        self.engine.set_active_name("healthy-acc")
        self.cache_ts = 1700000000.0
        self.engine.cache_dir.mkdir(parents=True, exist_ok=True)
        self.engine.cache_file.write_text(
            json.dumps({
                "timestamp": self.cache_ts,
                "accounts": {
                    "healthy-acc": {
                        "cached_at": self.cache_ts,
                        "gemini": {"quota": 80, "reset_time": 1700003600},
                    },
                    "verify-acc": {
                        "cached_at": self.cache_ts,
                        "gemini": {"quota": 55, "reset_time": 1700003600},
                    },
                },
            }),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    @staticmethod
    def _mk(path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        return path

    @staticmethod
    def _validation_403(url: str) -> Exception:
        import urllib.error
        from email.message import Message

        body = json.dumps({
            "error": {
                "code": 403,
                "details": [{
                    "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                    "reason": "VALIDATION_REQUIRED",
                    "metadata": {
                        "validation_url": "https://accounts.google.com/signin/continue?plt=SecretPlt99&authuser",
                    },
                }],
            }
        }).encode("utf-8")
        return urllib.error.HTTPError(url, 403, "Forbidden", Message(), io.BytesIO(body))

    @staticmethod
    def _quota_response(pct: int) -> MagicMock:
        resp = MagicMock()
        resp.read.return_value = json.dumps({
            "groups": [{
                "displayName": "Gemini Models",
                "buckets": [{
                    "bucketId": "5h",
                    "remainingFraction": pct / 100.0,
                    "resetTime": "2099-10-05T12:00:00Z",
                }],
            }]
        }).encode("utf-8")
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    def _fake_urlopen(self, verify_healthy: bool = False, healthy_pct: int = 80, verify_pct: int = 95) -> Any:
        def fake(req: Any, timeout: Any = None) -> Any:
            auth = req.get_header("Authorization") or ""
            if "verify-acc" in auth:
                if verify_healthy:
                    return self._quota_response(verify_pct)
                raise self._validation_403(req.full_url)
            if "healthy-acc" in auth:
                return self._quota_response(healthy_pct)
            raise AssertionError(f"Unexpected Authorization header: {auth}")
        return fake

    def _assert_verification_required(self, summary: FleetQuotaSummary) -> None:
        entry = summary.accounts["verify-acc"]
        self.assertEqual(entry["status"], "verification_required")
        self.assertEqual(entry["error_reason"], "VALIDATION_REQUIRED")
        self.assertEqual(entry["remediation"], self.REMEDIATION)
        dumped = json.dumps(summary.to_dict())
        for forbidden in ("validation_url", "accounts.google.com", "plt=", "SecretPlt99"):
            self.assertNotIn(forbidden, dumped)
        healthy = summary.accounts["healthy-acc"]
        self.assertNotEqual(healthy.get("status"), "verification_required")

    def test_verify_ephem_002_case1_quarantined_on_disk_refresh_false(self) -> None:
        """Case 1: quarantined in failover_state.json, refresh=False, for gemini and all."""
        self.engine.record_auth_error(
            "verify-acc",
            error="HTTP Error 403: Forbidden (VALIDATION_REQUIRED)",
            error_type="auth",
            error_reason="VALIDATION_REQUIRED",
        )
        for model in ("gemini", "all"):
            with self.subTest(model=model):
                summary = api.get_fleet_quota_summary(model=model, engine=self.engine, refresh=False)
                self._assert_verification_required(summary)
                self.assertEqual(summary.accounts["healthy-acc"]["quota"] if model == "gemini" else
                                 summary.accounts["healthy-acc"]["gemini"]["quota"], 80)

    def test_verify_ephem_002_case2_live_403_refresh_true(self) -> None:
        """Case 2: not quarantined on disk, live 403 VALIDATION_REQUIRED with plt=SecretPlt99."""
        for model in ("gemini", "all"):
            with self.subTest(model=model):
                with patch("urllib.request.urlopen", side_effect=self._fake_urlopen()), \
                        patch("sys.stderr", io.StringIO()):
                    summary = api.get_fleet_quota_summary(model=model, engine=self.engine, refresh=True)
                self._assert_verification_required(summary)

    def test_verify_ephem_002_unquarantined_error_without_reason_is_not_flagged(self) -> None:
        """A generic auth error (no VALIDATION_REQUIRED reason) never becomes verification_required."""
        self.engine.record_auth_error("verify-acc", error="HTTP Error 401: Unauthorized")
        summary = api.get_fleet_quota_summary(model="gemini", engine=self.engine)
        self.assertNotEqual(summary.accounts["verify-acc"].get("status"), "verification_required")
        self.assertEqual(summary.accounts["verify-acc"]["quota"], 55)

    def test_verify_ephem_edge_001_engine_without_load_failover_state(self) -> None:
        """[VERIFY-EPHEM-EDGE-001] Engine lacking load_failover_state() degrades safely."""
        class MinimalEngine:
            def __init__(self, inner: AgySwitchEngine) -> None:
                self.accounts_dir = inner.accounts_dir
                self.vault_dir = inner.vault_dir
                self.cache_file = inner.cache_file
                self._inner = inner

            def get_active_name(self) -> str | None:
                return self._inner.get_active_name()

            def list_accounts(self) -> dict[str, object]:
                return self._inner.list_accounts()

        summary = api.get_fleet_quota_summary(model="gemini", engine=MinimalEngine(self.engine))  # type: ignore[arg-type]
        self.assertIsInstance(summary, FleetQuotaSummary)
        self.assertEqual(summary.accounts["healthy-acc"]["quota"], 80)

    def test_verify_ephem_edge_001_load_failover_state_raises_or_malformed(self) -> None:
        for bad in (RuntimeError("boom"), None):
            with self.subTest(bad=repr(bad)):
                mock_load = MagicMock(side_effect=bad) if isinstance(bad, Exception) else MagicMock(return_value=bad)
                with patch.object(self.engine, "load_failover_state", mock_load):
                    summary = api.get_fleet_quota_summary(model="gemini", engine=self.engine)
                self.assertEqual(summary.accounts["healthy-acc"]["quota"], 80)
                self.assertNotIn("status", summary.accounts["verify-acc"])

    def test_verify_ephem_edge_001_corrupt_failover_state_file(self) -> None:
        for content in ('{"auth_errors": {"verify-acc": {"error_rea', "", "[1, 2]"):
            with self.subTest(content=content):
                self.engine.failover_state_file.write_text(content, encoding="utf-8")
                summary = api.get_fleet_quota_summary(model="gemini", engine=self.engine)
                self.assertIsInstance(summary, FleetQuotaSummary)
                self.assertEqual(summary.accounts["healthy-acc"]["quota"], 80)

    def test_verify_ephem_edge_003_healthy_probe_clears_quarantine(self) -> None:
        """[VERIFY-EPHEM-EDGE-003] Healthy live probe clears quarantine; summary reports 95%."""
        self.engine.record_auth_error(
            "verify-acc", error="HTTP Error 403: Forbidden (VALIDATION_REQUIRED)",
            error_type="auth", error_reason="VALIDATION_REQUIRED",
        )
        self._assert_verification_required(api.get_fleet_quota_summary(model="gemini", engine=self.engine))

        with patch("urllib.request.urlopen", side_effect=self._fake_urlopen(verify_healthy=True)), \
                patch("sys.stderr", io.StringIO()):
            from agy_switcher.telemetry import QuotaClient, fetch_account_quota
            client = QuotaClient(timeout=0.5, engine=self.engine)
            _, res = fetch_account_quota(self.engine, "verify-acc", client=client)
        self.assertNotIn("error", res)
        self.assertNotIn("verify-acc", self.engine.load_failover_state()["auth_errors"])
        client.save_cache({
            "timestamp": 1700000100.0,
            "accounts": {"verify-acc": res},
        }, merge=True)

        summary = api.get_fleet_quota_summary(model="gemini", engine=self.engine)
        entry = summary.accounts["verify-acc"]
        self.assertEqual(entry["quota"], 95)
        self.assertNotEqual(entry.get("status"), "verification_required")
        self.assertNotIn("error_reason", entry)

    def test_verify_ephem_edge_003_refresh_pipeline_clears_quarantine(self) -> None:
        """Refresh via run_quota_pipeline with healthy 200 clears quarantine and reports 95%."""
        self.engine.record_auth_error(
            "verify-acc", error="HTTP Error 403: Forbidden (VALIDATION_REQUIRED)",
            error_type="auth", error_reason="VALIDATION_REQUIRED",
        )
        with patch("urllib.request.urlopen", side_effect=self._fake_urlopen(verify_healthy=True)), \
                patch("sys.stderr", io.StringIO()):
            summary = api.get_fleet_quota_summary(model="gemini", engine=self.engine, refresh=True)
        self.assertNotIn("verify-acc", self.engine.load_failover_state()["auth_errors"])
        self.assertEqual(summary.accounts["verify-acc"]["quota"], 95)
        self.assertNotEqual(summary.accounts["verify-acc"].get("status"), "verification_required")


if __name__ == "__main__":
    unittest.main()


