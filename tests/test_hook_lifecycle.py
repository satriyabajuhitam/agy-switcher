#!/usr/bin/env python3
"""Tests for Ticket 01: Basic Hook Lifecycle & Configuration (agy-switch)."""

import base64
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from agy_switch import (
    AgySwitchEngine,
    main,
)


def _make_jwt(email: str) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"email": email}).encode("utf-8")).decode("utf-8").rstrip("=")
    return f"header.{payload}.signature"


def load_hook_declarations(
    hooks_path: Path | str | None,
    warning_sink: list[str] | None = None,
) -> dict[str, dict[str, object]]:
    """Loads and validates hook declarations from a hooks.json file.

    Resiliently handles missing, unreadable, corrupt, non-object JSON declarations,
    logging diagnostic warnings and defaulting unparsable hooks to disabled.
    """
    def _warn(msg: str) -> None:
        if warning_sink is not None:
            warning_sink.append(msg)
        sys.stderr.write(f"[agy-switch hook] {msg}\n")
        sys.stderr.flush()

    if hooks_path is None:
        _warn("Warning: Lifecycle hooks path is None; defaulting build-quality-gate to disabled.")
        return {}

    target = Path(hooks_path)
    if not target.exists():
        _warn(f"Warning: Lifecycle hooks file not found at '{target}'; defaulting build-quality-gate to disabled.")
        return {}

    if target.is_dir():
        _warn(f"Warning: Lifecycle hooks path '{target}' is a directory, not a file; defaulting build-quality-gate to disabled.")
        return {}

    try:
        content = target.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        _warn(f"Warning: Lifecycle hooks file '{target}' is not valid UTF-8 text: {exc}; defaulting build-quality-gate to disabled.")
        return {}
    except OSError as exc:
        _warn(f"Warning: Could not read lifecycle hooks file '{target}': {exc}; defaulting build-quality-gate to disabled.")
        return {}

    trimmed = content.strip()
    if not trimmed:
        _warn(f"Warning: Lifecycle hooks file '{target}' is empty (0 bytes); defaulting build-quality-gate to disabled.")
        return {}

    try:
        raw_data: object = json.loads(trimmed)
    except Exception as exc:
        _warn(f"Warning: Malformed JSON syntax in lifecycle hooks file '{target}': {exc}; defaulting build-quality-gate to disabled.")
        return {}

    if not isinstance(raw_data, dict):
        _warn(
            f"Warning: Malformed hooks file '{target}': root JSON element must be an object, "
            f"got {type(raw_data).__name__}; defaulting build-quality-gate to disabled."
        )
        return {}

    validated_hooks: dict[str, dict[str, object]] = {}
    for hook_name, hook_def in raw_data.items():
        if not isinstance(hook_def, dict):
            _warn(
                f"Warning: Malformed hook declaration '{hook_name}' in '{target}': entry must be an object, "
                f"got {type(hook_def).__name__}; defaulting hook to disabled."
            )
            continue

        entry: dict[str, object] = {str(k): v for k, v in hook_def.items()}
        # For build-quality-gate, ensure enabled is explicitly a boolean
        if hook_name == "build-quality-gate":
            if "enabled" not in entry or not isinstance(entry["enabled"], bool):
                _warn(
                    f"Warning: 'build-quality-gate' in '{target}' lacks boolean 'enabled' attribute; defaulting to disabled."
                )
                entry["enabled"] = False
        validated_hooks[str(hook_name)] = entry

    return validated_hooks


def resolve_effective_hooks(
    plugin_hooks: dict[str, dict[str, object]],
    workspace_hooks: dict[str, dict[str, object]],
) -> dict[str, dict[str, object]]:
    """Resolves effective hooks by layering workspace overrides over plugin-level hooks."""
    effective: dict[str, dict[str, object]] = {}
    for k, v in plugin_hooks.items():
        if isinstance(v, dict):
            effective[k] = dict(v)
    for k, v in workspace_hooks.items():
        if isinstance(v, dict):
            if k in effective:
                merged_entry = dict(effective[k])
                merged_entry.update(v)
                effective[k] = merged_entry
            else:
                effective[k] = dict(v)
    return effective


def get_scheduled_hooks(
    config: dict[str, dict[str, object]],
    event_name: str,
) -> list[dict[str, object]]:
    """Filters hooks scheduled to execute for a specific lifecycle event (e.g., Stop or PreInvocation)."""
    scheduled: list[dict[str, object]] = []
    for hook_id, hook_def in config.items():
        if not isinstance(hook_def, dict):
            continue
        if not hook_def.get("enabled", True):
            continue
        # For build-quality-gate, enabled must be boolean True
        if hook_id == "build-quality-gate" and hook_def.get("enabled") is not True:
            continue
        if event_name in hook_def:
            scheduled.append({"id": hook_id, "definition": hook_def})
    return scheduled


