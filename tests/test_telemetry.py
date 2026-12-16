"""Unit tests for Layer 1 Telemetry Engine: QuotaClient, thread-safe cache, and defensive parsers."""

from __future__ import annotations

import concurrent.futures
from datetime import datetime, timezone
import io
import json
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch
import urllib.error

# Ensure scripts is on sys.path
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from agy_switcher.exceptions import AgySwitchError
from agy_switcher.telemetry import (
    AUTH_ERROR_CODE_PATTERN,
    AUTH_PHRASES,
    DEFAULT_CLIENT_ID,
    DEFAULT_CLIENT_SECRET,
    HTTP_SERVER_ERROR_PATTERN,
    QuotaClient,
    _CACHE_LOCK,
    _has_auth_indicator,
    _is_auth_error,
    _is_network_error,
    _is_stale_exhausted_cache,
    _parse_quota_defensive,
    _parse_timestamp_defensive,
    _sanitize_expires_in,
    fetch_account_quota,
    fetch_all_accounts_quota,
    normalize_model_name,
    probe_account_auth,
    run_quota_pipeline,
    sort_accounts_by_quota,
)


class TestTelemetryLayerIsolation(unittest.TestCase):
    """Verifies that agy_switcher.telemetry can be imported in isolation without higher layers."""

    def test_isolated_import_does_not_load_vault_or_cli(self):
        scripts_dir = str(REPO_ROOT / "scripts")
        code = (
            "import sys; "
            f"sys.path.insert(0, {scripts_dir!r}); "
            "import agy_switcher.telemetry; "
            "assert 'agy_switcher.vault' not in sys.modules, 'vault leaked into sys.modules'; "
            "assert 'agy_switcher.cli' not in sys.modules, 'cli leaked into sys.modules'; "
            "assert 'agy_switcher.doctor' not in sys.modules, 'doctor leaked into sys.modules'; "
            "assert 'agy_switcher.watcher' not in sys.modules, 'watcher leaked into sys.modules'; "
            "assert 'agy_switcher.hook' not in sys.modules, 'hook leaked into sys.modules'"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Isolation assertion failed: {res.stderr}")


class TestDefensiveParsers(unittest.TestCase):
    def test_sanitize_expires_in(self):
        self.assertEqual(_sanitize_expires_in(3600), 3600)
        self.assertEqual(_sanitize_expires_in("1800"), 1800)
        self.assertEqual(_sanitize_expires_in("invalid", default=1234), 1234)
        self.assertEqual(_sanitize_expires_in(-50, default=3600), 3600)
        self.assertEqual(_sanitize_expires_in(0, default=3600), 3600)
        self.assertEqual(_sanitize_expires_in(True, default=3600), 3600)
        self.assertEqual(_sanitize_expires_in(False, default=3600), 3600)
        self.assertEqual(_sanitize_expires_in(float("inf"), default=3600), 3600)
        self.assertEqual(_sanitize_expires_in(float("nan"), default=3600), 3600)
        self.assertEqual(_sanitize_expires_in(40000000, default=3600), 3600)

    def test_parse_timestamp_defensive(self):
        self.assertEqual(_parse_timestamp_defensive(None), float("inf"))
        self.assertEqual(_parse_timestamp_defensive(True), float("inf"))
        self.assertEqual(_parse_timestamp_defensive(False), float("inf"))
        self.assertEqual(_parse_timestamp_defensive(-100), float("inf"))
        self.assertEqual(_parse_timestamp_defensive(0), float("inf"))
        self.assertEqual(_parse_timestamp_defensive(1700000000), 1700000000.0)
        self.assertEqual(_parse_timestamp_defensive("1700000000"), 1700000000.0)
        self.assertEqual(_parse_timestamp_defensive("2026-10-05T12:00:00Z"), 1791201600.0)
        self.assertEqual(_parse_timestamp_defensive("2026-10-05T12:00:00+00:00"), 1791201600.0)
        self.assertEqual(_parse_timestamp_defensive("not-a-date"), float("inf"))

    def test_parse_quota_defensive(self):
        self.assertEqual(_parse_quota_defensive(None), -1)
        self.assertEqual(_parse_quota_defensive(True), -1)
        self.assertEqual(_parse_quota_defensive(False), -1)
        self.assertEqual(_parse_quota_defensive(-5), -1)
        self.assertEqual(_parse_quota_defensive(0), 0)
        self.assertEqual(_parse_quota_defensive(85), 85)
        self.assertEqual(_parse_quota_defensive("90"), 90.0)
        self.assertEqual(_parse_quota_defensive("75%"), 75.0)
        self.assertEqual(_parse_quota_defensive("invalid"), -1)

    def test_normalize_model_name(self):
        self.assertEqual(normalize_model_name("gemini"), "gemini")
        self.assertEqual(normalize_model_name("Gemini-3.8-Pro"), "gemini")
        with self.assertRaises(AgySwitchError):
            normalize_model_name("claude")
        with self.assertRaises(AgySwitchError):
            normalize_model_name("claude-3-5-sonnet")
        with self.assertRaises(AgySwitchError):
            normalize_model_name("gpt-4")
        with self.assertRaises(AgySwitchError):
            normalize_model_name("")
        with self.assertRaises(AgySwitchError):
            normalize_model_name(None)  # type: ignore

    def test_normalize_model_name_gemini_variants(self) -> None:
        """[QUOTA-GEMINI-001] normalize_model_name normalizes Gemini model variants to 'gemini'."""
        variants = ["gemini", "gemini-3.8-flash", "gemini-3.8-pro", "GEMINI-2.5-FLASH"]
        for var in variants:
            with self.subTest(variant=var):
                self.assertEqual(normalize_model_name(var), "gemini")

    def test_normalize_model_name_rejects_non_gemini(self) -> None:
        """[QUOTA-GEMINI-ERR-001] normalize_model_name raises AgySwitchError on non-Gemini models."""
        unsupported_models = [
            "claude",
            "CLAUDE",
            "claude-3-5-sonnet",
            "  claude-3-5-sonnet  ",
            "gpt-4o",
            "GPT-4O",
            "anthropic",
            "ANTHROPIC",
            "  anthropic  ",
            "deepseek",
            "llama-3",
            "gemini-claude",
            "   ",
        ]
        for unsupported in unsupported_models:
            with self.assertRaises(AgySwitchError) as ctx:
                normalize_model_name(unsupported)
            self.assertIn("strictly 'gemini'", str(ctx.exception).lower())

    def test_has_auth_indicator(self):
        self.assertTrue(_has_auth_indicator("HTTP Error 401: Unauthorized"))
        self.assertTrue(_has_auth_indicator("Token refresh rejected"))
        self.assertTrue(_has_auth_indicator("access_denied"))
        self.assertFalse(_has_auth_indicator("Connection timed out"))
        self.assertFalse(_has_auth_indicator(None))

    def test_is_auth_error(self):
        self.assertTrue(_is_auth_error({"error_type": "auth"}))
        self.assertTrue(_is_auth_error({"code": 401}))
        self.assertTrue(_is_auth_error({"status_code": "403"}))
        self.assertFalse(_is_auth_error({"code": 500}))
        self.assertTrue(_is_auth_error(urllib.error.HTTPError("http://url", 401, "Unauthorized", {}, None)))
        self.assertFalse(_is_auth_error(urllib.error.HTTPError("http://url", 503, "Unavailable", {}, None)))
        self.assertFalse(_is_auth_error(TimeoutError("Timeout")))
        self.assertTrue(_is_auth_error("Token refresh rejected"))

    def test_is_network_error(self):
        self.assertTrue(_is_network_error(urllib.error.HTTPError("http://url", 503, "Unavailable", {}, None)))
        self.assertFalse(_is_network_error(urllib.error.HTTPError("http://url", 401, "Unauthorized", {}, None)))
        self.assertTrue(_is_network_error(TimeoutError("timed out")))
        self.assertTrue(_is_network_error(ConnectionError("connection reset")))
        self.assertTrue(_is_network_error({"error_type": "network"}))
        self.assertFalse(_is_network_error({"error_type": "auth"}))
        self.assertTrue(_is_network_error("socket timeout"))

    def test_is_stale_exhausted_cache(self):
        now = time.time()
        # Invalid cached entry
        self.assertTrue(_is_stale_exhausted_cache(None, None, "gemini", now))
        self.assertTrue(_is_stale_exhausted_cache("not_dict", None, "gemini", now))

        # Mock rot_engine
        mock_engine = MagicMock()
        # Healthy quota (fraction > 0) is never stale exhausted
        mock_status = MagicMock()
        mock_status.fraction = 0.5
        mock_engine.get_quota_status.return_value = mock_status
        self.assertFalse(_is_stale_exhausted_cache({"cached_at": now}, mock_engine, "gemini", now))

        # 0% quota, recent cached_at, future reset_time -> not stale
        mock_status.fraction = 0.0
        mock_status.reset_time = datetime.fromtimestamp(now + 1000, tz=timezone.utc)
        entry = {"cached_at": now}
        self.assertFalse(_is_stale_exhausted_cache(entry, mock_engine, "gemini", now))

        # 0% quota, old cached_at (beyond 300s TTL) -> stale
        old_entry = {"cached_at": now - 301}
        self.assertTrue(_is_stale_exhausted_cache(old_entry, mock_engine, "gemini", now))

        # 0% quota, past reset_time -> stale
        mock_status.reset_time = datetime.fromtimestamp(now - 10, tz=timezone.utc)
        self.assertTrue(_is_stale_exhausted_cache(entry, mock_engine, "gemini", now))


class TestQuotaClient(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.TemporaryDirectory()
        self.cache_dir = Path(self.test_dir.name) / "cache"
        self.client = QuotaClient(timeout=0.5, cache_dir=self.cache_dir)

    def tearDown(self):
        self.test_dir.cleanup()

    def test_init_defaults(self):
        self.assertEqual(self.client.client_id, DEFAULT_CLIENT_ID)
        self.assertEqual(self.client.client_secret, DEFAULT_CLIENT_SECRET)
        self.assertEqual(self.client.timeout, 0.5)
        self.assertEqual(self.client.cache_file, self.cache_dir / "last_known_quota.json")

    def test_thread_local_errors(self):
        self.assertIsNone(self.client.last_error)
        self.assertIsNone(self.client.last_error_type)
        self.client.last_error = "Test Error"
        self.client.last_error_type = "auth"
        self.assertEqual(self.client.last_error, "Test Error")
        self.assertEqual(self.client.last_error_type, "auth")

    def test_parse_quota_response_hybrid(self):
        raw = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {"bucketId": "5h", "remainingFraction": 0.8, "resetTime": "2026-10-05T12:00:00Z"},
                        {"bucketId": "weekly", "remainingFraction": 0.95, "resetTime": "2026-10-10T12:00:00Z"},
                    ]
                },
                {
                    "group": "Claude Models",
                    "buckets": [
                        {"bucketId": "5h", "remainingFraction": 0.5, "resetTime": "2026-10-05T15:00:00Z"}
                    ]
                }
            ]
        }
        res = self.client.parse_quota_response(raw)
        self.assertIn("gemini", res)
        self.assertEqual(res["gemini"]["quota"], 80)
        self.assertEqual(res["gemini"]["buckets"]["5h"]["quota"], 80)
        self.assertEqual(res["gemini"]["buckets"]["weekly"]["quota"], 95)
        self.assertNotIn("claude", res)

    def test_parse_quota_response_gemini_exclusive(self) -> None:
        """[QUOTA-GEMINI-002] parse_quota_response extracts exclusively Gemini models and ignores Claude/third-party."""
        raw = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {"bucketId": "5h", "remainingFraction": 0.8, "resetTime": "2026-10-05T12:00:00Z"},
                        {"bucketId": "weekly", "remainingFraction": 0.95, "resetTime": "2026-10-10T12:00:00Z"},
                    ]
                },
                {
                    "group": "Claude Models",
                    "buckets": [
                        {"bucketId": "5h", "remainingFraction": 0.5, "resetTime": "2026-10-05T15:00:00Z"}
                    ]
                },
                {
                    "displayName": "Claude and GPT models",
                    "buckets": [
                        {"bucketId": "weekly", "remainingFraction": 0.3, "resetTime": "2026-10-05T15:00:00Z"}
                    ]
                },
                {
                    "displayName": "Anthropic Claude 3.5 Sonnet",
                    "buckets": [
                        {"bucketId": "5h", "remainingFraction": 0.4, "resetTime": "2026-10-05T15:00:00Z"}
                    ]
                }
            ]
        }
        res = self.client.parse_quota_response(raw)
        self.assertIn("gemini", res)
        self.assertEqual(res["gemini"]["quota"], 80)
        self.assertEqual(res["gemini"]["buckets"]["5h"]["quota"], 80)
        self.assertEqual(res["gemini"]["buckets"]["weekly"]["quota"], 95)
        # Verify third-party / Claude models are completely ignored
        self.assertNotIn("claude", res)
        self.assertNotIn("gpt", res)
        self.assertNotIn("anthropic", res)
        self.assertEqual(list(res.keys()), ["gemini"])

    def test_parse_quota_response_missing_or_empty_gemini_group(self) -> None:
        """[QUOTA-GEMINI-ERR-002] parse_quota_response handles missing or empty Gemini group gracefully."""
        cases: list[object] = [
            {},
            {"groups": []},
            {"groups": [{"displayName": "Claude Models", "buckets": [{"bucketId": "5h", "remainingFraction": 0.5}]}]},
            {"groups": [{"displayName": "Gemini Models", "buckets": []}]},
            {"groups": [{"displayName": "Gemini Models"}]},
            {"groups": [{"displayName": "Gemini Models", "buckets": None}]},
            {"groups": [{"displayName": "Gemini Models", "buckets": "not-a-list"}]},
            {"groups": [{"displayName": "Gemini Models", "buckets": [None, 123, "bad", {}]}]},
            {"groups": [{"displayName": "Gemini Models", "buckets": [{"bucketId": {"nested": 1}, "remainingFraction": 0.5}]}]},
            {"groups": [{"group": None, "displayName": None}]},
            {"groups": [None, 123, "corrupted"]},
            None,
            [],
            "not-a-dict",
        ]
        for case in cases:
            with self.subTest(payload=case):
                res = self.client.parse_quota_response(case)
                self.assertEqual(res, {})
                self.assertNotIn("gemini", res)

    def test_parse_quota_response_malformed_bucket_values_do_not_crash(self) -> None:
        """[QUOTA-GEMINI-ERR-002] parse_quota_response sanitizes NaN/Inf/bool bucket metrics and non-string displayName."""
        # Non-finite or bool remainingFraction / resetTime must never crash or inflate quota to 100%
        nan_inf_bool_payload = {
            "groups": [
                {
                    "displayName": 123,
                    "group": "Gemini Models",
                    "buckets": [
                        {"bucketId": "5h", "remainingFraction": float("nan"), "resetTime": float("nan")},
                        {"bucketId": "weekly", "remainingFraction": float("inf"), "resetTime": float("inf")},
                    ],
                }
            ]
        }
        res_nan = self.client.parse_quota_response(nan_inf_bool_payload)
        self.assertEqual(res_nan["gemini"]["quota"], 0)
        self.assertEqual(res_nan["gemini"]["reset_time"], 0)
        self.assertEqual(res_nan["gemini"]["buckets"]["5h"]["quota"], 0)
        self.assertEqual(res_nan["gemini"]["buckets"]["weekly"]["quota"], 0)

        bool_payload = {
            "groups": [
                {
                    "displayName": "",
                    "group": "Gemini Models",
                    "buckets": [
                        {"bucketId": "5h", "remainingFraction": True, "resetTime": True},
                    ],
                }
            ]
        }
        res_bool = self.client.parse_quota_response(bool_payload)
        self.assertEqual(res_bool["gemini"]["quota"], 0)
        self.assertEqual(res_bool["gemini"]["reset_time"], 0)

        # Empty Gemini group followed by a valid Gemini group recovers cleanly
        recovery_payload = {
            "groups": [
                {"displayName": "Gemini Models", "buckets": []},
                {"displayName": "Gemini Models", "buckets": [{"bucketId": "5h", "remainingFraction": 0.6, "resetTime": 1700000000}]},
            ]
        }
        res_rec = self.client.parse_quota_response(recovery_payload)
        self.assertEqual(res_rec["gemini"]["quota"], 60)
        self.assertEqual(res_rec["gemini"]["reset_time"], 1700000000)

    @patch("urllib.request.urlopen")
    def test_fetch_quota_success(self, mock_urlopen):
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "groups": [{
                "displayName": "Gemini Models",
                "buckets": [{"bucketId": "5h", "remainingFraction": 0.7, "resetTime": "2026-10-05T12:00:00Z"}]
            }]
        }).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        res = self.client.fetch_quota("ya29.test_token")
        self.assertEqual(res["gemini"]["quota"], 70)

    @patch("urllib.request.urlopen")
    def test_fetch_quota_refresh_flow(self, mock_urlopen):
        # First call fails with 401, second call succeeds with refresh, third call succeeds with quota
        err_401 = urllib.error.HTTPError("http://quota", 401, "Unauthorized", {}, None)
        refresh_resp = MagicMock()
        refresh_resp.read.return_value = json.dumps({"access_token": "new_tok", "expires_in": 3600}).encode("utf-8")
        refresh_resp.__enter__.return_value = refresh_resp

        quota_resp = MagicMock()
        quota_resp.read.return_value = json.dumps({
            "groups": [{"displayName": "Gemini", "buckets": [{"bucketId": "5h", "remainingFraction": 0.9}]}]
        }).encode("utf-8")
        quota_resp.__enter__.return_value = quota_resp

        mock_urlopen.side_effect = [err_401, refresh_resp, quota_resp]

        on_refresh_mock = MagicMock()
        res = self.client.fetch_quota("old_tok", refresh_token="ref_tok", on_refresh=on_refresh_mock)
        self.assertEqual(res["gemini"]["quota"], 90)
        on_refresh_mock.assert_called_once()


