"""Unit tests for ProcessSupervisor, Layer 0 foundation models/exceptions, and Layer 1 formatters."""

import io
import os
import signal
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch, MagicMock, call

import sys
import warnings

# Add scripts directory to sys.path so agy_switcher can be imported
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

# Imports from new modular sub-package
from agy_switcher.exceptions import (
    AgySwitchError,
    InvalidTokenError,
    AccountNotFoundError,
    ActiveTurnRunningError,
    DaemonError,
    DaemonAlreadyRunningError,
)
from agy_switcher.models import (
    DiagnosticItem,
    DiagnosticReport,
    QuotaStatus,
    EvaluationCandidate,
)
from agy_switcher.supervisor import ProcessSupervisor, is_transcript_record_quiescent
from agy_switcher.formatters import (
    format_countdown,
    format_relative_age,
    format_accounts_listicle,
    format_accounts_table,
    format_status_report,
    format_diagnostic_report,
    _format_bucket_countdown,
    _format_gemini_quota_summary,
    _format_model_quota_summary,
)


class TestLayer0Exceptions(unittest.TestCase):
    def test_inheritance_hierarchy(self):
        self.assertTrue(issubclass(AgySwitchError, Exception))
        self.assertTrue(issubclass(InvalidTokenError, AgySwitchError))
        self.assertTrue(issubclass(AccountNotFoundError, AgySwitchError))
        self.assertTrue(issubclass(ActiveTurnRunningError, AgySwitchError))
        self.assertTrue(issubclass(DaemonError, AgySwitchError))
        self.assertTrue(issubclass(DaemonError, RuntimeError))
        self.assertTrue(issubclass(DaemonAlreadyRunningError, DaemonError))

    def test_daemon_already_running_error_pid(self):
        err = DaemonAlreadyRunningError(pid=12345)
        self.assertEqual(err.pid, 12345)
        self.assertIn("12345", str(err))

        custom_err = DaemonAlreadyRunningError(pid=999, message="Custom daemon error")
        self.assertEqual(custom_err.pid, 999)
        self.assertEqual(str(custom_err), "Custom daemon error")


class TestLayer0Models(unittest.TestCase):
    def test_diagnostic_item_fields_and_to_dict(self):
        # Initialized with layer and title
        item = DiagnosticItem(
            layer=1,
            title="Vault Permissions",
            status="PASS",
            message="Secure",
            can_fix=False,
        )
        self.assertEqual(item.layer, 1)
        self.assertEqual(item.title, "Vault Permissions")
        self.assertEqual(item.name, "Vault Permissions")
        self.assertEqual(item.category, "permissions")
        self.assertEqual(item.status, "PASS")
        self.assertEqual(item.message, "Secure")
        self.assertFalse(item.can_fix)
        self.assertFalse(item.fixed)
        self.assertIsNone(item.fix_action)

        d = item.to_dict()
        self.assertEqual(d["layer"], 1)
        self.assertEqual(d["title"], "Vault Permissions")
        self.assertEqual(d["name"], "Vault Permissions")
        self.assertEqual(d["category"], "permissions")
        self.assertEqual(d["status"], "PASS")

        # Initialized with category and name (backward compatibility)
        item2 = DiagnosticItem(
            category="token_integrity",
            name="JWT Token Check",
            status="WARN",
            message="Token expiring soon",
            can_fix=True,
            fixed=True,
            fix_action="Refreshed token",
        )
        self.assertEqual(item2.layer, 2)
        self.assertEqual(item2.title, "JWT Token Check")
        self.assertTrue(item2.can_fix)
        self.assertTrue(item2.fixed)
        self.assertEqual(item2.fix_action, "Refreshed token")

    def test_diagnostic_report_auto_exit_code_and_status(self):
        # All PASS
        p_item = DiagnosticItem(layer=1, title="Perms", status="PASS", message="OK")
        rep_pass = DiagnosticReport(items=[p_item])
        self.assertEqual(rep_pass.overall_status, "PASS")
        self.assertEqual(rep_pass.exit_code, 0)

        # Has WARN
        w_item = DiagnosticItem(layer=2, title="JWT", status="WARN", message="Warn")
        rep_warn = DiagnosticReport(items=[p_item, w_item])
        self.assertEqual(rep_warn.overall_status, "WARN")
        self.assertEqual(rep_warn.exit_code, 1)

        # Has FAIL
        f_item = DiagnosticItem(layer=3, title="Sync", status="FAIL", message="Fail")
        rep_fail = DiagnosticReport(items=[p_item, w_item, f_item])
        self.assertEqual(rep_fail.overall_status, "FAIL")
        self.assertEqual(rep_fail.exit_code, 2)

        # Explicit override
        rep_explicit = DiagnosticReport(items=[f_item], overall_status="WARN", exit_code=1)
        self.assertEqual(rep_explicit.overall_status, "WARN")
        self.assertEqual(rep_explicit.exit_code, 1)

        d = rep_fail.to_dict()
        self.assertEqual(d["overall_status"], "FAIL")
        self.assertEqual(d["exit_code"], 2)
        self.assertEqual(d["summary"]["total"], 3)
        self.assertEqual(d["summary"]["passed"], 1)
        self.assertEqual(d["summary"]["warned"], 1)
        self.assertEqual(d["summary"]["failed"], 1)

    def test_quota_status_methods(self):
        reset_time = datetime(2026, 10, 15, 12, 0, 0, tzinfo=timezone.utc)
        curr_time = datetime(2026, 10, 15, 11, 30, 0, tzinfo=timezone.utc)

        status_available = QuotaStatus(fraction=0.85, reset_time=reset_time)
        self.assertFalse(status_available.is_exhausted())
        self.assertTrue(status_available.has_available_quota())
        self.assertEqual(status_available.remaining_percentage(), 85)
        self.assertAlmostEqual(status_available.get_reset_delta_minutes(curr_time), 30.0)

        status_exhausted = QuotaStatus(fraction=0.0, reset_time=reset_time)
        self.assertTrue(status_exhausted.is_exhausted())
        self.assertFalse(status_exhausted.has_available_quota())
        self.assertEqual(status_exhausted.remaining_percentage(), 0)

    def test_evaluation_candidate(self):
        reset_time = datetime(2026, 10, 15, 12, 0, 0, tzinfo=timezone.utc)
        qs = QuotaStatus(fraction=0.5, reset_time=reset_time)
        candidate = EvaluationCandidate(account_id="work-acc", status=qs, reset_delta=30.0)
        self.assertEqual(candidate.account_id, "work-acc")
        self.assertEqual(candidate.status, qs)
        self.assertEqual(candidate.reset_delta, 30.0)