class TestHookLifecycleAndConfig(unittest.TestCase):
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

    def test_config_auto_switch_on_off(self):
        """Engine should get and set auto-switch configuration."""
        self.assertFalse(self.engine.get_auto_switch())

        # Set auto-switch on
        self.engine.set_auto_switch(True)
        self.assertTrue(self.engine.get_auto_switch())
        config_path = self.vault_dir / "config.json"
        self.assertTrue(config_path.is_file())
        self.assertEqual(stat.S_IMODE(config_path.stat().st_mode), 0o600)
        data = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertTrue(data.get("auto_switch"))

        # Set auto-switch off
        self.engine.set_auto_switch(False)
        self.assertFalse(self.engine.get_auto_switch())
        data = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertFalse(data.get("auto_switch"))

    def test_cli_config_auto_switch(self):
        """CLI config auto-switch on/off commands."""
        ret = main(["config", "auto-switch", "on"], engine=self.engine)
        self.assertEqual(ret, 0)
        self.assertTrue(self.engine.get_auto_switch())

        ret = main(["config", "auto-switch", "off"], engine=self.engine)
        self.assertEqual(ret, 0)
        self.assertFalse(self.engine.get_auto_switch())

        ret = main(["config", "auto-switch"], engine=self.engine)
        self.assertEqual(ret, 0)

    def test_hook_install_creates_hooks_json_and_merges(self):
        """hook install should create ~/.gemini/config/hooks.json and merge without clobbering."""
        hooks_file = self.gemini_dir / "config" / "hooks.json"
        hooks_file.parent.mkdir(parents=True, exist_ok=True)
        existing_hooks = {
            "existing-lint": {
                "PostToolUse": [{"type": "command", "command": "./lint.sh"}]
            }
        }
        hooks_file.write_text(json.dumps(existing_hooks), encoding="utf-8")

        res_path = self.engine.install_hook(hooks_file=hooks_file)
        self.assertEqual(res_path, hooks_file)
        self.assertTrue(hooks_file.is_file())

        data = json.loads(hooks_file.read_text(encoding="utf-8"))
        # Preserves existing hooks
        self.assertIn("existing-lint", data)
        self.assertEqual(data["existing-lint"], existing_hooks["existing-lint"])

        # Injects agy-switch-auto-rotate
        self.assertIn("agy-switch-auto-rotate", data)
        hook_obj = data["agy-switch-auto-rotate"]
        self.assertTrue(hook_obj.get("enabled"))
        self.assertIn("PreInvocation", hook_obj)
        pre_inv = hook_obj["PreInvocation"]
        self.assertIsInstance(pre_inv, list)
        self.assertEqual(len(pre_inv), 1)
        self.assertEqual(pre_inv[0]["type"], "command")
        self.assertIn("hook-pre-invocation", pre_inv[0]["command"])
        # Verify script path in command is absolute
        script_path = str(REPO_ROOT / "scripts" / "agy_switch.py")
        self.assertIn(script_path, pre_inv[0]["command"])

    def test_install_hook_prunes_stale_gate(self):
        """[HOOK-CLEAN-001] install_hook deletes build-quality-gate and sets 0o600 permissions."""
        hooks_file = self.gemini_dir / "config" / "hooks.json"
        hooks_file.parent.mkdir(parents=True, exist_ok=True)
        initial_hooks = {
            "agy-switch-auto-rotate": {
                "enabled": True,
                "PreInvocation": [{"type": "command", "command": "old-cmd"}],
            },
            "build-quality-gate": {
                "enabled": True,
                "Stop": [{"type": "command", "command": "./scripts/verify-build.sh"}],
            },
            "custom-hook": {
                "enabled": True,
                "PostToolUse": [{"type": "command", "command": "./lint.sh"}],
            },
        }
        hooks_file.write_text(json.dumps(initial_hooks), encoding="utf-8")

        res_path = self.engine.install_hook(hooks_file=hooks_file)
        self.assertEqual(res_path, hooks_file)
        self.assertTrue(hooks_file.is_file())

        # Check permissions: 0o600
        file_mode = stat.S_IMODE(os.stat(hooks_file).st_mode)
        self.assertEqual(file_mode, 0o600)

        data = json.loads(hooks_file.read_text(encoding="utf-8"))
        # Explicitly deletes build-quality-gate
        self.assertNotIn("build-quality-gate", data)
        # Preserves custom hooks
        self.assertIn("custom-hook", data)
        # Updates agy-switch-auto-rotate with PreInvocation
        self.assertIn("agy-switch-auto-rotate", data)
        hook_obj = data["agy-switch-auto-rotate"]
        self.assertTrue(hook_obj.get("enabled"))
        self.assertIn("PreInvocation", hook_obj)
        self.assertEqual(hook_obj["PreInvocation"][0]["timeout"], 5)

    def test_install_hook_prunes_stale_gate_permission_denied_file(self):
        """[HOOK-CLEAN-ERR-001] Read-only hooks.json reports error to stderr, leaves file unmodified without dangling tmp files."""
        hooks_file = self.gemini_dir / "config" / "hooks.json"
        hooks_file.parent.mkdir(parents=True, exist_ok=True)
        initial_content = json.dumps({
            "build-quality-gate": {
                "enabled": True,
                "Stop": [{"type": "command", "command": "./verify.sh"}],
            }
        })
        hooks_file.write_text(initial_content, encoding="utf-8")
        os.chmod(hooks_file, 0o400)

        import io
        stderr_capture = io.StringIO()
        try:
            with patch("sys.stderr", stderr_capture):
                res_path = self.engine.install_hook(hooks_file=hooks_file)
        finally:
            os.chmod(hooks_file, 0o600)

        err_output = stderr_capture.getvalue()
        self.assertIn("Permission denied", err_output)
        self.assertEqual(hooks_file.read_text(encoding="utf-8"), initial_content)
        tmp_files = list(hooks_file.parent.glob(f".{hooks_file.name}.tmp.*"))
        self.assertEqual(tmp_files, [])

    def test_install_hook_prunes_stale_gate_permission_denied_directory(self):
        """[HOOK-CLEAN-ERR-001] Read-only directory reports error to stderr, leaves file unmodified without dangling tmp files."""
        hooks_dir = self.gemini_dir / "config"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        hooks_file = hooks_dir / "hooks.json"
        initial_content = json.dumps({
            "build-quality-gate": {
                "enabled": True,
                "Stop": [{"type": "command", "command": "./verify.sh"}],
            }
        })
        hooks_file.write_text(initial_content, encoding="utf-8")
        os.chmod(hooks_dir, 0o500)

        import io
        stderr_capture = io.StringIO()
        try:
            with patch("sys.stderr", stderr_capture):
                res_path = self.engine.install_hook(hooks_file=hooks_file)
        finally:
            os.chmod(hooks_dir, 0o700)

        err_output = stderr_capture.getvalue()
        self.assertIn("Permission denied", err_output)
        self.assertEqual(hooks_file.read_text(encoding="utf-8"), initial_content)
        tmp_files = list(hooks_dir.glob(f".{hooks_file.name}.tmp.*"))
        self.assertEqual(tmp_files, [])

    def test_install_sh_prunes_stale_gate(self):
        """[HOOK-CLEAN-EDGE-001] install.sh fallback hook registration removes build-quality-gate while leaving user hooks intact."""
        hooks_dir = self.gemini_dir / "config"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        hooks_file = hooks_dir / "hooks.json"
        initial_hooks = {
            "agy-switch-auto-rotate": {
                "enabled": True,
                "PreInvocation": [{"type": "command", "command": "old-cmd"}],
            },
            "build-quality-gate": {
                "enabled": True,
                "Stop": [{"type": "command", "command": "./scripts/verify-build.sh"}],
            },
            "custom-hook": {
                "enabled": True,
                "PostToolUse": [{"type": "command", "command": "./lint.sh"}],
            },
        }
        hooks_file.write_text(json.dumps(initial_hooks, indent=2), encoding="utf-8")

        env = os.environ.copy()
        env["HOME"] = str(self.base_path)

        res = subprocess.run(
            ["bash", str(REPO_ROOT / "install.sh"), "__register_pre_invocation_hook", str(self.base_path / "nonexistent")],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, f"Command failed: {res.stderr}\n{res.stdout}")

        file_mode = stat.S_IMODE(os.stat(hooks_file).st_mode)
        self.assertEqual(file_mode, 0o600)

        data = json.loads(hooks_file.read_text(encoding="utf-8"))
        self.assertNotIn("build-quality-gate", data)
        self.assertIn("custom-hook", data)
        self.assertIn("agy-switch-auto-rotate", data)
        self.assertTrue(data["agy-switch-auto-rotate"]["enabled"])
        self.assertEqual(
            data["agy-switch-auto-rotate"]["PreInvocation"][0]["command"],
            "~/.local/bin/agy-switch hook-pre-invocation",
        )

    def test_install_sh_prunes_stale_gate_idempotent_multi_run(self):
        """[HOOK-CLEAN-EDGE-002] Multiple repeated invocations of install.sh fallback remain idempotent without duplicate backups."""
        hooks_dir = self.gemini_dir / "config"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        hooks_file = hooks_dir / "hooks.json"
        initial_hooks = {
            "build-quality-gate": {
                "enabled": True,
                "Stop": [{"type": "command", "command": "./scripts/verify-build.sh"}],
            },
            "custom-hook": {
                "enabled": True,
                "PostToolUse": [{"type": "command", "command": "./lint.sh"}],
            },
        }
        hooks_file.write_text(json.dumps(initial_hooks, indent=2), encoding="utf-8")

        env = os.environ.copy()
        env["HOME"] = str(self.base_path)

        for run_idx in range(3):
            res = subprocess.run(
                ["bash", str(REPO_ROOT / "install.sh"), "__register_pre_invocation_hook", str(self.base_path / "nonexistent")],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, f"Run {run_idx + 1} failed: {res.stderr}\n{res.stdout}")

        bak_files = list(hooks_dir.glob("hooks.json.bak.*"))
        self.assertEqual(bak_files, [], f"Expected zero backup files, found: {bak_files}")

        file_mode = stat.S_IMODE(os.stat(hooks_file).st_mode)
        self.assertEqual(file_mode, 0o600)

        data = json.loads(hooks_file.read_text(encoding="utf-8"))
        self.assertNotIn("build-quality-gate", data)
        self.assertIn("custom-hook", data)
        self.assertIn("agy-switch-auto-rotate", data)

    def test_install_sh_prunes_stale_gate_permission_denied_file(self):
        """[HOOK-CLEAN-ERR-001] Read-only hooks.json reports error to stderr, leaves file unmodified without dangling tmp files."""
        hooks_dir = self.gemini_dir / "config"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        hooks_file = hooks_dir / "hooks.json"
        initial_content = json.dumps({
            "build-quality-gate": {
                "enabled": True,
                "Stop": [{"type": "command", "command": "./verify.sh"}],
            }
        })
        hooks_file.write_text(initial_content, encoding="utf-8")
        os.chmod(hooks_file, 0o400)

        env = os.environ.copy()
        env["HOME"] = str(self.base_path)

        try:
            res = subprocess.run(
                ["bash", str(REPO_ROOT / "install.sh"), "__register_pre_invocation_hook", str(self.base_path / "nonexistent")],
                env=env,
                capture_output=True,
                text=True,
            )
        finally:
            os.chmod(hooks_file, 0o600)

        self.assertIn("Permission denied", res.stderr)
        self.assertEqual(hooks_file.read_text(encoding="utf-8"), initial_content)
        tmp_files = list(hooks_dir.glob(f".{hooks_file.name}.tmp.*"))
        self.assertEqual(tmp_files, [])

    def test_install_sh_prunes_stale_gate_permission_denied_directory(self):
        """[HOOK-CLEAN-ERR-001] Read-only directory reports error to stderr, leaves file unmodified without dangling tmp files."""
        hooks_dir = self.gemini_dir / "config"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        hooks_file = hooks_dir / "hooks.json"
        initial_content = json.dumps({
            "build-quality-gate": {
                "enabled": True,
                "Stop": [{"type": "command", "command": "./verify.sh"}],
            }
        })
        hooks_file.write_text(initial_content, encoding="utf-8")
        os.chmod(hooks_dir, 0o500)

        env = os.environ.copy()
        env["HOME"] = str(self.base_path)

        try:
            res = subprocess.run(
                ["bash", str(REPO_ROOT / "install.sh"), "__register_pre_invocation_hook", str(self.base_path / "nonexistent")],
                env=env,
                capture_output=True,
                text=True,
            )
        finally:
            os.chmod(hooks_dir, 0o700)

        self.assertIn("Permission denied", res.stderr)
        self.assertEqual(hooks_file.read_text(encoding="utf-8"), initial_content)
        tmp_files = list(hooks_dir.glob(f".{hooks_file.name}.tmp.*"))
        self.assertEqual(tmp_files, [])

    def test_install_sh_prunes_stale_gate_global_install(self):
        """[HOOK-CLEAN-EDGE-001] install.sh --global prunes build-quality-gate and preserves custom hooks."""
        hooks_dir = self.gemini_dir / "config"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        hooks_file = hooks_dir / "hooks.json"
        initial_hooks = {
            "build-quality-gate": {
                "enabled": True,
                "Stop": [{"type": "command", "command": "./scripts/verify-build.sh"}],
            },
            "custom-hook": {
                "enabled": True,
                "PostToolUse": [{"type": "command", "command": "./lint.sh"}],
            },
        }
        hooks_file.write_text(json.dumps(initial_hooks, indent=2), encoding="utf-8")

        env = os.environ.copy()
        env["HOME"] = str(self.base_path)

        res = subprocess.run(
            ["bash", str(REPO_ROOT / "install.sh"), "--global"],
            env=env,
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
        )
        self.assertEqual(res.returncode, 0, f"install.sh --global failed: {res.stderr}\n{res.stdout}")

        data = json.loads(hooks_file.read_text(encoding="utf-8"))
        self.assertNotIn("build-quality-gate", data)
        self.assertIn("custom-hook", data)
        self.assertIn("agy-switch-auto-rotate", data)

    def test_cli_hook_install(self):
        """CLI command 'hook install' should register hook."""
        ret = main(["hook", "install"], engine=self.engine)
        self.assertEqual(ret, 0)
        hooks_file = self.gemini_dir / "config" / "hooks.json"
        self.assertTrue(hooks_file.is_file())
        data = json.loads(hooks_file.read_text(encoding="utf-8"))
        self.assertIn("agy-switch-auto-rotate", data)

    def test_hook_pre_invocation_clean_stdout(self):
        """hook-pre-invocation should output strictly valid JSON on stdout."""
        script_path = REPO_ROOT / "scripts" / "agy_switch.py"
        sample_input = json.dumps({
            "conversationId": "test-conv-123",
            "modelName": "gemini-3.8-pro",
            "invocationNum": 1,
            "workspacePaths": ["/srv/agy-workspaces/booster/agy-switcher"]
        })

        proc = subprocess.run(
            [sys.executable, str(script_path), "hook-pre-invocation"],
            input=sample_input,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0)
        # Parse stdout as JSON
        try:
            out_data = json.loads(proc.stdout)
            self.assertIsInstance(out_data, dict)
        except json.JSONDecodeError as e:
            self.fail(f"stdout is not valid JSON: {proc.stdout!r}, error: {e}")

    def test_hook_pre_invocation_handles_empty_or_invalid_stdin(self):
        """hook-pre-invocation must not crash on empty or non-JSON stdin and return valid JSON."""
        script_path = REPO_ROOT / "scripts" / "agy_switch.py"

        for bad_input in ["", "not-a-json", "{broken"]:
            proc = subprocess.run(
                [sys.executable, str(script_path), "hook-pre-invocation"],
                input=bad_input,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0)
            try:
                out_data = json.loads(proc.stdout)
                self.assertIsInstance(out_data, dict)
            except json.JSONDecodeError as e:
                self.fail(f"stdout is not valid JSON for input {bad_input!r}: {proc.stdout!r}, error: {e}")

    def test_hook_pre_invocation_empty_quotas_proceeds_silently(self):
        """When auto-switch is on and all network quotas fail (empty quotas/network outage), hook must proceed silently with {} without emitting false alarm."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        # Register an account
        acc_dir = self.vault_dir / "accounts" / "acc1"
        acc_dir.mkdir(parents=True, exist_ok=True)
        (acc_dir / "token.json").write_text(json.dumps({
            "token": {"access_token": "token1", "refresh_token": "r1", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
            "auth_method": "oauth",
            "id_token": "header.eyJlbWFpbCI6ICJhY2MxQGV4YW1wbGUuY29tIn0.signature",
        }))
        self.engine.set_active_name("acc1")

        input_payload = json.dumps({"modelName": "gemini-3.8-pro"})

        # Mock QuotaClient.fetch_quota to return empty dict (simulating network failure)
        with patch("agy_switch.QuotaClient.fetch_quota", return_value={}):
            with patch("sys.stdin", io.StringIO(input_payload)):
                out_capture = io.StringIO()
                with patch("sys.stdout", out_capture):
                    ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        output = json.loads(out_capture.getvalue())
        self.assertEqual(output, {}, "Hook must proceed silently with {} when network quotas fail without valid cache")
        self.assertEqual(self.engine.get_active_name(), "acc1")

    def test_hook_pre_invocation_all_quotas_zero_warns_exhausted(self):
        """When auto-switch is on and all accounts have 0 quota, output exhausted warning ephemeralMessage."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        acc_dir = self.vault_dir / "accounts" / "acc1"
        acc_dir.mkdir(parents=True, exist_ok=True)
        (acc_dir / "token.json").write_text(json.dumps({
            "token": {"access_token": "token1", "refresh_token": "r1", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
            "auth_method": "oauth",
            "id_token": "header.eyJlbWFpbCI6ICJhY2MxQGV4YW1wbGUuY29tIn0.signature",
        }))
        self.engine.set_active_name("acc1")

        input_payload = json.dumps({"modelName": "gemini-3.8-pro"})
        zero_quota = {
            "groups": [
                {
                    "group": "Gemini Models",
                    "buckets": [{"bucketId": "five_hour", "remainingFraction": 0.0, "resetTime": "2026-10-05T15:00:00Z"}]
                }
            ]
        }

        with patch("agy_switch.QuotaClient.fetch_quota", return_value=zero_quota):
            with patch("sys.stdin", io.StringIO(input_payload)):
                out_capture = io.StringIO()
                with patch("sys.stdout", out_capture):
                    ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        output = json.loads(out_capture.getvalue())
        self.assertIn("injectSteps", output)
        step = output["injectSteps"][0]
        self.assertIn("ephemeralMessage", step)
        self.assertNotIn("type", step)
        self.assertNotIn("message", step)
        self.assertIn("exhausted their gemini-3.8-pro quota", step["ephemeralMessage"])

    def test_hook_pre_invocation_uses_get_account_tokens(self):
        """Hook must call engine.get_account_tokens instead of directly parsing token dicts."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        acc_dir = self.vault_dir / "accounts" / "acc1"
        acc_dir.mkdir(parents=True, exist_ok=True)
        (acc_dir / "token.json").write_text(json.dumps({
            "token": {"access_token": "token1", "refresh_token": "r1", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
            "auth_method": "oauth",
            "id_token": "header.eyJlbWFpbCI6ICJhY2MxQGV4YW1wbGUuY29tIn0.signature",
        }))
        self.engine.set_active_name("acc1")

        input_payload = json.dumps({"modelName": "auto"})

        with patch.object(self.engine, "get_account_tokens", wraps=self.engine.get_account_tokens) as spy_tokens:
            with patch("agy_switch.QuotaClient.fetch_quota", return_value={}):
                with patch("sys.stdin", io.StringIO(input_payload)):
                    out_capture = io.StringIO()
                    with patch("sys.stdout", out_capture):
                        handle_pre_invocation_hook(self.engine)

        self.assertTrue(spy_tokens.called, "Hook must invoke engine.get_account_tokens()")

    def test_hook_pre_invocation_uses_semantic_quota_methods(self):
        """Hook must use semantic methods on RotationEngine/QuotaStatus rather than raw fraction access."""
        from agy_switch import handle_pre_invocation_hook
        from agy_switch import RotationEngine
        import io

        self.engine.set_auto_switch(True)
        acc_dir = self.vault_dir / "accounts" / "acc1"
        acc_dir.mkdir(parents=True, exist_ok=True)
        (acc_dir / "token.json").write_text(json.dumps({
            "token": {"access_token": "token1", "refresh_token": "r1", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
            "auth_method": "oauth",
            "id_token": "header.eyJlbWFpbCI6ICJhY2MxQGV4YW1wbGUuY29tIn0.signature",
        }))
        self.engine.set_active_name("acc1")

        input_payload = json.dumps({"modelName": "gemini-3.8-pro"})
        dummy_quota = {
            "groups": [
                {
                    "group": "Gemini Models",
                    "buckets": [{"bucketId": "five_hour", "remainingFraction": 0.8, "resetTime": "2026-10-05T15:00:00Z"}]
                }
            ]
        }

        with patch("agy_switch.QuotaClient.fetch_quota", return_value=dummy_quota):
            with patch.object(RotationEngine, "has_available_quota", return_value=True) as spy_has_quota:
                with patch("sys.stdin", io.StringIO(input_payload)):
                    out_capture = io.StringIO()
                    with patch("sys.stdout", out_capture):
                        handle_pre_invocation_hook(self.engine)

        self.assertTrue(spy_has_quota.called, "Hook must invoke rot_engine.has_available_quota()")

    def test_hook_pre_invocation_auto_rotate_ephemeral_schema(self):
        """When auto-rotation succeeds, hook output must use {"ephemeralMessage": "..."} without type/message keys."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        # Register acc1 (active, low quota) and acc2 (standby, high quota)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {"access_token": f"tok_{acc_name}", "refresh_token": f"ref_{acc_name}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        input_payload = json.dumps({"modelName": "gemini-3.8-pro"})

        mock_quotas = {
            "tok_acc1": {"gemini": {"quota": 5, "reset_time": 1700000000}},
            "tok_acc2": {"gemini": {"quota": 90, "reset_time": 1700000000}},
        }

        with patch("agy_switch.QuotaClient.fetch_quota", side_effect=lambda tok, refresh_token=None: mock_quotas.get(tok, {})):
            with patch("sys.stdin", io.StringIO(input_payload)):
                out_capture = io.StringIO()
                with patch("sys.stdout", out_capture):
                    ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        self.assertEqual(self.engine.get_active_name(), "acc2")
        output = json.loads(out_capture.getvalue())
        self.assertIn("injectSteps", output)
        self.assertEqual(len(output["injectSteps"]), 1)
        step = output["injectSteps"][0]
        self.assertIn("ephemeralMessage", step)
        self.assertNotIn("type", step)
        self.assertNotIn("message", step)
        self.assertIn("Auto-rotated to **acc2**", step["ephemeralMessage"])
        self.assertIn("90% remaining", step["ephemeralMessage"])

    def test_hook_pre_invocation_all_exhausted_only_when_all_accounts_zero(self):
        """all_exhausted should not trigger just because active account is at 0% when standby has quota."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        # acc1 has 0% quota, acc2 has 85% quota
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {"access_token": f"tok_{acc_name}", "refresh_token": f"ref_{acc_name}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        input_payload = json.dumps({"modelName": "gemini-3.8-pro"})

        mock_quotas = {
            "tok_acc1": {"gemini": {"quota": 0, "reset_time": 1700000000}},
            "tok_acc2": {"gemini": {"quota": 85, "reset_time": 1700000000}},
        }

        with patch("agy_switch.QuotaClient.fetch_quota", side_effect=lambda tok, refresh_token=None: mock_quotas.get(tok, {})):
            with patch("sys.stdin", io.StringIO(input_payload)):
                out_capture = io.StringIO()
                with patch("sys.stdout", out_capture):
                    ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        self.assertEqual(self.engine.get_active_name(), "acc2")
        output = json.loads(out_capture.getvalue())
        self.assertIn("injectSteps", output)
        step = output["injectSteps"][0]
        self.assertIn("ephemeralMessage", step)
        self.assertNotIn("type", step)
        self.assertNotIn("message", step)
        self.assertIn("Auto-rotated to **acc2**", step["ephemeralMessage"])
        self.assertNotIn("All Antigravity accounts have exhausted", step["ephemeralMessage"])

    def test_hook_pre_invocation_model_name_auto_with_zero_claude(self):
        """modelName: 'auto' gracefully defaults to evaluating Gemini and does not crash when Claude is 0%."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        acc_dir = self.vault_dir / "accounts" / "acc1"
        acc_dir.mkdir(parents=True, exist_ok=True)
        (acc_dir / "token.json").write_text(json.dumps({
            "token": {"access_token": "tok1", "refresh_token": "ref1", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
            "auth_method": "oauth",
            "id_token": "header.eyJlbWFpbCI6ICJhY2MxQGV4YW1wbGUuY29tIn0.sig",
        }))
        self.engine.set_active_name("acc1")

        input_payload = json.dumps({"modelName": "auto"})

        mock_quota = {
            "gemini": {"quota": 80, "reset_time": 1700000000},
            "claude": {"quota": 0, "reset_time": 1700000000},
        }

        with patch("agy_switch.QuotaClient.fetch_quota", return_value=mock_quota):
            with patch("sys.stdin", io.StringIO(input_payload)):
                out_capture = io.StringIO()
                with patch("sys.stdout", out_capture):
                    ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        output = json.loads(out_capture.getvalue())
        # acc1 has 80% Gemini quota (>15%), so it should retain acc1 and return empty {}
        self.assertEqual(output, {})
        self.assertEqual(self.engine.get_active_name(), "acc1")

    def test_hook_pre_invocation_model_name_auto_rotates_when_gemini_low(self):
        """modelName: 'auto' auto-rotates when Gemini is low, even when Claude quota is 0% across accounts."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {"access_token": f"tok_{acc_name}", "refresh_token": f"ref_{acc_name}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        input_payload = json.dumps({"modelName": "auto"})

        mock_quotas = {
            "tok_acc1": {"gemini": {"quota": 5, "reset_time": 1700000000}, "claude": {"quota": 0, "reset_time": 1700000000}},
            "tok_acc2": {"gemini": {"quota": 90, "reset_time": 1700000000}, "claude": {"quota": 0, "reset_time": 1700000000}},
        }

        with patch("agy_switch.QuotaClient.fetch_quota", side_effect=lambda tok, refresh_token=None: mock_quotas.get(tok, {})):
            with patch("sys.stdin", io.StringIO(input_payload)):
                out_capture = io.StringIO()
                with patch("sys.stdout", out_capture):
                    ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        self.assertEqual(self.engine.get_active_name(), "acc2")
        output = json.loads(out_capture.getvalue())
        self.assertIn("injectSteps", output)
        step = output["injectSteps"][0]
        self.assertIn("ephemeralMessage", step)
        self.assertNotIn("type", step)
        self.assertNotIn("message", step)
        self.assertIn("Auto-rotated to **acc2**", step["ephemeralMessage"])

    def test_tier_1_healthy_cache_bypasses_with_zero_network_and_disk_io(self):
        """Tier 1 bypasses execution with 0 network calls and 0 disk writes when active account has cached quota >= 25% and cached_at within 300s."""
        from agy_switch import handle_pre_invocation_hook, QuotaClient
        import io

        self.engine.set_auto_switch(True)
        acc_dir = self.vault_dir / "accounts" / "acc1"
        acc_dir.mkdir(parents=True, exist_ok=True)
        (acc_dir / "token.json").write_text(json.dumps({
            "token": {"access_token": "token1", "refresh_token": "r1", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
            "auth_method": "oauth",
            "id_token": "header.eyJlbWFpbCI6ICJhY2MxQGV4YW1wbGUuY29tIn0.sig",
        }))
        self.engine.set_active_name("acc1")

        # Seed cache with fresh quota (cached_at = 1000.0, quota = 80%)
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = cache_dir / "last_known_quota.json"
        cache_file.write_text(json.dumps({
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {
                    "cached_at": 1000.0,
                    "gemini": {"quota": 80, "reset_time": 1700000000},
                }
            }
        }), encoding="utf-8")

        input_payload = json.dumps({"modelName": "gemini-3.8-pro"})

        # Virtual clock at 1100.0 (delta = 100s <= 300s)
        with patch("time.time", return_value=1100.0):
            with patch("agy_switch.fetch_account_quota") as mock_fetch:
                with patch.object(QuotaClient, "save_cache") as mock_save:
                    with patch("sys.stdin", io.StringIO(input_payload)):
                        out_capture = io.StringIO()
                        with patch("sys.stdout", out_capture):
                            ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        self.assertEqual(json.loads(out_capture.getvalue()), {})
        # Strictly zero network calls and zero disk writes
        mock_fetch.assert_not_called()
        mock_save.assert_not_called()

    def test_tier_1_model_name_mapping(self):
        """Stdin payload modelName correctly maps to 'gemini' or 'claude' when looking up quota cache."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        acc_dir = self.vault_dir / "accounts" / "acc1"
        acc_dir.mkdir(parents=True, exist_ok=True)
        (acc_dir / "token.json").write_text(json.dumps({
            "token": {"access_token": "token1", "refresh_token": "r1", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
            "auth_method": "oauth",
            "id_token": "header.eyJlbWFpbCI6ICJhY2MxQGV4YW1wbGUuY29tIn0.sig",
        }))
        self.engine.set_active_name("acc1")

        # Cache where Gemini is healthy (80%) but Claude is low (10%)
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "last_known_quota.json").write_text(json.dumps({
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {
                    "cached_at": 1000.0,
                    "gemini": {"quota": 80, "reset_time": 1700000000},
                    "claude": {"quota": 10, "reset_time": 1700000000},
                }
            }
        }), encoding="utf-8")

        # 1. gemini-3.8-pro -> maps to gemini (80% >= 25%) -> Tier 1 bypasses (0 network calls)
        with patch("time.time", return_value=1100.0):
            with patch("agy_switch.fetch_account_quota") as mock_fetch:
                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                    out_capture = io.StringIO()
                    with patch("sys.stdout", out_capture):
                        ret = handle_pre_invocation_hook(self.engine)
                self.assertEqual(ret, 0)
                self.assertEqual(json.loads(out_capture.getvalue()), {})
                mock_fetch.assert_not_called()

        # 2. auto -> maps to gemini (80% >= 25%) -> Tier 1 bypasses (0 network calls)
        with patch("time.time", return_value=1100.0):
            with patch("agy_switch.fetch_account_quota") as mock_fetch:
                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "auto"}))):
                    out_capture = io.StringIO()
                    with patch("sys.stdout", out_capture):
                        ret = handle_pre_invocation_hook(self.engine)
                self.assertEqual(ret, 0)
                self.assertEqual(json.loads(out_capture.getvalue()), {})
                mock_fetch.assert_not_called()

        # 3. claude-3-5-sonnet -> maps to claude (10% < 25%) -> Tier 1 does NOT bypass (probes active account)
        with patch("time.time", return_value=1100.0):
            with patch("agy_switch.fetch_account_quota", return_value=("acc1", {"claude": {"quota": 85}})) as mock_fetch:
                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "claude-3-5-sonnet"}))):
                    out_capture = io.StringIO()
                    with patch("sys.stdout", out_capture):
                        ret = handle_pre_invocation_hook(self.engine)
                self.assertEqual(ret, 0)
                mock_fetch.assert_called_once()

    def test_tier_2_single_account_probe_when_cache_expired(self):
        """Cache expiration (> 300s) triggers Tier 2 single probe and updates cache with fresh cached_at; standby accounts not probed."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {"access_token": f"tok_{acc_name}", "refresh_token": f"ref_{acc_name}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # Cache created at 1000.0
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = cache_dir / "last_known_quota.json"
        cache_file.write_text(json.dumps({
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {
                    "cached_at": 1000.0,
                    "gemini": {"quota": 80, "reset_time": 1700000000},
                },
                "acc2": {
                    "cached_at": 1000.0,
                    "gemini": {"quota": 90, "reset_time": 1700000000},
                }
            }
        }), encoding="utf-8")

        # Virtual time at 1350.0 (delta = 350s > 300s TTL)
        fresh_quota = {"gemini": {"quota": 85, "reset_time": 1700000000}}
        with patch("time.time", return_value=1350.0):
            with patch("agy_switch.fetch_account_quota", return_value=("acc1", fresh_quota)) as mock_fetch:
                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                    out_capture = io.StringIO()
                    with patch("sys.stdout", out_capture):
                        ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        self.assertEqual(json.loads(out_capture.getvalue()), {})
        # Tier 2 probes ONLY active account 'acc1'; zero calls to standby 'acc2'
        self.assertEqual(mock_fetch.call_count, 1)
        self.assertEqual(mock_fetch.call_args[0][1], "acc1")

        # Verify cache persisted with fresh cached_at = 1350.0 and merged standby preserved
        saved_cache = json.loads(cache_file.read_text(encoding="utf-8"))
        self.assertEqual(saved_cache["accounts"]["acc1"]["cached_at"], 1350.0)
        self.assertEqual(saved_cache["accounts"]["acc1"]["gemini"]["quota"], 85)
        self.assertIn("acc2", saved_cache["accounts"])

    def test_tier_2_single_account_probe_when_quota_intermediate(self):
        """Intermediate quota (threshold <= quota < tier1_threshold) triggers Tier 2 single probe even if cache is fresh."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {"access_token": f"tok_{acc_name}", "refresh_token": f"ref_{acc_name}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # Cache created at 1000.0 with 30% quota (intermediate: < 35% tier1 threshold)
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "last_known_quota.json").write_text(json.dumps({
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {
                    "cached_at": 1000.0,
                    "gemini": {"quota": 30, "reset_time": 1700000000},
                },
                "acc2": {
                    "cached_at": 1000.0,
                    "gemini": {"quota": 90, "reset_time": 1700000000},
                }
            }
        }), encoding="utf-8")

        # Virtual clock at 1050.0 (delta = 50s <= 300s, but quota 30% is intermediate)
        fresh_quota = {"gemini": {"quota": 28, "reset_time": 1700000000}}
        with patch("time.time", return_value=1050.0):
            with patch("agy_switch.fetch_account_quota", return_value=("acc1", fresh_quota)) as mock_fetch:
                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                    out_capture = io.StringIO()
                    with patch("sys.stdout", out_capture):
                        ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        self.assertEqual(json.loads(out_capture.getvalue()), {})
        # Only active account probed
        mock_fetch.assert_called_once()
        self.assertEqual(mock_fetch.call_args[0][1], "acc1")
        self.assertEqual(self.engine.get_active_name(), "acc1")

    def test_tier_2_probe_auth_corruption_skips_cache_and_fails_over(self):
        """Auth corruption on active account skips cache fallback and triggers failover to healthy standby."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {"access_token": f"tok_{acc_name}", "refresh_token": f"ref_{acc_name}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # acc1 has high cached quota (90%), but expired cache (delta > 300s)
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "last_known_quota.json").write_text(json.dumps({
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {
                    "cached_at": 1000.0,
                    "gemini": {"quota": 90, "reset_time": 1700000000},
                },
            }
        }), encoding="utf-8")

        mock_quotas = {
            "tok_acc1": {},  # token revoked / invalid
            "tok_acc2": {"gemini": {"quota": 80, "reset_time": 1700000000}},
        }

        # Mock fetch_quota returning HTTPError 401 Unauthorized for acc1 (revoked token)
        def fake_fetch_quota(tok, refresh_token=None, on_refresh=None):
            if tok == "tok_acc1":
                raise urllib.error.HTTPError("https://cloudcode-pa.googleapis.com", 401, "Unauthorized", {}, io.BytesIO(b""))
            return mock_quotas.get(tok, {})

        with patch("time.time", return_value=1350.0):
            with patch("agy_switch.QuotaClient.fetch_quota", side_effect=fake_fetch_quota):
                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                    out_capture = io.StringIO()
                    with patch("sys.stdout", out_capture):
                        ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        # Auth failure on acc1 must NOT fall back to 90% cache; must rotate to acc2
        self.assertEqual(self.engine.get_active_name(), "acc2")
        output = json.loads(out_capture.getvalue())
        self.assertIn("injectSteps", output)
        self.assertIn("Auto-rotated to **acc2**", output["injectSteps"][0]["ephemeralMessage"])

    def test_tier_2_probe_network_timeout_with_cached_quota_retains_active_silently(self):
        """Network timeout with cached quota >= 15% retains active account silently without emitting false alarms."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        acc_dir = self.vault_dir / "accounts" / "acc1"
        acc_dir.mkdir(parents=True, exist_ok=True)
        (acc_dir / "token.json").write_text(json.dumps({
            "token": {"access_token": "tok1", "refresh_token": "ref1", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
            "auth_method": "oauth",
            "id_token": "header.eyJlbWFpbCI6ICJhY2MxQGV4YW1wbGUuY29tIn0.sig",
        }))
        self.engine.set_active_name("acc1")

        # Cache with 50% quota
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "last_known_quota.json").write_text(json.dumps({
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {
                    "cached_at": 1000.0,
                    "gemini": {"quota": 50, "reset_time": 1700000000},
                }
            }
        }), encoding="utf-8")

        # Virtual clock at 1400.0 (cache expired). Probe fails with TimeoutError.
        with patch("time.time", return_value=1400.0):
            with patch("agy_switch.QuotaClient.fetch_quota", side_effect=TimeoutError("Timed out")):
                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                    out_capture = io.StringIO()
                    with patch("sys.stdout", out_capture):
                        ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        # Retained active account silently: output is {} and no false alarm warning emitted
        output = json.loads(out_capture.getvalue())
        self.assertEqual(output, {})
        self.assertEqual(self.engine.get_active_name(), "acc1")

    def test_tier_2_probe_quota_drops_below_15_triggers_failover(self):
        """When Tier 2 single probe reveals active quota < 15%, hook proceeds to Tier 3 failover."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {"access_token": f"tok_{acc_name}", "refresh_token": f"ref_{acc_name}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # Cache expired (delta > 300s)
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "last_known_quota.json").write_text(json.dumps({
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {
                    "cached_at": 1000.0,
                    "gemini": {"quota": 80, "reset_time": 1700000000},
                },
                "acc2": {
                    "cached_at": 1000.0,
                    "gemini": {"quota": 90, "reset_time": 1700000000},
                }
            }
        }), encoding="utf-8")

        mock_quotas = {
            "tok_acc1": {"gemini": {"quota": 10, "reset_time": 1700000000}},
            "tok_acc2": {"gemini": {"quota": 90, "reset_time": 1700000000}},
        }

        with patch("time.time", return_value=1350.0):
            with patch("agy_switch.QuotaClient.fetch_quota", side_effect=lambda tok, refresh_token=None: mock_quotas.get(tok, {})):
                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                    out_capture = io.StringIO()
                    with patch("sys.stdout", out_capture):
                        ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        self.assertEqual(self.engine.get_active_name(), "acc2")
        output = json.loads(out_capture.getvalue())
        self.assertIn("injectSteps", output)
        self.assertIn("Auto-rotated to **acc2**", output["injectSteps"][0]["ephemeralMessage"])

    def test_total_network_failure_no_cache_proceeds_silently(self):
        """When network probe fails and no cache exists in vault, hook proceeds silently with {} without false alarm."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        acc_dir = self.vault_dir / "accounts" / "acc1"
        acc_dir.mkdir(parents=True, exist_ok=True)
        (acc_dir / "token.json").write_text(json.dumps({
            "token": {"access_token": "tok1", "refresh_token": "ref1", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
            "auth_method": "oauth",
            "id_token": "header.eyJlbWFpbCI6ICJhY2MxQGV4YW1wbGUuY29tIn0.sig",
        }))
        self.engine.set_active_name("acc1")

        # No cache file exists
        with patch("time.time", return_value=1000.0):
            with patch("agy_switch.QuotaClient.fetch_quota", side_effect=TimeoutError("Network down")):
                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                    out_capture = io.StringIO()
                    with patch("sys.stdout", out_capture):
                        ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        output = json.loads(out_capture.getvalue())
        self.assertEqual(output, {}, "Must output empty {} without injecting false alarm")
        self.assertEqual(self.engine.get_active_name(), "acc1")

    def test_partial_standby_unreachable_does_not_warn_exhausted(self):
        """Acc 1 is 0%, Acc 2 probe times out (no cache) -> Hook does NOT emit all-exhausted warning; outputs {} and remains on acc1."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {"access_token": f"tok_{acc_name}", "refresh_token": f"ref_{acc_name}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        def fake_fetch_quota(tok, refresh_token=None):
            if tok == "tok_acc1":
                return {"gemini": {"quota": 0, "reset_time": 1700000000}}
            raise TimeoutError("Standby unreachable")

        with patch("time.time", return_value=1000.0):
            with patch("agy_switch.QuotaClient.fetch_quota", side_effect=fake_fetch_quota):
                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                    out_capture = io.StringIO()
                    with patch("sys.stdout", out_capture):
                        ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        output = json.loads(out_capture.getvalue())
        # Standby status is indeterminate: hook must NOT emit all-exhausted warning
        self.assertEqual(output, {})
        self.assertEqual(self.engine.get_active_name(), "acc1")

    def test_tier_3_standby_probes_persist_to_cache(self):
        """Tier 3 concurrent probe across standby accounts persists fresh telemetry with cached_at to cache."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {"access_token": f"tok_{acc_name}", "refresh_token": f"ref_{acc_name}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = cache_dir / "last_known_quota.json"

        mock_quotas = {
            "tok_acc1": {"gemini": {"quota": 5, "reset_time": 1700000000}},
            "tok_acc2": {"gemini": {"quota": 95, "reset_time": 1700000000}},
        }

        with patch("time.time", return_value=2000.0):
            with patch("agy_switch.QuotaClient.fetch_quota", side_effect=lambda tok, refresh_token=None: mock_quotas.get(tok, {})):
                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                    out_capture = io.StringIO()
                    with patch("sys.stdout", out_capture):
                        ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        self.assertEqual(self.engine.get_active_name(), "acc2")

        # Verify cache persisted both accounts with cached_at = 2000.0
        self.assertTrue(cache_file.is_file())
        saved_cache = json.loads(cache_file.read_text(encoding="utf-8"))
        self.assertEqual(saved_cache["accounts"]["acc2"]["cached_at"], 2000.0)
        self.assertEqual(saved_cache["accounts"]["acc2"]["gemini"]["quota"], 95)
        self.assertEqual(saved_cache["accounts"]["acc1"]["cached_at"], 2000.0)
        self.assertEqual(saved_cache["accounts"]["acc1"]["gemini"]["quota"], 5)

    def test_tier_1_model_name_auto_and_missing_defaults_to_gemini(self):
        """When modelName is None, missing, or non-string, hook defaults safely to auto/gemini without crashing."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        acc_dir = self.vault_dir / "accounts" / "acc1"
        acc_dir.mkdir(parents=True, exist_ok=True)
        (acc_dir / "token.json").write_text(json.dumps({
            "token": {"access_token": "tok1", "refresh_token": "ref1", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
            "auth_method": "oauth",
            "id_token": "header.eyJlbWFpbCI6ICJhY2MxQGV4YW1wbGUuY29tIn0.sig",
        }))
        self.engine.set_active_name("acc1")

        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "last_known_quota.json").write_text(json.dumps({
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {
                    "cached_at": 1000.0,
                    "gemini": {"quota": 80, "reset_time": 1700000000},
                }
            }
        }), encoding="utf-8")

        for payload_dict in [{}, {"modelName": None}, {"modelName": 123}, {"modelName": ""}, {"modelName": "auto"}]:
            with patch("time.time", return_value=1100.0):
                with patch("agy_switch.fetch_account_quota") as mock_fetch:
                    with patch("sys.stdin", io.StringIO(json.dumps(payload_dict))):
                        out_capture = io.StringIO()
                        with patch("sys.stdout", out_capture):
                            ret = handle_pre_invocation_hook(self.engine)
                    self.assertEqual(ret, 0)
                    self.assertEqual(json.loads(out_capture.getvalue()), {})
                    # Tier 1 healthy bypass on gemini quota (80% >= 25%)
                    mock_fetch.assert_not_called()

    def test_tier_3_revoked_refresh_token_failover_to_standby(self):
        """Active account refresh token rejection (e.g. HTTP 400 Bad Request on OAuth token refresh) triggers Tier 3 failover to standby."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {"access_token": f"tok_{acc_name}", "refresh_token": f"ref_{acc_name}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # Stale cache for acc1 indicating 90% quota
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "last_known_quota.json").write_text(json.dumps({
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {
                    "cached_at": 1000.0,
                    "gemini": {"quota": 90, "reset_time": 1700000000},
                },
            }
        }), encoding="utf-8")

        mock_quotas = {
            "tok_acc2": {"gemini": {"quota": 85, "reset_time": 1700000000}},
        }

        # Mock QuotaClient.fetch_quota:
        # For acc1, simulates 401 on CloudCode and refresh failure (returns {} and sets auth error)
        # For acc2, returns valid 85% quota
        def fake_fetch_quota(client_self, tok, refresh_token=None, on_refresh=None):
            if tok == "tok_acc1":
                client_self.last_error = "Token refresh rejected"
                client_self.last_error_type = "auth"
                return {}
            return mock_quotas.get(tok, {})

        with patch("time.time", return_value=1500.0):
            with patch("agy_switch.QuotaClient.fetch_quota", new=fake_fetch_quota):
                with patch.object(self.engine, "switch_tokens", wraps=self.engine.switch_tokens) as spy_switch:
                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                        out_capture = io.StringIO()
                        err_capture = io.StringIO()
                        with patch("sys.stdout", out_capture), patch("sys.stderr", err_capture):
                            ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        # Succeeded in failover to acc2
        self.assertEqual(self.engine.get_active_name(), "acc2")
        spy_switch.assert_called_once_with(
            "acc2", restart_server=False, force=True, clear_failover=False
        )

        output = json.loads(out_capture.getvalue())
        self.assertIn("injectSteps", output)
        step = output["injectSteps"][0]
        self.assertIn("ephemeralMessage", step)
        self.assertIn("Auto-rotated to **acc2**", step["ephemeralMessage"])
        self.assertIn("85% remaining", step["ephemeralMessage"])

        # Credential protection assertion: never leak token strings
        stderr_text = err_capture.getvalue()
        stdout_text = out_capture.getvalue()
        for secret in ["tok_acc1", "ref_acc1", "tok_acc2", "ref_acc2"]:
            self.assertNotIn(secret, stderr_text)
            self.assertNotIn(secret, stdout_text)

    def test_tier_3_all_registered_accounts_zero_warns_exhausted(self):
        """When all registered accounts in vault are verified at 0% quota, hook strictly emits exhaustion warning."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2", "acc3"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {"access_token": f"tok_{acc_name}", "refresh_token": f"ref_{acc_name}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        zero_quota = {"gemini": {"quota": 0, "reset_time": 1700000000}}

        with patch("time.time", return_value=1000.0):
            with patch("agy_switch.QuotaClient.fetch_quota", return_value=zero_quota):
                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                    out_capture = io.StringIO()
                    with patch("sys.stdout", out_capture):
                        ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        output = json.loads(out_capture.getvalue())
        self.assertIn("injectSteps", output)
        step = output["injectSteps"][0]
        self.assertIn("ephemeralMessage", step)
        self.assertIn("⚠️ All Antigravity accounts have exhausted their gemini-3.8-pro quota.", step["ephemeralMessage"])
        # Active account remains acc1
        self.assertEqual(self.engine.get_active_name(), "acc1")

    def test_tier_3_partial_standby_unreachable_multi_accounts_proceeds_silently(self):
        """When 2 accounts are 0% and 1 standby account is unreachable without cache, all_exhausted is False and hook proceeds silently with {}."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2", "acc3"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {"access_token": f"tok_{acc_name}", "refresh_token": f"ref_{acc_name}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        def fake_fetch_quota(tok, refresh_token=None):
            if tok in ("tok_acc1", "tok_acc2"):
                return {"gemini": {"quota": 0, "reset_time": 1700000000}}
            raise TimeoutError("acc3 network timeout")

        with patch("time.time", return_value=1000.0):
            with patch("agy_switch.QuotaClient.fetch_quota", side_effect=fake_fetch_quota):
                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                    out_capture = io.StringIO()
                    with patch("sys.stdout", out_capture):
                        ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        output = json.loads(out_capture.getvalue())
        # Must output empty {} without false alarm
        self.assertEqual(output, {})
        self.assertEqual(self.engine.get_active_name(), "acc1")

    def test_tier_3_standby_probe_failure_falls_back_to_standby_cache(self):
        """When active account quota drops < 15% and standby probe fails but standby has valid cached quota, hook rotates to standby using cache."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {"access_token": f"tok_{acc_name}", "refresh_token": f"ref_{acc_name}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # Cache with 75% quota for acc2
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "last_known_quota.json").write_text(json.dumps({
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {
                    "cached_at": 1000.0,
                    "gemini": {"quota": 10, "reset_time": 1700000000},
                },
                "acc2": {
                    "cached_at": 1000.0,
                    "gemini": {"quota": 75, "reset_time": 1700000000},
                },
            }
        }), encoding="utf-8")

        # Probe for acc1 returns 10%, probe for acc2 fails with TimeoutError
        def fake_fetch_quota(tok, refresh_token=None):
            if tok == "tok_acc1":
                return {"gemini": {"quota": 10, "reset_time": 1700000000}}
            raise TimeoutError("Standby acc2 timeout")

        with patch("time.time", return_value=1200.0):
            with patch("agy_switch.QuotaClient.fetch_quota", side_effect=fake_fetch_quota):
                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                    out_capture = io.StringIO()
                    with patch("sys.stdout", out_capture):
                        ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        # Rotated to acc2 using cached telemetry
        self.assertEqual(self.engine.get_active_name(), "acc2")
        output = json.loads(out_capture.getvalue())
        self.assertIn("injectSteps", output)
        self.assertIn("Auto-rotated to **acc2**", output["injectSteps"][0]["ephemeralMessage"])
        self.assertIn("75% remaining", output["injectSteps"][0]["ephemeralMessage"])

    def test_tier_3_standby_auth_corruption_purged_from_combined_quotas(self):
        """When standby account in cache suffers auth corruption during Tier 3 probe, it is evicted from combined_quotas so engine does not rotate to it."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {"access_token": f"tok_{acc_name}", "refresh_token": f"ref_{acc_name}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # Stale cache has acc2 with 90% quota
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "last_known_quota.json").write_text(json.dumps({
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {
                    "cached_at": 1000.0,
                    "gemini": {"quota": 10, "reset_time": 1700000000},
                },
                "acc2": {
                    "cached_at": 1000.0,
                    "gemini": {"quota": 90, "reset_time": 1700000000},
                },
            }
        }), encoding="utf-8")

        # acc1 has 10% quota. acc2 fails with 401 Unauthorized (revoked)
        def fake_fetch_quota(tok, refresh_token=None):
            if tok == "tok_acc1":
                return {"gemini": {"quota": 10, "reset_time": 1700000000}}
            raise urllib.error.HTTPError("https://cloudcode-pa.googleapis.com", 401, "Unauthorized", {}, io.BytesIO(b""))

        with patch("time.time", return_value=1200.0):
            with patch("agy_switch.QuotaClient.fetch_quota", side_effect=fake_fetch_quota):
                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                    out_capture = io.StringIO()
                    with patch("sys.stdout", out_capture):
                        ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        # acc2 must NOT be rotated to because its token is corrupted, even though cache had 90%
        self.assertEqual(self.engine.get_active_name(), "acc1")
        output = json.loads(out_capture.getvalue())
        self.assertEqual(output, {})

    def test_tier_3_excludes_active_account_from_standby_probe(self):
        """Tier 3 concurrent probe only queries standby accounts, never active_name."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2", "acc3"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {
                    "access_token": f"tok_{acc_name}",
                    "refresh_token": f"ref_{acc_name}",
                    "token_type": "Bearer",
                    "expiry": "2026-10-05T12:00:00Z",
                },
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # Mock fetch_account_quota (Tier 2 probe for active account) to return 10% (< 15%)
        with patch("agy_switch.fetch_account_quota", return_value=("acc1", {"gemini": {"quota": 10, "reset_time": 1700000000}})):
            with patch("agy_switch.fetch_all_accounts_quota", return_value={
                "acc2": {"gemini": {"quota": 80, "reset_time": 1700000000}},
                "acc3": {"gemini": {"quota": 90, "reset_time": 1700000000}},
            }) as mock_fetch_all:
                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                    with patch("sys.stdout", io.StringIO()):
                        ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        mock_fetch_all.assert_called_once()
        probed_accounts = mock_fetch_all.call_args[0][1]
        probed_names = [a.get("name") for a in probed_accounts]
        self.assertNotIn("acc1", probed_names)
        self.assertIn("acc2", probed_names)
        self.assertIn("acc3", probed_names)

    def test_tier_2_does_not_write_cache_on_critical_quota_fallthrough(self):
        """Tier 2 does not write to disk cache when quota < 15%, deferring single write to Tier 3."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {
                    "access_token": f"tok_{acc_name}",
                    "refresh_token": f"ref_{acc_name}",
                    "token_type": "Bearer",
                    "expiry": "2026-10-05T12:00:00Z",
                },
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        with patch("agy_switch.fetch_account_quota", return_value=("acc1", {"gemini": {"quota": 10, "reset_time": 1700000000}})):
            with patch("agy_switch.fetch_all_accounts_quota", return_value={
                "acc2": {"gemini": {"quota": 80, "reset_time": 1700000000}},
            }):
                with patch("agy_switch.QuotaClient.save_cache") as mock_save:
                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                        with patch("sys.stdout", io.StringIO()):
                            ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        # Exactly 1 save_cache call in Tier 3, NOT 2 (Tier 2 did not write before fallthrough)
        self.assertEqual(mock_save.call_count, 1)

    def test_fallback_model_name_defaults_to_auto_and_sanitizes_display_to_gemini(self):
        """Fallback modelName defaults to 'auto' and sanitizes warning display to 'Gemini'."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {
                    "access_token": f"tok_{acc_name}",
                    "refresh_token": f"ref_{acc_name}",
                    "token_type": "Bearer",
                    "expiry": "2026-10-05T12:00:00Z",
                },
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # acc1 has 0% quota
        with patch("agy_switch.fetch_account_quota", return_value=("acc1", {"gemini": {"quota": 0, "reset_time": 1700000000}})):
            with patch("agy_switch.fetch_all_accounts_quota", return_value={}):
                # Test with empty payload (no modelName)
                with patch("sys.stdin", io.StringIO("{}")):
                    out_capture = io.StringIO()
                    with patch("sys.stdout", out_capture):
                        ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        output = json.loads(out_capture.getvalue())
        self.assertIn("injectSteps", output)
        self.assertEqual(
            output["injectSteps"][0]["ephemeralMessage"],
            "⚠️ All Antigravity accounts have exhausted their Gemini quota.",
        )

    def test_combined_quotas_strictly_excludes_unregistered_vault_accounts(self):
        """combined_quotas only retains accounts currently registered in the vault."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        # Vault only has acc1 and acc2
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {
                    "access_token": f"tok_{acc_name}",
                    "refresh_token": f"ref_{acc_name}",
                    "token_type": "Bearer",
                    "expiry": "2026-10-05T12:00:00Z",
                },
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # Cache file has a stale deleted account 'acc_deleted' with 100% quota
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "last_known_quota.json").write_text(json.dumps({
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {"cached_at": 1000.0, "gemini": {"quota": 10, "reset_time": 1700000000}},
                "acc2": {"cached_at": 1000.0, "gemini": {"quota": 80, "reset_time": 1700000000}},
                "acc_deleted": {"cached_at": 1000.0, "gemini": {"quota": 100, "reset_time": 1700000000}},
            }
        }), encoding="utf-8")

        with patch("time.time", return_value=1200.0):
            with patch("agy_switch.fetch_account_quota", return_value=("acc1", {"gemini": {"quota": 10, "reset_time": 1700000000}})):
                with patch("agy_switch.fetch_all_accounts_quota", return_value={
                    "acc2": {"gemini": {"quota": 80, "reset_time": 1700000000}},
                }):
                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                        with patch("sys.stdout", io.StringIO()):
                            ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        # Rotated to acc2 (80%), NOT acc_deleted (100%) because acc_deleted was purged from combined_quotas
        self.assertEqual(self.engine.get_active_name(), "acc2")

    def test_hook_active_auth_error_standby_timeout_rotates_to_standby_without_eviction(self):
        """Active auth corruption + standby transient network timeout retains standby cache and rotates."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {
                    "access_token": f"tok_{acc_name}",
                    "refresh_token": f"ref_{acc_name}",
                    "token_type": "Bearer",
                    "expiry": "2026-10-05T12:00:00Z",
                },
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # Cache contains acc1 (10%) and acc2 (80%)
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "last_known_quota.json").write_text(json.dumps({
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {"cached_at": 1000.0, "gemini": {"quota": 10, "reset_time": 1700000000}},
                "acc2": {"cached_at": 1000.0, "gemini": {"quota": 80, "reset_time": 1700000000}},
            }
        }), encoding="utf-8")

        # acc1 fails with auth error setting client.last_error_type="auth"; acc2 fails with transient network timeout
        def fake_fetch_quota(self_client, token, refresh_token=None, on_refresh=None):
            self_client.last_error = "HTTP Error 401: Unauthorized"
            self_client.last_error_type = "auth"
            return {}

        with patch("time.time", return_value=1200.0):
            with patch("agy_switch.QuotaClient.fetch_quota", new=fake_fetch_quota):
                with patch("agy_switch.fetch_all_accounts_quota", return_value={
                    "acc2": {"error": "Timed out", "error_type": "network"},
                }):
                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                        out_capture = io.StringIO()
                        with patch("sys.stdout", out_capture):
                            ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        # acc2 must NOT be evicted despite client.last_error_type="auth" from Tier 2
        # Switcher should successfully rotate to acc2
        self.assertEqual(self.engine.get_active_name(), "acc2")
        out_json = json.loads(out_capture.getvalue())
        self.assertIn("injectSteps", out_json)
        self.assertIn("acc2", out_json["injectSteps"][0]["ephemeralMessage"])

    def test_hook_tier3_permanently_purges_deleted_vault_accounts_from_disk_cache(self):
        """Deleted vault accounts are permanently removed from last_known_quota.json on disk."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        # Vault only has acc1 and acc2
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {
                    "access_token": f"tok_{acc_name}",
                    "refresh_token": f"ref_{acc_name}",
                    "token_type": "Bearer",
                    "expiry": "2026-10-05T12:00:00Z",
                },
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # Cache file on disk contains acc1, acc2, and deleted account acc_deleted
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = cache_dir / "last_known_quota.json"
        cache_file.write_text(json.dumps({
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {"cached_at": 1000.0, "gemini": {"quota": 10, "reset_time": 1700000000}},
                "acc2": {"cached_at": 1000.0, "gemini": {"quota": 80, "reset_time": 1700000000}},
                "acc_deleted": {"cached_at": 1000.0, "gemini": {"quota": 100, "reset_time": 1700000000}},
            }
        }), encoding="utf-8")

        with patch("time.time", return_value=1200.0):
            with patch("agy_switch.fetch_account_quota", return_value=("acc1", {"gemini": {"quota": 10, "reset_time": 1700000000}})):
                with patch("agy_switch.fetch_all_accounts_quota", return_value={
                    "acc2": {"gemini": {"quota": 80, "reset_time": 1700000000}},
                }):
                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                        with patch("sys.stdout", io.StringIO()):
                            ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        # Directly inspect disk cache file
        disk_data = json.loads(cache_file.read_text(encoding="utf-8"))
        self.assertIn("acc1", disk_data.get("accounts", {}))
        self.assertIn("acc2", disk_data.get("accounts", {}))
        self.assertNotIn("acc_deleted", disk_data.get("accounts", {}))

    def test_hook_tier2_http_5xx_retains_active_via_cache_without_standby_probe(self):
        """Active account probe returning HTTP 5xx falls back to cache without triggering Tier 3 probe."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {
                    "access_token": f"tok_{acc_name}",
                    "refresh_token": f"ref_{acc_name}",
                    "token_type": "Bearer",
                    "expiry": "2026-10-05T12:00:00Z",
                },
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # Cache contains acc1 with 50% quota
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "last_known_quota.json").write_text(json.dumps({
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {"cached_at": 1000.0, "gemini": {"quota": 50, "reset_time": 1700000000}},
            }
        }), encoding="utf-8")

        # Tier 2 returns HTTP 503 (stale cache >300s bypasses Tier 1)
        with patch("time.time", return_value=1500.0):
            with patch("agy_switch.fetch_account_quota", return_value=("acc1", {"error": "HTTP Error 503: Service Unavailable", "error_type": "http"})):
                with patch("agy_switch.fetch_all_accounts_quota") as mock_standby_fetch:
                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                        out_capture = io.StringIO()
                        with patch("sys.stdout", out_capture):
                            ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        # Standby probe must NOT be called
        mock_standby_fetch.assert_not_called()
        self.assertEqual(self.engine.get_active_name(), "acc1")
        self.assertEqual(out_capture.getvalue().strip(), "{}")


    def test_hook_tier2_401ms_probe_error_retains_active_via_cache_without_tier3_auth_failover(self):
        """Active account probe error containing '401ms' falls back to valid cache rather than triggering Tier 3 auth failover."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {
                    "access_token": f"tok_{acc_name}",
                    "refresh_token": f"ref_{acc_name}",
                    "token_type": "Bearer",
                    "expiry": "2026-10-05T12:00:00Z",
                },
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # Cache contains acc1 with 50% quota
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "last_known_quota.json").write_text(json.dumps({
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {"cached_at": 1000.0, "gemini": {"quota": 50, "reset_time": 1700000000}},
                "acc2": {"cached_at": 1000.0, "gemini": {"quota": 90, "reset_time": 1700000000}},
            }
        }), encoding="utf-8")

        # Tier 2 returns 'Timed out after 401ms'
        with patch("time.time", return_value=1500.0):
            with patch("agy_switch.fetch_account_quota", return_value=("acc1", {"error": "Timed out after 401ms", "error_type": "network"})):
                with patch("agy_switch.fetch_all_accounts_quota") as mock_standby_fetch:
                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                        out_capture = io.StringIO()
                        with patch("sys.stdout", out_capture):
                            ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        # 401ms must NOT trigger Tier 3 failover
        mock_standby_fetch.assert_not_called()
        self.assertEqual(self.engine.get_active_name(), "acc1")
        self.assertEqual(out_capture.getvalue().strip(), "{}")

    def test_hook_tier3_active_network_error_not_evicted_from_combined_quotas(self):
        """Active account experiencing network error is not evicted from combined_quotas during Tier 3 rotation."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {
                    "access_token": f"tok_{acc_name}",
                    "refresh_token": f"ref_{acc_name}",
                    "token_type": "Bearer",
                    "expiry": "2026-10-05T12:00:00Z",
                },
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # Cache contains acc1 (10% - below 15% threshold so Tier 2 falls through) and acc2 (80%)
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = cache_dir / "last_known_quota.json"
        cache_file.write_text(json.dumps({
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {"cached_at": 1000.0, "gemini": {"quota": 10, "reset_time": 1700000000}},
                "acc2": {"cached_at": 1000.0, "gemini": {"quota": 80, "reset_time": 1700000000}},
            }
        }), encoding="utf-8")

        # Tier 2 returns network error with 401ms
        with patch("time.time", return_value=1500.0):
            with patch("agy_switch.fetch_account_quota", return_value=("acc1", {"error": "Timed out after 401ms", "error_type": "network"})):
                with patch("agy_switch.fetch_all_accounts_quota", return_value={
                    "acc2": {"gemini": {"quota": 80, "reset_time": 1700000000}},
                }):
                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                        out_capture = io.StringIO()
                        with patch("sys.stdout", out_capture):
                            ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        # acc1 has network error, NOT auth corruption. It should NOT be evicted from disk cache
        disk_data = json.loads(cache_file.read_text(encoding="utf-8"))
        self.assertIn("acc1", disk_data.get("accounts", {}))
        self.assertIn("acc2", disk_data.get("accounts", {}))

    def test_hook_active_zero_standby_auth_corruption_warns_exhausted(self):
        """Account 1 is 0% quota, Account 2 has revoked token (auth corruption) -> emits exhaustion warning."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {
                    "access_token": f"tok_{acc_name}",
                    "refresh_token": f"ref_{acc_name}",
                    "token_type": "Bearer",
                    "expiry": "2026-10-05T12:00:00Z",
                },
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # acc1 returns verified 0% quota
        zero_quota = {"gemini": {"quota": 0, "reset_time": 1700000000}}

        def fake_fetch_account_quota(eng, name, client=None):
            if name == "acc1":
                return "acc1", zero_quota
            return "acc2", {"error": "HTTP Error 401: Unauthorized", "error_type": "auth"}

        def fake_fetch_all(eng, accounts, client=None, max_workers=5):
            return {"acc2": {"error": "HTTP Error 401: Unauthorized", "error_type": "auth"}}

        with patch("agy_switch.fetch_account_quota", side_effect=fake_fetch_account_quota):
            with patch("agy_switch.fetch_all_accounts_quota", side_effect=fake_fetch_all):
                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                    out_capture = io.StringIO()
                    with patch("sys.stdout", out_capture):
                        ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        output = json.loads(out_capture.getvalue())
        self.assertIn("injectSteps", output, "Must emit injectSteps when all functional accounts are 0% and others dead from auth error")
        step = output["injectSteps"][0]
        self.assertIn("ephemeralMessage", step)
        self.assertIn("exhausted their gemini-3.8-pro quota", step["ephemeralMessage"])

    def test_hook_active_zero_standby_timeout_expired_cache_proceeds_silently(self):
        """Account 1 is 0% quota, Account 2 probe times out with expired 0% cache -> outputs {} (no false alarm)."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {
                    "access_token": f"tok_{acc_name}",
                    "refresh_token": f"ref_{acc_name}",
                    "token_type": "Bearer",
                    "expiry": "2026-10-05T12:00:00Z",
                },
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # Cache contains acc2 with 0% quota from hours ago (>300s TTL)
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "last_known_quota.json").write_text(json.dumps({
            "timestamp": 1000.0,
            "accounts": {
                "acc2": {"cached_at": 1000.0, "gemini": {"quota": 0, "reset_time": 1100.0}},
            }
        }), encoding="utf-8")

        zero_quota = {"gemini": {"quota": 0, "reset_time": 1700000000}}

        with patch("time.time", return_value=1500.0):
            with patch("agy_switch.fetch_account_quota", return_value=("acc1", zero_quota)):
                with patch("agy_switch.fetch_all_accounts_quota", return_value={
                    "acc2": {"error": "Timed out", "error_type": "network"},
                }):
                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                        out_capture = io.StringIO()
                        with patch("sys.stdout", out_capture):
                            ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        output = json.loads(out_capture.getvalue())
        self.assertEqual(output, {}, "Standby probe timeout with expired 0% cache must output {} without false warning")

    def test_hook_active_zero_standby_timeout_reset_elapsed_cache_proceeds_silently(self):
        """Account 1 is 0% quota, Account 2 probe times out with fresh cached_at but elapsed reset_time -> outputs {}."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {
                    "access_token": f"tok_{acc_name}",
                    "refresh_token": f"ref_{acc_name}",
                    "token_type": "Bearer",
                    "expiry": "2026-10-05T12:00:00Z",
                },
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # Cache has acc2 cached_at=1450.0 (fresh <= 300s relative to now=1500.0), but reset_time=1400.0 (elapsed!)
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "last_known_quota.json").write_text(json.dumps({
            "timestamp": 1450.0,
            "accounts": {
                "acc2": {"cached_at": 1450.0, "gemini": {"quota": 0, "reset_time": 1400.0}},
            }
        }), encoding="utf-8")

        zero_quota = {"gemini": {"quota": 0, "reset_time": 1700000000}}

        with patch("time.time", return_value=1500.0):
            with patch("agy_switch.fetch_account_quota", return_value=("acc1", zero_quota)):
                with patch("agy_switch.fetch_all_accounts_quota", return_value={
                    "acc2": {"error": "Network unreachable", "error_type": "network"},
                }):
                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                        out_capture = io.StringIO()
                        with patch("sys.stdout", out_capture):
                            ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        output = json.loads(out_capture.getvalue())
        self.assertEqual(output, {}, "Standby probe timeout with elapsed reset_time must output {} without false alarm")

    def test_hook_active_auth_corruption_standby_zero_warns_exhausted(self):
        """Active account suffers auth corruption, standby account has verified 0% quota -> emits exhaustion warning."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {
                    "access_token": f"tok_{acc_name}",
                    "refresh_token": f"ref_{acc_name}",
                    "token_type": "Bearer",
                    "expiry": "2026-10-05T12:00:00Z",
                },
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        zero_quota = {"gemini": {"quota": 0, "reset_time": 1700000000}}

        with patch("time.time", return_value=1500.0):
            with patch("agy_switch.fetch_account_quota", return_value=("acc1", {"error": "HTTP Error 401: Unauthorized", "error_type": "auth"})):
                with patch("agy_switch.fetch_all_accounts_quota", return_value={
                    "acc2": zero_quota,
                }):
                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                        out_capture = io.StringIO()
                        with patch("sys.stdout", out_capture):
                            ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        output = json.loads(out_capture.getvalue())
        self.assertIn("injectSteps", output)
        step = output["injectSteps"][0]
        self.assertIn("ephemeralMessage", step)
        self.assertIn("exhausted their gemini-3.8-pro quota", step["ephemeralMessage"])

    def test_hook_active_auth_error_standby_timeout_no_err_type_does_not_leak_auth(self):
        """Active account auth error must not contaminate standby network timeout lacking error_type key."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {
                    "access_token": f"tok_{acc_name}",
                    "refresh_token": f"ref_{acc_name}",
                    "token_type": "Bearer",
                    "expiry": "2026-10-05T12:00:00Z",
                },
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # acc1 active probe fails with 401 Unauthorized, setting client.last_error_type="auth"
        # acc2 standby probe fails with bare error dict without error_type key
        def fake_fetch_account_quota(eng, name, client=None):
            if name == "acc1":
                if client is not None:
                    client.last_error = "HTTP Error 401: Unauthorized"
                    client.last_error_type = "auth"
                return "acc1", {"error": "HTTP Error 401: Unauthorized", "error_type": "auth"}
            return "acc2", {"error": "Connection timed out"}

        with patch("agy_switch.fetch_account_quota", side_effect=fake_fetch_account_quota):
            with patch("agy_switch.fetch_all_accounts_quota", return_value={
                "acc2": {"error": "Connection timed out"},
            }):
                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                    out_capture = io.StringIO()
                    with patch("sys.stdout", out_capture):
                        ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        output = json.loads(out_capture.getvalue())
        # acc2 must NOT be treated as terminal auth corruption; output must be empty {}
        self.assertEqual(output, {}, "Standby network timeout without error_type must not be poisoned by active auth error")

    def test_hook_active_zero_standby_timeout_missing_cached_at_proceeds_silently(self):
        """Cache entry with 0% quota but missing/zero cached_at is treated as expired even when now <= 300s."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {
                    "access_token": f"tok_{acc_name}",
                    "refresh_token": f"ref_{acc_name}",
                    "token_type": "Bearer",
                    "expiry": "2026-10-05T12:00:00Z",
                },
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # Cache contains acc2 with 0% quota and missing cached_at (or 0)
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "last_known_quota.json").write_text(json.dumps({
            "timestamp": 100.0,
            "accounts": {
                "acc2": {"gemini": {"quota": 0, "reset_time": 2000.0}},
            }
        }), encoding="utf-8")

        zero_quota = {"gemini": {"quota": 0, "reset_time": 1700000000}}

        with patch("time.time", return_value=100.0):
            with patch("agy_switch.fetch_account_quota", return_value=("acc1", zero_quota)):
                with patch("agy_switch.fetch_all_accounts_quota", return_value={
                    "acc2": {"error": "Timed out", "error_type": "network"},
                }):
                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                        out_capture = io.StringIO()
                        with patch("sys.stdout", out_capture):
                            ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        output = json.loads(out_capture.getvalue())
        self.assertEqual(output, {}, "Missing cached_at must be treated as expired and proceed silently without false alarm")

    def test_hook_model_mismatch_missing_model_quota_does_not_warn_exhausted(self):
        """Accounts with healthy Gemini quota but missing Claude quota must not trigger false Claude exhaustion alarm."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {
                    "access_token": f"tok_{acc_name}",
                    "refresh_token": f"ref_{acc_name}",
                    "token_type": "Bearer",
                    "expiry": "2026-10-05T12:00:00Z",
                },
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # Both accounts have valid Gemini quota, but NO Claude quota
        gemini_quota_1 = {"gemini": {"quota": 80, "reset_time": 1700000000}}
        gemini_quota_2 = {"gemini": {"quota": 90, "reset_time": 1700000000}}

        with patch("time.time", return_value=1500.0):
            with patch("agy_switch.fetch_account_quota", return_value=("acc1", gemini_quota_1)):
                with patch("agy_switch.fetch_all_accounts_quota", return_value={
                    "acc2": gemini_quota_2,
                }):
                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "claude-3-5-sonnet"}))):
                        out_capture = io.StringIO()
                        with patch("sys.stdout", out_capture):
                            ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        output = json.loads(out_capture.getvalue())
        self.assertEqual(output, {}, "Missing model quota must not trigger false all-exhausted warning")

    def test_hook_active_timeout_stale_cache_standby_zero_proceeds_silently(self):
        """Active account probe timeout with stale 0% cache is dropped, preventing false exhaustion warning."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {
                    "access_token": f"tok_{acc_name}",
                    "refresh_token": f"ref_{acc_name}",
                    "token_type": "Bearer",
                    "expiry": "2026-10-05T12:00:00Z",
                },
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # Cache contains acc1 with 0% quota and old cached_at (1000s ago)
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "last_known_quota.json").write_text(json.dumps({
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {"gemini": {"quota": 0, "reset_time": 2000.0}, "cached_at": 1000.0},
            }
        }), encoding="utf-8")

        standby_zero = {"gemini": {"quota": 0, "reset_time": 1700000000}}

        with patch("time.time", return_value=1500.0):
            with patch("agy_switch.fetch_account_quota", return_value=("acc1", {"error": "Connection timed out", "error_type": "network"})):
                with patch("agy_switch.fetch_all_accounts_quota", return_value={
                    "acc2": standby_zero,
                }):
                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                        out_capture = io.StringIO()
                        with patch("sys.stdout", out_capture):
                            ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        output = json.loads(out_capture.getvalue())
        self.assertEqual(output, {}, "Active timeout with stale 0% cache must be indeterminate and proceed silently")

    def test_hook_all_accounts_auth_corruption_proceeds_silently(self):
        """When all accounts suffer auth corruption, no verified accounts exist, so hook proceeds silently."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {
                    "access_token": f"tok_{acc_name}",
                    "refresh_token": f"ref_{acc_name}",
                    "token_type": "Bearer",
                    "expiry": "2026-10-05T12:00:00Z",
                },
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        with patch("time.time", return_value=1500.0):
            with patch("agy_switch.fetch_account_quota", return_value=("acc1", {"error": "HTTP Error 401: Unauthorized", "error_type": "auth"})):
                with patch("agy_switch.fetch_all_accounts_quota", return_value={
                    "acc2": {"error": "HTTP Error 401: Unauthorized", "error_type": "auth"},
                }):
                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                        out_capture = io.StringIO()
                        with patch("sys.stdout", out_capture):
                            ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        output = json.loads(out_capture.getvalue())
        self.assertEqual(output, {}, "Complete auth corruption across all accounts must not emit false quota exhaustion warning")

    def test_hook_active_dict_network_error_triggers_stale_cache_evaluation(self):
        """Active account probe returning a dict network error with stale 0% cache drops active account from combined quotas."""
        from agy_switch import handle_pre_invocation_hook
        import io

        self.engine.set_auto_switch(True)
        for acc_name in ["acc1", "acc2"]:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(json.dumps({
                "token": {
                    "access_token": f"tok_{acc_name}",
                    "refresh_token": f"ref_{acc_name}",
                    "token_type": "Bearer",
                    "expiry": "2026-10-05T12:00:00Z",
                },
                "auth_method": "oauth",
                "id_token": _make_jwt(f"{acc_name}@example.com"),
            }))
        self.engine.set_active_name("acc1")

        # Cache contains acc1 with 0% quota and old cached_at (1000s ago)
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "last_known_quota.json").write_text(json.dumps({
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {"gemini": {"quota": 0, "reset_time": 2000.0}, "cached_at": 1000.0},
            }
        }), encoding="utf-8")

        standby_zero = {"gemini": {"quota": 0, "reset_time": 1700000000}}

        with patch("time.time", return_value=1500.0):
            with patch("agy_switch.fetch_account_quota", return_value=("acc1", {"error": "Connection reset by peer", "error_type": "network"})):
                with patch("agy_switch.fetch_all_accounts_quota", return_value={
                    "acc2": standby_zero,
                }):
                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-3.8-pro"}))):
                        out_capture = io.StringIO()
                        with patch("sys.stdout", out_capture):
                            ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        output = json.loads(out_capture.getvalue())
        self.assertEqual(output, {}, "Active network error with stale 0% cache must evict stale cache and proceed silently")

    def test_hook_active_guard_symmetry_ast_contract(self):
        """Line 2226 in handle_pre_invocation_hook must inspect both probe_error and active_quota.get('error') for symmetry with line 2219."""
        import inspect
        from agy_switch import handle_pre_invocation_hook

        source = inspect.getsource(handle_pre_invocation_hook)
        # Check specific guard symmetry in Tier 3
        expected_guard = 'elif active_name and (probe_error is not None or (isinstance(active_quota, dict) and active_quota.get("error"))):'
        self.assertIn(expected_guard, source)

    def test_hooks_json_scoping(self) -> None:
        """[HOOK-SCOPE-001] [HOOK-SCOPE-EDGE-001] Scoped lifecycle hooks in root hooks.json and workspace overrides."""
        root_hooks_path = REPO_ROOT / "hooks.json"
        self.assertTrue(root_hooks_path.is_file(), f"Repository root hooks.json must exist at {root_hooks_path}")

        raw_content = root_hooks_path.read_text(encoding="utf-8")
        try:
            hooks_data_raw = json.loads(raw_content)
        except Exception as exc:
            self.fail(f"Root hooks.json must be valid JSON: {exc}")

        self.assertIsInstance(hooks_data_raw, dict)
        assert isinstance(hooks_data_raw, dict)

        hooks_data: dict[str, dict[str, object]] = {}
        for k, v in hooks_data_raw.items():
            self.assertIsInstance(v, dict, f"Hook entry {k} must be an object")
            assert isinstance(v, dict)
            hooks_data[str(k)] = {str(inner_k): inner_v for inner_k, inner_v in v.items()}

        # [HOOK-SCOPE-001] build-quality-gate must be disabled by default; agy-switch-auto-rotate enabled
        self.assertIn("build-quality-gate", hooks_data, "build-quality-gate must be declared in root hooks.json")
        self.assertIn("agy-switch-auto-rotate", hooks_data, "agy-switch-auto-rotate must be declared in root hooks.json")

        gate_hook = hooks_data["build-quality-gate"]
        auto_rotate_hook = hooks_data["agy-switch-auto-rotate"]

        self.assertIs(
            gate_hook.get("enabled"),
            False,
            "build-quality-gate must have 'enabled': false by default to prevent triggering in foreign workspaces",
        )
        self.assertIs(
            auto_rotate_hook.get("enabled"),
            True,
            "agy-switch-auto-rotate must have 'enabled': true by default",
        )

        # Verify command structures and target hooks
        self.assertIn("Stop", gate_hook, "build-quality-gate must define a Stop lifecycle hook")
        gate_stop = gate_hook.get("Stop")
        self.assertIsInstance(gate_stop, list)
        assert isinstance(gate_stop, list)
        self.assertTrue(len(gate_stop) > 0, "build-quality-gate Stop hook list must not be empty")
        gate_stop_first = gate_stop[0]
        self.assertIsInstance(gate_stop_first, dict)
        assert isinstance(gate_stop_first, dict)
        self.assertIn("verify-build.sh", str(gate_stop_first.get("command", "")))

        self.assertIn("PreInvocation", auto_rotate_hook, "agy-switch-auto-rotate must define a PreInvocation hook")
        auto_rotate_pre = auto_rotate_hook.get("PreInvocation")
        self.assertIsInstance(auto_rotate_pre, list)
        assert isinstance(auto_rotate_pre, list)
        self.assertTrue(len(auto_rotate_pre) > 0, "agy-switch-auto-rotate PreInvocation list must not be empty")
        auto_rotate_first = auto_rotate_pre[0]
        self.assertIsInstance(auto_rotate_first, dict)
        assert isinstance(auto_rotate_first, dict)
        self.assertIn("hook-pre-invocation", str(auto_rotate_first.get("command", "")))

        # Scheduling evaluation: build-quality-gate must not be scheduled automatically on agent turn Stop events
        def get_scheduled_hooks(config: dict[str, dict[str, object]], event_name: str) -> list[dict[str, object]]:
            scheduled: list[dict[str, object]] = []
            for hook_id, hook_def in config.items():
                if not isinstance(hook_def, dict):
                    continue
                if not hook_def.get("enabled", True):
                    continue
                if event_name in hook_def:
                    scheduled.append({"id": hook_id, "definition": hook_def})
            return scheduled

        plugin_scheduled_stop = get_scheduled_hooks(hooks_data, "Stop")
        self.assertEqual(
            plugin_scheduled_stop,
            [],
            "build-quality-gate must not be scheduled or invoked automatically on agent turn Stop events when disabled",
        )

        plugin_scheduled_pre = get_scheduled_hooks(hooks_data, "PreInvocation")
        self.assertEqual(len(plugin_scheduled_pre), 1)
        self.assertEqual(plugin_scheduled_pre[0]["id"], "agy-switch-auto-rotate")

        # [HOOK-SCOPE-EDGE-001] Workspace-level local opt-in override preservation
        def resolve_effective_hooks(
            plugin_hooks: dict[str, dict[str, object]],
            workspace_hooks: dict[str, dict[str, object]],
        ) -> dict[str, dict[str, object]]:
            effective: dict[str, dict[str, object]] = {}
            for k, v in plugin_hooks.items():
                effective[k] = dict(v)
            for k, v in workspace_hooks.items():
                if k in effective:
                    merged_entry = dict(effective[k])
                    merged_entry.update(v)
                    effective[k] = merged_entry
                else:
                    effective[k] = dict(v)
            return effective

        # Scenario A: Workspace overrides with .agents/hooks.json setting enabled: True
        agents_workspace_config: dict[str, dict[str, object]] = {
            "build-quality-gate": {
                "enabled": True,
            }
        }
        resolved_agents = resolve_effective_hooks(hooks_data, agents_workspace_config)
        resolved_gate_agents = resolved_agents["build-quality-gate"]
        self.assertIsInstance(resolved_gate_agents, dict)
        assert isinstance(resolved_gate_agents, dict)
        self.assertIs(resolved_gate_agents.get("enabled"), True)
        scheduled_stop_agents = get_scheduled_hooks(resolved_agents, "Stop")
        self.assertEqual(len(scheduled_stop_agents), 1)
        self.assertEqual(scheduled_stop_agents[0]["id"], "build-quality-gate")
        gate_stop_def = scheduled_stop_agents[0]["definition"]
        self.assertIsInstance(gate_stop_def, dict)
        assert isinstance(gate_stop_def, dict)
        gate_stop_handlers = gate_stop_def.get("Stop")
        self.assertIsInstance(gate_stop_handlers, list)
        assert isinstance(gate_stop_handlers, list)
        self.assertIn("verify-build.sh", str(gate_stop_handlers[0].get("command", "")))

        # Scenario B: Workspace overrides with .gemini/hooks.json setting enabled: True and custom Stop command
        gemini_workspace_config: dict[str, dict[str, object]] = {
            "build-quality-gate": {
                "enabled": True,
                "Stop": [
                    {
                        "type": "command",
                        "command": "bash /srv/agy-workspaces/booster/agy-switcher/scripts/verify-build.sh",
                        "timeout": 45,
                    }
                ],
            }
        }
        resolved_gemini = resolve_effective_hooks(hooks_data, gemini_workspace_config)
        resolved_gate_gemini = resolved_gemini["build-quality-gate"]
        self.assertIsInstance(resolved_gate_gemini, dict)
        assert isinstance(resolved_gate_gemini, dict)
        self.assertIs(resolved_gate_gemini.get("enabled"), True)
        scheduled_stop_gemini = get_scheduled_hooks(resolved_gemini, "Stop")
        self.assertEqual(len(scheduled_stop_gemini), 1)
        self.assertEqual(scheduled_stop_gemini[0]["id"], "build-quality-gate")

        # Scenario C: Foreign workspace without override keeps build-quality-gate disabled
        foreign_workspace_config: dict[str, dict[str, object]] = {}
        resolved_foreign = resolve_effective_hooks(hooks_data, foreign_workspace_config)
        resolved_gate_foreign = resolved_foreign["build-quality-gate"]
        self.assertIsInstance(resolved_gate_foreign, dict)
        assert isinstance(resolved_gate_foreign, dict)
        self.assertIs(resolved_gate_foreign.get("enabled"), False)
        self.assertEqual(get_scheduled_hooks(resolved_foreign, "Stop"), [])

        # Scenario D: Workspace explicitly disables agy-switch-auto-rotate
        disable_auto_rotate_config: dict[str, dict[str, object]] = {
            "agy-switch-auto-rotate": {
                "enabled": False,
            }
        }
        resolved_disabled_auto = resolve_effective_hooks(hooks_data, disable_auto_rotate_config)
        self.assertIs(resolved_disabled_auto["agy-switch-auto-rotate"].get("enabled"), False)
        self.assertEqual(get_scheduled_hooks(resolved_disabled_auto, "PreInvocation"), [])

        # Scenario E: Workspace explicitly maintains build-quality-gate disabled
        explicit_disabled_gate_config: dict[str, dict[str, object]] = {
            "build-quality-gate": {
                "enabled": False,
            }
        }
        resolved_explicit_disabled = resolve_effective_hooks(hooks_data, explicit_disabled_gate_config)
        self.assertIs(resolved_explicit_disabled["build-quality-gate"].get("enabled"), False)
        self.assertEqual(get_scheduled_hooks(resolved_explicit_disabled, "Stop"), [])

        # Scenario F: Workspace introduces a new unrelated hook without clobbering existing scoping
        unrelated_workspace_config: dict[str, dict[str, object]] = {
            "custom-linter": {
                "enabled": True,
                "PostToolUse": [{"type": "command", "command": "./lint.sh"}],
            }
        }
        resolved_unrelated = resolve_effective_hooks(hooks_data, unrelated_workspace_config)
        self.assertIn("custom-linter", resolved_unrelated)
        self.assertIs(resolved_unrelated["build-quality-gate"].get("enabled"), False)
        self.assertIs(resolved_unrelated["agy-switch-auto-rotate"].get("enabled"), True)
        self.assertEqual(len(get_scheduled_hooks(resolved_unrelated, "Stop")), 0)
        self.assertEqual(len(get_scheduled_hooks(resolved_unrelated, "PreInvocation")), 1)
        self.assertEqual(len(get_scheduled_hooks(resolved_unrelated, "PostToolUse")), 1)

    def test_corrupt_hooks_json(self) -> None:
        """[HOOK-SCOPE-ERR-001] Missing, unreadable, or syntactically invalid hooks.json fallback resilience."""
        # 1. Non-existent path returns empty dict, logs diagnostic warning, Stop hooks empty
        with self.subTest(scenario="missing_hooks_file"):
            missing_path = self.base_path / "nonexistent_hooks.json"
            warnings: list[str] = []
            hooks = load_hook_declarations(missing_path, warning_sink=warnings)
            self.assertEqual(hooks, {})
            self.assertTrue(len(warnings) > 0)
            self.assertIn("not found", warnings[0].lower())
            self.assertIn("defaulting build-quality-gate to disabled", warnings[0].lower())
            scheduled_stop = get_scheduled_hooks(hooks, "Stop")
            self.assertEqual(scheduled_stop, [])

        # 2. None path returns empty dict, logs diagnostic warning, Stop hooks empty
        with self.subTest(scenario="none_hooks_path"):
            warnings = []
            hooks = load_hook_declarations(None, warning_sink=warnings)
            self.assertEqual(hooks, {})
            self.assertTrue(len(warnings) > 0)
            self.assertIn("path is none", warnings[0].lower())
            self.assertIn("defaulting build-quality-gate to disabled", warnings[0].lower())
            self.assertEqual(get_scheduled_hooks(hooks, "Stop"), [])

        # 3. 0-byte empty file returns empty dict, logs diagnostic warning, Stop hooks empty
        with self.subTest(scenario="empty_0_byte_hooks_file"):
            empty_file = self.base_path / "empty_hooks.json"
            empty_file.write_bytes(b"")
            warnings = []
            hooks = load_hook_declarations(empty_file, warning_sink=warnings)
            self.assertEqual(hooks, {})
            self.assertTrue(len(warnings) > 0)
            self.assertIn("empty (0 bytes)", warnings[0].lower())
            self.assertIn("defaulting build-quality-gate to disabled", warnings[0].lower())
            self.assertEqual(get_scheduled_hooks(hooks, "Stop"), [])

        # 4. Whitespace-only file returns empty dict, logs diagnostic warning, Stop hooks empty
        with self.subTest(scenario="whitespace_only_hooks_file"):
            ws_file = self.base_path / "whitespace_hooks.json"
            ws_file.write_text("   \n\t  \n  ", encoding="utf-8")
            warnings = []
            hooks = load_hook_declarations(ws_file, warning_sink=warnings)
            self.assertEqual(hooks, {})
            self.assertTrue(len(warnings) > 0)
            self.assertIn("empty (0 bytes)", warnings[0].lower())
            self.assertIn("defaulting build-quality-gate to disabled", warnings[0].lower())
            self.assertEqual(get_scheduled_hooks(hooks, "Stop"), [])

        # 5. Syntactically invalid JSON: truncated, trailing commas, garbage text
        corrupt_syntax_cases: list[tuple[str, str]] = [
            ("truncated_json", '{"build-quality-gate": {"enabled": true, "Stop": ['),
            ("trailing_comma", '{"build-quality-gate": {"enabled": true,}, }'),
            ("unquoted_keys", '{build-quality-gate: true}'),
            ("random_binary_garbage", '<<< ANTIGRAVITY_CORRUPT_BUFFER >>>\x00\x01\x02'),
        ]
        for name, bad_content in corrupt_syntax_cases:
            with self.subTest(scenario=f"malformed_syntax_{name}"):
                bad_file = self.base_path / f"corrupt_{name}.json"
                bad_file.write_text(bad_content, encoding="utf-8", errors="replace")
                warnings = []
                hooks = load_hook_declarations(bad_file, warning_sink=warnings)
                self.assertEqual(hooks, {})
                self.assertTrue(len(warnings) > 0)
                self.assertIn("malformed json syntax", warnings[0].lower())
                self.assertIn("defaulting build-quality-gate to disabled", warnings[0].lower())
                self.assertEqual(get_scheduled_hooks(hooks, "Stop"), [])

        # 6. Non-object root JSON elements (lists, strings, numbers, booleans, null)
        non_object_cases: list[tuple[str, str]] = [
            ("list_root", '["build-quality-gate", "agy-switch-auto-rotate"]'),
            ("string_root", '"build-quality-gate"'),
            ("int_root", '42'),
            ("float_root", '3.14159'),
            ("bool_root", 'true'),
            ("null_root", 'null'),
        ]
        for name, bad_content in non_object_cases:
            with self.subTest(scenario=f"non_object_root_{name}"):
                non_obj_file = self.base_path / f"non_obj_{name}.json"
                non_obj_file.write_text(bad_content, encoding="utf-8")
                warnings = []
                hooks = load_hook_declarations(non_obj_file, warning_sink=warnings)
                self.assertEqual(hooks, {})
                self.assertTrue(len(warnings) > 0)
                self.assertIn("root json element must be an object", warnings[0].lower())
                self.assertIn("defaulting build-quality-gate to disabled", warnings[0].lower())
                self.assertEqual(get_scheduled_hooks(hooks, "Stop"), [])

        # 7. Corrupted individual hook entries (non-object values in valid root dictionary)
        with self.subTest(scenario="corrupted_entry_types"):
            entry_corrupt_file = self.base_path / "corrupt_entries.json"
            entry_corrupt_file.write_text(
                json.dumps({
                    "build-quality-gate": "corrupted_string_value",
                    "agy-switch-auto-rotate": [1, 2, 3],
                    "valid-custom-hook": {"enabled": False, "PostToolUse": []},
                }),
                encoding="utf-8",
            )
            warnings = []
            hooks = load_hook_declarations(entry_corrupt_file, warning_sink=warnings)
            self.assertIn("valid-custom-hook", hooks)
            self.assertNotIn("build-quality-gate", hooks)
            self.assertNotIn("agy-switch-auto-rotate", hooks)
            self.assertTrue(len(warnings) >= 2)
            self.assertTrue(any("build-quality-gate" in w and "must be an object" in w for w in warnings))
            self.assertTrue(any("agy-switch-auto-rotate" in w and "must be an object" in w for w in warnings))
            self.assertEqual(get_scheduled_hooks(hooks, "Stop"), [])

        # 8. Non-boolean enabled attribute in build-quality-gate coerces to disabled
        with self.subTest(scenario="non_boolean_enabled_coercion"):
            non_bool_file = self.base_path / "non_bool_enabled.json"
            non_bool_file.write_text(
                json.dumps({
                    "build-quality-gate": {
                        "enabled": "true",  # string, not bool
                        "Stop": [{"type": "command", "command": "bash /scripts/verify-build.sh"}],
                    }
                }),
                encoding="utf-8",
            )
            warnings = []
            hooks = load_hook_declarations(non_bool_file, warning_sink=warnings)
            self.assertIn("build-quality-gate", hooks)
            self.assertIs(hooks["build-quality-gate"].get("enabled"), False)
            self.assertTrue(len(warnings) > 0)
            self.assertIn("lacks boolean 'enabled' attribute", warnings[0])
            self.assertEqual(get_scheduled_hooks(hooks, "Stop"), [])

        # 9. Path is a directory instead of a file
        with self.subTest(scenario="directory_path_resilience"):
            dir_hooks = self.base_path / "hooks_dir_target"
            dir_hooks.mkdir(parents=True, exist_ok=True)
            warnings = []
            hooks = load_hook_declarations(dir_hooks, warning_sink=warnings)
            self.assertEqual(hooks, {})
            self.assertTrue(len(warnings) > 0)
            self.assertIn("is a directory, not a file", warnings[0].lower())
            self.assertEqual(get_scheduled_hooks(hooks, "Stop"), [])

        # 10. Unreadable file permissions / OS read failure
        with self.subTest(scenario="unreadable_file_permissions"):
            unreadable_file = self.base_path / "unreadable_hooks.json"
            unreadable_file.write_text('{"build-quality-gate": {"enabled": true}}', encoding="utf-8")
            try:
                unreadable_file.chmod(0o000)
                warnings = []
                if not os.access(unreadable_file, os.R_OK):
                    hooks = load_hook_declarations(unreadable_file, warning_sink=warnings)
                    self.assertEqual(hooks, {})
                    self.assertTrue(len(warnings) > 0)
                    self.assertIn("could not read lifecycle hooks file", warnings[0].lower())
                    self.assertEqual(get_scheduled_hooks(hooks, "Stop"), [])
                else:
                    # In environments running as root where chmod 0o000 is still readable,
                    # test unreadable directory traversal
                    sub_unreadable = self.base_path / "denied_dir" / "hooks.json"
                    sub_unreadable.parent.mkdir(parents=True, exist_ok=True)
                    sub_unreadable.write_text("{}", encoding="utf-8")
                    sub_unreadable.parent.chmod(0o000)
                    try:
                        if not os.access(sub_unreadable, os.R_OK):
                            hooks = load_hook_declarations(sub_unreadable, warning_sink=warnings)
                            self.assertEqual(hooks, {})
                            self.assertTrue(len(warnings) > 0)
                    finally:
                        sub_unreadable.parent.chmod(0o755)
            finally:
                unreadable_file.chmod(0o644)

        # 11. Malformed non-UTF-8 byte sequences
        with self.subTest(scenario="invalid_utf8_encoding"):
            bad_utf8_file = self.base_path / "bad_utf8.json"
            bad_utf8_file.write_bytes(b"\x80\x81\xff\xfe\xaa\xbb\xcc")
            warnings = []
            hooks = load_hook_declarations(bad_utf8_file, warning_sink=warnings)
            self.assertEqual(hooks, {})
            self.assertTrue(len(warnings) > 0)
            self.assertIn("not valid utf-8 text", warnings[0].lower())
            self.assertEqual(get_scheduled_hooks(hooks, "Stop"), [])

        # 12. Workspace override fallback resilience
        with self.subTest(scenario="workspace_override_fallback_layering"):
            # Sub-scenario 12a: Corrupted plugin hooks + valid workspace override
            corrupt_plugin_file = self.base_path / "corrupt_plugin_hooks.json"
            corrupt_plugin_file.write_text('{"build-quality-gate": INVALID_SYNTAX', encoding="utf-8")
            valid_ws_file = self.base_path / "valid_ws_hooks.json"
            valid_ws_file.write_text(
                json.dumps({
                    "build-quality-gate": {
                        "enabled": True,
                        "Stop": [{"type": "command", "command": "bash /srv/agy-workspaces/booster/agy-switcher/scripts/verify-build.sh"}],
                    }
                }),
                encoding="utf-8",
            )
            warn_plugin: list[str] = []
            warn_ws: list[str] = []
            p_hooks = load_hook_declarations(corrupt_plugin_file, warning_sink=warn_plugin)
            w_hooks = load_hook_declarations(valid_ws_file, warning_sink=warn_ws)
            self.assertEqual(p_hooks, {})
            self.assertTrue(len(warn_plugin) > 0)
            self.assertEqual(len(warn_ws), 0)

            effective_a = resolve_effective_hooks(p_hooks, w_hooks)
            self.assertIn("build-quality-gate", effective_a)
            self.assertIs(effective_a["build-quality-gate"].get("enabled"), True)
            scheduled_stop_a = get_scheduled_hooks(effective_a, "Stop")
            self.assertEqual(len(scheduled_stop_a), 1)
            self.assertEqual(scheduled_stop_a[0]["id"], "build-quality-gate")

            # Sub-scenario 12b: Corrupted plugin hooks + corrupted workspace override
            corrupt_ws_file = self.base_path / "corrupt_ws_hooks.json"
            corrupt_ws_file.write_text('["not", "a", "dict"]', encoding="utf-8")
            warn_ws_corrupt: list[str] = []
            w_corrupt_hooks = load_hook_declarations(corrupt_ws_file, warning_sink=warn_ws_corrupt)
            self.assertEqual(w_corrupt_hooks, {})
            self.assertTrue(len(warn_ws_corrupt) > 0)

            effective_b = resolve_effective_hooks(p_hooks, w_corrupt_hooks)
            self.assertEqual(effective_b, {})
            scheduled_stop_b = get_scheduled_hooks(effective_b, "Stop")
            self.assertEqual(scheduled_stop_b, [])

            # Sub-scenario 12c: Valid plugin root hooks + corrupted workspace override
            root_hooks_path = REPO_ROOT / "hooks.json"
            warn_root: list[str] = []
            root_hooks = load_hook_declarations(root_hooks_path, warning_sink=warn_root)
            self.assertEqual(len(warn_root), 0)
            self.assertIs(root_hooks["build-quality-gate"].get("enabled"), False)
            self.assertIs(root_hooks["agy-switch-auto-rotate"].get("enabled"), True)

            effective_c = resolve_effective_hooks(root_hooks, w_corrupt_hooks)
            self.assertIs(effective_c["build-quality-gate"].get("enabled"), False)
            self.assertIs(effective_c["agy-switch-auto-rotate"].get("enabled"), True)
            self.assertEqual(get_scheduled_hooks(effective_c, "Stop"), [])
            scheduled_pre_c = get_scheduled_hooks(effective_c, "PreInvocation")
            self.assertEqual(len(scheduled_pre_c), 1)
            self.assertEqual(scheduled_pre_c[0]["id"], "agy-switch-auto-rotate")

    def test_pre_invocation_fast_path(self):
        """Scenarios [PREINV-FAST-001], [PREINV-FAST-EDGE-001], [PREINV-FAST-ERR-001], [PREINV-FAST-EDGE-002]."""
        import time
        script_path = REPO_ROOT / "scripts" / "agy_switch.py"

        # 1. Scenario [PREINV-FAST-001]: Sub-40ms execution on Tier 1 cache hit for hook-pre-invocation
        with self.subTest(scenario="tier1_cache_hit_sub_40ms"):
            with tempfile.TemporaryDirectory() as tmpdir:
                vault_path = Path(tmpdir)
                config_path = vault_path / "config.json"
                config_path.write_text(json.dumps({"auto_switch": True, "quota_threshold": 0.25}), encoding="utf-8")
                active_path = vault_path / "active"
                active_path.write_text("acc1\n", encoding="utf-8")

                now_ts = time.time()
                quota_cache = {
                    "timestamp": now_ts,
                    "accounts": {
                        "acc1": {
                            "gemini": {
                                "quota": 90,
                                "reset_time": int(now_ts + 7200),
                            },
                            "cached_at": now_ts,
                        }
                    }
                }
                summary_path = vault_path / "quota_summary.json"
                summary_path.write_text(json.dumps(quota_cache), encoding="utf-8")

                env = dict(os.environ)
                env["AGY_VAULT_DIR"] = str(vault_path)
                env["PYTHONPATH"] = str(REPO_ROOT / "scripts")

                # Warmup run to ensure OS file buffers and pyc cache are populated
                subprocess.run(
                    [sys.executable, str(script_path), "hook-pre-invocation"],
                    input=json.dumps({"modelName": "gemini-2.5-pro"}),
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=5,
                )

                # Measure cold-start spawn duration over 5 runs (best of 5 to account for container scheduling noise)
                durations: list[float] = []
                last_proc = None
                for _ in range(5):
                    t0 = time.perf_counter()
                    proc = subprocess.run(
                        [sys.executable, str(script_path), "hook-pre-invocation"],
                        input=json.dumps({"modelName": "gemini-2.5-pro"}),
                        capture_output=True,
                        text=True,
                        env=env,
                        timeout=5,
                    )
                    t1 = time.perf_counter()
                    durations.append((t1 - t0) * 1000.0)
                    last_proc = proc

                assert last_proc is not None
                self.assertEqual(last_proc.returncode, 0, f"Stderr: {last_proc.stderr}")
                out_data = json.loads(last_proc.stdout)
                self.assertEqual(out_data, {})

                best_duration = min(durations)
                self.assertLess(
                    best_duration,
                    40.0,
                    f"Cold-start execution duration {best_duration:.2f}ms exceeds target (<40ms): {durations}",
                )

                # Verify module isolation: heavy modules must NOT be loaded on Tier 1 cache hit
                check_cmd = [
                    sys.executable,
                    "-c",
                    "import sys, json, os\n"
                    "from pathlib import Path\n"
                    "import agy_switch\n"
                    "sys.stdin = open(os.devnull)\n"
                    "code = agy_switch.hook_pre_invocation_dispatch(['hook-pre-invocation'])\n"
                    "assert code == 0\n"
                    "assert 'agy_switcher.doctor' not in sys.modules, 'doctor leaked into sys.modules'\n"
                    "assert 'agy_switcher.formatters' not in sys.modules, 'formatters leaked into sys.modules'\n"
                    "assert 'urllib.request' not in sys.modules, 'urllib.request leaked into sys.modules'\n"
                    "print('MODULE_ISOLATION_OK')\n"
                ]
                proc_mod = subprocess.run(
                    check_cmd,
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=5,
                )
                self.assertEqual(proc_mod.returncode, 0, f"Module isolation check failed: {proc_mod.stderr}")
                self.assertIn("MODULE_ISOLATION_OK", proc_mod.stdout)

        # 2. Scenario [PREINV-FAST-EDGE-001]: Full module lazy-loading when quota refresh or rotation required
        with self.subTest(scenario="stale_or_low_quota_dynamic_import_failover"):
            with tempfile.TemporaryDirectory() as tmpdir:
                vault_path = Path(tmpdir)
                config_path = vault_path / "config.json"
                config_path.write_text(json.dumps({"auto_switch": True, "quota_threshold": 0.25}), encoding="utf-8")
                active_path = vault_path / "active"
                active_path.write_text("acc1\n", encoding="utf-8")

                # Cache is stale (>5 minutes old)
                stale_ts = time.time() - 600.0
                stale_cache = {
                    "timestamp": stale_ts,
                    "accounts": {
                        "acc1": {
                            "gemini": {
                                "quota": 10,
                                "reset_time": int(stale_ts + 7200),
                            },
                            "cached_at": stale_ts,
                        }
                    }
                }
                (vault_path / "quota_summary.json").write_text(json.dumps(stale_cache), encoding="utf-8")

                env = dict(os.environ)
                env["AGY_VAULT_DIR"] = str(vault_path)
                env["PYTHONPATH"] = str(REPO_ROOT / "scripts")

                proc = subprocess.run(
                    [sys.executable, str(script_path), "hook-pre-invocation"],
                    input=json.dumps({"modelName": "gemini-2.5-pro"}),
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=5,
                )
                self.assertEqual(proc.returncode, 0, f"Stderr: {proc.stderr}")
                out_data = json.loads(proc.stdout)
                self.assertIsInstance(out_data, dict)

        # 3. Scenario [PREINV-FAST-ERR-001]: Fallback on corrupted or unparseable Tier 1 quota cache file
        with self.subTest(scenario="corrupted_cache_fallback_warning"):
            with tempfile.TemporaryDirectory() as tmpdir:
                vault_path = Path(tmpdir)
                config_path = vault_path / "config.json"
                config_path.write_text(json.dumps({"auto_switch": True, "quota_threshold": 0.25}), encoding="utf-8")
                active_path = vault_path / "active"
                active_path.write_text("acc1\n", encoding="utf-8")

                # Corrupted cache file
                (vault_path / "quota_summary.json").write_text('{"accounts": INVALID_JSON', encoding="utf-8")

                env = dict(os.environ)
                env["AGY_VAULT_DIR"] = str(vault_path)
                env["PYTHONPATH"] = str(REPO_ROOT / "scripts")

                proc = subprocess.run(
                    [sys.executable, str(script_path), "hook-pre-invocation"],
                    input=json.dumps({"modelName": "gemini-2.5-pro"}),
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=5,
                )
                self.assertEqual(proc.returncode, 0, f"Stderr: {proc.stderr}")
                self.assertIn("Warning: Corrupted or unparseable Tier 1 quota cache file", proc.stderr)
                out_data = json.loads(proc.stdout)
                self.assertIsInstance(out_data, dict)

        # 4. Scenario [PREINV-FAST-EDGE-002]: Symbol re-export and mock bridge compatibility
        with self.subTest(scenario="symbol_reexport_and_mock_patch"):
            import agy_switch
            self.assertTrue(hasattr(agy_switch, "hook_pre_invocation_dispatch"))
            self.assertTrue(hasattr(agy_switch, "QuotaClient"))
            self.assertTrue(hasattr(agy_switch, "RotationEngine"))
            self.assertTrue(hasattr(agy_switch, "DoctorEngine"))

            from unittest.mock import patch
            with patch("agy_switch.QuotaClient") as mock_qc:
                mock_qc.return_value = "mocked_client"
                self.assertEqual(agy_switch.QuotaClient(), "mocked_client")

    def test_re_export_parity(self):
        """Scenarios [PREINV-FAST-ERR-001] and [PREINV-FAST-EDGE-002]:

        Validates corrupt cache resilience and 100% symbol re-export & dynamic patch parity.
        """
        import io
        from unittest.mock import MagicMock, patch
        script_path = REPO_ROOT / "scripts" / "agy_switch.py"

        # -------------------------------------------------------------------------
        # Scenario 1: [PREINV-FAST-ERR-001] Corrupt Cache Resilience
        # -------------------------------------------------------------------------
        corrupt_payloads = [
            ("truncated_json", '{"accounts": {"acc1": {"quota": 90, "cached_at": '),
            ("empty_file", ""),
            ("whitespace_only", "   \n\t  \n"),
            ("non_obj_list", json.dumps([1, 2, 3])),
            ("non_obj_string", json.dumps("unexpected string payload")),
            ("non_obj_int", json.dumps(12345)),
            ("non_obj_bool", json.dumps(True)),
            ("non_obj_null", json.dumps(None)),
            ("malformed_accounts_scalar", json.dumps({"accounts": "invalid_scalar"})),
            ("malformed_account_entry", json.dumps({"accounts": {"acc1": "not_a_dict"}})),
            ("malformed_cached_at_str", json.dumps({"accounts": {"acc1": {"gemini": {"quota": 90}, "cached_at": "not-a-timestamp"}}})),
            ("malformed_cached_at_nan", '{"accounts": {"acc1": {"gemini": {"quota": 90}, "cached_at": NaN}}}'),
            ("malformed_quota_val", json.dumps({"accounts": {"acc1": {"gemini": {"quota": [1, 2, 3]}, "cached_at": 1000.0}}})),
        ]

        for label, payload in corrupt_payloads:
            with self.subTest(scenario="corrupt_cache_matrix", corrupt_type=label):
                with tempfile.TemporaryDirectory() as tmpdir:
                    vault_path = Path(tmpdir)
                    config_path = vault_path / "config.json"
                    config_path.write_text(json.dumps({"auto_switch": True, "quota_threshold": 0.25}), encoding="utf-8")
                    active_path = vault_path / "active"
                    active_path.write_text("acc1\n", encoding="utf-8")

                    # Write corrupt cache file
                    cache_file = vault_path / "quota_summary.json"
                    cache_file.write_text(payload, encoding="utf-8")

                    env = dict(os.environ)
                    env["AGY_VAULT_DIR"] = str(vault_path)
                    env["PYTHONPATH"] = str(REPO_ROOT / "scripts")

                    proc = subprocess.run(
                        [sys.executable, str(script_path), "hook-pre-invocation"],
                        input=json.dumps({"modelName": "gemini-2.5-pro"}),
                        capture_output=True,
                        text=True,
                        env=env,
                        timeout=5,
                    )
                    self.assertEqual(proc.returncode, 0, f"[{label}] Stderr: {proc.stderr}")
                    self.assertIn("Warning: Corrupted or unparseable Tier 1 quota cache file", proc.stderr)
                    out_data = json.loads(proc.stdout)
                    self.assertIsInstance(out_data, dict)

        # -------------------------------------------------------------------------
        # Scenario 2: [PREINV-FAST-EDGE-002] Symbol Re-Export Parity & Resolution
        # -------------------------------------------------------------------------
        with self.subTest(scenario="all_symbols_resolvable"):
            import agy_switch
            if str(REPO_ROOT) not in sys.path:
                sys.path.insert(0, str(REPO_ROOT))
            import scripts.agy_switch as scripts_agy_switch

            # 1. Assert __all__ is non-empty and every symbol is resolvable
            self.assertGreater(len(agy_switch.__all__), 40)
            for sym in agy_switch.__all__:
                self.assertTrue(
                    hasattr(agy_switch, sym),
                    f"Symbol '{sym}' from __all__ not resolvable via hasattr on agy_switch",
                )
                val_pkg = getattr(agy_switch, sym)
                self.assertIsNotNone(val_pkg, f"Symbol '{sym}' resolved to None on agy_switch")

                self.assertTrue(
                    hasattr(scripts_agy_switch, sym),
                    f"Symbol '{sym}' from __all__ not resolvable via hasattr on scripts.agy_switch",
                )
                val_mod = getattr(scripts_agy_switch, sym)
                self.assertIsNotNone(val_mod, f"Symbol '{sym}' resolved to None on scripts.agy_switch")

            # 2. Assert dir() contains all symbols from __all__
            dir_symbols = set(dir(agy_switch))
            for sym in agy_switch.__all__:
                self.assertIn(sym, dir_symbols, f"Symbol '{sym}' not in dir(agy_switch)")

        # -------------------------------------------------------------------------
        # Scenario 3: [PREINV-FAST-EDGE-002] Dynamic Patchability & Bridge Parity
        # -------------------------------------------------------------------------
        with self.subTest(scenario="dynamic_patching_parity"):
            import agy_switch
            import scripts.agy_switch as scripts_agy_switch

            # Verify patching directly on agy_switch
            with patch("agy_switch.AgySwitchEngine") as mock_engine:
                mock_engine.return_value = "mock_engine_instance"
                self.assertEqual(agy_switch.AgySwitchEngine(), "mock_engine_instance")

            # Verify patching directly on scripts.agy_switch
            with patch("scripts.agy_switch.AgySwitchEngine") as mock_engine:
                mock_engine.return_value = "mock_scripts_engine_instance"
                self.assertEqual(scripts_agy_switch.AgySwitchEngine(), "mock_scripts_engine_instance")

            # Verify patching datetime, QuotaClient, RotationEngine
            with patch("agy_switch.datetime") as mock_dt:
                mock_dt.now.return_value = "mock_now"
                self.assertEqual(agy_switch.datetime.now(), "mock_now")

            with patch("scripts.agy_switch.QuotaClient") as mock_qc:
                mock_qc.return_value = "mock_qc_instance"
                self.assertEqual(scripts_agy_switch.QuotaClient(), "mock_qc_instance")

            with patch("agy_switch.RotationEngine") as mock_rot:
                mock_rot.return_value = "mock_rot_instance"
                self.assertEqual(agy_switch.RotationEngine(), "mock_rot_instance")

            # Verify that patched symbols in scripts.agy_switch intercept hook_pre_invocation_dispatch fallback
            with tempfile.TemporaryDirectory() as tmpdir:
                vault_dir = Path(tmpdir)
                (vault_dir / "config.json").write_text(json.dumps({"auto_switch": True}), encoding="utf-8")
                (vault_dir / "active").write_text("acc1\n", encoding="utf-8")

                mock_eng_cls = MagicMock()
                mock_eng_inst = MagicMock()
                mock_eng_cls.return_value = mock_eng_inst
                mock_eng_inst._vault_dir = str(vault_dir)
                mock_eng_inst.get_auto_switch.return_value = True
                mock_eng_inst.get_active_name.return_value = "acc1"

                orig_stdin = sys.stdin
                orig_env_vault = os.environ.get("AGY_VAULT_DIR")
                try:
                    os.environ["AGY_VAULT_DIR"] = str(vault_dir)
                    sys.stdin = io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))

                    with patch("scripts.agy_switch.AgySwitchEngine", mock_eng_cls), \
                         patch("scripts.agy_switch.handle_pre_invocation_hook", return_value=123) as mock_hook:
                        ret = scripts_agy_switch.hook_pre_invocation_dispatch([])
                        self.assertEqual(ret, 123)
                        self.assertTrue(mock_hook.called)
                        self.assertTrue(mock_eng_cls.called)
                finally:
                    sys.stdin = orig_stdin
                    if orig_env_vault is not None:
                        os.environ["AGY_VAULT_DIR"] = orig_env_vault
                    else:
                        os.environ.pop("AGY_VAULT_DIR", None)