class TestThreadSafeCache(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.TemporaryDirectory()
        self.cache_dir = Path(self.test_dir.name) / "cache"
        self.client = QuotaClient(cache_dir=self.cache_dir)

    def tearDown(self):
        self.test_dir.cleanup()

    def test_cache_permissions(self):
        self.client.save_cache({"accounts": {"acc1": {"gemini": {"quota": 80}}}})
        self.assertTrue(self.client.cache_file.is_file())
        file_mode = stat.S_IMODE(self.client.cache_file.stat().st_mode)
        dir_mode = stat.S_IMODE(self.cache_dir.stat().st_mode)
        self.assertEqual(file_mode, 0o600)
        self.assertEqual(dir_mode, 0o700)

    def test_concurrent_save_cache_no_lost_updates(self):
        """Spawns 10 threads concurrently updating distinct accounts with merge=True."""
        num_threads = 10
        errors = []

        def worker(acc_id: int):
            try:
                acc_name = f"acc_{acc_id}"
                client = QuotaClient(cache_dir=self.cache_dir)
                for i in range(5):
                    client.save_cache({
                        "accounts": {
                            acc_name: {
                                "gemini": {
                                    "quota": 10 * acc_id + i,
                                    "reset_time": 1700000000 + i,
                                }
                            }
                        }
                    }, merge=True)
                    time.sleep(0.005)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        cache = self.client.load_cache()
        accounts = cache.get("accounts", {})
        # All 10 accounts must be present in the merged cache without data loss
        self.assertEqual(len(accounts), num_threads)
        for i in range(num_threads):
            self.assertIn(f"acc_{i}", accounts)
            self.assertIn("gemini", accounts[f"acc_{i}"])

    def test_cache_sanitization_strips_claude(self) -> None:
        """[QUOTA-GEMINI-EDGE-001] load_cache and save_cache strip legacy 'claude' keys and persist sanitized cache."""
        self.cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        legacy_disk_payload = {
            "timestamp": 1700000000.0,
            "claude": {"legacy_top_level": True},
            "accounts": {
                "acc_mixed": {
                    "cached_at": 1700000000.0,
                    "gemini": {
                        "quota": 85,
                        "reset_time": 1700005000,
                        "cached": False,
                        "buckets": {"5h": {"quota": 85, "reset_time": 1700005000}},
                    },
                    "claude": {
                        "quota": 60,
                        "reset_time": 1700003000,
                        "cached": False,
                        "buckets": {"5h": {"quota": 60, "reset_time": 1700003000}},
                    },
                },
                "acc_claude_only": {
                    "cached_at": 1700000000.0,
                    "claude": {
                        "quota": 50,
                        "reset_time": 1700002000,
                        "cached": False,
                        "buckets": {},
                    },
                },
                "acc_gemini_only": {
                    "cached_at": 1700000000.0,
                    "gemini": {
                        "quota": 90,
                        "reset_time": 1700006000,
                        "cached": False,
                        "buckets": {"weekly": {"quota": 90, "reset_time": 1700006000}},
                    },
                },
            },
        }
        self.client.cache_file.write_text(json.dumps(legacy_disk_payload), encoding="utf-8")

        # 1. QuotaClient.load_cache() must strip all legacy 'claude' keys and persist sanitized file to disk
        loaded = self.client.load_cache()
        self.assertNotIn("claude", loaded)
        self.assertIn("acc_mixed", loaded.get("accounts", {}))
        self.assertNotIn("claude", loaded["accounts"]["acc_mixed"])
        self.assertIn("gemini", loaded["accounts"]["acc_mixed"])
        self.assertEqual(loaded["accounts"]["acc_mixed"]["gemini"]["quota"], 85)
        self.assertIn("acc_gemini_only", loaded["accounts"])
        self.assertIn("gemini", loaded["accounts"]["acc_gemini_only"])
        self.assertNotIn("claude", loaded["accounts"].get("acc_claude_only", {}))

        # Check persisted file on disk after load_cache()
        on_disk_raw = self.client.cache_file.read_text(encoding="utf-8")
        self.assertNotIn("claude", on_disk_raw)
        on_disk = json.loads(on_disk_raw)
        self.assertNotIn("claude", on_disk)
        self.assertNotIn("claude", on_disk.get("accounts", {}).get("acc_mixed", {}))
        self.assertIn("gemini", on_disk.get("accounts", {}).get("acc_mixed", {}))
        self.assertEqual(stat.S_IMODE(self.client.cache_file.stat().st_mode), 0o600)

        # 2. QuotaClient.save_cache() must strip legacy 'claude' keys on write
        incoming_with_claude = {
            "timestamp": 1700001000.0,
            "claude": {"stray": 123},
            "accounts": {
                "acc_new": {
                    "gemini": {"quota": 70, "reset_time": 1700007000},
                    "claude": {"quota": 40, "reset_time": 1700004000},
                },
                "acc_stray_claude": {
                    "claude": {"quota": 30, "reset_time": 1700001000},
                },
            },
        }
        self.client.save_cache(incoming_with_claude, merge=True)
        on_disk_raw2 = self.client.cache_file.read_text(encoding="utf-8")
        self.assertNotIn("claude", on_disk_raw2)
        loaded2 = self.client.load_cache()
        self.assertNotIn("claude", loaded2)
        self.assertIn("acc_new", loaded2.get("accounts", {}))
        self.assertIn("gemini", loaded2["accounts"]["acc_new"])
        self.assertNotIn("claude", loaded2["accounts"]["acc_new"])
        self.assertEqual(loaded2["accounts"]["acc_new"]["gemini"]["quota"], 70)

    def test_cache_sanitization_strips_claude_deep_nested_case_variants_and_corrupt_entries(self) -> None:
        """[QUOTA-GEMINI-EDGE-001] Sanitizes case-variant/nested claude keys, invalid accounts, and syncs schema."""
        self.cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

        # 1. Missing/invalid timestamp + deeply nested case-variant Claude + non-dict entries + alias named claude
        dirty_disk_payload = {
            "timestamp": "corrupt-ts",
            "Claude": {"top": True},
            "metadata": {"nested": [{"CLAUDE": 1, "keep": "ok"}]},
            "accounts": {
                "acc_valid": {
                    "Claude": {"quota": 30},
                    "gemini": {
                        "quota": 85,
                        "reset_time": 1700005000,
                        "claude": {"nested_in_gemini": True},
                        "buckets": {
                            "5h": {"quota": 85, "reset_time": 1700005000, "Claude": 10},
                            "claude_bucket": {"quota": 20},
                        },
                    },
                    "extra_errored": {"error": "stale"},
                },
                "claude@example.com": {
                    "gemini": {"quota": 92, "reset_time": 1700006000},
                    "claude": {"quota": 15},
                },
                "acc_only_nested_claude": {
                    "gemini": {"Claude": {"quota": 40}},
                },
                "acc_non_dict": "corrupt-string",
                "acc_none": None,
                "acc_err_legacy": {"error": "Fetch failed", "quota": 50},
                "acc_legacy_groups": {
                    "groups": [
                        {"displayName": "Claude Models", "buckets": [{"bucketId": "5h", "remainingFraction": 0.4}]},
                        {"displayName": "Gemini Models", "buckets": [{"bucketId": "5h", "remainingFraction": 0.7}]},
                    ]
                },
                "acc_claude_groups_only": {
                    "groups": [
                        {"displayName": "Claude and GPT models", "buckets": [{"bucketId": "5h", "remainingFraction": 0.4}]},
                    ]
                },
                "   ": {"gemini": {"quota": 100}},
            },
        }
        self.client.cache_file.write_text(json.dumps(dirty_disk_payload), encoding="utf-8")

        loaded = self.client.load_cache()
        persisted = json.loads(self.client.cache_file.read_text(encoding="utf-8"))

        # Returned dict must match the exact persisted schema (including generated timestamp and cached_at)
        self.assertEqual(loaded, persisted)
        self.assertIsInstance(loaded["timestamp"], float)
        self.assertGreater(loaded["timestamp"], 0.0)
        self.assertNotIn("Claude", loaded)
        self.assertEqual(loaded["metadata"], {"nested": [{"keep": "ok"}]})

        accounts = loaded["accounts"]
        self.assertIn("acc_valid", accounts)
        self.assertEqual(accounts["acc_valid"]["cached_at"], loaded["timestamp"])
        self.assertNotIn("Claude", accounts["acc_valid"])
        self.assertNotIn("extra_errored", accounts["acc_valid"])
        self.assertNotIn("claude", accounts["acc_valid"]["gemini"])
        self.assertEqual(
            accounts["acc_valid"]["gemini"]["buckets"],
            {"5h": {"quota": 85, "reset_time": 1700005000}},
        )

        # Account alias containing 'claude' must be preserved when it has valid Gemini quota
        self.assertIn("claude@example.com", accounts)
        self.assertEqual(accounts["claude@example.com"]["gemini"]["quota"], 92)
        self.assertNotIn("claude", accounts["claude@example.com"])

        # Legacy groups stripped of Claude while keeping Gemini group; Claude-only groups discarded
        self.assertIn("acc_legacy_groups", accounts)
        self.assertEqual(len(accounts["acc_legacy_groups"]["groups"]), 1)
        self.assertEqual(accounts["acc_legacy_groups"]["groups"][0]["displayName"], "Gemini Models")
        self.assertNotIn("acc_claude_groups_only", accounts)

        # Invalid/corrupt/claude-only entries must be purged from both memory and disk
        for removed in ("acc_only_nested_claude", "acc_non_dict", "acc_none", "acc_err_legacy", "   "):
            self.assertNotIn(removed, accounts)

        # 2. Non-dict 'accounts' field on disk is sanitized and persisted cleanly
        self.client.cache_file.write_text(
            json.dumps({"timestamp": 1700000000.0, "accounts": "corrupt"}),
            encoding="utf-8",
        )
        loaded_bad_accounts = self.client.load_cache()
        persisted_bad_accounts = json.loads(self.client.cache_file.read_text(encoding="utf-8"))
        self.assertEqual(loaded_bad_accounts, persisted_bad_accounts)
        self.assertEqual(loaded_bad_accounts["accounts"], {})

        # 3. save_cache(merge=True/False) strips nested/case-variant Claude in metadata & accounts
        self.client.save_cache(
            {
                "timestamp": 1700002000.0,
                "Claude": {"stray": True},
                "meta": {"CLAUDE": "drop"},
                "accounts": {
                    "acc_save_nested": {
                        "gemini": {
                            "quota": 75,
                            "buckets": {"5h": {"quota": 75}, "Claude": {"quota": 10}},
                        }
                    }
                },
            },
            merge=True,
        )
        saved_disk = json.loads(self.client.cache_file.read_text(encoding="utf-8"))
        self.assertNotIn("Claude", saved_disk)
        self.assertEqual(saved_disk["meta"], {})
        self.assertEqual(saved_disk["accounts"]["acc_save_nested"]["gemini"]["buckets"], {"5h": {"quota": 75}})

    def test_cache_corruption_and_concurrency_load_resilience(self) -> None:
        """[QUOTA-GEMINI-ERR-003] load_cache safely returns {} on binary corruption, bad JSON, and OSError."""
        self.cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

        corrupt_payloads: list[tuple[str, bytes]] = [
            ("binary_garbage", b"\xff\xfe\x00\x80\x81\x90\xde\xad\xbe\xef\x00\xff"),
            ("empty_file", b""),
            ("whitespace_only", b"   \n\t  "),
            ("malformed_json", b"{malformed: json [unclosed"),
            ("truncated_json", b'{"timestamp": 1700000000.0, "accounts": {"acc1": {"gemini":'),
            ("nul_prefixed_json", b"\x00\x01\x02{\"accounts\": {}}"),
            ("json_null", b"null"),
            ("json_list", b"[1, 2, 3]"),
            ("json_string", b'"corrupted-string"'),
            ("json_number", b"42"),
        ]
        for case_name, raw_bytes in corrupt_payloads:
            with self.subTest(case=case_name):
                self.client.cache_file.write_bytes(raw_bytes)
                self.assertEqual(self.client.load_cache(), {})

        def _assert_empty_with_legacy_home(legacy_bytes: bytes, *, legacy_dir_mode: int = 0o700) -> None:
            with tempfile.TemporaryDirectory() as fake_home:
                legacy_dir = Path(fake_home) / ".gemini" / "config" / "skills" / "agy-quota-checker"
                legacy_dir.mkdir(parents=True, exist_ok=True)
                (legacy_dir / "last_known_quota.json").write_bytes(legacy_bytes)
                if legacy_dir_mode != 0o700:
                    os.chmod(legacy_dir, legacy_dir_mode)
                try:
                    with patch.dict(os.environ, {"HOME": fake_home}):
                        self.assertEqual(self.client.load_cache(), {})
                finally:
                    if legacy_dir_mode != 0o700:
                        os.chmod(legacy_dir, 0o700)

        valid_legacy_bytes = json.dumps({"accounts": {"legacy_acc": {"gemini": {"quota": 55}}}}).encode("utf-8")

        if os.geteuid() != 0:
            with self.subTest(case="unreadable_cache_file_permission_error"):
                self.client.save_cache(
                    {"timestamp": 1700000000.0, "accounts": {"acc1": {"gemini": {"quota": 80}}}},
                    merge=False,
                )
                os.chmod(self.client.cache_file, 0o000)
                try:
                    self.assertEqual(self.client.load_cache(), {})
                finally:
                    os.chmod(self.client.cache_file, 0o600)

            with self.subTest(case="unreadable_cache_dir_permission_error"):
                self.client.save_cache(
                    {"timestamp": 1700000000.0, "accounts": {"acc1": {"gemini": {"quota": 80}}}},
                    merge=False,
                )
                os.chmod(self.cache_dir, 0o000)
                try:
                    _assert_empty_with_legacy_home(valid_legacy_bytes)
                finally:
                    os.chmod(self.cache_dir, 0o700)

        with self.subTest(case="directory_at_cache_path"):
            if self.client.cache_file.exists():
                self.client.cache_file.unlink()
            self.client.cache_file.mkdir(parents=True, exist_ok=True)
            try:
                _assert_empty_with_legacy_home(valid_legacy_bytes)
            finally:
                self.client.cache_file.rmdir()

        with self.subTest(case="broken_symlink_at_cache_path"):
            self.client.cache_file.symlink_to(self.cache_dir / "nonexistent_target.json")
            try:
                _assert_empty_with_legacy_home(valid_legacy_bytes)
            finally:
                self.client.cache_file.unlink()

        with self.subTest(case="corrupt_legacy_cache_fallback"):
            if self.client.cache_file.exists():
                self.client.cache_file.unlink()
            _assert_empty_with_legacy_home(b"\xff\xfe{bad-legacy-json")
            if os.geteuid() != 0:
                _assert_empty_with_legacy_home(valid_legacy_bytes, legacy_dir_mode=0o000)

        with self.subTest(case="valid_symlink_to_valid_and_corrupt_files"):
            target_file = self.cache_dir / "symlink_target.json"
            target_file.write_text(
                json.dumps({"timestamp": 1700000000.0, "accounts": {"sym_acc": {"gemini": {"quota": 64}}}}),
                encoding="utf-8",
            )
            self.client.cache_file.symlink_to(target_file)
            try:
                loaded_sym = self.client.load_cache()
                self.assertIn("sym_acc", loaded_sym.get("accounts", {}))
                self.assertEqual(loaded_sym["accounts"]["sym_acc"]["gemini"]["quota"], 64)

                target_file.write_bytes(b"\xff\xfe{corrupt-target")
                self.assertEqual(self.client.load_cache(), {})
            finally:
                if self.client.cache_file.is_symlink() or self.client.cache_file.exists():
                    self.client.cache_file.unlink()
                if target_file.exists():
                    target_file.unlink()

        if hasattr(os, "mkfifo"):
            with self.subTest(case="fifo_special_file_does_not_block"):
                os.mkfifo(self.client.cache_file)
                try:
                    _assert_empty_with_legacy_home(valid_legacy_bytes)
                finally:
                    self.client.cache_file.unlink()

        with self.subTest(case="excessive_integer_digits_and_overflow_timestamps"):
            excessive_digits_payload = (
                '{"timestamp": ' + ("9" * 5000) + ', "accounts": {"acc1": {"gemini": {"quota": 80}}}}'
            ).encode("utf-8")
            self.client.cache_file.write_bytes(excessive_digits_payload)
            self.assertEqual(self.client.load_cache(), {})

            overflow_int = "9" * 400
            overflow_with_claude = (
                '{"timestamp": ' + overflow_int + ', "claude": 1, '
                '"accounts": {"acc_ovf": {"cached_at": ' + overflow_int + ', "gemini": {"quota": 82}}}}'
            ).encode("utf-8")
            self.client.cache_file.write_bytes(overflow_with_claude)
            loaded_ovf = self.client.load_cache()
            self.assertIsInstance(loaded_ovf.get("timestamp"), float)
            self.assertTrue(math.isfinite(float(loaded_ovf["timestamp"])))
            self.assertIn("acc_ovf", loaded_ovf.get("accounts", {}))
            self.assertNotIn("claude", loaded_ovf)

        with self.subTest(case="deeply_nested_json_does_not_crash"):
            depth = 1500
            deep_json = (
                '{"accounts": {"acc_deep": {"gemini": {"quota": 75}}}, "meta": '
                + ('{"a": ' * depth)
                + "1"
                + ("}" * depth)
                + "}"
            ).encode("utf-8")
            self.client.cache_file.write_bytes(deep_json)
            loaded_deep = self.client.load_cache()
            self.assertIsInstance(loaded_deep, dict)
            if loaded_deep:
                self.assertIn("acc_deep", loaded_deep.get("accounts", {}))

        with self.subTest(case="recovery_via_save_cache_after_corruption"):
            self.client.cache_file.write_bytes(b"\xff\xfe\x00\x80corrupted")
            self.assertEqual(self.client.load_cache(), {})
            self.client.save_cache(
                {
                    "timestamp": 1700000100.0,
                    "accounts": {
                        "acc_recovered": {
                            "gemini": {"quota": 88, "reset_time": 1700005000},
                        }
                    },
                },
                merge=True,
            )
            recovered = self.client.load_cache()
            self.assertIn("acc_recovered", recovered.get("accounts", {}))
            self.assertEqual(recovered["accounts"]["acc_recovered"]["gemini"]["quota"], 88)

    def test_cache_corruption_and_concurrency_save_resilience(self) -> None:
        """[QUOTA-GEMINI-ERR-003] save_cache handles extreme payloads, I/O errors, and fd failures without leaks."""
        self.cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

        with self.subTest(case="overflow_timestamp_and_cached_at"):
            stderr_ovf = io.StringIO()
            with patch("sys.stderr", stderr_ovf):
                self.client.save_cache(
                    {
                        "timestamp": 10**400,
                        "accounts": {
                            "acc_save_ovf": {
                                "cached_at": 10**400,
                                "gemini": {"quota": 91, "reset_time": 1700005000},
                            }
                        },
                    },
                    merge=False,
                )
            self.assertEqual(stderr_ovf.getvalue(), "")
            loaded = self.client.load_cache()
            self.assertIn("acc_save_ovf", loaded.get("accounts", {}))
            self.assertTrue(math.isfinite(float(loaded["timestamp"])))
            self.assertTrue(math.isfinite(float(loaded["accounts"]["acc_save_ovf"]["cached_at"])))

        with self.subTest(case="deeply_nested_payload_preserves_prior_cache_without_crash"):
            self.client.save_cache(
                {"accounts": {"acc_existing": {"gemini": {"quota": 72, "reset_time": 1700004000}}}},
                merge=False,
            )
            deep_nested: dict[str, object] | int = 1
            for _ in range(1500):
                deep_nested = {"a": deep_nested}
            stderr_deep = io.StringIO()
            with patch("sys.stderr", stderr_deep):
                self.client.save_cache(
                    {
                        "accounts": {"acc_new": {"gemini": {"quota": 91, "reset_time": 1700005000}}},
                        "meta": deep_nested,
                    },
                    merge=True,
                )
            self.assertIn("[QuotaClient] Failed to persist quota cache", stderr_deep.getvalue())
            self.assertEqual(list(self.cache_dir.glob("*.tmp")), [])
            preserved = self.client.load_cache()
            self.assertIn("acc_existing", preserved.get("accounts", {}))

        with self.subTest(case="fdopen_failure_closes_fd_and_cleans_tmp"):
            orig_mkstemp = tempfile.mkstemp
            created_fds: list[int] = []
            created_paths: list[str] = []

            def spy_mkstemp(
                suffix: str | None = None,
                prefix: str | None = None,
                dir: Path | str | None = None,
                text: bool = False,
            ) -> tuple[int, str]:
                fd, tmp_path = orig_mkstemp(suffix=suffix, prefix=prefix, dir=dir, text=text)
                created_fds.append(fd)
                created_paths.append(tmp_path)
                return fd, tmp_path

            stderr_capture = io.StringIO()
            with patch("sys.stderr", stderr_capture):
                with patch("tempfile.mkstemp", side_effect=spy_mkstemp):
                    with patch("os.fdopen", side_effect=OSError("fdopen boom")):
                        self.client.save_cache({"accounts": {"acc_fd": {"gemini": {"quota": 50}}}}, merge=False)
            self.assertEqual(len(created_fds), 1)
            self.assertFalse(os.path.exists(created_paths[0]))
            with self.assertRaises(OSError):
                os.fstat(created_fds[0])
            self.assertIn("fdopen boom", stderr_capture.getvalue())

        with self.subTest(case="unwritable_target_dir_and_directory_target"):
            dir_target_client = QuotaClient(cache_dir=self.cache_dir / "dir_collision")
            dir_target_client.cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            dir_target_client.cache_file.mkdir(parents=True, exist_ok=True)
            stderr_capture = io.StringIO()
            with patch("sys.stderr", stderr_capture):
                dir_target_client.save_cache({"accounts": {"acc1": {"gemini": {"quota": 40}}}}, merge=False)
            self.assertEqual(list(dir_target_client.cache_dir.glob("*.tmp")), [])
            self.assertIn("[QuotaClient] Failed to persist quota cache", stderr_capture.getvalue())
            dir_target_client.cache_file.rmdir()

            if os.geteuid() != 0:
                locked_parent = self.cache_dir / "locked_parent"
                locked_parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.chmod(locked_parent, 0o500)
                try:
                    unwritable_client = QuotaClient(cache_dir=locked_parent / "subcache")
                    stderr_locked = io.StringIO()
                    with patch("sys.stderr", stderr_locked):
                        unwritable_client.save_cache({"accounts": {"acc1": {"gemini": {"quota": 40}}}}, merge=False)
                    self.assertIn("[QuotaClient] Failed to persist quota cache", stderr_locked.getvalue())
                finally:
                    os.chmod(locked_parent, 0o700)

        with self.subTest(case="invalid_nul_byte_cache_path"):
            for bad_path in (
                str(self.cache_dir / "bad\x00quota.json"),
                str(self.cache_dir / "bad\x00dir" / "quota.json"),
            ):
                bad_client = QuotaClient(cache_dir=self.cache_dir)
                bad_client.cache_file = bad_path
                stderr_bad = io.StringIO()
                with patch("sys.stderr", stderr_bad):
                    bad_client.save_cache({"accounts": {"acc1": {"gemini": {"quota": 40}}}}, merge=False)
                self.assertIn("[QuotaClient] Failed to persist quota cache", stderr_bad.getvalue())

    def test_cache_corruption_and_concurrency_serializes_save_and_load(self) -> None:
        """[QUOTA-GEMINI-EDGE-003] _CACHE_LOCK serializes concurrent save_cache and load_cache operations."""
        self.client.save_cache(
            {
                "timestamp": 1700000000.0,
                "accounts": {
                    "acc_seed": {"gemini": {"quota": 99, "reset_time": 1700009000}},
                },
            },
            merge=False,
        )

        # 1. Verify _CACHE_LOCK serializes both load_cache() and save_cache() across threads
        load_started = threading.Event()
        load_done = threading.Event()
        save_started = threading.Event()
        save_done = threading.Event()
        lock_errors: list[BaseException] = []
        loaded_under_lock: list[dict[str, object]] = []

        def blocked_reader() -> None:
            try:
                reader_client = QuotaClient(cache_dir=self.cache_dir)
                load_started.set()
                loaded_under_lock.append(reader_client.load_cache())
            except BaseException as exc:
                lock_errors.append(exc)
            finally:
                load_done.set()

        def blocked_writer() -> None:
            try:
                writer_client = QuotaClient(cache_dir=self.cache_dir)
                save_started.set()
                writer_client.save_cache(
                    {
                        "accounts": {
                            "acc_lock_test": {"gemini": {"quota": 77, "reset_time": 1700008000}},
                        }
                    },
                    merge=True,
                )
            except BaseException as exc:
                lock_errors.append(exc)
            finally:
                save_done.set()

        t_read = threading.Thread(target=blocked_reader)
        t_write = threading.Thread(target=blocked_writer)

        try:
            with _CACHE_LOCK:
                t_read.start()
                t_write.start()
                self.assertTrue(load_started.wait(timeout=2.0))
                self.assertTrue(save_started.wait(timeout=2.0))
                self.assertFalse(load_done.wait(timeout=0.05))
                self.assertFalse(save_done.wait(timeout=0.05))

            self.assertTrue(load_done.wait(timeout=5.0))
            self.assertTrue(save_done.wait(timeout=5.0))
        finally:
            t_read.join(timeout=5.0)
            t_write.join(timeout=5.0)
        self.assertFalse(t_read.is_alive())
        self.assertFalse(t_write.is_alive())
        self.assertEqual(lock_errors, [])
        self.assertEqual(len(loaded_under_lock), 1)
        locked_accounts = loaded_under_lock[0].get("accounts")
        if not isinstance(locked_accounts, dict):
            self.fail(f"Expected dict 'accounts' under lock, got {type(locked_accounts).__name__}")
        self.assertIn("acc_seed", locked_accounts)

        # 2. Stress concurrent writers + readers simultaneously without truncated reads or lost updates
        num_writers = 6
        writes_per_writer = 10
        num_readers = 6
        start_barrier = threading.Barrier(num_writers + num_readers)
        writers_done = threading.Event()
        writer_errors: list[BaseException] = []
        reader_errors: list[BaseException] = []
        read_counts: list[int] = [0] * num_readers

        def writer_worker(writer_id: int) -> None:
            try:
                w_client = QuotaClient(cache_dir=self.cache_dir)
                start_barrier.wait(timeout=5.0)
                for step in range(writes_per_writer):
                    w_client.save_cache(
                        {
                            "accounts": {
                                f"writer_{writer_id}": {
                                    "gemini": {
                                        "quota": 10 + step,
                                        "reset_time": 1700001000 + step,
                                    }
                                }
                            }
                        },
                        merge=True,
                    )
            except BaseException as exc:
                writer_errors.append(exc)

        def reader_worker(reader_id: int) -> None:
            try:
                r_client = QuotaClient(cache_dir=self.cache_dir)
                start_barrier.wait(timeout=5.0)
                while not writers_done.is_set() or read_counts[reader_id] < 10:
                    snapshot = r_client.load_cache()
                    self.assertIsInstance(snapshot, dict)
                    accounts = snapshot.get("accounts")
                    if not isinstance(accounts, dict):
                        self.fail(f"Expected dict 'accounts' in cache snapshot, got {type(accounts).__name__}")
                    self.assertIn("acc_seed", accounts)
                    self.assertIn("acc_lock_test", accounts)
                    for acc_entry in accounts.values():
                        self.assertIsInstance(acc_entry, dict)
                        self.assertIn("gemini", acc_entry)
                        self.assertNotIn("claude", acc_entry)
                    read_counts[reader_id] += 1
            except BaseException as exc:
                reader_errors.append(exc)

        writers: list[threading.Thread] = [
            threading.Thread(target=writer_worker, args=(i,)) for i in range(num_writers)
        ]
        readers: list[threading.Thread] = [
            threading.Thread(target=reader_worker, args=(i,)) for i in range(num_readers)
        ]
        try:
            for t in writers + readers:
                t.start()
            for t in writers:
                t.join(timeout=15.0)
        finally:
            writers_done.set()
            for t in writers + readers:
                t.join(timeout=15.0)

        for t in writers + readers:
            self.assertFalse(t.is_alive())
        self.assertEqual(writer_errors, [])
        self.assertEqual(reader_errors, [])
        self.assertTrue(all(count >= 10 for count in read_counts))

        final_cache = self.client.load_cache()
        final_accounts = final_cache.get("accounts", {})
        self.assertIn("acc_seed", final_accounts)
        self.assertIn("acc_lock_test", final_accounts)
        for i in range(num_writers):
            w_key = f"writer_{i}"
            self.assertIn(w_key, final_accounts)
            self.assertEqual(final_accounts[w_key]["gemini"]["quota"], 10 + writes_per_writer - 1)

        self.assertEqual(list(self.cache_dir.glob("*.tmp")), [])
        raw_disk = json.loads(self.client.cache_file.read_text(encoding="utf-8"))
        self.assertEqual(raw_disk, final_cache)

        # 3. Concurrent readers and writers starting from a corrupted cache file
        self.client.cache_file.write_bytes(b"\xff\xfe\x00corrupt-concurrent")
        rec_barrier = threading.Barrier(4)
        rec_done = threading.Event()
        rec_errors: list[BaseException] = []
        rec_reads: list[int] = [0, 0]

        def rec_writer(idx: int) -> None:
            try:
                wc = QuotaClient(cache_dir=self.cache_dir)
                rec_barrier.wait(timeout=5.0)
                for step in range(5):
                    wc.save_cache(
                        {"accounts": {f"rec_{idx}": {"gemini": {"quota": 50 + step, "reset_time": 1700002000}}}},
                        merge=True,
                    )
            except BaseException as exc:
                rec_errors.append(exc)

        def rec_reader(idx: int) -> None:
            try:
                rc = QuotaClient(cache_dir=self.cache_dir)
                rec_barrier.wait(timeout=5.0)
                while not rec_done.is_set() or rec_reads[idx] < 5:
                    snap = rc.load_cache()
                    self.assertIsInstance(snap, dict)
                    if snap:
                        self.assertIsInstance(snap.get("accounts"), dict)
                    rec_reads[idx] += 1
            except BaseException as exc:
                rec_errors.append(exc)

        rec_writers = [threading.Thread(target=rec_writer, args=(i,)) for i in range(2)]
        rec_readers = [threading.Thread(target=rec_reader, args=(i,)) for i in range(2)]
        try:
            for t in rec_writers + rec_readers:
                t.start()
            for t in rec_writers:
                t.join(timeout=10.0)
        finally:
            rec_done.set()
            for t in rec_writers + rec_readers:
                t.join(timeout=10.0)
        for t in rec_writers + rec_readers:
            self.assertFalse(t.is_alive())
        self.assertEqual(rec_errors, [])
        self.assertTrue(all(c >= 5 for c in rec_reads))
        recovered_final = self.client.load_cache()
        self.assertIn("rec_0", recovered_final.get("accounts", {}))
        self.assertIn("rec_1", recovered_final.get("accounts", {}))
        self.assertEqual(list(self.cache_dir.glob("*.tmp")), [])


class TestStandaloneTelemetryHelpers(unittest.TestCase):
    def test_sort_accounts_by_quota_gemini(self):
        accounts = [
            {"name": "b", "quota": {"gemini": {"quota": 50, "reset_time": 1000}}},
            {"name": "a", "quota": {"gemini": {"quota": 90, "reset_time": 2000}}},
            {"name": "c", "quota": {"gemini": {"quota": 50, "reset_time": 500}}},
        ]
        sorted_accs = sort_accounts_by_quota(accounts)
        self.assertEqual([a["name"] for a in sorted_accs], ["a", "c", "b"])

    def test_sort_accounts_by_quota_custom_model(self):
        accounts = [
            {"name": "acc1", "quota": {"gemini": {"quota": 30, "reset_time": 1000}}},
            {"name": "acc2", "quota": {"gemini": {"quota": 80, "reset_time": 1000}}},
        ]
        sorted_accs = sort_accounts_by_quota(accounts, target_model="gemini-3.8-flash")
        self.assertEqual([a["name"] for a in sorted_accs], ["acc2", "acc1"])

    def test_fetch_account_quota_and_all_accounts(self):
        mock_engine = MagicMock()
        mock_engine.get_account_tokens.return_value = {
            "access_token": "fake_token",
            "refresh_token": "fake_refresh",
        }
        mock_client = MagicMock()
        mock_client.fetch_quota.return_value = {
            "gemini": {"quota": 95, "reset_time": 1700000000, "cached": False, "buckets": {}}
        }

        name, q = fetch_account_quota(mock_engine, "acc1", client=mock_client)
        self.assertEqual(name, "acc1")
        self.assertEqual(q["gemini"]["quota"], 95)

        all_q = fetch_all_accounts_quota(mock_engine, [{"name": "acc1"}, {"name": "acc2"}], client=mock_client)
        self.assertIn("acc1", all_q)
        self.assertIn("acc2", all_q)

    def test_run_quota_pipeline(self):
        mock_engine = MagicMock()
        mock_engine.get_account_tokens.return_value = {"access_token": "fake_token"}
        mock_client = MagicMock()
        mock_client.load_cache.return_value = {}
        mock_client.fetch_quota.return_value = {
            "gemini": {"quota": 85, "reset_time": 1700000000, "cached": False, "buckets": {}}
        }

        data = {"accounts": [{"name": "acc1"}, {"name": "acc2"}]}
        res = run_quota_pipeline(mock_engine, data, client=mock_client)
        self.assertEqual(len(res["accounts"]), 2)
        mock_client.save_cache.assert_called_once()

    def test_run_quota_pipeline_strips_claude_quota_and_retains_gemini(self):
        """[QUOTA-GEMINI-EDGE-001] run_quota_pipeline strictly retains Gemini and excises Claude keys."""
        mock_engine = MagicMock()
        mock_engine.get_account_tokens.side_effect = lambda name: {
            "acc_claude": {"access_token": "token_claude"},
            "acc_gemini": {"access_token": "token_gemini"},
            "acc_hybrid": {"access_token": "token_hybrid"},
        }.get(name)
        mock_client = MagicMock()
        mock_client.load_cache.return_value = {}

        def mock_fetch(tok, refresh_token=None, on_refresh=None):
            if tok == "token_claude":
                return {
                    "claude": {"quota": 80, "reset_time": 1700001000, "cached": False, "buckets": {}}
                }
            elif tok == "token_gemini":
                return {
                    "gemini": {"quota": 90, "reset_time": 1700002000, "cached": False, "buckets": {}}
                }
            elif tok == "token_hybrid":
                return {
                    "gemini": {"quota": 30, "reset_time": 1700003000, "cached": False, "buckets": {}},
                    "claude": {"quota": 95, "reset_time": 1700003000, "cached": False, "buckets": {}},
                }
            return {}

        mock_client.fetch_quota.side_effect = mock_fetch

        data = {"accounts": [{"name": "acc_claude"}, {"name": "acc_gemini"}, {"name": "acc_hybrid"}]}
        res = run_quota_pipeline(mock_engine, data, client=mock_client)

        # Verify save_cache was called with Gemini-bearing quotas; pure Claude is discarded
        self.assertTrue(mock_client.save_cache.called)
        saved_cache = mock_client.save_cache.call_args[0][0]
        self.assertNotIn("acc_claude", saved_cache["accounts"])
        self.assertIn("acc_gemini", saved_cache["accounts"])
        self.assertIn("acc_hybrid", saved_cache["accounts"])

        acc_map = {a["name"]: a for a in res["accounts"]}
        # acc_claude lacks gemini, marked Unreachable
        self.assertEqual(acc_map["acc_claude"]["quota"].get("error"), "Unreachable")

        # acc_hybrid must strictly retain gemini without repopulating claude
        self.assertIn("gemini", acc_map["acc_hybrid"]["quota"])
        self.assertNotIn("claude", acc_map["acc_hybrid"]["quota"])

        # Sorting by gemini model must place acc_gemini (90%) before others
        sorted_by_gemini = sort_accounts_by_quota(res["accounts"], target_model="gemini")
        gemini_order = [a["name"] for a in sorted_by_gemini]
        self.assertEqual(gemini_order[0], "acc_gemini")

    def test_run_quota_pipeline_claude_cache_ignored(self):
        """[QUOTA-GEMINI-EDGE-001] run_quota_pipeline does not fall back to legacy cached Claude when live fetch fails."""
        mock_engine = MagicMock()
        mock_engine.get_account_tokens.return_value = {"access_token": "fake_token"}
        mock_client = MagicMock()
        mock_client.load_cache.return_value = {
            "timestamp": 1700000000,
            "accounts": {
                "acc_claude": {
                    "claude": {"quota": 75, "reset_time": 1700001000, "cached": False, "buckets": {}}
                }
            },
        }
        mock_client.fetch_quota.return_value = None

        data = {"accounts": [{"name": "acc_claude"}]}
        res = run_quota_pipeline(mock_engine, data, client=mock_client)
        acc_map = {a["name"]: a for a in res["accounts"]}

        # Cached Claude must not be used as fallback; account marked Unreachable
        self.assertEqual(acc_map["acc_claude"]["quota"]["error"], "Unreachable")
        self.assertIsNone(acc_map["acc_claude"]["quota"]["gemini"])

    def test_run_quota_pipeline_partial_live_excises_claude_cache(self):
        """[QUOTA-GEMINI-EDGE-001] run_quota_pipeline retains live Gemini and ignores legacy cached Claude."""
        mock_engine = MagicMock()
        mock_engine.get_account_tokens.return_value = {"access_token": "token_partial"}
        mock_client = MagicMock()
        mock_client.load_cache.return_value = {
            "timestamp": 1700000000,
            "accounts": {
                "acc_partial": {
                    "claude": {"quota": 65, "reset_time": 1700002000, "cached": False, "buckets": {}}
                }
            },
        }
        mock_client.fetch_quota.return_value = {
            "gemini": {"quota": 90, "reset_time": 1700003000, "cached": False, "buckets": {}}
        }

        data = {"accounts": [{"name": "acc_partial"}]}
        res = run_quota_pipeline(mock_engine, data, client=mock_client)
        acc = res["accounts"][0]

        self.assertIn("gemini", acc["quota"])
        self.assertNotIn("claude", acc["quota"])
        self.assertEqual(acc["quota"]["gemini"]["quota"], 90)
        self.assertFalse(acc["quota"]["gemini"]["cached"])

    def test_run_quota_pipeline_unreachable_symmetric_model_schema(self):
        """run_quota_pipeline provides both gemini and claude keys when account is unreachable and uncached."""
        mock_engine = MagicMock()
        mock_engine.get_account_tokens.return_value = {"access_token": "token_err"}
        mock_client = MagicMock()
        mock_client.load_cache.return_value = {}
        mock_client.fetch_quota.return_value = None

        data = {"accounts": [{"name": "acc_down"}]}
        res = run_quota_pipeline(mock_engine, data, client=mock_client)
        acc = res["accounts"][0]

        self.assertEqual(acc["quota"]["error"], "Unreachable")
        self.assertIn("gemini", acc["quota"])
        self.assertIn("claude", acc["quota"])
        self.assertIsNone(acc["quota"]["gemini"])
        self.assertIsNone(acc["quota"]["claude"])


class TestValidationRequiredAuthGateAndPipeline(unittest.TestCase):
    """[AUTH-GATE-VERIFY-* / VERIFY-CLI-*] Pre-flight auth probe and quota pipeline VALIDATION_REQUIRED behavior."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.temp_dir.name)
        self.vault_dir = self.base_path / ".antigravity-vault"
        self.gemini_dir = self.base_path / ".gemini"
        self.legacy_root = self.base_path / ".agy-cli-manager"
        self.proc_dir = self.base_path / "proc"
        self.vault_dir.mkdir(parents=True, mode=0o700)
        self.gemini_dir.mkdir(parents=True, mode=0o700)
        self.legacy_root.mkdir(parents=True, mode=0o700)
        self.proc_dir.mkdir(parents=True, mode=0o700)

        from agy_switcher.vault import AgySwitchEngine

        self.engine = AgySwitchEngine(
            vault_dir=self.vault_dir,
            gemini_dir=self.gemini_dir,
            legacy_root=self.legacy_root,
            proc_dir=self.proc_dir,
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _write_account_token(
        self,
        alias: str,
        *,
        email: str | None = None,
        access_token: str = "ya29.acc_tok",
        refresh_token: str = "rt-valid",
        expiry: str = "2026-12-31T00:00:00Z",
    ) -> Path:
        acc_dir = self.engine.accounts_dir / alias
        acc_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        token_path = acc_dir / "token.json"
        payload: dict[str, object] = {
            "token": {
                "access_token": access_token,
                "refresh_token": refresh_token,
                "token_type": "Bearer",
                "expiry": expiry,
            },
            "auth_method": "oauth",
        }
        if email is not None:
            payload["id_token_email"] = email
        token_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return token_path

    @staticmethod
    def _make_http_error(
        url: str,
        code: int,
        reason: str,
        body: bytes,
    ) -> urllib.error.HTTPError:
        from email.message import Message

        return urllib.error.HTTPError(
            url,
            code,
            reason,
            Message(),
            io.BytesIO(body),
        )

    @staticmethod
    def _make_validation_403(
        url: str,
        validation_url: str | None = None,
    ) -> urllib.error.HTTPError:
        metadata: dict[str, str] = {}
        if validation_url is not None:
            metadata["validation_url"] = validation_url
        body = json.dumps(
            {
                "error": {
                    "code": 403,
                    "details": [
                        {
                            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                            "reason": "VALIDATION_REQUIRED",
                            "metadata": metadata,
                        }
                    ],
                }
            }
        ).encode("utf-8")
        return TestValidationRequiredAuthGateAndPipeline._make_http_error(
            url,
            403,
            "Forbidden",
            body,
        )

    @staticmethod
    def _make_json_response(payload: dict[str, object]) -> MagicMock:
        raw = json.dumps(payload).encode("utf-8")
        resp = MagicMock()
        resp.read.return_value = raw
        resp.__enter__ = MagicMock(return_value=resp)
        resp.__exit__ = MagicMock(return_value=False)
        return resp

    def test_auth_gate_verify_001_initial_403_validation_required_skips_refresh_and_returns_targeted_url(self) -> None:
        """[AUTH-GATE-VERIFY-001] Initial 403 VALIDATION_REQUIRED skips refresh_access_token and returns normalized validation_url."""
        self._write_account_token(
            "verify-acc",
            email="verify@example.com",
            access_token="ya29.verify_tok",
            refresh_token="rt-valid",
        )
        client = QuotaClient(timeout=0.5, engine=self.engine)
        raw_url = "https://accounts.google.com/signin/continue?plt=GatePlt1&authuser"

        with self.subTest("allowlisted_validation_url"):
            err_403 = self._make_validation_403(client.quota_endpoint, validation_url=raw_url)
            with (
                patch.object(client, "refresh_access_token", wraps=client.refresh_access_token) as spy_refresh,
                patch("urllib.request.urlopen", side_effect=err_403),
                patch("sys.stderr", io.StringIO()),
            ):
                verdict = probe_account_auth(self.engine, "verify-acc", client=client)

            self.assertEqual(spy_refresh.call_count, 0)
            self.assertFalse(verdict["ok"])
            self.assertEqual(verdict["account"], "verify-acc")
            self.assertIn("VALIDATION_REQUIRED", verdict.get("error", ""))
            self.assertEqual(verdict.get("error_type"), "auth")
            self.assertEqual(verdict.get("error_reason"), "VALIDATION_REQUIRED")
            self.assertFalse(verdict["refreshed"])
            self.assertFalse(verdict["fail_open"])
            self.assertEqual(
                verdict.get("validation_url"),
                "https://accounts.google.com/signin/continue?plt=GatePlt1&authuser=verify%40example.com",
            )

        with self.subTest("absent_or_rejected_validation_url_omitted"):
            for bad_url in (None, "https://evil.example.com/phish"):
                err_403_bad = self._make_validation_403(client.quota_endpoint, validation_url=bad_url)
                with (
                    patch.object(client, "refresh_access_token", wraps=client.refresh_access_token) as spy_refresh,
                    patch("urllib.request.urlopen", side_effect=err_403_bad),
                    patch("sys.stderr", io.StringIO()),
                ):
                    verdict_bad = probe_account_auth(self.engine, "verify-acc", client=client)

                self.assertEqual(spy_refresh.call_count, 0)
                self.assertFalse(verdict_bad["ok"])
                self.assertEqual(verdict_bad.get("error_type"), "auth")
                self.assertEqual(verdict_bad.get("error_reason"), "VALIDATION_REQUIRED")
                self.assertFalse(verdict_bad["refreshed"])
                self.assertFalse(verdict_bad["fail_open"])
                self.assertNotIn("validation_url", verdict_bad)

    def test_auth_gate_verify_edge_001_post_401_refresh_403_validation_required_persists_token_and_fails_closed(self) -> None:
        """[AUTH-GATE-VERIFY-EDGE-001] 401 -> 1x refresh -> 403 VALIDATION_REQUIRED persists refreshed token and fails closed."""
        token_path = self._write_account_token(
            "stale-verify",
            email="stale@example.com",
            access_token="ya29.stale_tok",
            refresh_token="rt-valid",
        )
        client = QuotaClient(timeout=0.5, engine=self.engine)
        err_401 = self._make_http_error(client.quota_endpoint, 401, "Unauthorized", b'{"error":"invalid_token"}')
        refresh_resp = self._make_json_response({"access_token": "ya29.refreshed_tok", "expires_in": 3600})
        err_403 = self._make_validation_403(
            client.quota_endpoint,
            validation_url="https://accounts.google.com/signin/continue?plt=RetryPlt1&authuser",
        )

        with (
            patch.object(client, "refresh_access_token", wraps=client.refresh_access_token) as spy_refresh,
            patch("urllib.request.urlopen", side_effect=[err_401, refresh_resp, err_403]),
            patch("sys.stderr", io.StringIO()),
        ):
            verdict = probe_account_auth(self.engine, "stale-verify", client=client)

        self.assertEqual(spy_refresh.call_count, 1)
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["account"], "stale-verify")
        self.assertIn("VALIDATION_REQUIRED", verdict.get("error", ""))
        self.assertEqual(verdict.get("error_type"), "auth")
        self.assertEqual(verdict.get("error_reason"), "VALIDATION_REQUIRED")
        self.assertTrue(verdict["refreshed"])
        self.assertFalse(verdict["fail_open"])
        self.assertEqual(
            verdict.get("validation_url"),
            "https://accounts.google.com/signin/continue?plt=RetryPlt1&authuser=stale%40example.com",
        )

        persisted = json.loads(token_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["token"]["access_token"], "ya29.refreshed_tok")

        with self.subTest("post_refresh_absent_or_rejected_url_omitted"):
            for bad_url in (None, "https://evil.example.com/phish"):
                err_401_sub = self._make_http_error(
                    client.quota_endpoint, 401, "Unauthorized", b'{"error":"invalid_token"}'
                )
                refresh_resp_sub = self._make_json_response({"access_token": "ya29.refreshed_tok2", "expires_in": 3600})
                err_403_sub = self._make_validation_403(client.quota_endpoint, validation_url=bad_url)
                with (
                    patch.object(client, "refresh_access_token", wraps=client.refresh_access_token) as spy_sub,
                    patch("urllib.request.urlopen", side_effect=[err_401_sub, refresh_resp_sub, err_403_sub]),
                    patch("sys.stderr", io.StringIO()),
                ):
                    verdict_sub = probe_account_auth(self.engine, "stale-verify", client=client)

                self.assertEqual(spy_sub.call_count, 1)
                self.assertFalse(verdict_sub["ok"])
                self.assertEqual(verdict_sub.get("error_type"), "auth")
                self.assertEqual(verdict_sub.get("error_reason"), "VALIDATION_REQUIRED")
                self.assertTrue(verdict_sub["refreshed"])
                self.assertFalse(verdict_sub["fail_open"])
                self.assertNotIn("validation_url", verdict_sub)

    def test_verify_cli_001_run_quota_pipeline_bypasses_cached_fallback_and_never_persists_url(self) -> None:
        """[VERIFY-CLI-001] run_quota_pipeline bypasses (Cached) fallback on VALIDATION_REQUIRED and never persists validation_url."""
        self._write_account_token(
            "blocked-acc",
            email="blocked@example.com",
            access_token="tok-blocked",
            refresh_token="rt-blocked",
        )
        self._write_account_token(
            "untrusted-acc",
            email="untrusted@example.com",
            access_token="tok-untrusted",
            refresh_token="rt-untrusted",
        )
        self._write_account_token(
            "down-acc",
            email="down@example.com",
            access_token="tok-down",
            refresh_token="rt-down",
        )

        client = QuotaClient(timeout=0.5, engine=self.engine)
        client.save_cache(
            {
                "timestamp": 1700000000.0,
                "accounts": {
                    "blocked-acc": {
                        "cached_at": 1700000000.0,
                        "gemini": {"quota": 85, "reset_time": 1700200000, "buckets": {}},
                    },
                    "untrusted-acc": {
                        "cached_at": 1700000000.0,
                        "gemini": {"quota": 75, "reset_time": 1700200000, "buckets": {}},
                    },
                    "down-acc": {
                        "cached_at": 1700000000.0,
                        "gemini": {"quota": 40, "reset_time": 1700200000, "buckets": {}},
                    },
                },
            },
            merge=False,
        )

        def fake_urlopen(req, timeout=None):
            auth_header = req.get_header("Authorization") or ""
            if auth_header == "Bearer tok-blocked":
                raise self._make_validation_403(
                    req.full_url,
                    validation_url="https://accounts.google.com/signin/continue?plt=FreshPlt1&authuser",
                )
            if auth_header == "Bearer tok-untrusted":
                raise self._make_validation_403(
                    req.full_url,
                    validation_url="https://evil.example.com/phish",
                )
            if auth_header == "Bearer tok-down":
                raise self._make_http_error(req.full_url, 503, "Service Unavailable", b"down")
            raise AssertionError(f"Unexpected Authorization header: {auth_header}")

        input_data: dict[str, object] = {
            "active": "down-acc",
            "accounts": [
                {"name": "blocked-acc", "email": "blocked@example.com"},
                {"name": "untrusted-acc", "email": "untrusted@example.com"},
                {"name": "down-acc", "email": "down@example.com"},
            ],
        }
        input_snapshot = json.loads(json.dumps(input_data))

        with patch("urllib.request.urlopen", side_effect=fake_urlopen), patch("sys.stderr", io.StringIO()):
            result = run_quota_pipeline(self.engine, input_data, client=client)

        self.assertEqual(input_data, input_snapshot)

        acc_map = {acc["name"]: acc for acc in result["accounts"]}

        blocked_q = acc_map["blocked-acc"]["quota"]
        self.assertIsNone(blocked_q["gemini"])
        self.assertIsNone(blocked_q["claude"])
        self.assertIn("VALIDATION_REQUIRED", blocked_q["error"])
        self.assertEqual(blocked_q["error_type"], "auth")
        self.assertEqual(blocked_q["error_reason"], "VALIDATION_REQUIRED")
        self.assertEqual(
            blocked_q.get("validation_url"),
            "https://accounts.google.com/signin/continue?plt=FreshPlt1&authuser=blocked%40example.com",
        )

        untrusted_q = acc_map["untrusted-acc"]["quota"]
        self.assertIsNone(untrusted_q["gemini"])
        self.assertIsNone(untrusted_q["claude"])
        self.assertEqual(untrusted_q["error_type"], "auth")
        self.assertEqual(untrusted_q["error_reason"], "VALIDATION_REQUIRED")
        self.assertNotIn("validation_url", untrusted_q)

        down_q = acc_map["down-acc"]["quota"]
        self.assertEqual(down_q["gemini"]["quota"], 40)
        self.assertTrue(down_q["gemini"]["cached"])
        self.assertEqual(down_q["gemini"]["cached_at"], 1700000000.0)

        persisted_raw = Path(client.cache_file).read_text(encoding="utf-8")
        self.assertNotIn("validation_url", persisted_raw)
        self.assertNotIn("FreshPlt1", persisted_raw)

    def test_verify_cli_edge_001_run_quota_pipeline_sorts_healthy_before_verification_blocked_alphabetically(self) -> None:
        """[VERIFY-CLI-EDGE-001] run_quota_pipeline sorts healthy accounts first and verification-blocked accounts alphabetically."""
        self._write_account_token(
            "verify-b",
            email="verify-b@example.com",
            access_token="tok-verify-b",
            refresh_token="rt-b",
        )
        self._write_account_token(
            "healthy",
            email="healthy@example.com",
            access_token="tok-healthy",
            refresh_token="rt-h",
        )
        self._write_account_token(
            "verify-a",
            email="verify-a@example.com",
            access_token="tok-verify-a",
            refresh_token="rt-a",
        )

        client = QuotaClient(timeout=0.5, engine=self.engine)
        healthy_payload: dict[str, object] = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {
                            "bucketId": "five_hour",
                            "remainingFraction": 0.8,
                            "resetTime": "2026-12-01T12:00:00Z",
                        }
                    ],
                }
            ]
        }

        def fake_urlopen(req, timeout=None):
            auth_header = req.get_header("Authorization") or ""
            if auth_header == "Bearer tok-healthy":
                return self._make_json_response(healthy_payload)
            if auth_header == "Bearer tok-verify-a":
                raise self._make_validation_403(
                    req.full_url,
                    validation_url="https://accounts.google.com/signin/continue?plt=A&authuser",
                )
            if auth_header == "Bearer tok-verify-b":
                raise self._make_validation_403(
                    req.full_url,
                    validation_url="https://accounts.google.com/signin/continue?plt=B&authuser",
                )
            raise AssertionError(f"Unexpected Authorization header: {auth_header}")

        input_data: dict[str, object] = {
            "active": "verify-b",
            "accounts": [
                {"name": "verify-b", "email": "verify-b@example.com"},
                {"name": "healthy", "email": "healthy@example.com"},
                {"name": "verify-a", "email": "verify-a@example.com"},
            ],
        }

        with patch("urllib.request.urlopen", side_effect=fake_urlopen), patch("sys.stderr", io.StringIO()):
            result = run_quota_pipeline(self.engine, input_data, client=client)

        self.assertEqual([a["name"] for a in result["accounts"]], ["healthy", "verify-a", "verify-b"])

        by_name = {a["name"]: a for a in result["accounts"]}
        self.assertEqual(by_name["healthy"]["quota"]["gemini"]["quota"], 80)
        self.assertFalse(by_name["healthy"]["quota"]["gemini"]["cached"])

        self.assertEqual(by_name["verify-a"]["quota"]["error_reason"], "VALIDATION_REQUIRED")
        self.assertEqual(
            by_name["verify-a"]["quota"]["validation_url"],
            "https://accounts.google.com/signin/continue?plt=A&authuser=verify-a%40example.com",
        )
        self.assertEqual(by_name["verify-b"]["quota"]["error_reason"], "VALIDATION_REQUIRED")
        self.assertEqual(
            by_name["verify-b"]["quota"]["validation_url"],
            "https://accounts.google.com/signin/continue?plt=B&authuser=verify-b%40example.com",
        )

        persisted_cache = client.load_cache()
        self.assertIn("healthy", persisted_cache.get("accounts", {}))
        self.assertNotIn("verify-a", persisted_cache.get("accounts", {}))
        self.assertNotIn("verify-b", persisted_cache.get("accounts", {}))

    def test_auth_gate_verify_missing_refresh_token_and_jwt_identity(self) -> None:
        """probe_account_auth preserves VALIDATION_REQUIRED when refresh_token is empty/missing and binds JWT email."""
        import base64

        header_b64 = base64.urlsafe_b64encode(b'{"alg":"none"}').decode("ascii").rstrip("=")
        payload_b64 = base64.urlsafe_b64encode(b'{"email":"jwt-verify@example.com"}').decode("ascii").rstrip("=")
        fake_jwt = f"{header_b64}.{payload_b64}.sig"

        for alias, refresh_tok, id_token in (
            ("no-rt-empty", "", fake_jwt),
            ("no-rt-spaces", "   ", None),
        ):
            acc_dir = self.engine.accounts_dir / alias
            acc_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            token_doc: dict[str, object] = {
                "token": {
                    "access_token": "ya29.no_rt_tok",
                    "refresh_token": refresh_tok,
                    "token_type": "Bearer",
                    "expiry": "2026-12-31T00:00:00Z",
                },
                "auth_method": "oauth",
            }
            if id_token is not None:
                token_doc["id_token"] = id_token
            (acc_dir / "token.json").write_text(json.dumps(token_doc, indent=2), encoding="utf-8")

        client = QuotaClient(timeout=0.5, engine=self.engine)
        raw_url = "https://accounts.google.com/signin/continue?plt=NoRtPlt1&authuser"

        with self.subTest("empty_refresh_token_with_jwt_email"):
            err_403 = self._make_validation_403(client.quota_endpoint, validation_url=raw_url)
            with (
                patch.object(client, "refresh_access_token", wraps=client.refresh_access_token) as spy_refresh,
                patch("urllib.request.urlopen", side_effect=err_403),
                patch("sys.stderr", io.StringIO()),
            ):
                verdict = probe_account_auth(self.engine, "no-rt-empty", client=client)

            self.assertEqual(spy_refresh.call_count, 0)
            self.assertFalse(verdict["ok"])
            self.assertEqual(verdict.get("error_type"), "auth")
            self.assertEqual(verdict.get("error_reason"), "VALIDATION_REQUIRED")
            self.assertFalse(verdict["refreshed"])
            self.assertFalse(verdict["fail_open"])
            self.assertEqual(
                verdict.get("validation_url"),
                "https://accounts.google.com/signin/continue?plt=NoRtPlt1&authuser=jwt-verify%40example.com",
            )

        with self.subTest("missing_email_and_rejected_url_with_empty_refresh_token"):
            err_403_allow = self._make_validation_403(client.quota_endpoint, validation_url=raw_url)
            with (
                patch.object(client, "refresh_access_token", wraps=client.refresh_access_token) as spy_refresh,
                patch("urllib.request.urlopen", side_effect=err_403_allow),
                patch("sys.stderr", io.StringIO()),
            ):
                verdict_no_email = probe_account_auth(self.engine, "no-rt-spaces", client=client)
            self.assertEqual(spy_refresh.call_count, 0)
            self.assertEqual(verdict_no_email.get("error_reason"), "VALIDATION_REQUIRED")
            self.assertEqual(verdict_no_email.get("validation_url"), raw_url)

            err_403_bad = self._make_validation_403(
                client.quota_endpoint,
                validation_url="https://evil.example.com/phish",
            )
            with (
                patch.object(client, "refresh_access_token", wraps=client.refresh_access_token) as spy_refresh2,
                patch("urllib.request.urlopen", side_effect=err_403_bad),
                patch("sys.stderr", io.StringIO()),
            ):
                verdict_bad = probe_account_auth(self.engine, "no-rt-spaces", client=client)
            self.assertEqual(spy_refresh2.call_count, 0)
            self.assertEqual(verdict_bad.get("error_reason"), "VALIDATION_REQUIRED")
            self.assertFalse(verdict_bad["fail_open"])
            self.assertNotIn("validation_url", verdict_bad)

    def test_verify_cli_mixed_healthy_cache_write_and_untrusted_payloads_omit_validation_url(self) -> None:
        """run_quota_pipeline keeps cache clean when healthy accounts write cache alongside VALIDATION_REQUIRED and drops unsafe URLs."""
        self._write_account_token(
            "healthy-acc",
            email="healthy@example.com",
            access_token="tok-healthy",
            refresh_token="rt-healthy",
        )
        self._write_account_token(
            "blocked-acc",
            email="blocked@example.com",
            access_token="tok-blocked",
            refresh_token="rt-blocked",
        )

        client = QuotaClient(timeout=0.5, engine=self.engine)
        client.save_cache(
            {
                "timestamp": 1700000000.0,
                "accounts": {
                    "blocked-acc": {
                        "cached_at": 1700000000.0,
                        "gemini": {"quota": 85, "reset_time": 1700200000, "buckets": {}},
                    },
                },
            },
            merge=False,
        )

        healthy_payload: dict[str, object] = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {
                            "bucketId": "five_hour",
                            "remainingFraction": 0.9,
                            "resetTime": "2026-12-01T12:00:00Z",
                        }
                    ],
                }
            ]
        }

        def fake_urlopen(req, timeout=None):
            auth_header = req.get_header("Authorization") or ""
            if auth_header == "Bearer tok-healthy":
                return self._make_json_response(healthy_payload)
            if auth_header == "Bearer tok-blocked":
                raise self._make_validation_403(
                    req.full_url,
                    validation_url="https://accounts.google.com/signin/continue?plt=MixPlt1&authuser",
                )
            raise AssertionError(f"Unexpected Authorization header: {auth_header}")

        input_data: dict[str, object] = {
            "active": "blocked-acc",
            "accounts": [
                {"name": "blocked-acc", "email": "blocked@example.com", "quota": {"gemini": {"quota": 85}}},
                {"name": "healthy-acc", "email": "healthy@example.com"},
            ],
        }
        input_snapshot = json.loads(json.dumps(input_data))

        with patch("urllib.request.urlopen", side_effect=fake_urlopen), patch("sys.stderr", io.StringIO()):
            result = run_quota_pipeline(self.engine, input_data, client=client)

        self.assertEqual(input_data, input_snapshot)
        by_name = {a["name"]: a for a in result["accounts"]}
        self.assertEqual(by_name["healthy-acc"]["quota"]["gemini"]["quota"], 90)
        self.assertEqual(by_name["blocked-acc"]["quota"]["error_reason"], "VALIDATION_REQUIRED")
        self.assertEqual(
            by_name["blocked-acc"]["quota"]["validation_url"],
            "https://accounts.google.com/signin/continue?plt=MixPlt1&authuser=blocked%40example.com",
        )

        persisted_raw = Path(client.cache_file).read_text(encoding="utf-8")
        self.assertNotIn("validation_url", persisted_raw)
        self.assertNotIn("MixPlt1", persisted_raw)
        self.assertNotIn("VALIDATION_REQUIRED", persisted_raw)
        persisted = client.load_cache()
        self.assertIn("healthy-acc", persisted.get("accounts", {}))

        with self.subTest("untrusted_non_string_or_missing_url_in_pipeline"):
            self._write_account_token(
                "bad-host",
                email="a@example.com",
                access_token="tok-bad-host",
                refresh_token="rt-bad-host",
            )
            self._write_account_token(
                "non-string",
                email="b@example.com",
                access_token="tok-non-string",
                refresh_token="rt-non-string",
            )
            self._write_account_token(
                "missing-url",
                email="c@example.com",
                access_token="tok-missing-url",
                refresh_token="rt-missing-url",
            )
            non_string_body = json.dumps(
                {
                    "error": {
                        "code": 403,
                        "details": [
                            {
                                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                                "reason": "VALIDATION_REQUIRED",
                                "metadata": {"validation_url": 12345},
                            }
                        ],
                    }
                }
            ).encode("utf-8")

            def fake_untrusted_urlopen(req, timeout=None):
                auth_header = req.get_header("Authorization") or ""
                if auth_header == "Bearer tok-bad-host":
                    raise self._make_validation_403(
                        req.full_url,
                        validation_url="https://evil.example.com/phish",
                    )
                if auth_header == "Bearer tok-non-string":
                    raise self._make_http_error(req.full_url, 403, "Forbidden", non_string_body)
                if auth_header == "Bearer tok-missing-url":
                    raise self._make_validation_403(req.full_url, validation_url=None)
                raise AssertionError(f"Unexpected Authorization header: {auth_header}")

            payload_data = {
                "accounts": [
                    {"name": "bad-host", "email": "a@example.com"},
                    {"name": "non-string", "email": "b@example.com"},
                    {"name": "missing-url", "email": "c@example.com"},
                ]
            }
            with patch("urllib.request.urlopen", side_effect=fake_untrusted_urlopen), patch(
                "sys.stderr", io.StringIO()
            ):
                out = run_quota_pipeline(self.engine, payload_data, client=client)
            out_map = {a["name"]: a["quota"] for a in out["accounts"]}
            for alias in ("bad-host", "non-string", "missing-url"):
                self.assertIsNone(out_map[alias]["gemini"])
                self.assertIsNone(out_map[alias]["claude"])
                self.assertEqual(out_map[alias]["error_type"], "auth")
                self.assertEqual(out_map[alias]["error_reason"], "VALIDATION_REQUIRED")
                self.assertNotIn("validation_url", out_map[alias])
            self.assertIn("VALIDATION_REQUIRED", out_map["missing-url"]["error"])


if __name__ == "__main__":
    unittest.main()