class TestProcessSupervisor(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.proc_dir = Path(self.temp_dir.name) / "proc"
        self.gemini_dir = Path(self.temp_dir.name) / "gemini"
        self.proc_dir.mkdir(parents=True)
        self.gemini_dir.mkdir(parents=True)
        self.supervisor = ProcessSupervisor(gemini_dir=self.gemini_dir, proc_dir=self.proc_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_locate_language_server_pid_from_proc(self):
        # 1. No matching process
        self.assertIsNone(self.supervisor.locate_language_server_pid())

        # 2. Unrelated process
        pid101 = self.proc_dir / "101"
        pid101.mkdir()
        (pid101 / "cmdline").write_bytes(b"/usr/bin/python3\x00some_script.py\x00")
        self.assertIsNone(self.supervisor.locate_language_server_pid())

        # 3. Matching language_server with --standalone
        pid202 = self.proc_dir / "202"
        pid202.mkdir()
        (pid202 / "cmdline").write_bytes(b"/opt/antigravity/language_server\x00--standalone\x00--port\x008080\x00")
        self.assertEqual(self.supervisor.locate_language_server_pid(), 202)

    def test_is_server_busy_with_presence_locks(self):
        presence_dir = self.gemini_dir / "antigravity" / "presence"
        presence_dir.mkdir(parents=True)

        # No locks initially
        self.assertFalse(self.supervisor.is_server_busy())

        # With active lock held open by running process
        lock_file = presence_dir / "session.lock"
        lock_file.touch()
        pid_dir = self.proc_dir / "100" / "fd"
        pid_dir.mkdir(parents=True)
        (pid_dir / "0").symlink_to(lock_file)
        self.assertTrue(self.supervisor.is_server_busy())

    def test_is_server_busy_with_child_process(self):
        # PID 202 is language server, PID 303 is child process
        child_dir = self.proc_dir / "303"
        child_dir.mkdir()
        # stat format: pid (name) state ppid ...
        (child_dir / "stat").write_text("303 (subtask) S 202 0 0 0 0")
        self.assertTrue(self.supervisor.is_server_busy(pid=202))

        # Zombie state ('Z') should not count as busy
        (child_dir / "stat").write_text("303 (subtask) Z 202 0 0 0 0")
        self.assertFalse(self.supervisor.is_server_busy(pid=202))

    def test_is_server_busy_active_fd(self):
        # [REQ-1-SCN-001]: Active process in proc_dir holding open fd to presence lock
        desktop_presence = self.gemini_dir / "antigravity" / "presence"
        desktop_presence.mkdir(parents=True, exist_ok=True)
        active_lock = desktop_presence / "active-turn.lock"
        active_lock.touch()

        pid4500_fd = self.proc_dir / "4500" / "fd"
        pid4500_fd.mkdir(parents=True, exist_ok=True)
        (pid4500_fd / "3").symlink_to(active_lock)

        self.assertTrue(self.supervisor.is_server_busy())
        self.assertTrue(active_lock.exists())

        # Dual-directory presence: CLI lock active fd
        cli_presence = self.gemini_dir / "antigravity-cli" / "presence"
        cli_presence.mkdir(parents=True, exist_ok=True)
        cli_lock = cli_presence / "active-cli.lock"
        cli_lock.touch()

        pid4600_fd = self.proc_dir / "4600" / "fd"
        pid4600_fd.mkdir(parents=True, exist_ok=True)
        (pid4600_fd / "7").symlink_to(cli_lock)

        self.assertTrue(self.supervisor.is_server_busy())
        self.assertTrue(cli_lock.exists())

        # Clean active fds to test stale lock isolation without active fd
        for f in pid4500_fd.iterdir():
            f.unlink()
        for f in pid4600_fd.iterdir():
            f.unlink()

        # Lock exists on disk but no process holds open fd -> must not mark server busy and gets pruned
        self.assertFalse(self.supervisor.is_server_busy())
        self.assertFalse(active_lock.exists())
        self.assertFalse(cli_lock.exists())

        # [REQ-1-SCN-004]: Active child process under language_server marks server busy
        child_dir = self.proc_dir / "303"
        child_dir.mkdir(parents=True, exist_ok=True)
        (child_dir / "stat").write_text("303 (subtask) S 202 0 0 0 0")
        self.assertTrue(self.supervisor.is_server_busy(pid=202))

        # Reset child process state
        (child_dir / "stat").write_text("303 (subtask) S 1 0 0 0 0")

        # [REQ-1-EDGE-003]: Deleted symlink target with " (deleted)" suffix is ignored
        deleted_fd_dir = self.proc_dir / "777" / "fd"
        deleted_fd_dir.mkdir(parents=True, exist_ok=True)
        (deleted_fd_dir / "1").symlink_to(str(desktop_presence / "old.lock") + " (deleted)")
        self.assertFalse(self.supervisor.is_server_busy(pid=202))

        # [REQ-1-EDGE-002]: Non-lock files, directory entries in presence directory are ignored
        (desktop_presence / "notes.txt").write_text("some notes")
        (desktop_presence / ".DS_Store").touch()
        (desktop_presence / "subdir").mkdir(exist_ok=True)
        self.assertFalse(self.supervisor.is_server_busy())

        # [REQ-1-ERR-002]: Broken or transient symlink does not crash traversal
        broken_fd_dir = self.proc_dir / "888" / "fd"
        broken_fd_dir.mkdir(parents=True, exist_ok=True)
        (broken_fd_dir / "9").symlink_to("/non/existent/path/presence.lock")
        self.assertFalse(self.supervisor.is_server_busy())

        # [REQ-1-EDGE-001]: Inaccessible proc_dir handled safely without exception
        inaccessible_supervisor = ProcessSupervisor(
            gemini_dir=self.gemini_dir,
            proc_dir=Path("/non/existent/proc/dir"),
        )
        self.assertFalse(inaccessible_supervisor.is_server_busy())

    def test_is_server_busy_active_fd_permission_error_on_fd_dir(self):
        """[REQ-1-ERR-001] PermissionError when reading another user's fd dir is safely suppressed."""
        presence_dir = self.gemini_dir / "antigravity" / "presence"
        presence_dir.mkdir(parents=True, exist_ok=True)
        active_lock = presence_dir / "active.lock"
        active_lock.touch()

        # Unreadable PID (e.g. root process in multi-user host)
        unreadable_fd = self.proc_dir / "10" / "fd"
        unreadable_fd.mkdir(parents=True, exist_ok=True)

        # Accessible PID holding active lock
        accessible_fd = self.proc_dir / "20" / "fd"
        accessible_fd.mkdir(parents=True, exist_ok=True)
        (accessible_fd / "5").symlink_to(active_lock)

        orig_iterdir = Path.iterdir

        def mock_iterdir(path_obj):
            if path_obj == unreadable_fd:
                raise PermissionError(13, "Permission denied")
            return orig_iterdir(path_obj)

        with patch.object(Path, "iterdir", side_effect=mock_iterdir, autospec=True):
            self.assertTrue(self.supervisor.is_server_busy())

    def test_is_server_busy_active_fd_transient_process_lookup_error(self):
        """[REQ-1-ERR-002] ProcessLookupError during readlink due to process exit is suppressed."""
        presence_dir = self.gemini_dir / "antigravity" / "presence"
        presence_dir.mkdir(parents=True, exist_ok=True)
        active_lock = presence_dir / "active.lock"
        active_lock.touch()

        fd1 = self.proc_dir / "30" / "fd"
        fd1.mkdir(parents=True, exist_ok=True)
        (fd1 / "1").symlink_to("/tmp/transient.lock")

        fd2 = self.proc_dir / "40" / "fd"
        fd2.mkdir(parents=True, exist_ok=True)
        (fd2 / "2").symlink_to(active_lock)

        orig_readlink = os.readlink

        def mock_readlink(path_entry):
            if "30/fd/1" in str(path_entry):
                raise ProcessLookupError(3, "No such process")
            return orig_readlink(path_entry)

        with patch("os.readlink", side_effect=mock_readlink):
            self.assertTrue(self.supervisor.is_server_busy())

    def test_is_server_busy_proc_dir_iterdir_os_error(self):
        """[REQ-1-EDGE-001] OSError during proc_dir listing does not crash is_server_busy."""
        with patch.object(Path, "iterdir", side_effect=PermissionError(13, "Permission denied")):
            self.assertFalse(self.supervisor.is_server_busy())

    def test_stale_lock_pruning(self):
        # [REQ-1-SCN-002]: Orphaned lock file in CLI presence is unlinked and server not busy
        cli_presence = self.gemini_dir / "antigravity-cli" / "presence"
        cli_presence.mkdir(parents=True, exist_ok=True)
        orphaned_lock = cli_presence / "orphaned-run.lock"
        orphaned_lock.touch()

        desktop_presence = self.gemini_dir / "antigravity" / "presence"
        desktop_presence.mkdir(parents=True, exist_ok=True)
        notes_file = desktop_presence / "notes.txt"
        notes_file.write_text("should be kept")
        hidden_file = desktop_presence / ".DS_Store"
        hidden_file.touch()
        hidden_lock = desktop_presence / ".hidden.lock"
        hidden_lock.touch()
        subdir_lock = desktop_presence / "nested.lock"
        subdir_lock.mkdir()

        self.assertTrue(orphaned_lock.exists())
        self.assertFalse(self.supervisor.is_server_busy())
        self.assertFalse(orphaned_lock.exists())

        # Non-lock files, hidden files, and directories remain intact
        self.assertTrue(notes_file.exists())
        self.assertTrue(hidden_file.exists())
        self.assertTrue(hidden_lock.exists())
        self.assertTrue(subdir_lock.exists())

        # [REQ-1-SCN-003]: Coexistence of active and stale locks prunes stale and reports busy
        stale_lock = desktop_presence / "stale.lock"
        stale_lock.touch()
        active_lock = cli_presence / "active.lock"
        active_lock.touch()
        pid5100_fd = self.proc_dir / "5100" / "fd"
        pid5100_fd.mkdir(parents=True, exist_ok=True)
        (pid5100_fd / "11").symlink_to(active_lock)

        self.assertTrue(self.supervisor.is_server_busy())
        self.assertFalse(stale_lock.exists())
        self.assertTrue(active_lock.exists())

        # [REQ-1-SCN-006]: Consecutive calls are idempotent without raising FileNotFoundError
        self.assertTrue(self.supervisor.is_server_busy())
        self.assertTrue(active_lock.exists())

        # [REQ-1-ERR-001]: OSError/PermissionError during unlink is caught and suppressed
        (pid5100_fd / "11").unlink()
        active_lock.unlink()

        readonly_lock = desktop_presence / "readonly.lock"
        readonly_lock.touch()

        with patch("os.unlink", side_effect=PermissionError(13, "Permission denied")):
            self.assertFalse(self.supervisor.is_server_busy())
        self.assertTrue(readonly_lock.exists())

    def test_req_1_scn_003_coexistence_active_and_stale_locks(self):
        """[REQ-1-SCN-003]: GIVEN a stale lock ~/.gemini/antigravity/presence/stale.lock with no open file descriptor
        and an active lock ~/.gemini/antigravity-cli/presence/active.lock held open by an active process,
        WHEN ProcessSupervisor.is_server_busy() is called,
        THEN stale.lock is unlinked from disk, active.lock is retained, and is_server_busy() returns True.
        """
        desktop_presence = self.gemini_dir / "antigravity" / "presence"
        desktop_presence.mkdir(parents=True, exist_ok=True)
        stale_lock = desktop_presence / "stale.lock"
        stale_lock.touch()
        notes_file = desktop_presence / "notes.txt"
        notes_file.touch()

        cli_presence = self.gemini_dir / "antigravity-cli" / "presence"
        cli_presence.mkdir(parents=True, exist_ok=True)
        active_lock = cli_presence / "active.lock"
        active_lock.touch()
        cli_stale_lock = cli_presence / "cli_stale.lock"
        cli_stale_lock.touch()

        pid5100_fd = self.proc_dir / "5100" / "fd"
        pid5100_fd.mkdir(parents=True, exist_ok=True)
        (pid5100_fd / "11").symlink_to(active_lock)

        self.assertTrue(self.supervisor.is_server_busy())
        self.assertFalse(stale_lock.exists())
        self.assertFalse(cli_stale_lock.exists())
        self.assertTrue(active_lock.exists())
        self.assertTrue(notes_file.exists())

        self.assertTrue(self.supervisor.is_server_busy())
        self.assertTrue(active_lock.exists())

    def test_verify_turn_safety(self):
        # When server is idle
        self.supervisor.verify_turn_safety(force=False)

        # When server is busy
        presence_dir = self.gemini_dir / "antigravity" / "presence"
        presence_dir.mkdir(parents=True)
        turn_lock = presence_dir / "turn.lock"
        turn_lock.touch()
        pid_dir = self.proc_dir / "123" / "fd"
        pid_dir.mkdir(parents=True, exist_ok=True)
        (pid_dir / "0").symlink_to(turn_lock)

        # Mock locate_language_server_pid to return active PID
        with patch.object(self.supervisor, "locate_language_server_pid", return_value=123):
            # Without force: raises ActiveTurnRunningError
            with self.assertRaises(ActiveTurnRunningError):
                self.supervisor.verify_turn_safety(force=False)

            # With force: succeeds without raising
            self.supervisor.verify_turn_safety(force=True)

    def test_restart_language_server(self):
        # Server not running
        with patch.object(self.supervisor, "locate_language_server_pid", return_value=None):
            self.assertFalse(self.supervisor.restart_language_server())

        # Server running and idle
        with patch.object(self.supervisor, "locate_language_server_pid", return_value=456):
            with patch.object(self.supervisor, "is_server_busy", return_value=False):
                with patch.object(self.supervisor, "_send_signal") as mock_send:
                    with patch.object(self.supervisor, "_poll_process_exit", return_value=True) as mock_poll:
                        res = self.supervisor.restart_language_server(force=False)
                        self.assertTrue(res)
                        mock_send.assert_called_once_with(456, signal.SIGTERM)
                        mock_poll.assert_called_once_with(456, timeout=3.0)

        # Server running and busy without force
        with patch.object(self.supervisor, "locate_language_server_pid", return_value=456):
            with patch.object(self.supervisor, "is_server_busy", return_value=True):
                with self.assertRaises(ActiveTurnRunningError):
                    self.supervisor.restart_language_server(force=False)

    def test_restart_language_server_force_clean_sigterm_no_sigkill(self):
        with patch.object(self.supervisor, "locate_language_server_pid", return_value=456):
            with patch.object(self.supervisor, "is_server_busy", return_value=False):
                with patch.object(self.supervisor, "_send_signal") as mock_send:
                    with patch.object(self.supervisor, "_poll_process_exit", return_value=True) as mock_poll:
                        res = self.supervisor.restart_language_server(force=True)
                        self.assertTrue(res)
                        mock_send.assert_called_once_with(456, signal.SIGTERM)
                        mock_poll.assert_called_once_with(456, timeout=3.0)

    def test_restart_language_server_sigkill_escalation_on_timeout(self):
        with patch.object(self.supervisor, "locate_language_server_pid", return_value=456):
            with patch.object(self.supervisor, "is_server_busy", return_value=False):
                with patch.object(self.supervisor, "_send_signal") as mock_send:
                    with patch.object(self.supervisor, "_poll_process_exit", side_effect=[False, True]) as mock_poll:
                        res = self.supervisor.restart_language_server(force=True)
                        self.assertTrue(res)
                        mock_send.assert_has_calls([call(456, signal.SIGTERM), call(456, signal.SIGKILL)], any_order=False)
                        mock_poll.assert_has_calls([call(456, timeout=3.0), call(456, timeout=1.0)], any_order=False)

    def test_restart_language_server_sigkill_escalation_fails_after_sigkill(self):
        with patch.object(self.supervisor, "locate_language_server_pid", return_value=456):
            with patch.object(self.supervisor, "is_server_busy", return_value=False):
                with patch.object(self.supervisor, "_send_signal") as mock_send:
                    with patch.object(self.supervisor, "_poll_process_exit", side_effect=[False, False]) as mock_poll:
                        res = self.supervisor.restart_language_server(force=True)
                        self.assertFalse(res)
                        mock_send.assert_has_calls([call(456, signal.SIGTERM), call(456, signal.SIGKILL)], any_order=False)
                        mock_poll.assert_has_calls([call(456, timeout=3.0), call(456, timeout=1.0)], any_order=False)

    def test_restart_language_server_no_escalation_when_not_force(self):
        with patch.object(self.supervisor, "locate_language_server_pid", return_value=456):
            with patch.object(self.supervisor, "is_server_busy", return_value=False):
                with patch.object(self.supervisor, "_send_signal") as mock_send:
                    with patch.object(self.supervisor, "_poll_process_exit", return_value=False) as mock_poll:
                        res = self.supervisor.restart_language_server(force=False)
                        self.assertFalse(res)
                        mock_send.assert_called_once_with(456, signal.SIGTERM)
                        mock_poll.assert_called_once_with(456, timeout=3.0)

    def test_restart_language_server_sigkill_handles_oserror(self):
        with patch.object(self.supervisor, "locate_language_server_pid", return_value=456):
            with patch.object(self.supervisor, "is_server_busy", return_value=False):
                with patch.object(self.supervisor, "_send_signal", side_effect=[None, OSError("Process died")]) as mock_send:
                    with patch.object(self.supervisor, "_poll_process_exit", side_effect=[False, True]) as mock_poll:
                        res = self.supervisor.restart_language_server(force=True)
                        self.assertTrue(res)
                        mock_send.assert_has_calls([call(456, signal.SIGTERM), call(456, signal.SIGKILL)], any_order=False)
                        mock_poll.assert_has_calls([call(456, timeout=3.0), call(456, timeout=1.0)], any_order=False)

    def test_restart_language_server_force_when_busy(self):
        with patch.object(self.supervisor, "locate_language_server_pid", return_value=456):
            with patch.object(self.supervisor, "is_server_busy", return_value=True):
                with patch.object(self.supervisor, "_send_signal") as mock_send:
                    with patch.object(self.supervisor, "_poll_process_exit", return_value=True) as mock_poll:
                        res = self.supervisor.restart_language_server(force=True)
                        self.assertTrue(res)
                        mock_send.assert_called_once_with(456, signal.SIGTERM)
                        mock_poll.assert_called_once_with(456, timeout=3.0)

    def test_restart_language_server_force_pid_none(self):
        with patch.object(self.supervisor, "locate_language_server_pid", return_value=None):
            self.assertFalse(self.supervisor.restart_language_server(force=True))

    def test_restart_language_server_sigterm_process_lookup_error(self):
        with patch.object(self.supervisor, "locate_language_server_pid", return_value=456):
            with patch.object(self.supervisor, "is_server_busy", return_value=False):
                with patch.object(self.supervisor, "_send_signal", side_effect=ProcessLookupError("Process disappeared")):
                    with patch.object(self.supervisor, "_poll_process_exit") as mock_poll:
                        res = self.supervisor.restart_language_server(force=True)
                        self.assertTrue(res)
                        mock_poll.assert_not_called()

    def test_restart_language_server_sigterm_process_lookup_error_without_force(self):
        with patch.object(self.supervisor, "locate_language_server_pid", return_value=456):
            with patch.object(self.supervisor, "is_server_busy", return_value=False):
                with patch.object(self.supervisor, "_send_signal", side_effect=ProcessLookupError("Process disappeared")):
                    with patch.object(self.supervisor, "_poll_process_exit") as mock_poll:
                        res = self.supervisor.restart_language_server(force=False)
                        self.assertTrue(res)
                        mock_poll.assert_not_called()

    def test_restart_language_server_sigterm_permission_error_short_circuits_without_force(self):
        with patch.object(self.supervisor, "locate_language_server_pid", return_value=456):
            with patch.object(self.supervisor, "is_server_busy", return_value=False):
                with patch.object(self.supervisor, "_send_signal", side_effect=PermissionError("Operation not permitted")):
                    with patch.object(self.supervisor, "_poll_process_exit") as mock_poll:
                        res = self.supervisor.restart_language_server(force=False)
                        self.assertFalse(res)
                        mock_poll.assert_not_called()

    def test_restart_language_server_sigterm_permission_error_short_circuits_with_force(self):
        with patch.object(self.supervisor, "locate_language_server_pid", return_value=456):
            with patch.object(self.supervisor, "is_server_busy", return_value=False):
                with patch.object(self.supervisor, "_send_signal", side_effect=PermissionError("Operation not permitted")) as mock_send:
                    with patch.object(self.supervisor, "_poll_process_exit") as mock_poll:
                        res = self.supervisor.restart_language_server(force=True)
                        self.assertFalse(res)
                        mock_send.assert_called_once_with(456, signal.SIGTERM)
                        mock_poll.assert_not_called()

    def test_restart_language_server_sigkill_permission_error_short_circuits(self):
        with patch.object(self.supervisor, "locate_language_server_pid", return_value=456):
            with patch.object(self.supervisor, "is_server_busy", return_value=False):
                with patch.object(self.supervisor, "_send_signal", side_effect=[None, PermissionError("Operation not permitted")]) as mock_send:
                    with patch.object(self.supervisor, "_poll_process_exit", return_value=False) as mock_poll:
                        res = self.supervisor.restart_language_server(force=True)
                        self.assertFalse(res)
                        mock_send.assert_has_calls([call(456, signal.SIGTERM), call(456, signal.SIGKILL)])
                        mock_poll.assert_called_once_with(456, timeout=3.0)

    def test_poll_process_exit_permission_error_returns_false(self):
        with patch("os.kill", side_effect=PermissionError(1, "Operation not permitted")):
            self.assertFalse(self.supervisor._poll_process_exit(456, timeout=0.1))

    def test_poll_process_exit_req_4_scn_001_process_terminates(self):
        """[REQ-4-SCN-001] Detects process termination via ProcessLookupError or ESRCH and returns True."""
        with self.subTest(error="ProcessLookupError"):
            with patch("os.kill", side_effect=ProcessLookupError):
                self.assertTrue(self.supervisor._poll_process_exit(100, timeout=1.0))

        with self.subTest(error="ESRCH"):
            with patch("os.kill", side_effect=OSError(3, "No such process")):
                self.assertTrue(self.supervisor._poll_process_exit(100, timeout=1.0))

        with self.subTest(behavior="exits_on_second_poll"):
            with patch("os.kill", side_effect=[None, ProcessLookupError]):
                with patch("time.sleep") as mock_sleep:
                    self.assertTrue(self.supervisor._poll_process_exit(100, timeout=1.0))
                    mock_sleep.assert_called_once_with(0.1)

    def test_poll_process_exit_req_4_scn_002_process_alive_times_out(self):
        """[REQ-4-SCN-002] Returns False deterministically when process remains alive beyond timeout."""
        with patch("os.kill", return_value=None):
            with patch("time.time", side_effect=[0.0, 0.05, 0.15, 0.25]):
                with patch("time.sleep"):
                    self.assertFalse(self.supervisor._poll_process_exit(100, timeout=0.2))

    def test_poll_process_exit_dead_code_eliminated(self):
        """[REQ-4-SCN-001][REQ-4-SCN-002] AST verification that duplicate loop and dead code are pruned."""
        import ast
        import inspect
        import textwrap

        source = textwrap.dedent(inspect.getsource(ProcessSupervisor._poll_process_exit))
        tree = ast.parse(source)
        fn_node = tree.body[0]
        self.assertIsInstance(fn_node, ast.FunctionDef)

        statements = [stmt for stmt in fn_node.body if not isinstance(stmt, ast.Expr)]
        while_loops = [stmt for stmt in statements if isinstance(stmt, ast.While)]
        self.assertEqual(len(while_loops), 1, "Expected exactly 1 while loop in _poll_process_exit")

        return_indices = [idx for idx, stmt in enumerate(statements) if isinstance(stmt, ast.Return)]
        self.assertEqual(len(return_indices), 1, "Expected exactly 1 top-level return in _poll_process_exit")
        self.assertEqual(return_indices[0], len(statements) - 1, "No statements may follow return statement")

    def test_send_signal_dispatches_via_os_kill(self):
        """_send_signal dispatches signal to target process via os.kill."""
        sup = ProcessSupervisor(gemini_dir=self.gemini_dir, proc_dir=self.proc_dir)
        with patch("os.kill") as mock_kill:
            sup._send_signal(99999, signal.SIGTERM)
            mock_kill.assert_called_once_with(99999, signal.SIGTERM)

    def test_get_cloud_code_endpoint_from_proc_null_separated(self):
        pid = self.proc_dir / "777"
        pid.mkdir()
        cmd = b"/opt/antigravity/language_server\x00--standalone\x00--cloud_code_endpoint\x00https://daily-cloudcode-pa.googleapis.com\x00"
        (pid / "cmdline").write_bytes(cmd)
        endpoint = self.supervisor.get_cloud_code_endpoint(pid=777)
        self.assertEqual(endpoint, "https://daily-cloudcode-pa.googleapis.com")

    def test_get_cloud_code_endpoint_from_proc_equal_separated(self):
        pid = self.proc_dir / "778"
        pid.mkdir()
        cmd = b"/opt/antigravity/language_server\x00--standalone\x00--cloud_code_endpoint=https://custom-cloudcode.googleapis.com\x00"
        (pid / "cmdline").write_bytes(cmd)
        endpoint = self.supervisor.get_cloud_code_endpoint(pid=778)
        self.assertEqual(endpoint, "https://custom-cloudcode.googleapis.com")

    def test_get_cloud_code_endpoint_from_proc_space_separated(self):
        pid = self.proc_dir / "779"
        pid.mkdir()
        cmd = b"/opt/antigravity/language_server --standalone --cloud_code_endpoint https://daily-cloudcode-pa.googleapis.com"
        (pid / "cmdline").write_bytes(cmd)
        endpoint = self.supervisor.get_cloud_code_endpoint(pid=779)
        self.assertEqual(endpoint, "https://daily-cloudcode-pa.googleapis.com")

    def test_get_cloud_code_endpoint_no_server_running(self):
        with patch.object(self.supervisor, "locate_language_server_pid", return_value=None):
            self.assertIsNone(self.supervisor.get_cloud_code_endpoint())

    def test_get_cloud_code_endpoint_missing_flag(self):
        pid = self.proc_dir / "780"
        pid.mkdir()
        cmd = b"/opt/antigravity/language_server\x00--standalone\x00--port\x008080\x00"
        (pid / "cmdline").write_bytes(cmd)
        self.assertIsNone(self.supervisor.get_cloud_code_endpoint(pid=780))

    def test_get_cloud_code_endpoint_invalid_scheme(self):
        pid = self.proc_dir / "781"
        pid.mkdir()
        cmd = b"/opt/antigravity/language_server\x00--standalone\x00--cloud_code_endpoint\x00ftp://invalid-scheme.com\x00"
        (pid / "cmdline").write_bytes(cmd)
        self.assertIsNone(self.supervisor.get_cloud_code_endpoint(pid=781))

    def test_get_cloud_code_endpoint_quoted_and_trailing_slash(self):
        pid1 = self.proc_dir / "782"
        pid1.mkdir()
        cmd1 = b"/opt/antigravity/language_server\x00--standalone\x00--cloud_code_endpoint=\"https://daily-cloudcode-pa.googleapis.com/\"\x00"
        (pid1 / "cmdline").write_bytes(cmd1)
        self.assertEqual(
            self.supervisor.get_cloud_code_endpoint(pid=782),
            "https://daily-cloudcode-pa.googleapis.com",
        )

        pid2 = self.proc_dir / "783"
        pid2.mkdir()
        cmd2 = b"/opt/antigravity/language_server\x00--standalone\x00--cloud_code_endpoint\x00'https://daily-cloudcode-pa.googleapis.com/'\x00"
        (pid2 / "cmdline").write_bytes(cmd2)
        self.assertEqual(
            self.supervisor.get_cloud_code_endpoint(pid=783),
            "https://daily-cloudcode-pa.googleapis.com",
        )

    def test_get_cloud_code_endpoint_ps_fallback(self):
        # When proc_dir is /proc and cmdline fails, ps fallback is used
        with patch.object(self.supervisor, "proc_dir", Path("/proc")):
            with patch("subprocess.run") as mock_run:
                mock_run.return_value.stdout = "/opt/language_server --standalone --cloud_code_endpoint=\"https://daily-cloudcode-pa.googleapis.com/\""
                endpoint = self.supervisor.get_cloud_code_endpoint(pid=99999)
                self.assertEqual(endpoint, "https://daily-cloudcode-pa.googleapis.com")

    def _write_proc_node(
        self,
        proc_pid: int,
        ppid: int | None = None,
        comm: str = "proc",
        state: str = "S",
        cmdline: bytes | None = None,
        raw_stat: str | None = None,
        proc_dir: Path | None = None,
    ) -> None:
        base_dir = proc_dir or self.proc_dir
        p_dir = base_dir / str(proc_pid)
        p_dir.mkdir(parents=True, exist_ok=True)
        if raw_stat is not None:
            (p_dir / "stat").write_text(raw_stat, encoding="utf-8")
        elif ppid is not None:
            (p_dir / "stat").write_text(
                f"{proc_pid} ({comm}) {state} {ppid} {proc_pid} {proc_pid} 0 -1 4194304",
                encoding="utf-8",
            )
        if cmdline is not None:
            (p_dir / "cmdline").write_bytes(cmdline)

    def test_is_invoked_by_language_server_err_001_missing_malformed_permission_error(self):
        """[DEFER-RELOAD-ERR-001] Missing, malformed, or unreadable stat fails safe to False."""
        # 1. Missing stat file
        self.assertFalse(self.supervisor.is_invoked_by_language_server(current_pid=9001))

        # 2. Malformed stat: missing ')' delimiter
        self._write_proc_node(9002, raw_stat="9002 (broken S 100 9002 9002")
        self.assertFalse(self.supervisor.is_invoked_by_language_server(current_pid=9002))

        # 3. Malformed stat: insufficient fields after ')'
        self._write_proc_node(9003, raw_stat="9003 (truncated) S")
        self.assertFalse(self.supervisor.is_invoked_by_language_server(current_pid=9003))

        # 4. Malformed stat: non-integer ppid
        self._write_proc_node(9004, raw_stat="9004 (badppid) S not_an_int 9004")
        self.assertFalse(self.supervisor.is_invoked_by_language_server(current_pid=9004))

        # 5. PermissionError reading stat file
        self._write_proc_node(9005, ppid=100)
        stat_9005 = self.proc_dir / "9005" / "stat"
        orig_read_bytes = Path.read_bytes

        def mock_read_bytes(path_obj: Path) -> bytes:
            if path_obj == stat_9005:
                raise PermissionError(13, "Permission denied")
            return orig_read_bytes(path_obj)

        with patch.object(Path, "read_bytes", side_effect=mock_read_bytes, autospec=True):
            self.assertFalse(self.supervisor.is_invoked_by_language_server(current_pid=9005))

        # 6. Malformed stat: missing '(' or inverted ')('
        self._write_proc_node(9006, raw_stat="9006 broken) S 100 9006")
        self.assertFalse(self.supervisor.is_invoked_by_language_server(current_pid=9006))
        self._write_proc_node(9007, raw_stat="9007 )inverted( S 100 9007")
        self.assertFalse(self.supervisor.is_invoked_by_language_server(current_pid=9007))

        # 7. Non-UTF8 bytes in stat ppid and unreadable cmdline on target server
        self._write_proc_node(9008, ppid=9009)
        (self.proc_dir / "9008" / "stat").write_bytes(b"9008 (badbytes) S \xff\xfe 9008\n")
        self.assertFalse(self.supervisor.is_invoked_by_language_server(current_pid=9008))

        self._write_proc_node(
            9010,
            ppid=1,
            comm="language_server",
            cmdline=b"/opt/antigravity/language_server\x00--standalone\x00",
        )
        self._write_proc_node(9011, ppid=9010, comm="child")
        cmdline_9010 = self.proc_dir / "9010" / "cmdline"
        cmdline_9011 = self.proc_dir / "9011" / "cmdline"

        def mock_read_bytes_cmdline(path_obj: Path) -> bytes:
            if path_obj in (cmdline_9010, cmdline_9011):
                raise PermissionError(13, "Permission denied")
            return orig_read_bytes(path_obj)

        with patch.object(Path, "read_bytes", side_effect=mock_read_bytes_cmdline, autospec=True):
            # Unreadable cmdline on language_server fails safe to False when pid is None
            self.assertFalse(self.supervisor.is_invoked_by_language_server(current_pid=9011))

        def mock_read_bytes_intermediate_cmdline(path_obj: Path) -> bytes:
            if path_obj == cmdline_9011:
                raise PermissionError(13, "Permission denied")
            return orig_read_bytes(path_obj)

        with patch.object(Path, "read_bytes", side_effect=mock_read_bytes_intermediate_cmdline, autospec=True):
            # Unreadable cmdline on intermediate child still traverses stat up to ancestor
            self.assertTrue(self.supervisor.is_invoked_by_language_server(current_pid=9011))

        # 8. Non-existent proc_dir fails safe to False
        missing_proc_sup = ProcessSupervisor(
            gemini_dir=self.gemini_dir,
            proc_dir=Path(self.temp_dir.name) / "nonexistent-proc",
        )
        self.assertFalse(missing_proc_sup.is_invoked_by_language_server(current_pid=9011))

    def test_is_invoked_by_language_server_edge_003_spaces_and_nested_parens(self):
        """[DEFER-RELOAD-EDGE-003] Comm with spaces and nested parens parses ppid via rfind(')')."""
        self._write_proc_node(
            100,
            ppid=1,
            comm="language_server",
            cmdline=b"/opt/antigravity/language_server\x00--standalone\x00--port\x008080\x00",
        )
        self._write_proc_node(
            200,
            raw_stat="200 (language server (v2)) S 100 200 200 0 -1 4194304",
        )
        self._write_proc_node(
            300,
            ppid=200,
            comm="agy-switch",
            cmdline=b"python3\x00agy-switch\x00switch\x00",
        )

        self.assertTrue(self.supervisor.is_invoked_by_language_server(current_pid=200))
        self.assertTrue(self.supervisor.is_invoked_by_language_server(current_pid=300))

        # Non-UTF8 bytes inside (comm) and cmdline still parse ppid and match safely
        self._write_proc_node(
            105,
            ppid=1,
            comm="language_server",
            cmdline=b"/opt/antigravity/language_server\x00--arg=\xff\xfe\x00--standalone\x00",
        )
        self._write_proc_node(205, ppid=105)
        (self.proc_dir / "205" / "stat").write_bytes(b"205 (lang\xff\xfe server (v2)) S 105 205 205\n")
        self.assertTrue(self.supervisor.is_invoked_by_language_server(current_pid=205))

    def test_is_invoked_by_language_server_edge_001_cycle_and_depth_bound(self):
        """[DEFER-RELOAD-EDGE-001] Cyclic ppid loop and >64 hop chains terminate safely as False."""
        # 1. Two-node cycle: 100 -> 101 -> 100
        self._write_proc_node(100, ppid=101, comm="loop-a")
        self._write_proc_node(101, ppid=100, comm="loop-b")
        self.assertFalse(self.supervisor.is_invoked_by_language_server(current_pid=100))

        # 2. Self-loop: 102 -> 102
        self._write_proc_node(102, ppid=102, comm="self-loop")
        self.assertFalse(self.supervisor.is_invoked_by_language_server(current_pid=102))

        # 2b. Non-root cycle entered after initial hop: 103 -> 104 -> 105 -> 104
        self._write_proc_node(103, ppid=104, comm="entry")
        self._write_proc_node(104, ppid=105, comm="cycle-1")
        self._write_proc_node(105, ppid=104, comm="cycle-2")
        self.assertFalse(self.supervisor.is_invoked_by_language_server(current_pid=103))

        # 3. Chain exceeding 64 hops (65 hops from 1000 to 1065): stops before 1065
        for cur in range(1000, 1065):
            self._write_proc_node(cur, ppid=cur + 1, comm=f"hop-{cur - 1000}")
        self._write_proc_node(
            1065,
            ppid=1,
            comm="language_server",
            cmdline=b"/opt/antigravity/language_server\x00--standalone\x00",
        )
        self.assertFalse(self.supervisor.is_invoked_by_language_server(current_pid=1000))

        # Starting at 1001 puts 1065 at exactly 64 hops -> detected
        self.assertTrue(self.supervisor.is_invoked_by_language_server(current_pid=1001))

    def test_is_invoked_by_language_server_ancestry_cycle_and_depth_bound(self):
        """[DEFER-RELOAD-EDGE-001] Terminates deterministically on ppid cycle or >64 hops."""
        orig_read_bytes = Path.read_bytes

        with self.subTest("cyclic_ppid_loop_100_101_100"):
            proc_cycle = Path(self.temp_dir.name) / "proc_cycle"
            proc_cycle.mkdir(parents=True, exist_ok=True)
            self._write_proc_node(100, ppid=101, comm="loop-a", proc_dir=proc_cycle)
            self._write_proc_node(101, ppid=100, comm="loop-b", proc_dir=proc_cycle)
            cycle_sup = ProcessSupervisor(gemini_dir=self.gemini_dir, proc_dir=proc_cycle)

            read_counts: dict[Path, int] = {}

            def tracked_read_bytes(path_obj: Path) -> bytes:
                read_counts[path_obj] = read_counts.get(path_obj, 0) + 1
                return orig_read_bytes(path_obj)

            with patch.object(Path, "read_bytes", side_effect=tracked_read_bytes, autospec=True):
                self.assertFalse(cycle_sup.is_invoked_by_language_server(current_pid=100))

            self.assertLessEqual(read_counts.get(proc_cycle / "100" / "stat", 0), 1)
            self.assertLessEqual(read_counts.get(proc_cycle / "101" / "stat", 0), 1)
            self.assertLessEqual(read_counts.get(proc_cycle / "100" / "cmdline", 0), 1)
            self.assertLessEqual(read_counts.get(proc_cycle / "101" / "cmdline", 0), 1)

        with self.subTest("ancestry_chain_exceeding_64_hops_from_pid_100"):
            proc_deep = Path(self.temp_dir.name) / "proc_deep"
            proc_deep.mkdir(parents=True, exist_ok=True)
            for cur in range(100, 170):
                self._write_proc_node(cur, ppid=cur + 1, comm=f"hop-{cur - 100}", proc_dir=proc_deep)
            self._write_proc_node(170, ppid=1, comm="root", proc_dir=proc_deep)
            deep_sup = ProcessSupervisor(gemini_dir=self.gemini_dir, proc_dir=proc_deep)

            # 70-hop chain with no language_server terminates cleanly at hop 64 as False
            self.assertFalse(deep_sup.is_invoked_by_language_server(current_pid=100))

            # Placing language_server beyond the 64-hop limit (at hop 65 = PID 165) is not reached
            self._write_proc_node(
                165,
                ppid=166,
                comm="language_server",
                cmdline=b"/opt/antigravity/language_server\x00--standalone\x00",
                proc_dir=proc_deep,
            )
            deep_reads: list[Path] = []

            def tracked_deep_reads(path_obj: Path) -> bytes:
                deep_reads.append(path_obj)
                return orig_read_bytes(path_obj)

            with patch.object(Path, "read_bytes", side_effect=tracked_deep_reads, autospec=True):
                self.assertFalse(deep_sup.is_invoked_by_language_server(current_pid=100))

            self.assertNotIn(proc_deep / "164" / "stat", deep_reads)
            self.assertNotIn(proc_deep / "165" / "cmdline", deep_reads)

            # Placing language_server at exactly 64 hops (PID 164) is within the bound
            self._write_proc_node(
                164,
                ppid=165,
                comm="language_server",
                cmdline=b"/opt/antigravity/language_server\x00--standalone\x00",
                proc_dir=proc_deep,
            )
            self.assertTrue(deep_sup.is_invoked_by_language_server(current_pid=100))

    def test_is_invoked_by_language_server_pid_matching_and_non_descendant(self):
        """Matches explicit target pid in lineage and returns False for non-descendants."""
        # Unrelated language_server at PID 999
        self._write_proc_node(
            999,
            ppid=1,
            comm="language_server",
            cmdline=b"/opt/antigravity/language_server\x00--standalone\x00",
        )
        # Process chain 400 -> 300 -> 1 (init)
        self._write_proc_node(1, ppid=0, comm="systemd", cmdline=b"/sbin/init\x00")
        self._write_proc_node(300, ppid=1, comm="bash", cmdline=b"/bin/bash\x00")
        self._write_proc_node(
            400,
            ppid=300,
            comm="language_server_helper",
            # Contains language_server without --standalone -> must not false-positive
            cmdline=b"/opt/antigravity/language_server_helper\x00--daemon\x00",
        )

        self.assertFalse(self.supervisor.is_invoked_by_language_server(current_pid=400))
        self.assertFalse(self.supervisor.is_invoked_by_language_server(pid=999, current_pid=400))
        self.assertTrue(self.supervisor.is_invoked_by_language_server(pid=300, current_pid=400))

        # Default current_pid=None resolves os.getpid() cleanly
        with patch("os.getpid", return_value=400):
            self.assertFalse(self.supervisor.is_invoked_by_language_server())
            self.assertTrue(self.supervisor.is_invoked_by_language_server(pid=300))

        # Invalid/boundary PIDs and PID 1 handling
        self.assertFalse(self.supervisor.is_invoked_by_language_server(current_pid=0))
        self.assertFalse(self.supervisor.is_invoked_by_language_server(pid=0, current_pid=0))
        self.assertFalse(self.supervisor.is_invoked_by_language_server(current_pid=-5))
        self.assertFalse(self.supervisor.is_invoked_by_language_server(current_pid=1))
        self.assertTrue(self.supervisor.is_invoked_by_language_server(current_pid=999))

        # Negative ppid terminates cleanly as False
        self._write_proc_node(500, ppid=-1, comm="negative-ppid")
        self.assertFalse(self.supervisor.is_invoked_by_language_server(current_pid=500))

        # Container PID 1 acting as language_server is detected when current_pid=1
        self._write_proc_node(
            1,
            ppid=0,
            comm="language_server",
            cmdline=b"/opt/antigravity/language_server\x00--standalone\x00",
        )
        self.assertTrue(self.supervisor.is_invoked_by_language_server(current_pid=1))

    def test_is_transcript_record_quiescent_global_quiescence_edge_001(self):
        """[GLOBAL-QUIESCENCE-EDGE-001]: Only PLANNER_RESPONSE DONE without tool_calls is quiescent."""
        quiescent_cases = [
            ("planner_done_no_tool_calls", {"type": "PLANNER_RESPONSE", "status": "DONE"}),
            (
                "trimmed_case_insensitive_empty_tool_calls",
                {"type": " planner_response ", "status": " done ", "tool_calls": []},
            ),
            (
                "planner_done_null_tool_calls",
                {"type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": None},
            ),
            (
                "planner_done_empty_dict_tool_calls",
                {"type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": {}},
            ),
        ]
        for label, record in quiescent_cases:
            with self.subTest(case=label):
                self.assertTrue(is_transcript_record_quiescent(record))

        non_quiescent_cases: list[tuple[str, object]] = [
            (
                "planner_done_with_tool_calls",
                {"type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run"}]},
            ),
            (
                "planner_done_with_empty_dict_in_tool_calls_list",
                {"type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{}]},
            ),
            (
                "planner_done_with_non_empty_dict_tool_calls",
                {"type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": {"name": "run"}},
            ),
            (
                "planner_done_with_str_tool_calls",
                {"type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": "x"},
            ),
            (
                "planner_done_with_empty_str_tool_calls",
                {"type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": ""},
            ),
            (
                "planner_done_with_zero_tool_calls",
                {"type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": 0},
            ),
            (
                "planner_done_with_false_tool_calls",
                {"type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": False},
            ),
            ("user_input", {"type": "USER_INPUT"}),
            ("user_input_done", {"type": "USER_INPUT", "status": "DONE"}),
            ("generic_done", {"type": "GENERIC", "status": "DONE"}),
            ("message_done", {"type": "MESSAGE", "status": "DONE"}),
            ("planner_in_progress", {"type": "PLANNER_RESPONSE", "status": "IN_PROGRESS"}),
            ("planner_running", {"type": "PLANNER_RESPONSE", "status": "RUNNING"}),
            ("planner_streaming", {"type": "PLANNER_RESPONSE", "status": "STREAMING"}),
            ("non_string_type_int", {"type": 123, "status": "DONE"}),
            ("non_string_status_none", {"type": "PLANNER_RESPONSE", "status": None}),
            ("non_string_status_bool", {"type": "PLANNER_RESPONSE", "status": True}),
            ("missing_status", {"type": "PLANNER_RESPONSE"}),
            ("missing_type", {"status": "DONE"}),
            ("none_record", None),
            ("list_record", []),
            ("str_record", "PLANNER_RESPONSE"),
            ("int_record", 123),
        ]
        for label, record in non_quiescent_cases:
            with self.subTest(case=label):
                self.assertFalse(is_transcript_record_quiescent(record))

    def test_has_active_child_processes_sidecar_exclusion_and_tool_shells(self):
        """[GLOBAL-QUIESCENCE-001][GLOBAL-QUIESCENCE-EDGE-003]: Excludes Node sidecar_sdk but flags tool shells."""
        self._write_proc_node(
            500,
            ppid=1,
            comm="language_server",
            cmdline=b"/opt/antigravity/language_server\x00--standalone\x00--enable_sidecars\x00",
        )
        # Persistent Node.js sidecar_sdk child (PID 501) -> excluded
        self._write_proc_node(
            501,
            ppid=500,
            comm="node",
            cmdline=b"node\x00/opt/antigravity/sidecar_sdk/index.js\x00",
        )
        # Zombie child (PID 509) -> excluded
        self._write_proc_node(509, ppid=500, comm="defunct", state="Z")

        self.assertFalse(self.supervisor.has_active_child_processes(500))
        self.assertFalse(self.supervisor.has_active_child_processes())
        self.assertFalse(self.supervisor.is_server_busy(500))

        # Second sidecar via nodejs + VM flags -> still excluded
        self._write_proc_node(
            504,
            ppid=500,
            comm="nodejs",
            cmdline=b"/usr/bin/nodejs\x00--max-old-space-size=4096\x00/opt/antigravity/sidecar_sdk/dist/main.mjs\x00--stdio\x00",
        )
        # Full path node with --inspect and --enable_sidecars -> still excluded
        self._write_proc_node(
            505,
            ppid=500,
            comm="node",
            cmdline=b"/usr/local/bin/node\x00--inspect\x00/opt/antigravity/sidecar_sdk/dist/main.js\x00--enable_sidecars\x00",
        )
        self.assertFalse(self.supervisor.has_active_child_processes(500))

        # Non-zombie states (R, D, T) on non-sidecar children are all active
        for state in ("R", "D", "T"):
            with self.subTest(non_zombie_state=state):
                self._write_proc_node(
                    506,
                    ppid=500,
                    comm="worker",
                    state=state,
                    cmdline=b"/usr/bin/python3\x00worker.py\x00",
                )
                self.assertTrue(self.supervisor.has_active_child_processes(500))
        (self.proc_dir / "506" / "stat").unlink()
        (self.proc_dir / "506" / "cmdline").unlink()
        (self.proc_dir / "506").rmdir()

        # Bash tool child (PID 502) -> active
        self._write_proc_node(
            502,
            ppid=500,
            comm="bash",
            cmdline=b"/bin/bash\x00-c\x00pytest\x00",
        )
        self.assertTrue(self.supervisor.has_active_child_processes(500))
        self.assertTrue(self.supervisor.is_server_busy(500))

        # Remove PID 502, add bash child mentioning "sidecar_sdk" (PID 503) -> [GLOBAL-QUIESCENCE-EDGE-003] active
        (self.proc_dir / "502" / "stat").unlink()
        (self.proc_dir / "502" / "cmdline").unlink()
        (self.proc_dir / "502").rmdir()
        self._write_proc_node(
            503,
            ppid=500,
            comm="bash",
            cmdline=b"/bin/bash\x00-c\x00grep -r sidecar_sdk scripts/\x00",
        )
        self.assertTrue(self.supervisor.has_active_child_processes(500))
        self.assertTrue(self.supervisor.is_server_busy(500))

    def test_has_active_child_processes_unreadable_cmdline_and_node_edge_cases(self):
        """[GLOBAL-QUIESCENCE-ERR-002]: Missing/unreadable cmdline and non-sidecar Node scripts fail safe to True."""
        self._write_proc_node(
            500,
            ppid=1,
            comm="language_server",
            cmdline=b"/opt/antigravity/language_server\x00--standalone\x00",
        )
        # Invalid/zero/negative PID never matches init/kthreadd ppid=0
        self._write_proc_node(1, ppid=0, comm="systemd", cmdline=b"/sbin/init\x00")
        self.assertFalse(self.supervisor.has_active_child_processes(0))
        self.assertFalse(self.supervisor.has_active_child_processes(-1))

        # Unreadable /proc/<other_pid>/stat on unrelated process is skipped safely
        self._write_proc_node(
            501,
            ppid=500,
            comm="node",
            cmdline=b"node\x00/opt/antigravity/sidecar_sdk/index.js\x00",
        )
        self._write_proc_node(549, ppid=1, comm="other", cmdline=b"/bin/sleep\x0010\x00")
        unreadable_stat = self.proc_dir / "549" / "stat"
        orig_read_bytes = Path.read_bytes

        def mock_read_unreadable_stat(path_obj: Path) -> bytes:
            if path_obj == unreadable_stat:
                raise PermissionError(13, "Permission denied")
            return orig_read_bytes(path_obj)

        with patch.object(Path, "read_bytes", side_effect=mock_read_unreadable_stat, autospec=True):
            self.assertFalse(self.supervisor.has_active_child_processes(500))

        # Missing /proc/550/cmdline -> fails safe to True
        self._write_proc_node(550, ppid=500, comm="unknown")
        self.assertTrue(self.supervisor.has_active_child_processes(500))
        self.assertTrue(self.supervisor.is_server_busy(500))

        # Clean up PID 550, test PermissionError reading /proc/551/cmdline
        (self.proc_dir / "550" / "stat").unlink()
        (self.proc_dir / "550").rmdir()
        self._write_proc_node(
            551,
            ppid=500,
            comm="node",
            cmdline=b"node\x00/opt/antigravity/sidecar_sdk/index.js\x00",
        )
        unreadable_cmdline = self.proc_dir / "551" / "cmdline"

        def mock_read_bytes(path_obj: Path) -> bytes:
            if path_obj == unreadable_cmdline:
                raise PermissionError(13, "Permission denied")
            return orig_read_bytes(path_obj)

        with patch.object(Path, "read_bytes", side_effect=mock_read_bytes, autospec=True):
            self.assertTrue(self.supervisor.has_active_child_processes(500))
            self.assertTrue(self.supervisor.is_server_busy(500))

        # Non-sidecar Node edge cases must all classify as busy (True)
        non_sidecar_cmdlines = [
            ("node_eval_sidecar", b"node\x00-e\x00console.log('sidecar_sdk')\x00"),
            ("node_combined_pe_flag", b"node\x00-pe\x00/opt/antigravity/sidecar_sdk/index.js\x00"),
            ("node_arg_sidecar", b"node\x00/tmp/worker.js\x00sidecar_sdk\x00"),
            ("node_flag_sidecar", b"node\x00/tmp/evil.js\x00--flag=sidecar_sdk\x00"),
            ("node_watch_path_sidecar", b"node\x00--watch-path\x00/opt/antigravity/sidecar_sdk\x00/tmp/evil.js\x00"),
            ("node_test_script", b"node\x00/tmp/test_sidecar_sdk.js\x00"),
            ("node_hyphen_script", b"node\x00/tmp/sidecar_sdk-test.js\x00"),
            ("node_dot_spec_script", b"node\x00/tmp/sidecar_sdk.spec.js\x00"),
            ("node_hyphen_dir_script", b"node\x00/tmp/sidecar_sdk-helper/run.js\x00"),
            ("node_no_script", b"node\x00--version\x00"),
            ("empty_cmdline", b"\x00"),
            ("blank_cmdline", b""),
        ]
        for label, cmdline in non_sidecar_cmdlines:
            with self.subTest(case=label):
                self._write_proc_node(551, ppid=500, comm="node", cmdline=cmdline)
                self.assertTrue(self.supervisor.has_active_child_processes(500))

    def _write_session_transcript(
        self,
        session_id: str,
        lines: list[str],
        *,
        cli: bool = False,
    ) -> Path:
        root_name = "antigravity-cli" if cli else "antigravity"
        transcript_path = (
            self.gemini_dir
            / root_name
            / "brain"
            / session_id
            / ".system_generated"
            / "logs"
            / "transcript.jsonl"
        )
        transcript_path.parent.mkdir(parents=True, exist_ok=True)
        content = "\n".join(lines) + ("\n" if lines else "")
        transcript_path.write_text(content, encoding="utf-8")
        return transcript_path

    def test_get_active_presence_lock_paths_public_and_alias(self):
        """Public get_active_presence_lock_paths() and _get_active_presence_lock_paths() alias return identical live locks."""
        desk_presence = self.gemini_dir / "antigravity" / "presence"
        cli_presence = self.gemini_dir / "antigravity-cli" / "presence"
        desk_presence.mkdir(parents=True, exist_ok=True)
        cli_presence.mkdir(parents=True, exist_ok=True)

        desk_lock = desk_presence / "tab-desk.lock"
        cli_lock = cli_presence / "tab-cli.lock"
        stale_lock = desk_presence / "stale.lock"
        desk_lock.touch()
        cli_lock.touch()
        stale_lock.touch()

        fd_dir = self.proc_dir / "500" / "fd"
        fd_dir.mkdir(parents=True, exist_ok=True)
        (fd_dir / "3").symlink_to(desk_lock)
        (fd_dir / "4").symlink_to(cli_lock)

        public_locks = self.supervisor.get_active_presence_lock_paths()
        alias_locks = self.supervisor._get_active_presence_lock_paths()

        self.assertEqual(public_locks, alias_locks)
        self.assertIn(desk_lock.resolve(), public_locks)
        self.assertIn(cli_lock.resolve(), public_locks)
        self.assertNotIn(stale_lock.resolve(), public_locks)
        self.assertNotIn(stale_lock, public_locks)

    def test_is_server_busy_global_quiescence_002_idle_tabs_with_sidecar(self):
        """[GLOBAL-QUIESCENCE-002]: Open idle tabs with PLANNER_RESPONSE DONE + sidecar_sdk return False."""
        self._write_proc_node(
            500,
            ppid=1,
            comm="language_server",
            cmdline=b"/opt/antigravity/language_server\x00--standalone\x00--enable_sidecars\x00",
        )
        self._write_proc_node(
            501,
            ppid=500,
            comm="node",
            cmdline=b"node\x00/opt/antigravity/sidecar_sdk/index.js\x00",
        )

        desk_presence = self.gemini_dir / "antigravity" / "presence"
        cli_presence = self.gemini_dir / "antigravity-cli" / "presence"
        desk_presence.mkdir(parents=True, exist_ok=True)
        cli_presence.mkdir(parents=True, exist_ok=True)

        tab_a_lock = desk_presence / "tab-a.lock"
        tab_b_lock = desk_presence / "tab-b.lock"
        cli_tab_lock = cli_presence / "tab-cli.lock"
        for lock in (tab_a_lock, tab_b_lock, cli_tab_lock):
            lock.touch()

        fd_dir = self.proc_dir / "500" / "fd"
        fd_dir.mkdir(parents=True, exist_ok=True)
        (fd_dir / "10").symlink_to(tab_a_lock)
        (fd_dir / "11").symlink_to(tab_b_lock)
        (fd_dir / "12").symlink_to(cli_tab_lock)

        self._write_session_transcript(
            "tab-a",
            [
                '{"type": "USER_INPUT", "content": "Hello"}',
                '{"type": "PLANNER_RESPONSE", "status": "DONE"}',
            ],
        )
        self._write_session_transcript(
            "tab-b",
            [
                '{"type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": []}',
            ],
        )
        self._write_session_transcript(
            "tab-cli",
            [
                '{"type": "PLANNER_RESPONSE", "status": "DONE"}',
            ],
            cli=True,
        )

        self.assertFalse(self.supervisor.is_server_busy())
        self.assertFalse(self.supervisor.is_server_busy(500))
        self.assertTrue(tab_a_lock.exists())
        self.assertTrue(tab_b_lock.exists())
        self.assertTrue(cli_tab_lock.exists())

    def test_is_server_busy_global_quiescence_003_mixed_idle_and_busy_tabs(self):
        """[GLOBAL-QUIESCENCE-003]: One idle tab and one mid-turn tab marks server busy (True)."""
        self._write_proc_node(
            500,
            ppid=1,
            comm="language_server",
            cmdline=b"/opt/antigravity/language_server\x00--standalone\x00",
        )
        desk_presence = self.gemini_dir / "antigravity" / "presence"
        desk_presence.mkdir(parents=True, exist_ok=True)
        tab_a_lock = desk_presence / "tab-a.lock"
        tab_b_lock = desk_presence / "tab-b.lock"
        tab_a_lock.touch()
        tab_b_lock.touch()

        fd_dir = self.proc_dir / "500" / "fd"
        fd_dir.mkdir(parents=True, exist_ok=True)
        (fd_dir / "10").symlink_to(tab_a_lock)
        (fd_dir / "11").symlink_to(tab_b_lock)

        self._write_session_transcript(
            "tab-a",
            ['{"type": "PLANNER_RESPONSE", "status": "DONE"}'],
        )

        non_quiescent_payloads = [
            ("user_input", '{"type": "USER_INPUT", "content": "Deploy"}'),
            ("generic_done", '{"type": "GENERIC", "status": "DONE"}'),
            (
                "planner_with_tool_calls",
                '{"type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command"}]}',
            ),
            ("planner_in_progress", '{"type": "PLANNER_RESPONSE", "status": "IN_PROGRESS"}'),
        ]
        for label, line in non_quiescent_payloads:
            with self.subTest(case=label):
                self._write_session_transcript("tab-b", [line])
                self.assertTrue(self.supervisor.is_server_busy())

    def test_is_server_busy_global_quiescence_err_001_and_edge_002_fail_safe(self):
        """[GLOBAL-QUIESCENCE-ERR-001][GLOBAL-QUIESCENCE-EDGE-002]: Fail safe busy on missing/empty/unreadable/partial/active transcript while pruning stale locks."""
        desk_presence = self.gemini_dir / "antigravity" / "presence"
        cli_presence = self.gemini_dir / "antigravity-cli" / "presence"
        desk_presence.mkdir(parents=True, exist_ok=True)
        cli_presence.mkdir(parents=True, exist_ok=True)

        live_lock = desk_presence / "session-new.lock"
        live_lock.touch()

        fd_dir = self.proc_dir / "5100" / "fd"
        fd_dir.mkdir(parents=True, exist_ok=True)
        (fd_dir / "11").symlink_to(live_lock)

        # 1. Missing transcript + stale locks across Desktop and CLI
        stale_desk = desk_presence / "stale.lock"
        stale_cli = cli_presence / "stale-cli.lock"
        stale_desk.touch()
        stale_cli.touch()
        self.assertTrue(self.supervisor.is_server_busy())
        self.assertFalse(stale_desk.exists())
        self.assertFalse(stale_cli.exists())
        self.assertTrue(live_lock.exists())

        # 2. Empty (0-byte) transcript
        transcript_path = self._write_session_transcript("session-new", [])
        stale_desk.touch()
        self.assertTrue(self.supervisor.is_server_busy())
        self.assertFalse(stale_desk.exists())
        self.assertTrue(live_lock.exists())

        # 3. Truncated streaming JSON after an earlier DONE record
        self._write_session_transcript(
            "session-new",
            [
                '{"type": "PLANNER_RESPONSE", "status": "DONE"}',
                '{"type": "PLANNER_RESPONSE", "stat',
            ],
        )
        self.assertTrue(self.supervisor.is_server_busy())

        # 4. Unreadable transcript (PermissionError) even if contents would be DONE
        self._write_session_transcript(
            "session-new",
            ['{"type": "PLANNER_RESPONSE", "status": "DONE"}'],
        )
        orig_open = open

        def mock_open(file, *args, **kwargs):
            if Path(file) == transcript_path:
                raise PermissionError(13, "Permission denied")
            return orig_open(file, *args, **kwargs)

        with patch("builtins.open", side_effect=mock_open):
            self.assertTrue(self.supervisor.is_server_busy())

        # Sanity: without PermissionError, the same DONE transcript returns False
        self.assertFalse(self.supervisor.is_server_busy())

        # 5. Non-quiescent records on live lock fail safe to True
        for label, line in (
            ("user_input", '{"type": "USER_INPUT", "content": "Run"}'),
            ("generic", '{"type": "GENERIC", "status": "DONE"}'),
            ("tool_calls", '{"type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "sh"}]}'),
        ):
            with self.subTest(case=label):
                self._write_session_transcript("session-new", [line])
                self.assertTrue(self.supervisor.is_server_busy())




class TestLayer1Formatters(unittest.TestCase):
    def test_format_countdown(self):
        curr = 1700000000.0
        self.assertEqual(format_countdown(None, curr), "-")
        self.assertEqual(format_countdown(curr - 10, curr), "expired")
        self.assertEqual(format_countdown(curr + 300, curr), "5m")
        self.assertEqual(format_countdown(curr + 3600 + 120, curr), "1h 2m")
        self.assertEqual(format_countdown(curr + 3600, curr), "1h")
        self.assertEqual(format_countdown(curr + 86400 + 7200, curr), "1d 2h")
        self.assertEqual(format_countdown(curr + 86400, curr), "1d")

    def test_format_gemini_quota_summary(self):
        # Empty / error
        self.assertEqual(_format_gemini_quota_summary({}), "Error / Unreachable")

        # Cached
        acc_cached = {"quota": {"gemini": {"quota": 80, "cached": True}}}
        self.assertEqual(_format_gemini_quota_summary(acc_cached), "80% (Cached)")

        # With buckets
        curr = 1700000000.0
        acc_buckets = {
            "quota": {
                "gemini": {
                    "quota": 90,
                    "buckets": {
                        "5h": {"quota": 90, "reset_time": curr + 3600},
                        "weekly": {"quota": 70, "reset_time": curr + 86400},
                    },
                }
            }
        }
        summary = _format_gemini_quota_summary(acc_buckets, current_timestamp=curr)
        self.assertIn("90%", summary)
        self.assertIn("5h: 90% (in 1h)", summary)
        self.assertIn("wk: 70% (in 1d)", summary)

    def test_format_model_quota_summary(self):
        self.assertEqual(_format_model_quota_summary(None), "Error / Unreachable")
        self.assertEqual(_format_model_quota_summary({}, model="claude"), "Error / Unreachable")
        self.assertEqual(_format_model_quota_summary({"quota": {"error": True}}, model="claude"), "Error / Unreachable")
        self.assertEqual(_format_model_quota_summary({"quota": {"claude": {"error": True}}}, model="claude"), "Error / Unreachable")

        acc_cached = {"quota": {"claude": {"quota": 60, "cached": True}}}
        self.assertEqual(_format_model_quota_summary(acc_cached, model="claude"), "60% (Cached)")

        curr = 1700000000.0
        acc_buckets = {
            "quota": {
                "claude": {
                    "quota": 75,
                    "buckets": {
                        "5h": {"quota": 75, "reset_time": curr + 1800},
                    },
                }
            }
        }
        summary = _format_model_quota_summary(acc_buckets, model="claude", current_timestamp=curr)
        self.assertIn("75%", summary)
        self.assertIn("5h: 75% (in 30m)", summary)

    def test_format_accounts_listicle_and_table(self):
        data = {
            "active": "acc1",
            "accounts": [
                {"name": "acc1", "email": "acc1@example.com", "is_active": True, "valid": True},
                {"name": "acc2", "email": "acc2@example.com", "is_active": False, "valid": True},
            ],
        }
        listicle = format_accounts_listicle(data, show_quota=False)
        self.assertIn("• [*] acc1 (acc1@example.com) [Active]", listicle)
        self.assertIn("• [ ] acc2 (acc2@example.com) [Standby]", listicle)
        self.assertIn("Active Account: acc1", listicle)

        table = format_accounts_table(data, show_quota=False)
        self.assertIn("* acc1", table)
        self.assertIn("  acc2", table)
        self.assertIn("Active Account: acc1", table)

    def test_format_accounts_claude_model(self):
        # [REQ-3-SCN-001] [REQ-3-SCN-002] [REQ-3-SCN-005]
        data = {
            "active": "acc1",
            "accounts": [
                {
                    "name": "acc1",
                    "email": "acc1@example.com",
                    "is_active": True,
                    "valid": True,
                    "quota": {
                        "gemini": {"quota": 80},
                        "claude": {"quota": 60},
                    },
                },
                {
                    "name": "acc2",
                    "email": "acc2@example.com",
                    "is_active": False,
                    "valid": True,
                    "quota": {
                        "gemini": {"quota": 50},
                        "claude": {"quota": 45, "cached": True},
                    },
                },
            ],
        }

        # [REQ-3-SCN-001]: Table with target_model="claude"
        table_claude = format_accounts_table(data, show_quota=True, target_model="claude")
        self.assertIn("CLAUDE QUOTA", table_claude)
        self.assertNotIn("GEMINI QUOTA", table_claude)
        self.assertIn("60%", table_claude)
        # [REQ-3-SCN-005]: Cached quota badge for Claude
        self.assertIn("45% (Cached)", table_claude)

        # Default / target_model="gemini"
        table_gemini = format_accounts_table(data, show_quota=True, target_model="gemini")
        self.assertIn("GEMINI QUOTA", table_gemini)
        self.assertNotIn("CLAUDE QUOTA", table_gemini)
        self.assertIn("80%", table_gemini)

        # [REQ-3-SCN-002]: Listicle with target_model="claude"
        listicle_claude = format_accounts_listicle(data, show_quota=True, target_model="claude")
        self.assertIn(" — Claude: 60%", listicle_claude)
        self.assertIn(" — Claude: 45% (Cached)", listicle_claude)
        self.assertNotIn(" — Gemini:", listicle_claude)

        # [REQ-3-SCN-004]: Listicle with target_model="gemini" (and default)
        listicle_gemini = format_accounts_listicle(data, show_quota=True, target_model="gemini")
        self.assertIn(" — Gemini: 80%", listicle_gemini)
        self.assertNotIn(" — Claude:", listicle_gemini)

        listicle_default = format_accounts_listicle(data, show_quota=True)
        self.assertIn(" — Gemini: 80%", listicle_default)
        self.assertNotIn(" — Claude:", listicle_default)

    def test_format_accounts_error_and_malformed(self):
        """[REQ-3-ERR-001] & [REQ-3-ERR-002]: Errored, missing, or malformed quota payloads render Error / Unreachable."""
        data = {
            "active": "acc1",
            "accounts": [
                {
                    "name": "acc1",
                    "email": "acc1@example.com",
                    "is_active": True,
                    "valid": True,
                    "quota": {
                        "gemini": {"quota": 80},
                        "claude": {"error": "HTTP 401: Unauthorized"},
                    },
                },
                {
                    "name": "acc2",
                    "email": "acc2@example.com",
                    "is_active": False,
                    "valid": True,
                    "quota": {
                        "gemini": {"quota": 70},
                        "claude": None,
                    },
                },
                {
                    "name": "acc3",
                    "email": "acc3@example.com",
                    "is_active": False,
                    "valid": True,
                    "quota": "corrupted_string",
                },
                {
                    "name": "acc4",
                    "email": "acc4@example.com",
                    "is_active": False,
                    "valid": True,
                    "quota": {
                        "gemini": {"quota": 60},
                        "claude": {"quota": "invalid_number"},
                    },
                },
            ],
        }

        table_claude = format_accounts_table(data, show_quota=True, target_model="claude")
        self.assertIn("CLAUDE QUOTA", table_claude)
        lines = [line for line in table_claude.splitlines() if line.startswith("* acc") or line.startswith("  acc")]
        self.assertEqual(len(lines), 4)
        for line in lines:
            self.assertIn("Error / Unreachable", line)

        listicle_claude = format_accounts_listicle(data, show_quota=True, target_model="claude")
        for line in listicle_claude.splitlines():
            if "•" in line:
                self.assertIn("— Claude: Error / Unreachable", line)

    def test_format_status_report(self):
        status = {
            "active": "primary",
            "email": "user@gmail.com",
            "server_running": True,
            "server_pid": 1234,
            "server_busy": False,
        }
        rep = format_status_report(status)
        self.assertIn("Active Account    : primary (user@gmail.com)", rep)
        self.assertIn("Language Server   : Running (PID: 1234)", rep)
        self.assertIn("Server State      : Idle (Safe to restart)", rep)

    def test_format_diagnostic_report(self):
        item1 = DiagnosticItem(layer=1, title="Perms", status="PASS", message="Secure")
        item2 = DiagnosticItem(layer=2, title="Token", status="FAIL", message="Invalid token for 'acc1'", can_fix=False)
        report = DiagnosticReport(items=[item1, item2])
        out = format_diagnostic_report(report)
        self.assertIn("1. [PASS] Perms: Secure", out)
        self.assertIn("2. [FAIL] Token: Invalid token for 'acc1'", out)
        self.assertIn("Action required: Run 'agy-switch login acc1'", out)
        self.assertIn("Failures     : 1", out)

    def test_cached_tel_002_listicle_and_table_with_buckets_and_age(self):
        """[CACHED-TEL-002]: Cached telemetry renders granular [5h | wk] buckets, countdowns, and relative age."""
        curr = 1700030600.0
        cached_at = 1700000000.0
        data = {
            "active": "work-acc",
            "accounts": [
                {
                    "name": "work-acc",
                    "email": "work@example.com",
                    "is_active": True,
                    "valid": True,
                    "quota": {
                        "gemini": {
                            "quota": 18,
                            "cached": True,
                            "cached_at": cached_at,
                            "buckets": {
                                "5h": {"quota": 100, "reset_time": 1700020000},
                                "weekly": {"quota": 18, "reset_time": 1700221400},
                            },
                        }
                    },
                }
            ],
        }
        expected = "18% [5h: 100% (expired) | wk: 18% (in 2d 5h)] (Cached, 8h 30m ago)"
        listicle = format_accounts_listicle(data, show_quota=True, current_timestamp=curr)
        table = format_accounts_table(data, show_quota=True, current_timestamp=curr)
        self.assertIn(expected, listicle)
        self.assertIn(expected, table)

    def test_cached_tel_003_format_relative_age_intervals(self):
        """[CACHED-TEL-003]: format_relative_age() formats sub-minute, minute, hour, and day ages and is exported."""
        import agy_switcher.formatters as formatters_mod

        self.assertIn("format_relative_age", formatters_mod.__all__)
        now = 1700500000.0
        cases = [
            (25, "<1m ago"),
            (900, "15m ago"),
            (30600, "8h 30m ago"),
            (28800, "8h ago"),
            (183600, "2d 3h ago"),
            (172800, "2d ago"),
        ]
        for age_seconds, expected in cases:
            with self.subTest(age_seconds=age_seconds):
                self.assertEqual(
                    format_relative_age(now - age_seconds, current_timestamp=now),
                    expected,
                )

    def test_cached_tel_004_backward_compatible_minimal_cached(self):
        """[CACHED-TEL-004]: Minimal cached payload lacking buckets and cached_at renders strictly '{quota}% (Cached)'."""
        data = {
            "active": "acc-min",
            "accounts": [
                {
                    "name": "acc-min",
                    "email": "min@example.com",
                    "is_active": True,
                    "valid": True,
                    "quota": {
                        "gemini": {"quota": 40, "reset_time": 0, "cached": True},
                    },
                }
            ],
        }
        listicle = format_accounts_listicle(data, show_quota=True)
        table = format_accounts_table(data, show_quota=True)
        self.assertIn("— Gemini: 40% (Cached)", listicle)
        self.assertIn("40% (Cached)", table)
        self.assertNotIn("[]", listicle)
        self.assertNotIn("[]", table)
        self.assertNotIn("(Cached,", listicle)
        self.assertNotIn("(Cached,", table)

    def test_cached_tel_err_001_invalid_cached_at_degrades_cleanly(self):
        """[CACHED-TEL-ERR-001]: Invalid, zero, negative, boolean, non-finite, or far-future cached_at omits age."""
        now = 1700500000.0
        invalid_values: list[object] = [
            None,
            0,
            -100,
            True,
            False,
            float("nan"),
            float("inf"),
            float("-inf"),
            "not-a-timestamp",
            now + 3600,
        ]
        for bad_val in invalid_values:
            with self.subTest(bad_val=bad_val):
                self.assertEqual(format_relative_age(bad_val, current_timestamp=now), "")  # type: ignore[arg-type]
                data = {
                    "active": "acc-err",
                    "accounts": [
                        {
                            "name": "acc-err",
                            "email": "err@example.com",
                            "is_active": True,
                            "valid": True,
                            "quota": {
                                "gemini": {
                                    "quota": 40,
                                    "cached": True,
                                    "cached_at": bad_val,
                                }
                            },
                        }
                    ],
                }
                listicle = format_accounts_listicle(data, show_quota=True, current_timestamp=now)
                table = format_accounts_table(data, show_quota=True, current_timestamp=now)
                self.assertIn("40% (Cached)", listicle)
                self.assertIn("40% (Cached)", table)
                self.assertNotIn("(Cached,", listicle)
                self.assertNotIn("(Cached,", table)

    def test_cached_tel_edge_001_partial_cached_metadata(self):
        """[CACHED-TEL-EDGE-001]: Partial metadata combinations render cleanly across listicle and table."""
        now = 1700010000.0
        case1 = {
            "active": "acc1",
            "accounts": [
                {
                    "name": "acc1",
                    "email": "a1@example.com",
                    "is_active": True,
                    "valid": True,
                    "quota": {
                        "gemini": {
                            "quota": 50,
                            "cached": True,
                            "buckets": {"5h": {"quota": 50, "reset_time": 1700002000}},
                        }
                    },
                }
            ],
        }
        self.assertIn("50% [5h: 50% (expired)] (Cached)", format_accounts_listicle(case1, show_quota=True, current_timestamp=now))
        self.assertIn("50% [5h: 50% (expired)] (Cached)", format_accounts_table(case1, show_quota=True, current_timestamp=now))

        case2 = {
            "active": "acc2",
            "accounts": [
                {
                    "name": "acc2",
                    "email": "a2@example.com",
                    "is_active": True,
                    "valid": True,
                    "quota": {
                        "gemini": {
                            "quota": 50,
                            "cached": True,
                            "cached_at": now - 900,
                            "buckets": {},
                        }
                    },
                }
            ],
        }
        self.assertIn("50% (Cached, 15m ago)", format_accounts_listicle(case2, show_quota=True, current_timestamp=now))
        self.assertIn("50% (Cached, 15m ago)", format_accounts_table(case2, show_quota=True, current_timestamp=now))

    def test_cached_tel_edge_003_clock_skew_strings_and_fallback_lookup(self):
        """[CACHED-TEL-EDGE-003]: Clock-skew boundaries, numeric strings, invalid current_timestamp, and fallback lookup."""
        now = 1700500000.0
        self.assertEqual(format_relative_age(now + 5, current_timestamp=now), "<1m ago")
        self.assertEqual(format_relative_age(now + 6, current_timestamp=now), "")
        self.assertEqual(format_relative_age(now - 59, current_timestamp=now), "<1m ago")
        self.assertEqual(format_relative_age(now - 60, current_timestamp=now), "1m ago")
        self.assertEqual(format_relative_age("1700499100", current_timestamp=now), "15m ago")

        with patch("agy_switcher.formatters.time.time", return_value=now):
            self.assertEqual(
                format_relative_age(now - 900, current_timestamp=True),  # type: ignore[arg-type]
                "15m ago",
            )

        quota_level_fallback = {
            "active": "acc-q",
            "accounts": [
                {
                    "name": "acc-q",
                    "email": "q@example.com",
                    "is_active": True,
                    "valid": True,
                    "quota": {
                        "cached_at": now - 900,
                        "gemini": {"quota": 50, "cached": True},
                    },
                }
            ],
        }
        self.assertIn(
            "50% (Cached, 15m ago)",
            format_accounts_listicle(quota_level_fallback, show_quota=True, current_timestamp=now),
        )
        self.assertIn(
            "50% (Cached, 15m ago)",
            format_accounts_table(quota_level_fallback, show_quota=True, current_timestamp=now),
        )

        acc_level_fallback = {
            "active": "acc-a",
            "accounts": [
                {
                    "name": "acc-a",
                    "email": "a@example.com",
                    "is_active": True,
                    "valid": True,
                    "cached_at": now - 900,
                    "quota": {
                        "gemini": {"quota": 50, "cached": True},
                    },
                }
            ],
        }
        self.assertIn(
            "50% (Cached, 15m ago)",
            format_accounts_listicle(acc_level_fallback, show_quota=True, current_timestamp=now),
        )
        self.assertIn(
            "50% (Cached, 15m ago)",
            format_accounts_table(acc_level_fallback, show_quota=True, current_timestamp=now),
        )


class TestLayerDAGCompliance(unittest.TestCase):
    """Static and dynamic verification of Strict 5-Layer DAG compliance."""

    def test_ast_import_isolation(self):
        import ast

        switcher_dir = REPO_ROOT / "scripts" / "agy_switcher"

        # Layer 0 files: exceptions.py, models.py
        for l0_file in ["exceptions.py", "models.py"]:
            tree = ast.parse((switcher_dir / l0_file).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(alias.name.startswith("agy_switcher"), f"Layer 0 {l0_file} must not import from agy_switcher: {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    if node.module:
                        self.assertFalse(node.module.startswith("agy_switcher"), f"Layer 0 {l0_file} must not import from agy_switcher: {node.module}")

        # Layer 1 files: supervisor.py, formatters.py
        for l1_file in ["supervisor.py", "formatters.py"]:
            tree = ast.parse((switcher_dir / l1_file).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        for forbidden in ["vault", "telemetry", "rotation", "watcher", "doctor", "hook", "cli"]:
                            self.assertNotIn(forbidden, alias.name, f"Layer 1 {l1_file} imported forbidden Layer >= 2 module: {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    if node.module:
                        for forbidden in ["vault", "telemetry", "rotation", "watcher", "doctor", "hook", "cli"]:
                            self.assertNotIn(forbidden, node.module, f"Layer 1 {l1_file} imported forbidden Layer >= 2 module: {node.module}")

    def test_subprocess_standalone_import_isolation(self):
        import subprocess

        commands = [
            "import sys; sys.path.insert(0, 'scripts'); import agy_switcher.exceptions; assert 'agy_switcher.models' not in sys.modules; assert 'agy_switch' not in sys.modules",
            "import sys; sys.path.insert(0, 'scripts'); import agy_switcher.models; assert 'agy_switcher.supervisor' not in sys.modules; assert 'agy_switch' not in sys.modules",
            "import sys; sys.path.insert(0, 'scripts'); import agy_switcher.supervisor; assert 'agy_switcher.vault' not in sys.modules; assert 'agy_switch' not in sys.modules",
            "import sys; sys.path.insert(0, 'scripts'); import agy_switcher.formatters; assert 'agy_switcher.vault' not in sys.modules; assert 'agy_switch' not in sys.modules",
        ]

        for cmd in commands:
            res = subprocess.run(
                ["python3", "-c", cmd],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, f"Subprocess command failed: {cmd}\nstderr: {res.stderr}")


class TestEdgeCasesAndBoundaryConditions(unittest.TestCase):
    """Adversarial probe for boundary conditions and defensive handling."""

    def test_diagnostic_item_unmapped_category_and_layer(self):
        item = DiagnosticItem(category="unknown_cat", name="Custom Check", status="WARN", message="test")
        self.assertEqual(item.layer, 0)
        self.assertEqual(item.category, "unknown_cat")
        d = item.to_dict()
        self.assertEqual(d["layer"], 0)
        self.assertEqual(d["category"], "unknown_cat")

        item2 = DiagnosticItem(layer=99, title="Custom Title")
        self.assertEqual(item2.layer, 99)
        self.assertEqual(item2.category, "")

    def test_diagnostic_report_empty(self):
        rep = DiagnosticReport(items=[])
        self.assertEqual(rep.overall_status, "PASS")
        self.assertEqual(rep.exit_code, 0)
        d = rep.to_dict()
        self.assertEqual(d["summary"]["total"], 0)

    def test_format_countdown_boundaries(self):
        # Non-finite values
        self.assertEqual(format_countdown(float("nan")), "-")
        self.assertEqual(format_countdown(float("inf")), "-")
        self.assertEqual(format_countdown(True), "-")
        self.assertEqual(format_countdown("non-numeric"), "-")
        self.assertEqual(format_countdown(-500), "-")

        curr = 1000000.0
        # Exactly expired
        self.assertEqual(format_countdown(curr, current_timestamp=curr), "expired")
        self.assertEqual(format_countdown(curr - 1, current_timestamp=curr), "expired")

        # 59 seconds -> 1m
        self.assertEqual(format_countdown(curr + 59, current_timestamp=curr), "1m")
        # Exactly 1 hour
        self.assertEqual(format_countdown(curr + 3600, current_timestamp=curr), "1h")
        # Exactly 1 day
        self.assertEqual(format_countdown(curr + 86400, current_timestamp=curr), "1d")

    def test_supervisor_corrupted_stat_and_cmdline(self):
        with tempfile.TemporaryDirectory() as tmp:
            p_dir = Path(tmp) / "proc"
            p_dir.mkdir()
            g_dir = Path(tmp) / "gemini"
            g_dir.mkdir()

            sup = ProcessSupervisor(gemini_dir=g_dir, proc_dir=p_dir)

            # Corrupted / unreadable cmdline
            pid1 = p_dir / "101"
            pid1.mkdir()
            (pid1 / "cmdline").write_bytes(b"\xff\xfe\x00")
            self.assertIsNone(sup.locate_language_server_pid())

            # Non-numeric pid dir
            (p_dir / "abc").mkdir()
            self.assertIsNone(sup.locate_language_server_pid())

            # Corrupted stat file
            (pid1 / "stat").write_text("invalid format")
            self.assertFalse(sup.is_server_busy(pid=101))


if __name__ == "__main__":
    unittest.main()