class TestHookFailoverAuditDualPersistence(unittest.TestCase):
    """Tests for Ticket 16: PreInvocation Hook Dual-Persistence Audit Log & Auth Failover Message."""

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
        self.engine.set_auto_switch(True)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _register_accounts(self, names: list[str], active: str) -> None:
        for acc_name in names:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(
                json.dumps({
                    "token": {
                        "access_token": f"tok_{acc_name}",
                        "refresh_token": f"ref_{acc_name}",
                        "token_type": "Bearer",
                        "expiry": "2026-10-05T12:00:00Z",
                    },
                    "auth_method": "oauth",
                    "id_token": _make_jwt(f"{acc_name}@example.com"),
                }),
                encoding="utf-8",
            )
        self.engine.set_active_name(active)

    def test_failover_audit_dual_persistence_auth_corruption(self) -> None:
        """[AUDIT-HOOK-001] Auth corruption failover appends watch.log, writes failover_state.json, keeps quota cache clean, and emits differentiated ephemeralMessage."""
        import io
        from agy_switch import handle_pre_invocation_hook

        self._register_accounts(["automator", "honey"], active="automator")

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGY_VAULT_DIR", None)
            with patch("time.time", return_value=1700001000.0):
                with patch(
                    "agy_switch.fetch_account_quota",
                    return_value=("automator", {"error": "HTTP 403 Forbidden", "error_type": "auth"}),
                ):
                    with patch(
                        "agy_switch.fetch_all_accounts_quota",
                        return_value={"honey": {"gemini": {"quota": 85, "reset_time": 1700005000}}},
                    ):
                        with patch.object(self.engine, "switch_tokens", wraps=self.engine.switch_tokens) as spy_switch:
                            with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                out_capture = io.StringIO()
                                err_capture = io.StringIO()
                                with patch("sys.stdout", out_capture), patch("sys.stderr", err_capture):
                                    ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        self.assertEqual(self.engine.get_active_name(), "honey")
        spy_switch.assert_called_once_with(
            "honey", restart_server=False, force=True, clear_failover=False
        )

        # 1. Verify watch.log structured chronological entry (mode 0600)
        watch_log = self.vault_dir / "watch.log"
        self.assertTrue(watch_log.is_file(), "watch.log must be created on failover")
        self.assertEqual(stat.S_IMODE(watch_log.stat().st_mode), 0o600)
        log_text = watch_log.read_text(encoding="utf-8")
        self.assertIn("2023-11-14 22:30:00", log_text)
        self.assertIn("trigger: auth_corruption", log_text)
        self.assertIn("automator", log_text)
        self.assertIn("honey", log_text)
        self.assertIn("HTTP 403 Forbidden", log_text)

        # 2. Verify cache/failover_state.json (mode 0600)
        failover_file = self.vault_dir / "cache" / "failover_state.json"
        self.assertTrue(failover_file.is_file(), "cache/failover_state.json must be created on failover")
        self.assertEqual(stat.S_IMODE(failover_file.stat().st_mode), 0o600)
        failover_data = json.loads(failover_file.read_text(encoding="utf-8"))
        last_failover = failover_data.get("last_failover")
        self.assertIsInstance(last_failover, dict)
        self.assertEqual(last_failover["from_account"], "automator")
        self.assertEqual(last_failover["to_account"], "honey")
        self.assertEqual(last_failover["trigger"], "auth_corruption")
        self.assertIn("HTTP 403 Forbidden", last_failover["reason"])
        self.assertEqual(last_failover["timestamp"], 1700001000.0)

        auth_errors = failover_data.get("auth_errors")
        self.assertIsInstance(auth_errors, dict)
        self.assertIn("automator", auth_errors)
        self.assertEqual(auth_errors["automator"]["error"], "HTTP 403 Forbidden")
        self.assertEqual(auth_errors["automator"]["error_type"], "auth")
        self.assertEqual(auth_errors["automator"]["timestamp"], 1700001000.0)

        # 3. Verify last_known_quota.json contains no failover metadata keys
        quota_cache_file = self.vault_dir / "cache" / "last_known_quota.json"
        self.assertTrue(quota_cache_file.is_file())
        quota_cache = json.loads(quota_cache_file.read_text(encoding="utf-8"))
        self.assertNotIn("last_failover", quota_cache)
        self.assertNotIn("auth_errors", quota_cache)
        self.assertNotIn("trigger", quota_cache)

        # 4. Verify differentiated ephemeralMessage
        output = json.loads(out_capture.getvalue())
        self.assertIn("injectSteps", output)
        msg = output["injectSteps"][0]["ephemeralMessage"]
        self.assertIn("Auto-rotated to **honey**", msg)
        self.assertIn("85% remaining", msg)
        self.assertIn("automator", msg)
        self.assertIn("HTTP 403 Forbidden", msg)
        self.assertIn("agy-switch login automator", msg)

        # 5. Credential protection
        for secret in ("tok_automator", "ref_automator", "tok_honey", "ref_honey"):
            self.assertNotIn(secret, out_capture.getvalue())
            self.assertNotIn(secret, err_capture.getvalue())
            self.assertNotIn(secret, log_text)
            self.assertNotIn(secret, failover_file.read_text(encoding="utf-8"))

    def test_failover_audit_dual_persistence_quota_rotation(self) -> None:
        """[AUDIT-HOOK-002] Quota rotation records trigger: quota_rotation in watch.log and failover_state.json without quarantining active account."""
        import io
        from agy_switch import handle_pre_invocation_hook

        self._register_accounts(["primary-acc", "standby-acc"], active="primary-acc")

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGY_VAULT_DIR", None)
            with patch("time.time", return_value=1700002000.0):
                with patch(
                    "agy_switch.fetch_account_quota",
                    return_value=("primary-acc", {"gemini": {"quota": 10, "reset_time": 1700005000}}),
                ):
                    with patch(
                        "agy_switch.fetch_all_accounts_quota",
                        return_value={"standby-acc": {"gemini": {"quota": 90, "reset_time": 1700005000}}},
                    ):
                        with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                            out_capture = io.StringIO()
                            with patch("sys.stdout", out_capture):
                                ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        self.assertEqual(self.engine.get_active_name(), "standby-acc")

        watch_log = self.vault_dir / "watch.log"
        self.assertTrue(watch_log.is_file())
        self.assertEqual(stat.S_IMODE(watch_log.stat().st_mode), 0o600)
        log_text = watch_log.read_text(encoding="utf-8")
        self.assertIn("trigger: quota_rotation", log_text)
        self.assertIn("primary-acc", log_text)
        self.assertIn("standby-acc", log_text)

        failover_file = self.vault_dir / "cache" / "failover_state.json"
        self.assertTrue(failover_file.is_file())
        self.assertEqual(stat.S_IMODE(failover_file.stat().st_mode), 0o600)
        failover_data = json.loads(failover_file.read_text(encoding="utf-8"))
        last_failover = failover_data.get("last_failover")
        self.assertIsInstance(last_failover, dict)
        self.assertEqual(last_failover["from_account"], "primary-acc")
        self.assertEqual(last_failover["to_account"], "standby-acc")
        self.assertEqual(last_failover["trigger"], "quota_rotation")
        self.assertNotIn("primary-acc", failover_data.get("auth_errors", {}))
        self.assertEqual(failover_data.get("auth_errors"), {})

        output = json.loads(out_capture.getvalue())
        msg = output["injectSteps"][0]["ephemeralMessage"]
        self.assertIn("Auto-rotated to **standby-acc**", msg)
        self.assertIn("90% remaining", msg)
        self.assertNotIn("agy-switch login", msg)

    def test_failover_audit_dual_persistence_corrupt_and_error_resilience(self) -> None:
        """[AUDIT-HOOK-ERR-001] [AUDIT-HOOK-ERR-002] [AUDIT-HOOK-EDGE-002] Corrupt failover_state.json recovery, symlink safety, OSError tolerance, and Tier 1 zero-write pass."""
        import errno as errno_mod
        import io
        from agy_switch import handle_pre_invocation_hook

        # 1. [AUDIT-HOOK-ERR-001] Corrupt / non-dict failover_state.json recovers gracefully
        for label, corrupt_payload in (
            ("truncated_json", '{"last_failover": '),
            ("json_array", "[]"),
            ("json_int", "123"),
        ):
            with self.subTest(corrupt_case=label):
                with tempfile.TemporaryDirectory() as tmpdir:
                    vdir = Path(tmpdir) / "vault"
                    gdir = Path(tmpdir) / "gemini"
                    ldir = Path(tmpdir) / "legacy"
                    pdir = Path(tmpdir) / "proc"
                    pdir.mkdir(parents=True, exist_ok=True)
                    eng = AgySwitchEngine(vault_dir=vdir, gemini_dir=gdir, legacy_root=ldir, proc_dir=pdir)
                    eng.set_auto_switch(True)
                    for acc in ("automator", "honey"):
                        adir = vdir / "accounts" / acc
                        adir.mkdir(parents=True, exist_ok=True)
                        (adir / "token.json").write_text(
                            json.dumps({
                                "token": {"access_token": f"tok_{acc}", "refresh_token": f"ref_{acc}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                                "auth_method": "oauth",
                                "id_token": _make_jwt(f"{acc}@example.com"),
                            }),
                            encoding="utf-8",
                        )
                    eng.set_active_name("automator")
                    (vdir / "cache").mkdir(parents=True, exist_ok=True)
                    (vdir / "cache" / "failover_state.json").write_text(corrupt_payload, encoding="utf-8")

                    with patch.dict(os.environ, {}, clear=False):
                        os.environ.pop("AGY_VAULT_DIR", None)
                        with patch("time.time", return_value=1700003000.0):
                            with patch("agy_switch.fetch_account_quota", return_value=("automator", {"error": "HTTP 403 Forbidden", "error_type": "auth"})):
                                with patch("agy_switch.fetch_all_accounts_quota", return_value={"honey": {"gemini": {"quota": 80, "reset_time": 1700005000}}}):
                                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                        out_capture = io.StringIO()
                                        with patch("sys.stdout", out_capture):
                                            ret = handle_pre_invocation_hook(eng)

                    self.assertEqual(ret, 0)
                    self.assertEqual(eng.get_active_name(), "honey")
                    state = json.loads((vdir / "cache" / "failover_state.json").read_text(encoding="utf-8"))
                    self.assertEqual(stat.S_IMODE((vdir / "cache" / "failover_state.json").stat().st_mode), 0o600)
                    self.assertEqual(state["last_failover"]["trigger"], "auth_corruption")
                    self.assertIn("automator", state["auth_errors"])

        # 2. [AUDIT-HOOK-ERR-002] Symlink tampering at watch.log and failover_state.json never follows targets
        with self.subTest(case="symlink_tampering"):
            with tempfile.TemporaryDirectory() as tmpdir:
                vdir = Path(tmpdir) / "vault"
                gdir = Path(tmpdir) / "gemini"
                ldir = Path(tmpdir) / "legacy"
                pdir = Path(tmpdir) / "proc"
                pdir.mkdir(parents=True, exist_ok=True)
                eng = AgySwitchEngine(vault_dir=vdir, gemini_dir=gdir, legacy_root=ldir, proc_dir=pdir)
                eng.set_auto_switch(True)
                for acc in ("automator", "honey"):
                    adir = vdir / "accounts" / acc
                    adir.mkdir(parents=True, exist_ok=True)
                    (adir / "token.json").write_text(
                        json.dumps({
                            "token": {"access_token": f"tok_{acc}", "refresh_token": f"ref_{acc}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                            "auth_method": "oauth",
                            "id_token": _make_jwt(f"{acc}@example.com"),
                        }),
                        encoding="utf-8",
                    )
                eng.set_active_name("automator")

                ext_log = Path(tmpdir) / "external_log.txt"
                ext_log.write_text("UNTOUCHED_LOG\n", encoding="utf-8")
                ext_state = Path(tmpdir) / "external_state.json"
                ext_state.write_text('{"untouched": true}\n', encoding="utf-8")

                (vdir / "watch.log").symlink_to(ext_log)
                (vdir / "cache").mkdir(parents=True, exist_ok=True)
                (vdir / "cache" / "failover_state.json").symlink_to(ext_state)

                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("AGY_VAULT_DIR", None)
                    with patch("time.time", return_value=1700004000.0):
                        with patch("agy_switch.fetch_account_quota", return_value=("automator", {"error": "HTTP 403 Forbidden", "error_type": "auth"})):
                            with patch("agy_switch.fetch_all_accounts_quota", return_value={"honey": {"gemini": {"quota": 80, "reset_time": 1700005000}}}):
                                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                    out_capture = io.StringIO()
                                    with patch("sys.stdout", out_capture):
                                        ret = handle_pre_invocation_hook(eng)

                self.assertEqual(ret, 0)
                self.assertEqual(ext_log.read_text(encoding="utf-8"), "UNTOUCHED_LOG\n")
                self.assertEqual(ext_state.read_text(encoding="utf-8"), '{"untouched": true}\n')
                self.assertFalse((vdir / "watch.log").is_symlink())
                self.assertFalse((vdir / "cache" / "failover_state.json").is_symlink())

        # 3. [AUDIT-HOOK-ERR-002] OSError (ENOSPC) during persistence logs warning to stderr without breaking rotation
        with self.subTest(case="oserror_enospc_resilience"):
            self._register_accounts(["automator", "honey"], active="automator")
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_VAULT_DIR", None)
                with patch("time.time", return_value=1700005000.0):
                    with patch("agy_switch.fetch_account_quota", return_value=("automator", {"error": "HTTP 403 Forbidden", "error_type": "auth"})):
                        with patch("agy_switch.fetch_all_accounts_quota", return_value={"honey": {"gemini": {"quota": 85, "reset_time": 1700009000}}}):
                            with patch("agy_switcher.hook.append_secure_log_entry", side_effect=OSError(errno_mod.ENOSPC, "No space left on device")):
                                with patch.object(self.engine, "_atomic_write_json", side_effect=OSError(errno_mod.ENOSPC, "No space left on device")):
                                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                        out_capture = io.StringIO()
                                        err_capture = io.StringIO()
                                        with patch("sys.stdout", out_capture), patch("sys.stderr", err_capture):
                                            ret = handle_pre_invocation_hook(self.engine)

            self.assertEqual(ret, 0)
            self.assertEqual(self.engine.get_active_name(), "honey")
            output = json.loads(out_capture.getvalue())
            self.assertIn("Auto-rotated to **honey**", output["injectSteps"][0]["ephemeralMessage"])
            self.assertIn("Warning", err_capture.getvalue())

        # 4. [AUDIT-HOOK-EDGE-002] Tier 1 healthy fast-path performs zero writes to watch.log or failover_state.json
        with self.subTest(case="tier1_fast_path_zero_writes"):
            with tempfile.TemporaryDirectory() as tmpdir:
                vdir = Path(tmpdir) / "vault"
                gdir = Path(tmpdir) / "gemini"
                ldir = Path(tmpdir) / "legacy"
                pdir = Path(tmpdir) / "proc"
                pdir.mkdir(parents=True, exist_ok=True)
                eng = AgySwitchEngine(vault_dir=vdir, gemini_dir=gdir, legacy_root=ldir, proc_dir=pdir)
                eng.set_auto_switch(True)
                adir = vdir / "accounts" / "honey"
                adir.mkdir(parents=True, exist_ok=True)
                (adir / "token.json").write_text(
                    json.dumps({
                        "token": {"access_token": "tok_honey", "refresh_token": "ref_honey", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                        "auth_method": "oauth",
                        "id_token": _make_jwt("honey@example.com"),
                    }),
                    encoding="utf-8",
                )
                eng.set_active_name("honey")
                (vdir / "cache").mkdir(parents=True, exist_ok=True)
                (vdir / "cache" / "last_known_quota.json").write_text(
                    json.dumps({
                        "timestamp": 1700006000.0,
                        "accounts": {
                            "honey": {"cached_at": 1700006000.0, "gemini": {"quota": 85, "reset_time": 1700009000}},
                        },
                    }),
                    encoding="utf-8",
                )

                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("AGY_VAULT_DIR", None)
                    with patch("time.time", return_value=1700006010.0):
                        with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                            out_capture = io.StringIO()
                            with patch("sys.stdout", out_capture):
                                ret = handle_pre_invocation_hook(eng)

                self.assertEqual(ret, 0)
                self.assertEqual(json.loads(out_capture.getvalue()), {})
                self.assertFalse((vdir / "watch.log").exists())
                self.assertFalse((vdir / "cache" / "failover_state.json").exists())

        # 5. [AUDIT-HOOK-ERR-002] Real read-only watch.log (EACCES) fails safe without breaking failover_state or rotation
        with self.subTest(case="readonly_watch_log_real_eacces"):
            with tempfile.TemporaryDirectory() as tmpdir:
                vdir = Path(tmpdir) / "vault"
                gdir = Path(tmpdir) / "gemini"
                ldir = Path(tmpdir) / "legacy"
                pdir = Path(tmpdir) / "proc"
                pdir.mkdir(parents=True, exist_ok=True)
                eng = AgySwitchEngine(vault_dir=vdir, gemini_dir=gdir, legacy_root=ldir, proc_dir=pdir)
                eng.set_auto_switch(True)
                for acc in ("automator", "honey"):
                    adir = vdir / "accounts" / acc
                    adir.mkdir(parents=True, exist_ok=True)
                    (adir / "token.json").write_text(
                        json.dumps({
                            "token": {"access_token": f"tok_{acc}", "refresh_token": f"ref_{acc}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                            "auth_method": "oauth",
                            "id_token": _make_jwt(f"{acc}@example.com"),
                        }),
                        encoding="utf-8",
                    )
                eng.set_active_name("automator")
                ro_log = vdir / "watch.log"
                ro_log.write_text("EXISTING\n", encoding="utf-8")
                os.chmod(ro_log, 0o400)
                try:
                    with patch.dict(os.environ, {}, clear=False):
                        os.environ.pop("AGY_VAULT_DIR", None)
                        with patch("time.time", return_value=1700007000.0):
                            with patch("agy_switch.fetch_account_quota", return_value=("automator", {"error": "HTTP 403 Forbidden", "error_type": "auth"})):
                                with patch("agy_switch.fetch_all_accounts_quota", return_value={"honey": {"gemini": {"quota": 85, "reset_time": 1700009000}}}):
                                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                        out_capture = io.StringIO()
                                        err_capture = io.StringIO()
                                        with patch("sys.stdout", out_capture), patch("sys.stderr", err_capture):
                                            ret = handle_pre_invocation_hook(eng)
                finally:
                    os.chmod(ro_log, 0o600)

                self.assertEqual(ret, 0)
                self.assertEqual(eng.get_active_name(), "honey")
                output = json.loads(out_capture.getvalue())
                self.assertIn("Auto-rotated to **honey**", output["injectSteps"][0]["ephemeralMessage"])
                state = eng.load_failover_state()
                self.assertEqual(state["last_failover"]["trigger"], "auth_corruption")
                self.assertIn("automator", state["auth_errors"])

    def test_failover_audit_dual_persistence_auth_payload_variants_and_real_probe(self) -> None:
        """Exercises real fetch_account_quota/QuotaClient boundary, http_status 401/403 variants, multiline sanitization, and auth_errors preservation."""
        import io
        from agy_switch import QuotaClient, handle_pre_invocation_hook

        # 1. Real fetch_account_quota + fetch_all_accounts_quota seam with HTTP 403 mocked at QuotaClient.fetch_quota
        with self.subTest(case="real_fetch_account_quota_403_boundary"):
            with tempfile.TemporaryDirectory() as tmpdir:
                vdir = Path(tmpdir) / "vault"
                gdir = Path(tmpdir) / "gemini"
                ldir = Path(tmpdir) / "legacy"
                pdir = Path(tmpdir) / "proc"
                pdir.mkdir(parents=True, exist_ok=True)
                eng = AgySwitchEngine(vault_dir=vdir, gemini_dir=gdir, legacy_root=ldir, proc_dir=pdir)
                eng.set_auto_switch(True)
                for acc in ("automator", "honey"):
                    adir = vdir / "accounts" / acc
                    adir.mkdir(parents=True, exist_ok=True)
                    (adir / "token.json").write_text(
                        json.dumps({
                            "token": {"access_token": f"tok_{acc}", "refresh_token": f"ref_{acc}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                            "auth_method": "oauth",
                            "id_token": _make_jwt(f"{acc}@example.com"),
                        }),
                        encoding="utf-8",
                    )
                eng.set_active_name("automator")

                def _fake_fetch_quota(client_self, access_token: str, refresh_token: str | None = None, on_refresh=None):
                    if access_token == "tok_automator":
                        client_self.last_error = "HTTP Error 403: Forbidden"
                        client_self.last_error_type = "auth"
                        return {}
                    client_self.last_error = None
                    client_self.last_error_type = None
                    return {"gemini": {"quota": 85, "reset_time": 1700009000}}

                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("AGY_VAULT_DIR", None)
                    with patch("time.time", return_value=1700008000.0):
                        with patch.object(QuotaClient, "fetch_quota", autospec=True, side_effect=_fake_fetch_quota):
                            with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                out_capture = io.StringIO()
                                with patch("sys.stdout", out_capture):
                                    ret = handle_pre_invocation_hook(eng)

                self.assertEqual(ret, 0)
                self.assertEqual(eng.get_active_name(), "honey")
                state = eng.load_failover_state()
                self.assertEqual(state["last_failover"]["trigger"], "auth_corruption")
                self.assertIn("403", state["last_failover"]["reason"])
                self.assertIn("automator", state["auth_errors"])
                msg = json.loads(out_capture.getvalue())["injectSteps"][0]["ephemeralMessage"]
                self.assertIn("Auto-rotated to **honey**", msg)
                self.assertIn("agy-switch login automator", msg)

        # 2. Auth payload variants (http_status 403 with error_type='http', http_status 401, missing 'error' key, multiline error) + preserving existing auth_errors
        variants = [
            ("http_status_403_http_type", {"error": "Upstream access rejected", "http_status": 403, "error_type": "http"}, "Upstream access rejected"),
            ("http_status_401_no_type", {"error": "Token expired", "http_status": 401}, "Token expired"),
            ("missing_error_key_auth_type", {"error_type": "auth", "http_status": 403}, "HTTP 403"),
            ("multiline_error_sanitized", {"error": "HTTP 403\nForbidden\r\nSession revoked", "error_type": "auth"}, "HTTP 403 Forbidden Session revoked"),
        ]
        for label, active_err_payload, expected_reason in variants:
            with self.subTest(auth_variant=label):
                with tempfile.TemporaryDirectory() as tmpdir:
                    vdir = Path(tmpdir) / "vault"
                    gdir = Path(tmpdir) / "gemini"
                    ldir = Path(tmpdir) / "legacy"
                    pdir = Path(tmpdir) / "proc"
                    pdir.mkdir(parents=True, exist_ok=True)
                    eng = AgySwitchEngine(vault_dir=vdir, gemini_dir=gdir, legacy_root=ldir, proc_dir=pdir)
                    eng.set_auto_switch(True)
                    for acc in ("automator", "honey"):
                        adir = vdir / "accounts" / acc
                        adir.mkdir(parents=True, exist_ok=True)
                        (adir / "token.json").write_text(
                            json.dumps({
                                "token": {"access_token": f"tok_{acc}", "refresh_token": f"ref_{acc}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                                "auth_method": "oauth",
                                "id_token": _make_jwt(f"{acc}@example.com"),
                            }),
                            encoding="utf-8",
                        )
                    eng.set_active_name("automator")
                    eng.record_auth_error("other-broken", error="Previously revoked", error_type="auth", timestamp=1699999000.0)

                    with patch.dict(os.environ, {}, clear=False):
                        os.environ.pop("AGY_VAULT_DIR", None)
                        with patch("time.time", return_value=1700009000.0):
                            with patch("agy_switch.fetch_account_quota", return_value=("automator", active_err_payload)):
                                with patch("agy_switch.fetch_all_accounts_quota", return_value={"honey": {"gemini": {"quota": 85, "reset_time": 1700015000}}}):
                                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                        out_capture = io.StringIO()
                                        with patch("sys.stdout", out_capture):
                                            ret = handle_pre_invocation_hook(eng)

                    self.assertEqual(ret, 0)
                    self.assertEqual(eng.get_active_name(), "honey")
                    log_lines = (vdir / "watch.log").read_text(encoding="utf-8").splitlines()
                    self.assertEqual(len(log_lines), 1)
                    self.assertIn("trigger: auth_corruption", log_lines[0])
                    self.assertIn(expected_reason, log_lines[0])
                    state = eng.load_failover_state()
                    self.assertEqual(state["last_failover"]["trigger"], "auth_corruption")
                    self.assertEqual(state["last_failover"]["reason"], expected_reason)
                    self.assertIn("automator", state["auth_errors"])
                    self.assertEqual(state["auth_errors"]["automator"]["error_type"], "auth")
                    self.assertIn("other-broken", state["auth_errors"])
                    msg = json.loads(out_capture.getvalue())["injectSteps"][0]["ephemeralMessage"]
                    self.assertIn("Auto-rotated to **honey**", msg)
                    self.assertIn("agy-switch login automator", msg)

    def test_failover_audit_io_resilience_and_tier1_err_002(self) -> None:
        """[AUDIT-HOOK-ERR-002] Symlink tampering and EACCES/ENOSPC during audit/state persistence fail safe without breaking hook rotation."""
        import builtins
        import errno as errno_mod
        import io
        from agy_switch import QuotaClient, handle_pre_invocation_hook

        # 1. Symlink tampering (existing targets and dangling targets) never followed
        for symlink_mode in ("existing_targets", "dangling_targets"):
            with self.subTest(case="symlink_tampering", mode=symlink_mode):
                with tempfile.TemporaryDirectory() as tmpdir:
                    vdir = Path(tmpdir) / "vault"
                    gdir = Path(tmpdir) / "gemini"
                    ldir = Path(tmpdir) / "legacy"
                    pdir = Path(tmpdir) / "proc"
                    pdir.mkdir(parents=True, exist_ok=True)
                    eng = AgySwitchEngine(vault_dir=vdir, gemini_dir=gdir, legacy_root=ldir, proc_dir=pdir)
                    eng.set_auto_switch(True)
                    for acc in ("automator", "honey"):
                        adir = vdir / "accounts" / acc
                        adir.mkdir(parents=True, exist_ok=True)
                        (adir / "token.json").write_text(
                            json.dumps({
                                "token": {"access_token": f"tok_{acc}", "refresh_token": f"ref_{acc}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                                "auth_method": "oauth",
                                "id_token": _make_jwt(f"{acc}@example.com"),
                            }),
                            encoding="utf-8",
                        )
                    eng.set_active_name("automator")

                    ext_log = Path(tmpdir) / "external_watch.log"
                    ext_state = Path(tmpdir) / "external_failover_state.json"
                    if symlink_mode == "existing_targets":
                        ext_log.write_text("UNTOUCHED_LOG\n", encoding="utf-8")
                        ext_state.write_text('{"untouched": true}\n', encoding="utf-8")

                    (vdir / "watch.log").symlink_to(ext_log)
                    (vdir / "cache").mkdir(parents=True, exist_ok=True)
                    (vdir / "cache" / "failover_state.json").symlink_to(ext_state)

                    with patch.dict(os.environ, {}, clear=False):
                        os.environ.pop("AGY_VAULT_DIR", None)
                        with patch("time.time", return_value=1700010000.0):
                            with patch("agy_switch.fetch_account_quota", return_value=("automator", {"error": "HTTP 403 Forbidden", "error_type": "auth"})):
                                with patch("agy_switch.fetch_all_accounts_quota", return_value={"honey": {"gemini": {"quota": 85, "reset_time": 1700015000}}}):
                                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                        out_capture = io.StringIO()
                                        err_capture = io.StringIO()
                                        with patch("sys.stdout", out_capture), patch("sys.stderr", err_capture):
                                            ret = handle_pre_invocation_hook(eng)

                    self.assertEqual(ret, 0)
                    self.assertEqual(eng.get_active_name(), "honey")
                    desktop_tok = json.loads(eng.desktop_token_file.read_text(encoding="utf-8"))
                    cli_tok = json.loads(eng.cli_token_file.read_text(encoding="utf-8"))
                    self.assertEqual(desktop_tok["token"]["access_token"], "tok_honey")
                    self.assertEqual(cli_tok["token"]["access_token"], "tok_honey")
                    output = json.loads(out_capture.getvalue())
                    self.assertIn("Auto-rotated to **honey**", output["injectSteps"][0]["ephemeralMessage"])

                    if symlink_mode == "existing_targets":
                        self.assertEqual(ext_log.read_text(encoding="utf-8"), "UNTOUCHED_LOG\n")
                        self.assertEqual(ext_state.read_text(encoding="utf-8"), '{"untouched": true}\n')
                    else:
                        self.assertFalse(ext_log.exists())
                        self.assertFalse(ext_state.exists())

                    self.assertFalse((vdir / "watch.log").is_symlink())
                    self.assertFalse((vdir / "cache" / "failover_state.json").is_symlink())
                    self.assertEqual(stat.S_IMODE((vdir / "watch.log").stat().st_mode), 0o600)
                    self.assertEqual(stat.S_IMODE((vdir / "cache" / "failover_state.json").stat().st_mode), 0o600)

        # 2. Vault cache directory raises OSError (EACCES / ENOSPC) during persistence (OS boundary)
        for err_no, err_msg in (
            (errno_mod.EACCES, "Permission denied"),
            (errno_mod.ENOSPC, "No space left on device"),
        ):
            with self.subTest(case="cache_dir_mkstemp_oserror", errno=err_no):
                with tempfile.TemporaryDirectory() as tmpdir:
                    vdir = Path(tmpdir) / "vault"
                    gdir = Path(tmpdir) / "gemini"
                    ldir = Path(tmpdir) / "legacy"
                    pdir = Path(tmpdir) / "proc"
                    pdir.mkdir(parents=True, exist_ok=True)
                    eng = AgySwitchEngine(vault_dir=vdir, gemini_dir=gdir, legacy_root=ldir, proc_dir=pdir)
                    eng.set_auto_switch(True)
                    for acc in ("automator", "honey"):
                        adir = vdir / "accounts" / acc
                        adir.mkdir(parents=True, exist_ok=True)
                        (adir / "token.json").write_text(
                            json.dumps({
                                "token": {"access_token": f"tok_{acc}", "refresh_token": f"ref_{acc}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                                "auth_method": "oauth",
                                "id_token": _make_jwt(f"{acc}@example.com"),
                            }),
                            encoding="utf-8",
                        )
                    eng.set_active_name("automator")

                    ro_log = vdir / "watch.log"
                    ro_log.write_text("PREEXISTING\n", encoding="utf-8")
                    os.chmod(ro_log, 0o400)
                    real_mkstemp = tempfile.mkstemp
                    cache_dir_resolved = (vdir / "cache").resolve()

                    def _faulting_mkstemp(*args: object, **kwargs: object):
                        target_dir = kwargs.get("dir")
                        if target_dir is not None and Path(str(target_dir)).resolve() == cache_dir_resolved:
                            raise OSError(err_no, err_msg)
                        return real_mkstemp(*args, **kwargs)  # type: ignore[arg-type]

                    try:
                        with patch.dict(os.environ, {}, clear=False):
                            os.environ.pop("AGY_VAULT_DIR", None)
                            with patch("time.time", return_value=1700011000.0):
                                with patch("agy_switch.fetch_account_quota", return_value=("automator", {"error": "HTTP 403 Forbidden", "error_type": "auth"})):
                                    with patch("agy_switch.fetch_all_accounts_quota", return_value={"honey": {"gemini": {"quota": 85, "reset_time": 1700015000}}}):
                                        with patch("tempfile.mkstemp", side_effect=_faulting_mkstemp):
                                            with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                                out_capture = io.StringIO()
                                                err_capture = io.StringIO()
                                                with patch("sys.stdout", out_capture), patch("sys.stderr", err_capture):
                                                    ret = handle_pre_invocation_hook(eng)
                    finally:
                        os.chmod(ro_log, 0o600)

                    self.assertEqual(ret, 0)
                    self.assertEqual(eng.get_active_name(), "honey")
                    desktop_tok = json.loads(eng.desktop_token_file.read_text(encoding="utf-8"))
                    self.assertEqual(desktop_tok["token"]["access_token"], "tok_honey")
                    output = json.loads(out_capture.getvalue())
                    self.assertIn("Auto-rotated to **honey**", output["injectSteps"][0]["ephemeralMessage"])
                    stderr_text = err_capture.getvalue()
                    self.assertIn("Warning", stderr_text)
                    self.assertIn("Failed to write audit log entry", stderr_text)

        # 3. Direct OSError raised by QuotaClient.save_cache must not abort hook rotation
        with self.subTest(case="save_cache_direct_oserror"):
            with tempfile.TemporaryDirectory() as tmpdir:
                vdir = Path(tmpdir) / "vault"
                gdir = Path(tmpdir) / "gemini"
                ldir = Path(tmpdir) / "legacy"
                pdir = Path(tmpdir) / "proc"
                pdir.mkdir(parents=True, exist_ok=True)
                eng = AgySwitchEngine(vault_dir=vdir, gemini_dir=gdir, legacy_root=ldir, proc_dir=pdir)
                eng.set_auto_switch(True)
                for acc in ("automator", "honey"):
                    adir = vdir / "accounts" / acc
                    adir.mkdir(parents=True, exist_ok=True)
                    (adir / "token.json").write_text(
                        json.dumps({
                            "token": {"access_token": f"tok_{acc}", "refresh_token": f"ref_{acc}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                            "auth_method": "oauth",
                            "id_token": _make_jwt(f"{acc}@example.com"),
                        }),
                        encoding="utf-8",
                    )
                eng.set_active_name("automator")

                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("AGY_VAULT_DIR", None)
                    with patch("time.time", return_value=1700012000.0):
                        with patch("agy_switch.fetch_account_quota", return_value=("automator", {"error": "HTTP 403 Forbidden", "error_type": "auth"})):
                            with patch("agy_switch.fetch_all_accounts_quota", return_value={"honey": {"gemini": {"quota": 85, "reset_time": 1700015000}}}):
                                with patch.object(QuotaClient, "save_cache", side_effect=OSError(errno_mod.ENOSPC, "No space left on device")):
                                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                        out_capture = io.StringIO()
                                        err_capture = io.StringIO()
                                        with patch("sys.stdout", out_capture), patch("sys.stderr", err_capture):
                                            ret = handle_pre_invocation_hook(eng)

                self.assertEqual(ret, 0)
                self.assertEqual(eng.get_active_name(), "honey")
                output = json.loads(out_capture.getvalue())
                self.assertIn("Auto-rotated to **honey**", output["injectSteps"][0]["ephemeralMessage"])
                self.assertIn("Warning", err_capture.getvalue())

        # 4. Symlink unlink OSError (EACCES) on watch.log + symlink failover_state.json under cache ENOSPC never follows symlinks
        with self.subTest(case="symlink_unlink_oserror_and_cache_enospc"):
            with tempfile.TemporaryDirectory() as tmpdir:
                vdir = Path(tmpdir) / "vault"
                gdir = Path(tmpdir) / "gemini"
                ldir = Path(tmpdir) / "legacy"
                pdir = Path(tmpdir) / "proc"
                pdir.mkdir(parents=True, exist_ok=True)
                eng = AgySwitchEngine(vault_dir=vdir, gemini_dir=gdir, legacy_root=ldir, proc_dir=pdir)
                eng.set_auto_switch(True)
                for acc in ("automator", "honey"):
                    adir = vdir / "accounts" / acc
                    adir.mkdir(parents=True, exist_ok=True)
                    (adir / "token.json").write_text(
                        json.dumps({
                            "token": {"access_token": f"tok_{acc}", "refresh_token": f"ref_{acc}", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                            "auth_method": "oauth",
                            "id_token": _make_jwt(f"{acc}@example.com"),
                        }),
                        encoding="utf-8",
                    )
                eng.set_active_name("automator")

                ext_log = Path(tmpdir) / "external_watch.log"
                ext_log.write_text("UNTOUCHED_LOG\n", encoding="utf-8")
                ext_state = Path(tmpdir) / "external_failover_state.json"
                ext_state.write_text('{"untouched": true}\n', encoding="utf-8")

                watch_log_path = vdir / "watch.log"
                watch_log_path.symlink_to(ext_log)
                (vdir / "cache").mkdir(parents=True, exist_ok=True)
                (vdir / "cache" / "failover_state.json").symlink_to(ext_state)

                real_unlink = Path.unlink
                real_mkstemp = tempfile.mkstemp
                cache_dir_resolved = (vdir / "cache").resolve()

                def _faulting_unlink(path_self: Path, missing_ok: bool = False) -> None:
                    if path_self == watch_log_path:
                        raise OSError(errno_mod.EACCES, "Permission denied")
                    real_unlink(path_self, missing_ok=missing_ok)

                def _faulting_mkstemp(*args: object, **kwargs: object):
                    target_dir = kwargs.get("dir")
                    if target_dir is not None and Path(str(target_dir)).resolve() == cache_dir_resolved:
                        raise OSError(errno_mod.ENOSPC, "No space left on device")
                    return real_mkstemp(*args, **kwargs)  # type: ignore[arg-type]

                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("AGY_VAULT_DIR", None)
                    with patch("time.time", return_value=1700013000.0):
                        with patch("agy_switch.fetch_account_quota", return_value=("automator", {"error": "HTTP 403 Forbidden", "error_type": "auth"})):
                            with patch("agy_switch.fetch_all_accounts_quota", return_value={"honey": {"gemini": {"quota": 85, "reset_time": 1700015000}}}):
                                with patch.object(Path, "unlink", autospec=True, side_effect=_faulting_unlink):
                                    with patch("tempfile.mkstemp", side_effect=_faulting_mkstemp):
                                        with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                            out_capture = io.StringIO()
                                            err_capture = io.StringIO()
                                            with patch("sys.stdout", out_capture), patch("sys.stderr", err_capture):
                                                ret = handle_pre_invocation_hook(eng)

                self.assertEqual(ret, 0)
                self.assertEqual(eng.get_active_name(), "honey")
                desktop_tok = json.loads(eng.desktop_token_file.read_text(encoding="utf-8"))
                self.assertEqual(desktop_tok["token"]["access_token"], "tok_honey")
                output = json.loads(out_capture.getvalue())
                self.assertIn("Auto-rotated to **honey**", output["injectSteps"][0]["ephemeralMessage"])
                self.assertEqual(ext_log.read_text(encoding="utf-8"), "UNTOUCHED_LOG\n")
                self.assertEqual(ext_state.read_text(encoding="utf-8"), '{"untouched": true}\n')
                self.assertIn("Warning: Failed to append audit log", err_capture.getvalue())
                self.assertIn("Warning: Failed to persist failover state", err_capture.getvalue())

        # 5. Tier 2 healthy probe with QuotaClient.save_cache raising OSError must return {} with exit code 0
        with self.subTest(case="tier2_save_cache_direct_oserror"):
            with tempfile.TemporaryDirectory() as tmpdir:
                vdir = Path(tmpdir) / "vault"
                gdir = Path(tmpdir) / "gemini"
                ldir = Path(tmpdir) / "legacy"
                pdir = Path(tmpdir) / "proc"
                pdir.mkdir(parents=True, exist_ok=True)
                eng = AgySwitchEngine(vault_dir=vdir, gemini_dir=gdir, legacy_root=ldir, proc_dir=pdir)
                eng.set_auto_switch(True)
                adir = vdir / "accounts" / "honey"
                adir.mkdir(parents=True, exist_ok=True)
                (adir / "token.json").write_text(
                    json.dumps({
                        "token": {"access_token": "tok_honey", "refresh_token": "ref_honey", "token_type": "Bearer", "expiry": "2026-10-05T12:00:00Z"},
                        "auth_method": "oauth",
                        "id_token": _make_jwt("honey@example.com"),
                    }),
                    encoding="utf-8",
                )
                eng.set_active_name("honey")

                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("AGY_VAULT_DIR", None)
                    with patch("time.time", return_value=1700014000.0):
                        with patch("agy_switch.fetch_account_quota", return_value=("honey", {"gemini": {"quota": 80, "reset_time": 1700018000}})):
                            with patch.object(QuotaClient, "save_cache", side_effect=OSError(errno_mod.ENOSPC, "No space left on device")):
                                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                    out_capture = io.StringIO()
                                    err_capture = io.StringIO()
                                    with patch("sys.stdout", out_capture), patch("sys.stderr", err_capture):
                                        ret = handle_pre_invocation_hook(eng)

                self.assertEqual(ret, 0)
                self.assertEqual(json.loads(out_capture.getvalue()), {})
                self.assertIn("Warning: Failed to persist quota cache", err_capture.getvalue())

    def test_failover_audit_io_resilience_and_tier1_edge_002(self) -> None:
        """[AUDIT-HOOK-EDGE-002] Tier 1 healthy cache fast-path exits with {} without reading/writing failover_state.json or writing watch.log."""
        import builtins
        import io
        import time
        from agy_switch import QuotaClient, handle_pre_invocation_hook, hook_pre_invocation_dispatch

        for quota_pct in (35, 85):
            # 1. hook_pre_invocation_dispatch() fast-path (both engine=None and engine=eng)
            for use_engine in (False, True):
                with self.subTest(entrypoint="hook_pre_invocation_dispatch", quota_pct=quota_pct, use_engine=use_engine):
                    with tempfile.TemporaryDirectory() as tmpdir:
                        vdir = Path(tmpdir) / "vault"
                        gdir = Path(tmpdir) / "gemini"
                        ldir = Path(tmpdir) / "legacy"
                        pdir = Path(tmpdir) / "proc"
                        pdir.mkdir(parents=True, exist_ok=True)
                        eng = AgySwitchEngine(vault_dir=vdir, gemini_dir=gdir, legacy_root=ldir, proc_dir=pdir)
                        eng.set_auto_switch(True)
                        eng.set_active_name("honey")

                        now_ts = 1700020000.0
                        (vdir / "cache").mkdir(parents=True, exist_ok=True)
                        (vdir / "cache" / "last_known_quota.json").write_text(
                            json.dumps({
                                "timestamp": now_ts,
                                "accounts": {
                                    "honey": {
                                        "cached_at": now_ts,
                                        "gemini": {"quota": quota_pct, "reset_time": int(now_ts + 3600)},
                                    }
                                },
                            }),
                            encoding="utf-8",
                        )
                        sentinel_state = json.dumps({"last_failover": {"from_account": "a", "to_account": "honey"}, "auth_errors": {}})
                        failover_file = vdir / "cache" / "failover_state.json"
                        failover_file.write_text(sentinel_state, encoding="utf-8")
                        watch_log = vdir / "watch.log"
                        watch_log.write_text("SENTINEL_LOG\n", encoding="utf-8")

                        opened_paths: list[str] = []
                        real_open = builtins.open

                        def _spy_open(file: object, *args: object, **kwargs: object):
                            opened_paths.append(str(file))
                            return real_open(file, *args, **kwargs)  # type: ignore[arg-type]

                        with patch.dict(os.environ, {"AGY_VAULT_DIR": str(vdir)}, clear=False):
                            with patch("time.time", return_value=now_ts + 5.0):
                                with patch("builtins.open", side_effect=_spy_open):
                                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                        out_capture = io.StringIO()
                                        with patch("sys.stdout", out_capture):
                                            ret = hook_pre_invocation_dispatch(
                                                ["hook-pre-invocation"],
                                                engine=eng if use_engine else None,
                                            )

                        self.assertEqual(ret, 0)
                        self.assertEqual(json.loads(out_capture.getvalue()), {})
                        self.assertFalse(any("failover_state.json" in p for p in opened_paths), f"Unexpected failover_state access: {opened_paths}")
                        self.assertFalse(any("watch.log" in p for p in opened_paths), f"Unexpected watch.log access: {opened_paths}")
                        self.assertEqual(failover_file.read_text(encoding="utf-8"), sentinel_state)
                        self.assertEqual(watch_log.read_text(encoding="utf-8"), "SENTINEL_LOG\n")

            # 2. handle_pre_invocation_hook(engine) fast-path
            with self.subTest(entrypoint="handle_pre_invocation_hook", quota_pct=quota_pct):
                with tempfile.TemporaryDirectory() as tmpdir:
                    vdir = Path(tmpdir) / "vault"
                    gdir = Path(tmpdir) / "gemini"
                    ldir = Path(tmpdir) / "legacy"
                    pdir = Path(tmpdir) / "proc"
                    pdir.mkdir(parents=True, exist_ok=True)
                    eng = AgySwitchEngine(vault_dir=vdir, gemini_dir=gdir, legacy_root=ldir, proc_dir=pdir)
                    eng.set_auto_switch(True)
                    eng.set_active_name("honey")

                    now_ts = 1700020000.0
                    (vdir / "cache").mkdir(parents=True, exist_ok=True)
                    (vdir / "cache" / "last_known_quota.json").write_text(
                        json.dumps({
                            "timestamp": now_ts,
                            "accounts": {
                                "honey": {
                                    "cached_at": now_ts,
                                    "gemini": {"quota": quota_pct, "reset_time": int(now_ts + 3600)},
                                }
                            },
                        }),
                        encoding="utf-8",
                    )
                    sentinel_state = json.dumps({"last_failover": {"from_account": "a", "to_account": "honey"}, "auth_errors": {}})
                    failover_file = vdir / "cache" / "failover_state.json"
                    failover_file.write_text(sentinel_state, encoding="utf-8")
                    watch_log = vdir / "watch.log"
                    watch_log.write_text("SENTINEL_LOG\n", encoding="utf-8")

                    opened_paths = []
                    real_open = builtins.open

                    def _spy_open_hook(file: object, *args: object, **kwargs: object):
                        opened_paths.append(str(file))
                        return real_open(file, *args, **kwargs)  # type: ignore[arg-type]

                    with patch.dict(os.environ, {}, clear=False):
                        os.environ.pop("AGY_VAULT_DIR", None)
                        with patch("time.time", return_value=now_ts + 5.0):
                            with patch.object(eng, "load_failover_state", wraps=eng.load_failover_state) as spy_load_fs:
                                with patch.object(eng, "record_last_failover", wraps=eng.record_last_failover) as spy_rec_lf:
                                    with patch.object(eng, "record_auth_error", wraps=eng.record_auth_error) as spy_rec_ae:
                                        with patch.object(QuotaClient, "fetch_quota", side_effect=AssertionError("Must not probe on Tier 1")):
                                            with patch("builtins.open", side_effect=_spy_open_hook):
                                                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                                    out_capture = io.StringIO()
                                                    with patch("sys.stdout", out_capture):
                                                        ret = handle_pre_invocation_hook(eng)

                    self.assertEqual(ret, 0)
                    self.assertEqual(json.loads(out_capture.getvalue()), {})
                    spy_load_fs.assert_not_called()
                    spy_rec_lf.assert_not_called()
                    spy_rec_ae.assert_not_called()
                    self.assertFalse(any("failover_state.json" in p for p in opened_paths), f"Unexpected failover_state access: {opened_paths}")
                    self.assertFalse(any("watch.log" in p for p in opened_paths), f"Unexpected watch.log access: {opened_paths}")
                    self.assertEqual(failover_file.read_text(encoding="utf-8"), sentinel_state)
                    self.assertEqual(watch_log.read_text(encoding="utf-8"), "SENTINEL_LOG\n")

        # 3. Subprocess module isolation for hook_pre_invocation_dispatch (zero import/read of failover_state.json)
        with self.subTest(entrypoint="subprocess_module_isolation"):
            with tempfile.TemporaryDirectory() as tmpdir:
                vdir = Path(tmpdir) / "vault"
                vdir.mkdir(parents=True, exist_ok=True)
                (vdir / "config.json").write_text(json.dumps({"auto_switch": True, "quota_threshold": 0.25}), encoding="utf-8")
                (vdir / "active").write_text("honey\n", encoding="utf-8")
                now_ts = time.time()
                (vdir / "cache").mkdir(parents=True, exist_ok=True)
                (vdir / "cache" / "last_known_quota.json").write_text(
                    json.dumps({
                        "timestamp": now_ts,
                        "accounts": {
                            "honey": {"cached_at": now_ts, "gemini": {"quota": 85, "reset_time": int(now_ts + 3600)}}
                        },
                    }),
                    encoding="utf-8",
                )
                env = dict(os.environ)
                env["AGY_VAULT_DIR"] = str(vdir)
                env["PYTHONPATH"] = str(REPO_ROOT / "scripts")
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        "import io, json, sys\n"
                        "import agy_switch\n"
                        "sys.stdin = io.StringIO(json.dumps({'modelName': 'gemini-2.5-pro'}))\n"
                        "rc = agy_switch.hook_pre_invocation_dispatch(['hook-pre-invocation'])\n"
                        "assert rc == 0\n"
                        "assert 'agy_switcher.hook' not in sys.modules\n"
                        "assert 'agy_switcher.vault' not in sys.modules\n",
                    ],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=5,
                )
                self.assertEqual(proc.returncode, 0, f"Stderr: {proc.stderr}")
                self.assertEqual(json.loads(proc.stdout), {})
                self.assertFalse((vdir / "watch.log").exists())
                self.assertFalse((vdir / "cache" / "failover_state.json").exists())


class TestHookSchemaDriftFailOpen(unittest.TestCase):
    """Tests for Ticket 04: Systemic Fail-Open on Schema Drift in PreInvocation Hook."""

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
        self.engine.set_auto_switch(True)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _register_accounts(self, names: list[str], active: str) -> None:
        for acc_name in names:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(
                json.dumps({
                    "token": {
                        "access_token": f"tok_{acc_name}",
                        "refresh_token": f"ref_{acc_name}",
                        "token_type": "Bearer",
                        "expiry": "2026-10-05T12:00:00Z",
                    },
                    "auth_method": "oauth",
                    "id_token": _make_jwt(f"{acc_name}@example.com"),
                }),
                encoding="utf-8",
            )
        self.engine.set_active_name(active)

    def _write_quota_cache(self, accounts: dict[str, dict[str, object]], root_ts: float) -> Path:
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = cache_dir / "last_known_quota.json"
        cache_file.write_text(
            json.dumps({"timestamp": root_ts, "accounts": accounts}),
            encoding="utf-8",
        )
        return cache_file

    def test_schema_drift_tier2_fails_open_and_skips_tier3(self) -> None:
        """[HOOK-SCHEMA-001] Tier 2 schema drift immediately fails open and skips Tier 3 probing/evaluation/switching."""
        import io
        from agy_switch import QuotaClient, RotationEngine, handle_pre_invocation_hook

        self._register_accounts(["primary-acc", "standby-acc"], active="primary-acc")
        now_ts = 1700030000.0
        expired_ts = now_ts - 600.0
        self._write_quota_cache(
            {
                "primary-acc": {"cached_at": expired_ts, "gemini": {"quota": 60, "reset_time": int(now_ts + 3600)}},
                "standby-acc": {"cached_at": expired_ts, "gemini": {"quota": 95, "reset_time": int(now_ts + 3600)}},
            },
            root_ts=expired_ts,
        )

        # Subtest 1: explicit error_type="schema" returned by fetch_account_quota
        with self.subTest(variant="payload_error_type"):
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_VAULT_DIR", None)
                with patch("time.time", return_value=now_ts):
                    with patch(
                        "agy_switch.fetch_account_quota",
                        return_value=(
                            "primary-acc",
                            {"error": "Quota Gating Drift: missing Gemini Models...", "error_type": "schema"},
                        ),
                    ):
                        with patch("agy_switch.fetch_all_accounts_quota") as mock_fetch_all:
                            with patch.object(RotationEngine, "evaluate", autospec=True) as mock_eval:
                                with patch.object(self.engine, "switch_tokens", wraps=self.engine.switch_tokens) as spy_switch:
                                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                        out_capture = io.StringIO()
                                        err_capture = io.StringIO()
                                        with patch("sys.stdout", out_capture), patch("sys.stderr", err_capture):
                                            ret = handle_pre_invocation_hook(self.engine)

            self.assertEqual(ret, 0)
            self.assertEqual(json.loads(out_capture.getvalue()), {})
            self.assertEqual(self.engine.get_active_name(), "primary-acc")
            self.assertIn("primary-acc", err_capture.getvalue())
            self.assertIn("AGY_QUOTA_USER_AGENT", err_capture.getvalue())
            mock_fetch_all.assert_not_called()
            mock_eval.assert_not_called()
            spy_switch.assert_not_called()

        # Subtest 2: client.last_error_type == "schema" fallback when payload omits error_type
        with self.subTest(variant="client_last_error_type"):
            def _probe_setting_client_attr(
                engine_arg: object,
                acc_arg: object,
                client: object = None,
            ) -> tuple[str, dict[str, object]]:
                if client is not None:
                    setattr(client, "last_error", "Quota Gating Drift via client attribute")
                    setattr(client, "last_error_type", "schema")
                return "primary-acc", {}

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_VAULT_DIR", None)
                with patch("time.time", return_value=now_ts):
                    with patch("agy_switch.fetch_account_quota", side_effect=_probe_setting_client_attr):
                        with patch("agy_switch.fetch_all_accounts_quota") as mock_fetch_all:
                            with patch.object(RotationEngine, "evaluate", autospec=True) as mock_eval:
                                with patch.object(self.engine, "switch_tokens", wraps=self.engine.switch_tokens) as spy_switch:
                                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                        out_capture = io.StringIO()
                                        err_capture = io.StringIO()
                                        with patch("sys.stdout", out_capture), patch("sys.stderr", err_capture):
                                            ret = handle_pre_invocation_hook(self.engine)

            self.assertEqual(ret, 0)
            self.assertEqual(json.loads(out_capture.getvalue()), {})
            self.assertEqual(self.engine.get_active_name(), "primary-acc")
            self.assertIn("primary-acc", err_capture.getvalue())
            self.assertIn("AGY_QUOTA_USER_AGENT", err_capture.getvalue())
            mock_fetch_all.assert_not_called()
            mock_eval.assert_not_called()
            spy_switch.assert_not_called()
            _ = QuotaClient  # keep reference explicit

    def test_schema_drift_low_stale_active_cache_with_higher_standby_fails_open(self) -> None:
        """[HOOK-SCHEMA-002] Low stale active cache (8%) with higher standby cache (18%) still fails open on schema drift."""
        import io
        from agy_switch import RotationEngine, handle_pre_invocation_hook

        self._register_accounts(["acc1", "acc2"], active="acc1")
        now_ts = 1700031000.0
        stale_ts = now_ts - 900.0
        self._write_quota_cache(
            {
                "acc1": {"cached_at": stale_ts, "gemini": {"quota": 8, "reset_time": int(now_ts + 3600)}},
                "acc2": {"cached_at": stale_ts, "gemini": {"quota": 18, "reset_time": int(now_ts + 3600)}},
            },
            root_ts=stale_ts,
        )

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGY_VAULT_DIR", None)
            with patch("time.time", return_value=now_ts):
                with patch(
                    "agy_switch.fetch_account_quota",
                    return_value=(
                        "acc1",
                        {"error": "Quota Gating Drift: missing Gemini Models", "error_type": "schema"},
                    ),
                ):
                    with patch("agy_switch.fetch_all_accounts_quota") as mock_fetch_all:
                        with patch.object(RotationEngine, "evaluate", autospec=True) as mock_eval:
                            with patch.object(self.engine, "switch_tokens", wraps=self.engine.switch_tokens) as spy_switch:
                                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                    out_capture = io.StringIO()
                                    err_capture = io.StringIO()
                                    with patch("sys.stdout", out_capture), patch("sys.stderr", err_capture):
                                        ret = handle_pre_invocation_hook(self.engine)

        self.assertEqual(ret, 0)
        self.assertEqual(json.loads(out_capture.getvalue()), {})
        self.assertEqual(self.engine.get_active_name(), "acc1")
        self.assertIn("acc1", err_capture.getvalue())
        self.assertIn("AGY_QUOTA_USER_AGENT", err_capture.getvalue())
        mock_fetch_all.assert_not_called()
        mock_eval.assert_not_called()
        spy_switch.assert_not_called()

    def test_schema_drift_never_quarantines_audits_enqueues_reload_or_evicts_cache(self) -> None:
        """[HOOK-SCHEMA-ERR-001] Schema drift never mutates failover_state.json, watch.log, pending_reload.json, or evicts active cache."""
        import io
        from agy_switch import handle_pre_invocation_hook

        self._register_accounts(["primary-acc", "standby-acc"], active="primary-acc")
        now_ts = 1700032000.0
        stale_ts = now_ts - 600.0
        initial_cache = {
            "primary-acc": {"cached_at": stale_ts, "gemini": {"quota": 12, "reset_time": int(now_ts + 3600)}},
            "standby-acc": {"cached_at": stale_ts, "gemini": {"quota": 80, "reset_time": int(now_ts + 3600)}},
        }

        for preset_empty_failover in (False, True):
            with self.subTest(preset_empty_failover=preset_empty_failover):
                quota_file = self._write_quota_cache(initial_cache, root_ts=stale_ts)
                failover_file = self.vault_dir / "cache" / "failover_state.json"
                if preset_empty_failover:
                    failover_file.write_text(json.dumps({}), encoding="utf-8")
                elif failover_file.exists():
                    failover_file.unlink()
                watch_log = self.vault_dir / "watch.log"
                if watch_log.exists():
                    watch_log.unlink()
                pending_reload_file = self.vault_dir / "cache" / "pending_reload.json"
                if pending_reload_file.exists():
                    pending_reload_file.unlink()

                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("AGY_VAULT_DIR", None)
                    with patch("time.time", return_value=now_ts):
                        with patch(
                            "agy_switch.fetch_account_quota",
                            return_value=(
                                "primary-acc",
                                {"error": "Quota Gating Drift: missing Gemini Models", "error_type": "schema"},
                            ),
                        ):
                            with patch("agy_switch.fetch_all_accounts_quota") as mock_fetch_all:
                                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                    out_capture = io.StringIO()
                                    err_capture = io.StringIO()
                                    with patch("sys.stdout", out_capture), patch("sys.stderr", err_capture):
                                        ret = handle_pre_invocation_hook(self.engine)

                self.assertEqual(ret, 0)
                self.assertEqual(json.loads(out_capture.getvalue()), {})
                mock_fetch_all.assert_not_called()

                if preset_empty_failover:
                    self.assertTrue(failover_file.is_file())
                    state_data = json.loads(failover_file.read_text(encoding="utf-8"))
                    self.assertNotIn("last_failover", state_data)
                    self.assertNotIn("primary-acc", state_data.get("auth_errors", {}))
                else:
                    self.assertFalse(failover_file.exists(), "failover_state.json must not be created on schema drift")

                self.assertFalse(watch_log.exists(), "watch.log must receive zero failover lines")
                self.assertFalse(pending_reload_file.exists(), "pending_reload.json must not be created on schema drift")

                persisted_cache = json.loads(quota_file.read_text(encoding="utf-8"))
                self.assertIn("primary-acc", persisted_cache.get("accounts", {}))
                self.assertEqual(persisted_cache["accounts"]["primary-acc"]["gemini"]["quota"], 12)

    def test_schema_drift_repeated_invocations_remain_idempotent(self) -> None:
        """[HOOK-SCHEMA-EDGE-001] Repeated PreInvocation invocations during sustained HTTP 200 {'groups': []} drift stay idempotent."""
        import io
        from agy_switch import handle_pre_invocation_hook

        self._register_accounts(["primary-acc", "standby-acc"], active="primary-acc")
        now_ts = 1700033000.0
        stale_ts = now_ts - 600.0
        self._write_quota_cache(
            {
                "standby-acc": {"cached_at": stale_ts, "gemini": {"quota": 90, "reset_time": int(now_ts + 3600)}},
            },
            root_ts=stale_ts,
        )

        class _FakeResponse:
            status = 200

            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            def read(self) -> bytes:
                return self._payload

            def __enter__(self) -> "_FakeResponse":
                return self

            def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
                return False

        def _fake_urlopen(req: object, timeout: float = 2.0) -> _FakeResponse:
            _ = req, timeout
            return _FakeResponse(json.dumps({"groups": []}).encode("utf-8"))

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGY_VAULT_DIR", None)
            with patch("time.time", return_value=now_ts):
                with patch("urllib.request.urlopen", side_effect=_fake_urlopen) as mock_urlopen:
                    with patch.object(self.engine, "switch_tokens", wraps=self.engine.switch_tokens) as spy_switch:
                        for turn in range(3):
                            with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                out_capture = io.StringIO()
                                err_capture = io.StringIO()
                                with patch("sys.stdout", out_capture), patch("sys.stderr", err_capture):
                                    ret = handle_pre_invocation_hook(self.engine)

                            self.assertEqual(ret, 0, f"Turn {turn + 1} must exit 0")
                            self.assertEqual(json.loads(out_capture.getvalue()), {})
                            self.assertEqual(self.engine.get_active_name(), "primary-acc")
                            self.assertIn("primary-acc", err_capture.getvalue())
                            self.assertIn("AGY_QUOTA_USER_AGENT", err_capture.getvalue())

        self.assertEqual(spy_switch.call_count, 0)
        self.assertGreaterEqual(mock_urlopen.call_count, 3)
        self.assertFalse((self.vault_dir / "cache" / "failover_state.json").exists())
        self.assertFalse((self.vault_dir / "watch.log").exists())
        self.assertFalse((self.vault_dir / "cache" / "pending_reload.json").exists())

    def test_schema_drift_preserves_existing_auth_quarantine_for_other_accounts(self) -> None:
        """[HOOK-SCHEMA-EDGE-002] Schema drift (including ' SCHEMA ' variants) preserves pre-existing auth_errors quarantine."""
        import io
        from agy_switch import handle_pre_invocation_hook

        self._register_accounts(["primary-acc", "revoked-standby"], active="primary-acc")
        now_ts = 1700034000.0
        cache_dir = self.vault_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        failover_file = cache_dir / "failover_state.json"
        initial_failover_state = {
            "auth_errors": {
                "revoked-standby": {
                    "timestamp": now_ts - 120.0,
                    "error": "HTTP 403 Forbidden",
                    "error_type": "auth",
                }
            }
        }

        for error_type_variant in (" SCHEMA ", "Schema", "schema\n"):
            with self.subTest(error_type_variant=error_type_variant):
                failover_file.write_text(json.dumps(initial_failover_state), encoding="utf-8")
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("AGY_VAULT_DIR", None)
                    with patch("time.time", return_value=now_ts):
                        with patch(
                            "agy_switch.fetch_account_quota",
                            return_value=(
                                "primary-acc",
                                {"error": "Quota Gating Drift: missing Gemini Models", "error_type": error_type_variant},
                            ),
                        ):
                            with patch("agy_switch.fetch_all_accounts_quota") as mock_fetch_all:
                                with patch.object(self.engine, "switch_tokens", wraps=self.engine.switch_tokens) as spy_switch:
                                    with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                        out_capture = io.StringIO()
                                        err_capture = io.StringIO()
                                        with patch("sys.stdout", out_capture), patch("sys.stderr", err_capture):
                                            ret = handle_pre_invocation_hook(self.engine)

                self.assertEqual(ret, 0)
                self.assertEqual(json.loads(out_capture.getvalue()), {})
                self.assertEqual(self.engine.get_active_name(), "primary-acc")
                mock_fetch_all.assert_not_called()
                spy_switch.assert_not_called()

                after_state = json.loads(failover_file.read_text(encoding="utf-8"))
                self.assertEqual(after_state, initial_failover_state)
                self.assertIn("revoked-standby", after_state["auth_errors"])
                self.assertNotIn("primary-acc", after_state["auth_errors"])

    def test_schema_drift_adversarial_payload_and_stale_client_edge_cases(self) -> None:
        """Adversarial edge cases: None/non-dict payload, omitted error_type, stale client attr on valid/HTTP-403/exception probes."""
        import io
        from agy_switch import QuotaClient, handle_pre_invocation_hook

        self._register_accounts(["primary-acc", "standby-acc"], active="primary-acc")
        now_ts = 1700035000.0
        expired_ts = now_ts - 600.0

        # 1. None, non-dict, and error-without-error_type payloads fall back to client.last_error_type
        for label, returned_payload in (
            ("none_payload", None),
            ("non_dict_payload", "unexpected-string"),
            ("error_without_error_type", {"error": "Missing Gemini Models"}),
        ):
            with self.subTest(case=label):
                def _probe_client_schema(
                    engine_arg: object,
                    acc_arg: object,
                    client: object = None,
                    payload: object = returned_payload,
                ) -> tuple[str, object]:
                    _ = engine_arg, acc_arg
                    if client is not None:
                        setattr(client, "last_error", "Quota Gating Drift via client")
                        setattr(client, "last_error_type", " SCHEMA ")
                    return "primary-acc", payload

                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("AGY_VAULT_DIR", None)
                    with patch("time.time", return_value=now_ts):
                        with patch("agy_switch.fetch_account_quota", side_effect=_probe_client_schema):
                            with patch("agy_switch.fetch_all_accounts_quota") as mock_fetch_all:
                                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                    out_capture = io.StringIO()
                                    err_capture = io.StringIO()
                                    with patch("sys.stdout", out_capture), patch("sys.stderr", err_capture):
                                        ret = handle_pre_invocation_hook(self.engine)

                self.assertEqual(ret, 0)
                self.assertEqual(json.loads(out_capture.getvalue()), {})
                self.assertEqual(self.engine.get_active_name(), "primary-acc")
                mock_fetch_all.assert_not_called()
                stderr_text = err_capture.getvalue()
                self.assertIn("primary-acc", stderr_text)
                self.assertIn("AGY_QUOTA_USER_AGENT", stderr_text)
                for secret in ("tok_primary-acc", "ref_primary-acc", "tok_standby-acc", "ref_standby-acc"):
                    self.assertNotIn(secret, stderr_text)

        # 2. Valid quota payload with empty/None error metadata must NOT trigger schema fail-open on stale client.last_error_type
        with self.subTest(case="valid_quota_with_stale_client_error_type"):
            def _probe_valid_with_stale_client(
                engine_arg: object,
                acc_arg: object,
                client: object = None,
            ) -> tuple[str, dict[str, object]]:
                _ = engine_arg, acc_arg
                if client is not None:
                    setattr(client, "last_error_type", "schema")
                return "primary-acc", {
                    "gemini": {"quota": 80, "reset_time": int(now_ts + 3600)},
                    "error": None,
                    "error_type": "  ",
                }

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_VAULT_DIR", None)
                with patch("time.time", return_value=now_ts):
                    with patch("agy_switch.fetch_account_quota", side_effect=_probe_valid_with_stale_client):
                        with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                            out_capture = io.StringIO()
                            err_capture = io.StringIO()
                            with patch("sys.stdout", out_capture), patch("sys.stderr", err_capture):
                                ret = handle_pre_invocation_hook(self.engine)

            self.assertEqual(ret, 0)
            self.assertEqual(json.loads(out_capture.getvalue()), {})
            self.assertNotIn("schema/User-Agent drift", err_capture.getvalue())
            self.assertIn("healthy (80%)", err_capture.getvalue())

        # 3. HTTP 403 error payload (without error_type) must NOT be hijacked by stale client.last_error_type == "schema"
        with self.subTest(case="http_403_not_hijacked_by_stale_client_schema"):
            self._write_quota_cache(
                {"primary-acc": {"cached_at": expired_ts, "gemini": {"quota": 50, "reset_time": int(now_ts + 3600)}}},
                root_ts=expired_ts,
            )

            def _probe_http_403_with_stale_client(
                engine_arg: object,
                acc_arg: object,
                client: object = None,
            ) -> tuple[str, dict[str, object]]:
                _ = engine_arg, acc_arg
                if client is not None:
                    setattr(client, "last_error_type", "schema")
                return "primary-acc", {"error": "HTTP 403 Forbidden", "code": 403}

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_VAULT_DIR", None)
                with patch("time.time", return_value=now_ts):
                    with patch("agy_switch.fetch_account_quota", side_effect=_probe_http_403_with_stale_client):
                        with patch(
                            "agy_switch.fetch_all_accounts_quota",
                            return_value={"standby-acc": {"gemini": {"quota": 90, "reset_time": int(now_ts + 3600)}}},
                        ):
                            with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                out_capture = io.StringIO()
                                err_capture = io.StringIO()
                                with patch("sys.stdout", out_capture), patch("sys.stderr", err_capture):
                                    ret = handle_pre_invocation_hook(self.engine)

            self.assertEqual(ret, 0)
            self.assertEqual(self.engine.get_active_name(), "standby-acc")
            output = json.loads(out_capture.getvalue())
            self.assertIn("Auto-rotated to **standby-acc**", output["injectSteps"][0]["ephemeralMessage"])
            self.assertNotIn("schema/User-Agent drift", err_capture.getvalue())

        # 4. Raised exception must NOT be hijacked by stale client.last_error_type == "schema"
        with self.subTest(case="raised_exception_not_hijacked_by_stale_client_schema"):
            self._register_accounts(["primary-acc", "standby-acc"], active="primary-acc")
            self._write_quota_cache(
                {"primary-acc": {"cached_at": expired_ts, "gemini": {"quota": 75, "reset_time": int(now_ts + 3600)}}},
                root_ts=expired_ts,
            )

            class _StaleSchemaClient(QuotaClient):
                def __init__(self, timeout: float = 2.0, engine: object = None) -> None:
                    super().__init__(timeout=timeout, engine=engine)
                    self.last_error_type = "schema"

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_VAULT_DIR", None)
                with patch("time.time", return_value=now_ts):
                    with patch("agy_switch.QuotaClient", _StaleSchemaClient):
                        with patch("agy_switch.fetch_account_quota", side_effect=TimeoutError("Network down")):
                            with patch("agy_switch.fetch_all_accounts_quota") as mock_fetch_all:
                                with patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))):
                                    out_capture = io.StringIO()
                                    err_capture = io.StringIO()
                                    with patch("sys.stdout", out_capture), patch("sys.stderr", err_capture):
                                        ret = handle_pre_invocation_hook(self.engine)

            self.assertEqual(ret, 0)
            self.assertEqual(json.loads(out_capture.getvalue()), {})
            mock_fetch_all.assert_not_called()
            stderr_text = err_capture.getvalue()
            self.assertNotIn("schema/User-Agent drift", stderr_text)
            self.assertIn("network error", stderr_text)


class TestHookVerifyValidationRequiredFailover(unittest.TestCase):
    """Tests for Ticket 08: PreInvocation Hook Verification Failover and Ephemeral Audit Isolation."""

    _URL_LEAK_MARKERS = ("validation_url", "accounts.google.com", "plt=")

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
        self.engine.set_auto_switch(True)
        self.watch_log = self.vault_dir / "watch.log"
        self.failover_file = self.vault_dir / "cache" / "failover_state.json"
        self.quota_cache_file = self.vault_dir / "cache" / "last_known_quota.json"
        self.pending_file = self.vault_dir / "cache" / "pending_reload.json"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _register_accounts(self, names: list[str], active: str) -> None:
        for acc_name in names:
            acc_dir = self.vault_dir / "accounts" / acc_name
            acc_dir.mkdir(parents=True, exist_ok=True)
            (acc_dir / "token.json").write_text(
                json.dumps({
                    "token": {
                        "access_token": f"tok_{acc_name}",
                        "refresh_token": f"ref_{acc_name}",
                        "token_type": "Bearer",
                        "expiry": "2026-10-05T12:00:00Z",
                    },
                    "auth_method": "oauth",
                    "id_token": _make_jwt(f"{acc_name}@example.com"),
                }),
                encoding="utf-8",
            )
        self.engine.set_active_name(active)

    @staticmethod
    def _validation_payload(plt: str, error: str | None = None) -> dict:
        return {
            "error": error or "HTTP Error 403: Forbidden (VALIDATION_REQUIRED)",
            "error_type": "auth",
            "error_reason": "VALIDATION_REQUIRED",
            "validation_url": f"https://accounts.google.com/signin/continue?plt={plt}&authuser=b%40example.com",
        }

    def _read_text(self, path: Path) -> str:
        return path.read_text(encoding="utf-8") if path.is_file() else ""

    def _assert_no_url_leak(self, label: str, text: str, extra: tuple[str, ...] = ()) -> None:
        for marker in self._URL_LEAK_MARKERS + extra:
            self.assertNotIn(marker, text, f"{label} leaked {marker!r}")

    def _run_hook(self, active_result, standby_result, now_ts: float, client_cls=None, rotation_cls=None):
        import io
        from contextlib import ExitStack
        from agy_switch import handle_pre_invocation_hook

        out_capture = io.StringIO()
        err_capture = io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {}, clear=False))
            os.environ.pop("AGY_VAULT_DIR", None)
            stack.enter_context(patch("time.time", return_value=now_ts))
            if client_cls is not None:
                stack.enter_context(patch("agy_switch.QuotaClient", client_cls))
            if rotation_cls is not None:
                stack.enter_context(patch("agy_switch.RotationEngine", rotation_cls))
            stack.enter_context(patch("agy_switch.fetch_account_quota", return_value=active_result))
            stack.enter_context(patch("agy_switch.fetch_all_accounts_quota", return_value=standby_result))
            spy_switch = stack.enter_context(
                patch.object(self.engine, "switch_tokens", wraps=self.engine.switch_tokens)
            )
            stack.enter_context(patch("sys.stdin", io.StringIO(json.dumps({"modelName": "gemini-2.5-pro"}))))
            stack.enter_context(patch("sys.stdout", out_capture))
            stack.enter_context(patch("sys.stderr", err_capture))
            ret = handle_pre_invocation_hook(self.engine)
        return ret, out_capture.getvalue(), err_capture.getvalue(), spy_switch

    def test_hook_verify_active_validation_required_rotates_and_advises_list_quota(self) -> None:
        """[HOOK-VERIFY-001] Active VALIDATION_REQUIRED rotates to healthy standby, persists safe error_reason, advises list --quota."""
        self._register_accounts(["blocked-acc", "honey"], active="blocked-acc")

        ret, stdout_text, stderr_text, spy_switch = self._run_hook(
            ("blocked-acc", self._validation_payload("HookPlt1")),
            {"honey": {"gemini": {"quota": 85, "reset_time": 1700005000}}},
            now_ts=1700001000.0,
        )

        self.assertEqual(ret, 0)
        self.assertEqual(self.engine.get_active_name(), "honey")
        spy_switch.assert_called_once_with("honey", restart_server=False, force=True, clear_failover=False)

        # Deferred Safe-Turn Reload marker enqueued
        self.assertTrue(self.pending_file.is_file(), "cache/pending_reload.json must be written")
        pending = json.loads(self._read_text(self.pending_file))
        self.assertEqual(pending.get("target_account"), "honey")

        # failover_state.json persists safe error_reason without URL
        failover_text = self._read_text(self.failover_file)
        failover_data = json.loads(failover_text)
        self.assertEqual(failover_data["last_failover"]["trigger"], "auth_corruption")
        self.assertEqual(failover_data["last_failover"]["from_account"], "blocked-acc")
        self.assertEqual(failover_data["last_failover"]["to_account"], "honey")
        auth_entry = failover_data["auth_errors"]["blocked-acc"]
        self.assertEqual(auth_entry["error_reason"], "VALIDATION_REQUIRED")
        self.assertEqual(auth_entry["error_type"], "auth")
        self.assertNotIn("validation_url", auth_entry)

        # Ephemeral audit isolation across all persisted sinks
        log_text = self._read_text(self.watch_log)
        self.assertIn("trigger: auth_corruption", log_text)
        self.assertIn("VALIDATION_REQUIRED", log_text)
        self._assert_no_url_leak("watch.log", log_text, ("HookPlt1",))
        self._assert_no_url_leak("failover_state.json", failover_text, ("HookPlt1",))
        quota_text = self._read_text(self.quota_cache_file)
        self.assertNotIn("blocked-acc", json.loads(quota_text or "{}").get("accounts", {}))
        self._assert_no_url_leak("last_known_quota.json", quota_text, ("HookPlt1",))
        self._assert_no_url_leak("stdout", stdout_text, ("HookPlt1",))
        self._assert_no_url_leak("stderr", stderr_text, ("HookPlt1",))

        # Verification-specific ephemeralMessage
        msg = json.loads(stdout_text)["injectSteps"][0]["ephemeralMessage"]
        self.assertIn("Auto-rotated to **honey**", msg)
        self.assertIn("85% remaining", msg)
        self.assertIn("**blocked-acc**", msg)
        self.assertIn("verification", msg.lower())
        self.assertIn("VALIDATION_REQUIRED", msg)
        self.assertIn("agy-switch list --quota", msg)
        self.assertNotIn("agy-switch login", msg)

    def test_hook_verify_validation_required_via_client_reason_and_embedded_url_scrubbed(self) -> None:
        """[HOOK-VERIFY-001] client.last_error_reason detection and embedded plt= URLs in error text are scrubbed from every sink."""
        from agy_switch import QuotaClient

        class _ValidationClient(QuotaClient):
            def __init__(self, timeout: float = 2.0, engine: object = None) -> None:
                super().__init__(timeout=timeout, engine=engine)
                self.last_error_reason = "VALIDATION_REQUIRED"

        self._register_accounts(["blocked-acc", "honey"], active="blocked-acc")
        embedded_err = (
            "HTTP Error 403: Forbidden see https://accounts.google.com/signin/continue?plt=EmbeddedPlt7 "
            "and plt=BarePlt8"
        )
        ret, stdout_text, stderr_text, spy_switch = self._run_hook(
            ("blocked-acc", {"error": embedded_err, "error_type": "auth"}),
            {"honey": {"gemini": {"quota": 80, "reset_time": 1700005000}}},
            now_ts=1700001500.0,
            client_cls=_ValidationClient,
        )

        self.assertEqual(ret, 0)
        self.assertEqual(self.engine.get_active_name(), "honey")
        spy_switch.assert_called_once()
        failover_text = self._read_text(self.failover_file)
        auth_entry = json.loads(failover_text)["auth_errors"]["blocked-acc"]
        self.assertEqual(auth_entry["error_reason"], "VALIDATION_REQUIRED")

        extra = ("EmbeddedPlt7", "BarePlt8")
        self._assert_no_url_leak("watch.log", self._read_text(self.watch_log), extra)
        self._assert_no_url_leak("failover_state.json", failover_text, extra)
        self._assert_no_url_leak("last_known_quota.json", self._read_text(self.quota_cache_file), extra)
        self._assert_no_url_leak("stdout", stdout_text, extra)
        self._assert_no_url_leak("stderr", stderr_text, extra)

        msg = json.loads(stdout_text)["injectSteps"][0]["ephemeralMessage"]
        self.assertIn("Auto-rotated to **honey**", msg)
        self.assertIn("agy-switch list --quota", msg)
        self.assertNotIn("agy-switch login", msg)

    def test_hook_verify_validation_required_no_healthy_standby_skips_switch_without_leak(self) -> None:
        """[HOOK-VERIFY-ERR-001] Active VALIDATION_REQUIRED with zero healthy standbys skips switch and never leaks plt= URL."""
        self._register_accounts(["blocked-acc", "also-broken"], active="blocked-acc")

        ret, stdout_text, stderr_text, spy_switch = self._run_hook(
            ("blocked-acc", self._validation_payload("LeakGuard9")),
            {"also-broken": {"error": "HTTP 401 Unauthorized", "error_type": "auth"}},
            now_ts=1700002000.0,
        )

        self.assertEqual(ret, 0)
        self.assertEqual(json.loads(stdout_text), {})
        spy_switch.assert_not_called()
        self.assertEqual(self.engine.get_active_name(), "blocked-acc")
        self.assertFalse(self.pending_file.exists(), "no pending reload without a switch")

        extra = ("LeakGuard9",)
        self._assert_no_url_leak("watch.log", self._read_text(self.watch_log), extra)
        self._assert_no_url_leak("failover_state.json", self._read_text(self.failover_file), extra)
        self._assert_no_url_leak("last_known_quota.json", self._read_text(self.quota_cache_file), extra)
        self._assert_no_url_leak("stdout", stdout_text, extra)
        self._assert_no_url_leak("stderr", stderr_text, extra)

    def test_hook_verify_standby_validation_required_evicted_from_tier3_candidates(self) -> None:
        """[HOOK-VERIFY-EDGE-001] Standby VALIDATION_REQUIRED during Tier 3 is excluded from combined_quotas and evicted from cache."""
        from agy_switch import QuotaClient, RotationEngine

        now_ts = 1700003000.0
        self._register_accounts(["low-acc", "verify-standby", "healthy-standby"], active="low-acc")
        # Pre-seed a fresh, attractive cache entry for verify-standby so a missed eviction would poison rotation.
        QuotaClient(timeout=2.0, engine=self.engine).save_cache(
            {"accounts": {"verify-standby": {"gemini": {"quota": 99, "reset_time": 1700005000}, "cached_at": now_ts - 30}}},
            merge=True,
        )

        evaluated: list[dict] = []

        class _SpyRotationEngine(RotationEngine):
            def evaluate(self, quotas, *args, **kwargs):  # type: ignore[override]
                evaluated.append(dict(quotas))
                return super().evaluate(quotas, *args, **kwargs)

        ret, stdout_text, stderr_text, spy_switch = self._run_hook(
            ("low-acc", {"gemini": {"quota": 10, "reset_time": 1700005000}}),
            {
                "verify-standby": self._validation_payload("StandbyPlt"),
                "healthy-standby": {"gemini": {"quota": 90, "reset_time": 1700005000}},
            },
            now_ts=now_ts,
            rotation_cls=_SpyRotationEngine,
        )

        self.assertEqual(ret, 0)
        self.assertEqual(self.engine.get_active_name(), "healthy-standby")
        spy_switch.assert_called_once_with("healthy-standby", restart_server=False, force=True, clear_failover=False)
        self.assertEqual(len(evaluated), 1)
        self.assertNotIn("verify-standby", evaluated[0])
        self.assertIn("healthy-standby", evaluated[0])

        quota_text = self._read_text(self.quota_cache_file)
        self.assertNotIn("verify-standby", json.loads(quota_text).get("accounts", {}))
        extra = ("StandbyPlt",)
        self._assert_no_url_leak("last_known_quota.json", quota_text, extra)
        self._assert_no_url_leak("watch.log", self._read_text(self.watch_log), extra)
        self._assert_no_url_leak("failover_state.json", self._read_text(self.failover_file), extra)
        self._assert_no_url_leak("stdout", stdout_text, extra)
        self._assert_no_url_leak("stderr", stderr_text, extra)

        msg = json.loads(stdout_text)["injectSteps"][0]["ephemeralMessage"]
        self.assertIn("Auto-rotated to **healthy-standby**", msg)
        self.assertNotIn("agy-switch login", msg)

    def test_hook_verify_standby_validation_required_without_error_type_still_evicted(self) -> None:
        """[HOOK-VERIFY-EDGE-001] A standby payload carrying only error_reason=VALIDATION_REQUIRED is classified as auth and evicted."""
        from agy_switch import QuotaClient

        now_ts = 1700004000.0
        self._register_accounts(["low-acc", "verify-standby", "healthy-standby"], active="low-acc")
        QuotaClient(timeout=2.0, engine=self.engine).save_cache(
            {"accounts": {"verify-standby": {"gemini": {"quota": 99, "reset_time": 1700005000}, "cached_at": now_ts - 30}}},
            merge=True,
        )
        bare_payload = {
            "error": "Upstream gate rejected request",
            "error_reason": "VALIDATION_REQUIRED",
            "validation_url": "https://accounts.google.com/signin/continue?plt=BareReason3",
        }
        ret, stdout_text, _, _ = self._run_hook(
            ("low-acc", {"gemini": {"quota": 10, "reset_time": 1700005000}}),
            {
                "verify-standby": bare_payload,
                "healthy-standby": {"gemini": {"quota": 90, "reset_time": 1700005000}},
            },
            now_ts=now_ts,
        )

        self.assertEqual(ret, 0)
        self.assertEqual(self.engine.get_active_name(), "healthy-standby")
        quota_text = self._read_text(self.quota_cache_file)
        self.assertNotIn("verify-standby", json.loads(quota_text).get("accounts", {}))
        self._assert_no_url_leak("last_known_quota.json", quota_text, ("BareReason3",))
        self._assert_no_url_leak("stdout", stdout_text, ("BareReason3",))


if __name__ == "__main__":
    unittest.main()


