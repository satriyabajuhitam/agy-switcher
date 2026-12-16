"""Tests for Fast Quota Telemetry Client."""

import io
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from agy_switch import (
    AUTH_PHRASES,
    DEFAULT_CLOUDCODE_ENDPOINT,
    DEFAULT_FALLBACK_CLOUDCODE_ENDPOINT,
    DEFAULT_FALLBACK_QUOTA_ENDPOINT,
    DEFAULT_QUOTA_ENDPOINT,
    QUOTA_SUMMARY_PATH,
    QuotaClient,
    _is_auth_error,
    _is_network_error,
    fetch_account_quota,
    fetch_all_accounts_quota,
    resolve_quota_endpoint,
)
from agy_switcher.telemetry import (
    DEFAULT_QUOTA_USER_AGENT,
    probe_account_auth,
    resolve_fallback_quota_endpoint,
    resolve_quota_user_agent,
    run_quota_pipeline,
)


class TestQuotaClient(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.TemporaryDirectory()
        self.cache_dir = Path(self.test_dir.name) / "cache"
        self.client = QuotaClient(timeout=0.1, cache_dir=self.cache_dir)
        self.access_token = "ya29.fake_access"
        self.refresh_token = "1//fake_refresh"
        self.mock_quota_resp = {
            "groups": [
                {
                    "group": "Gemini Models",
                    "buckets": [
                        {"bucketId": "five_hour", "remainingFraction": 0.8, "resetTime": "2026-10-05T12:00:00Z"},
                        {"bucketId": "weekly", "remainingFraction": 0.9, "resetTime": "2026-10-10T12:00:00Z"},
                    ]
                }
            ]
        }
        self.expected_parsed_resp = {
            "gemini": {
                "quota": 80,
                "reset_time": 1791201600,
                "cached": False,
                "buckets": {
                    "5h": {"quota": 80, "reset_time": 1791201600},
                    "weekly": {"quota": 90, "reset_time": 1791633600},
                },
            }
        }

    def tearDown(self):
        self.test_dir.cleanup()

    @patch("urllib.request.urlopen")
    def test_fetch_quota_success(self, mock_urlopen):
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(self.mock_quota_resp).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        res = self.client.fetch_quota(self.access_token)
        self.assertEqual(res, self.expected_parsed_resp)

        req_arg = mock_urlopen.call_args[0][0]
        self.assertEqual(req_arg.full_url, self.client.quota_endpoint)
        self.assertEqual(req_arg.headers.get("Authorization"), f"Bearer {self.access_token}")

    @patch("urllib.request.urlopen")
    def test_fetch_quota_success_display_name_schema(self, mock_urlopen):
        # Real CloudCode API returns displayName instead of group
        real_cloudcode_resp = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {"bucketId": "five_hour", "remainingFraction": 0.75, "resetTime": "2026-10-05T12:00:00Z"},
                    ]
                }
            ]
        }
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(real_cloudcode_resp).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        res = self.client.fetch_quota(self.access_token)
        self.assertEqual(
            res,
            {
                "gemini": {
                    "quota": 75,
                    "reset_time": 1791201600,
                    "cached": False,
                    "buckets": {
                        "5h": {"quota": 75, "reset_time": 1791201600},
                    },
                }
            },
        )

    @patch("urllib.request.urlopen")
    def test_fetch_quota_network_error_fails_gracefully(self, mock_urlopen):
        mock_urlopen.side_effect = urllib.error.URLError("Network unreachable")
        res = self.client.fetch_quota(self.access_token)
        self.assertEqual(res, {})

    @patch("urllib.request.urlopen")
    def test_fetch_quota_timeout_fails_gracefully(self, mock_urlopen):
        mock_urlopen.side_effect = TimeoutError("Timed out")
        res = self.client.fetch_quota(self.access_token)
        self.assertEqual(res, {})

    @patch("urllib.request.urlopen")
    def test_fetch_quota_refresh_flow(self, mock_urlopen):
        # Setup mock to return 401 on first call (fetch quota), success on token refresh, success on second fetch quota
        mock_401 = urllib.error.HTTPError(self.client.quota_endpoint, 401, "Unauthorized", {}, None)
        
        mock_refresh_resp = MagicMock()
        mock_refresh_resp.read.return_value = json.dumps({"access_token": "ya29.new_token"}).encode("utf-8")
        mock_refresh_resp.__enter__.return_value = mock_refresh_resp

        mock_quota_success = MagicMock()
        mock_quota_success.read.return_value = json.dumps(self.mock_quota_resp).encode("utf-8")
        mock_quota_success.__enter__.return_value = mock_quota_success

        mock_urlopen.side_effect = [mock_401, mock_refresh_resp, mock_quota_success]

        res = self.client.fetch_quota(self.access_token, refresh_token=self.refresh_token)
        self.assertEqual(res, self.expected_parsed_resp)
        self.assertEqual(mock_urlopen.call_count, 3)

    @patch("urllib.request.urlopen")
    def test_fetch_quota_refresh_fails_gracefully(self, mock_urlopen):
        # Fetch quota -> 401, refresh -> 400 (revoked), should fail gracefully
        mock_401 = urllib.error.HTTPError(self.client.quota_endpoint, 401, "Unauthorized", {}, None)
        mock_400_refresh = urllib.error.HTTPError(self.client.token_endpoint, 400, "Bad Request", {}, None)
        
        mock_urlopen.side_effect = [mock_401, mock_400_refresh]

        res = self.client.fetch_quota(self.access_token, refresh_token=self.refresh_token)
        self.assertEqual(res, {})
        self.assertEqual(mock_urlopen.call_count, 2)

    def test_cache_permissions_and_io(self):
        # Test save
        test_data = {"test_key": "test_val"}
        self.client.save_cache(test_data)
        
        # Verify directory permissions
        self.assertTrue(self.cache_dir.is_dir())
        dir_stat = os.stat(self.cache_dir)
        self.assertEqual(stat.S_IMODE(dir_stat.st_mode), 0o700)

        # Verify file permissions
        cache_file = self.client.cache_file
        self.assertTrue(cache_file.is_file())
        file_stat = os.stat(cache_file)
        self.assertEqual(stat.S_IMODE(file_stat.st_mode), 0o600)

        # Test load
        loaded = self.client.load_cache()
        self.assertEqual(loaded.get("test_key"), "test_val")
        self.assertIn("timestamp", loaded)
        self.assertIsInstance(loaded["timestamp"], float)

    def test_init_with_engine(self):
        engine_mock = MagicMock()
        engine_mock.cache_dir = self.cache_dir
        engine_mock.cache_file = self.cache_dir / "last_known_quota.json"
        
        client = QuotaClient(engine_mock)
        self.assertEqual(client.cache_dir, self.cache_dir)
        self.assertEqual(client.cache_file, engine_mock.cache_file)
        self.assertEqual(client.client_id, "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com")

    def test_parse_quota_response_invalid_inputs(self):
        for invalid_input in [None, {}, "invalid", 123, [], {"groups": []}, {"groups": None}, {"groups": "string"}]:
            res = self.client.parse_quota_response(invalid_input)
            self.assertEqual(res, {})

    def test_parse_quota_response_bucket_normalization(self):
        variations = [
            ("five_hour", "5h"),
            ("five_hours", "5h"),
            ("5h", "5h"),
            ("rolling_5h", "5h"),
            ("weekly", "weekly"),
            ("week", "weekly"),
            ("7d", "weekly"),
            ("custom-limit!", "customlimit"),
        ]
        for raw_id, expected_id in variations:
            payload = {
                "groups": [
                    {
                        "displayName": "Gemini Models",
                        "buckets": [
                            {"bucketId": raw_id, "remainingFraction": 0.8, "resetTime": "2026-10-05T12:00:00Z"}
                        ]
                    }
                ]
            }
            res = self.client.parse_quota_response(payload)
            self.assertIn("gemini", res)
            self.assertIn("buckets", res["gemini"])
            self.assertIn(expected_id, res["gemini"]["buckets"])
            self.assertEqual(res["gemini"]["buckets"][expected_id]["quota"], 80)
            self.assertEqual(res["gemini"]["buckets"][expected_id]["reset_time"], 1791201600)

    def test_parse_quota_response_rounding_and_clamping(self):
        test_cases = [
            (0.796, 80),
            (0.804, 80),
            (0.0, 0),
            (1.0, 100),
            (None, 0),
            (1.5, 100),
            (-0.2, 0),
            ("not_a_number", 0),
        ]
        for frac, expected_quota in test_cases:
            payload = {
                "groups": [
                    {
                        "displayName": "Gemini Models",
                        "buckets": [
                            {"bucketId": "5h", "remainingFraction": frac, "resetTime": "2026-10-05T12:00:00Z"}
                        ]
                    }
                ]
            }
            res = self.client.parse_quota_response(payload)
            self.assertEqual(res["gemini"]["quota"], expected_quota)
            self.assertEqual(res["gemini"]["buckets"]["5h"]["quota"], expected_quota)

    def test_parse_quota_response_deterministic_tie_breaking(self):
        # When 5h and weekly share identical percentages (100%), earliest reset timestamp wins
        payload = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {"bucketId": "weekly", "remainingFraction": 1.0, "resetTime": "2026-10-10T12:00:00Z"},
                        {"bucketId": "5h", "remainingFraction": 1.0, "resetTime": "2026-10-05T12:00:00Z"},
                    ]
                }
            ]
        }
        res = self.client.parse_quota_response(payload)
        self.assertEqual(res["gemini"]["quota"], 100)
        # 5h window (1791201600) is earlier than weekly (1791633600), so 5h must be selected as worst-case reset_time
        self.assertEqual(res["gemini"]["reset_time"], 1791201600)
        self.assertFalse(res["gemini"]["cached"])
        self.assertEqual(res["gemini"]["buckets"]["5h"]["quota"], 100)
        self.assertEqual(res["gemini"]["buckets"]["weekly"]["quota"], 100)

    def test_parse_quota_response_worst_case_selection(self):
        # Case 1: 5h is lower (10% vs 90%)
        payload1 = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {"bucketId": "5h", "remainingFraction": 0.1, "resetTime": "2026-10-05T12:00:00Z"},
                        {"bucketId": "weekly", "remainingFraction": 0.9, "resetTime": "2026-10-10T12:00:00Z"},
                    ]
                }
            ]
        }
        res1 = self.client.parse_quota_response(payload1)
        self.assertEqual(res1["gemini"]["quota"], 10)
        self.assertEqual(res1["gemini"]["reset_time"], 1791201600)

        # Case 2: Weekly is lower (5% vs 100%)
        payload2 = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {"bucketId": "5h", "remainingFraction": 1.0, "resetTime": "2026-10-05T12:00:00Z"},
                        {"bucketId": "weekly", "remainingFraction": 0.05, "resetTime": "2026-10-10T12:00:00Z"},
                    ]
                }
            ]
        }
        res2 = self.client.parse_quota_response(payload2)
        self.assertEqual(res2["gemini"]["quota"], 5)
        self.assertEqual(res2["gemini"]["reset_time"], 1791633600)

    def test_parse_quota_response_claude_ignored(self):
        """[QUOTA-GEMINI-002] parse_quota_response ignores Claude and GPT model groups completely."""
        payload = {
            "groups": [
                {
                    "displayName": "Claude and GPT models",
                    "buckets": [
                        {"bucketId": "5h", "remainingFraction": 0.6, "resetTime": "2026-10-05T12:00:00Z"},
                        {"bucketId": "weekly", "remainingFraction": 0.8, "resetTime": "2026-10-10T12:00:00Z"},
                    ]
                }
            ]
        }
        res = self.client.parse_quota_response(payload)
        self.assertEqual(res, {})
        self.assertNotIn("claude", res)

    def test_parse_quota_response_malformed_reset_time(self):
        payload = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {"bucketId": "5h", "remainingFraction": 0.5, "resetTime": "invalid-timestamp-string"},
                        {"bucketId": "weekly", "remainingFraction": 0.7}
                    ]
                }
            ]
        }
        res = self.client.parse_quota_response(payload)
        self.assertEqual(res["gemini"]["quota"], 50)
        self.assertEqual(res["gemini"]["reset_time"], 0)
        self.assertEqual(res["gemini"]["buckets"]["5h"]["reset_time"], 0)
        self.assertEqual(res["gemini"]["buckets"]["weekly"]["reset_time"], 0)

    def test_parse_quota_response_float_tie_breaking(self):
        # When rounded integer percentages tie (e.g. 5%), raw unrounded float remainingFraction breaks the tie
        payload = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        # Bucket B: 0.054 -> rounds to 5%, earlier reset time
                        {"bucketId": "weekly", "remainingFraction": 0.054, "resetTime": "2026-10-01T12:00:00Z"},
                        # Bucket A: 0.046 -> rounds to 5%, later reset time, but lower raw fraction (worst case)
                        {"bucketId": "5h", "remainingFraction": 0.046, "resetTime": "2026-10-05T12:00:00Z"},
                    ]
                }
            ]
        }
        res = self.client.parse_quota_response(payload)
        self.assertEqual(res["gemini"]["quota"], 5)
        # Raw float 0.046 < 0.054, so 5h (1791201600) must win as worst case despite later resetTime
        self.assertEqual(res["gemini"]["reset_time"], 1791201600)

    def test_save_cache_excludes_error_entries(self):
        # Pre-seed cache with a valid account
        self.client.save_cache({
            "timestamp": 1000.0,
            "accounts": {
                "acc_existing": {"gemini": {"quota": 90, "reset_time": 5000}}
            }
        })

        # Save with merge=True where incoming has a valid account and an error account
        incoming = {
            "timestamp": 2000.0,
            "accounts": {
                "acc_valid": {"gemini": {"quota": 80, "reset_time": 6000}},
                "acc_error": {"error": "Fetch failed"},
            }
        }
        self.client.save_cache(incoming, merge=True)

        loaded = self.client.load_cache()
        self.assertIn("acc_existing", loaded["accounts"])
        self.assertIn("acc_valid", loaded["accounts"])
        self.assertNotIn("acc_error", loaded["accounts"])

    def test_save_cache_auto_generates_root_timestamp_when_absent(self):
        """save_cache guarantees top-level 'timestamp' defaulting to time.time() when absent."""
        fixed_now = 1791200500.0
        with patch("time.time", return_value=fixed_now):
            self.client.save_cache({
                "accounts": {
                    "acc1": {"gemini": {"quota": 80, "reset_time": 5000}}
                }
            })

        loaded = self.client.load_cache()
        self.assertIn("timestamp", loaded)
        self.assertEqual(loaded["timestamp"], fixed_now)
        self.assertIn("acc1", loaded["accounts"])

    def test_save_cache_preserves_provided_root_timestamp(self):
        """save_cache preserves top-level 'timestamp' if explicitly provided."""
        self.client.save_cache({
            "timestamp": 12345.67,
            "accounts": {
                "acc1": {"gemini": {"quota": 80, "reset_time": 5000}}
            }
        })
        loaded = self.client.load_cache()
        self.assertEqual(loaded.get("timestamp"), 12345.67)

    def test_save_cache_preserves_account_level_cached_at(self):
        """save_cache preserves account-level cached_at as epoch float or int."""
        payload = {
            "timestamp": 1791200000.0,
            "accounts": {
                "acc_float": {
                    "cached_at": 1791200100.5,
                    "gemini": {"quota": 85, "reset_time": 5000}
                },
                "acc_int": {
                    "cached_at": 1791200200,
                    "gemini": {"quota": 90, "reset_time": 6000}
                }
            }
        }
        self.client.save_cache(payload)
        loaded = self.client.load_cache()
        self.assertIn("accounts", loaded)
        self.assertEqual(loaded["accounts"]["acc_float"]["cached_at"], 1791200100.5)
        self.assertIsInstance(loaded["accounts"]["acc_float"]["cached_at"], float)
        self.assertEqual(loaded["accounts"]["acc_int"]["cached_at"], 1791200200)
        self.assertIsInstance(loaded["accounts"]["acc_int"]["cached_at"], int)

    def test_save_cache_partial_merge_preserves_standby_and_cached_at(self):
        """save_cache(merge=True) preserves standby accounts and their cached_at when updating single account."""
        # Initial cache with standby and active accounts
        self.client.save_cache({
            "timestamp": 1000.0,
            "accounts": {
                "acc_active": {"cached_at": 1000.0, "gemini": {"quota": 50, "reset_time": 5000}},
                "acc_standby": {"cached_at": 900.0, "gemini": {"quota": 90, "reset_time": 6000}},
            }
        })

        # Single account update for active account with fresh cached_at and no top-level timestamp
        fixed_now = 1500.0
        with patch("time.time", return_value=fixed_now):
            self.client.save_cache({
                "accounts": {
                    "acc_active": {"cached_at": 1500.0, "gemini": {"quota": 85, "reset_time": 5000}}
                }
            }, merge=True)

        loaded = self.client.load_cache()
        self.assertEqual(loaded["timestamp"], fixed_now)
        # Standby account preserved with its original cached_at intact
        self.assertIn("acc_standby", loaded["accounts"])
        self.assertEqual(loaded["accounts"]["acc_standby"]["cached_at"], 900.0)
        self.assertEqual(loaded["accounts"]["acc_standby"]["gemini"]["quota"], 90)
        # Active account updated with fresh cached_at
        self.assertIn("acc_active", loaded["accounts"])
        self.assertEqual(loaded["accounts"]["acc_active"]["cached_at"], 1500.0)
        self.assertEqual(loaded["accounts"]["acc_active"]["gemini"]["quota"], 85)

    def test_save_cache_filters_error_laden_accounts_without_corrupting_valid_cache(self):
        """save_cache excludes error-laden or malformed accounts without corrupting existing valid entries."""
        self.client.save_cache({
            "timestamp": 1000.0,
            "accounts": {
                "acc_valid": {"cached_at": 1000.0, "gemini": {"quota": 75, "reset_time": 5000}},
            }
        })

        incoming = {
            "accounts": {
                "acc_valid": {"error": "Fetch failed"},  # Should not overwrite existing valid acc_valid
                "acc_gem_err": {"gemini": {"error": "Quota error"}},
                "acc_claude_err": {"claude": {"error": "Quota error"}},
                "acc_empty": {},
                "acc_none": None,
                "acc_str": "malformed_string",
                "acc_fresh": {"cached_at": 1200.0, "gemini": {"quota": 95, "reset_time": 6000}},
            }
        }
        self.client.save_cache(incoming, merge=True)

        loaded = self.client.load_cache()
        # Existing valid account kept intact
        self.assertIn("acc_valid", loaded["accounts"])
        self.assertEqual(loaded["accounts"]["acc_valid"]["gemini"]["quota"], 75)
        self.assertEqual(loaded["accounts"]["acc_valid"]["cached_at"], 1000.0)
        # Fresh valid account added
        self.assertIn("acc_fresh", loaded["accounts"])
        self.assertEqual(loaded["accounts"]["acc_fresh"]["gemini"]["quota"], 95)
        # Error-laden accounts filtered out
        for invalid_key in ["acc_gem_err", "acc_claude_err", "acc_empty", "acc_none", "acc_str"]:
            self.assertNotIn(invalid_key, loaded["accounts"])

    def test_save_cache_directory_and_file_permissions_restoration(self):
        """save_cache creates and restores 0700 dir permissions and 0600 file permissions."""
        self.client.save_cache({"accounts": {"acc1": {"gemini": {"quota": 80}}}})
        self.assertEqual(stat.S_IMODE(os.stat(self.cache_dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.client.cache_file).st_mode), 0o600)

        # Deliberately loosen permissions
        os.chmod(self.cache_dir, 0o755)
        os.chmod(self.client.cache_file, 0o644)
        self.assertEqual(stat.S_IMODE(os.stat(self.cache_dir).st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(os.stat(self.client.cache_file).st_mode), 0o644)

        # Save again and verify permissions restored
        self.client.save_cache({"accounts": {"acc1": {"gemini": {"quota": 85}}}})
        self.assertEqual(stat.S_IMODE(os.stat(self.cache_dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.client.cache_file).st_mode), 0o600)

    def test_save_cache_handles_non_dict_data_gracefully(self):
        """save_cache gracefully handles non-dict data without crashing."""
        for invalid_data in [None, "string", [1, 2, 3], 123]:
            self.client.save_cache(invalid_data)  # type: ignore
            loaded = self.client.load_cache()
            self.assertIn("timestamp", loaded)
            self.assertIsInstance(loaded["timestamp"], float)
            self.assertEqual(loaded.get("accounts"), {})

    def test_save_cache_malformed_accounts_field_does_not_corrupt_merge(self):
        """save_cache(merge=True) preserves existing accounts when incoming accounts field is non-dict."""
        self.client.save_cache({
            "timestamp": 1000.0,
            "accounts": {
                "acc_standby": {"cached_at": 950.0, "gemini": {"quota": 80, "reset_time": 5000}}
            }
        })

        for malformed_accounts in [None, "not_a_dict", [1, 2, 3], 123]:
            self.client.save_cache({"accounts": malformed_accounts}, merge=True)  # type: ignore
            loaded = self.client.load_cache()
            self.assertIn("acc_standby", loaded["accounts"])
            self.assertEqual(loaded["accounts"]["acc_standby"]["cached_at"], 950.0)

    def test_save_cache_filters_whitespace_and_empty_account_keys(self):
        """save_cache filters out empty strings or whitespace-only account keys."""
        incoming = {
            "accounts": {
                "": {"gemini": {"quota": 50}},
                "   ": {"gemini": {"quota": 60}},
                "acc_real": {"gemini": {"quota": 70}},
            }
        }
        self.client.save_cache(incoming, merge=False)
        loaded = self.client.load_cache()
        self.assertIn("acc_real", loaded["accounts"])
        self.assertNotIn("", loaded["accounts"])
        self.assertNotIn("   ", loaded["accounts"])

    def test_save_cache_invalid_timestamp_types_fallback_to_time(self):
        """save_cache falls back to time.time() if incoming timestamp is unparseable or non-finite."""
        fixed_now = 1791200999.0
        with patch("time.time", return_value=fixed_now):
            for bad_ts in ["not_a_number", None, float("inf"), float("-inf"), float("nan"), True, False, -100, 0]:
                self.client.save_cache({"timestamp": bad_ts, "accounts": {}})
                loaded = self.client.load_cache()
                self.assertEqual(loaded["timestamp"], fixed_now, f"Failed for bad timestamp: {bad_ts}")

    def test_save_cache_auto_injects_cached_at_when_omitted(self):
        """save_cache automatically injects cached_at equal to root timestamp when omitted by caller."""
        fixed_now = 1791200555.0
        with patch("time.time", return_value=fixed_now):
            self.client.save_cache({
                "accounts": {
                    "acc_no_cached_at": {"gemini": {"quota": 80, "reset_time": 5000}}
                }
            })
        loaded = self.client.load_cache()
        self.assertIn("acc_no_cached_at", loaded["accounts"])
        self.assertEqual(loaded["accounts"]["acc_no_cached_at"]["cached_at"], fixed_now)

    def test_save_cache_rejects_non_dict_model_and_arbitrary_junk_payloads(self):
        """save_cache rejects accounts with non-dict model data (e.g. string errors) or missing quota info."""
        incoming = {
            "accounts": {
                "acc_str_gemini": {"gemini": "500 Internal Server Error"},
                "acc_none_gemini": {"gemini": None},
                "acc_arbitrary_junk": {"dummy_key": "some_value"},
                "acc_valid_legacy": {"quota": 60, "reset_time": 5000},
                "acc_valid_hybrid": {"gemini": {"quota": 90, "reset_time": 6000}},
            }
        }
        self.client.save_cache(incoming, merge=False)
        loaded = self.client.load_cache()
        self.assertNotIn("acc_str_gemini", loaded["accounts"])
        self.assertNotIn("acc_none_gemini", loaded["accounts"])
        self.assertNotIn("acc_arbitrary_junk", loaded["accounts"])
        self.assertIn("acc_valid_legacy", loaded["accounts"])
        self.assertIn("acc_valid_hybrid", loaded["accounts"])

    def test_save_cache_logs_stderr_on_write_failure(self):
        """save_cache outputs diagnostic error to stderr when atomic write fails."""
        import io
        stderr_capture = io.StringIO()
        with patch("sys.stderr", stderr_capture):
            with patch("os.replace", side_effect=OSError("Disk full")):
                self.client.save_cache({"accounts": {"acc1": {"gemini": {"quota": 80}}}})
        err_output = stderr_capture.getvalue()
        self.assertIn("[QuotaClient] Failed to persist quota cache", err_output)
        self.assertIn("Disk full", err_output)

    def test_save_cache_custom_cache_file_distinct_directory(self):
        """save_cache creates temporary files in cache_file.parent, preventing EXDEV across mounts."""
        dir_distinct = tempfile.TemporaryDirectory()
        try:
            custom_cache_file = Path(dir_distinct.name) / "custom_subdir" / "custom_quota.json"
            self.client.cache_file = custom_cache_file

            orig_mkstemp = tempfile.mkstemp
            mkstemp_dirs = []

            def spy_mkstemp(*args, **kwargs):
                if "dir" in kwargs:
                    mkstemp_dirs.append(Path(kwargs["dir"]).resolve())
                elif len(args) >= 3:
                    mkstemp_dirs.append(Path(args[2]).resolve())
                return orig_mkstemp(*args, **kwargs)

            with patch("tempfile.mkstemp", side_effect=spy_mkstemp):
                self.client.save_cache({"accounts": {"acc1": {"gemini": {"quota": 80}}}})

            self.assertTrue(custom_cache_file.is_file())
            self.assertEqual(stat.S_IMODE(os.stat(custom_cache_file).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(custom_cache_file.parent).st_mode), 0o700)
            self.assertTrue(len(mkstemp_dirs) > 0)
            self.assertEqual(mkstemp_dirs[0], custom_cache_file.parent.resolve())
            self.assertNotEqual(mkstemp_dirs[0], self.cache_dir.resolve())
            loaded = self.client.load_cache()
            self.assertIn("acc1", loaded["accounts"])
            self.assertEqual(loaded["accounts"]["acc1"]["gemini"]["quota"], 80)
        finally:
            dir_distinct.cleanup()

    def test_save_cache_partial_multi_model_preserves_healthy_gemini_and_strips_errored_claude(self):
        """save_cache strips errored model sub-keys (claude error) while preserving healthy models (gemini)."""
        incoming = {
            "accounts": {
                "acc_mixed": {
                    "gemini": {"quota": 85, "reset_time": 5000},
                    "claude": {"error": "Model not found"},
                }
            }
        }
        self.client.save_cache(incoming, merge=False)
        loaded = self.client.load_cache()
        self.assertIn("acc_mixed", loaded["accounts"])
        self.assertIn("gemini", loaded["accounts"]["acc_mixed"])
        self.assertEqual(loaded["accounts"]["acc_mixed"]["gemini"]["quota"], 85)
        self.assertNotIn("claude", loaded["accounts"]["acc_mixed"])

    def test_save_cache_strips_legacy_claude_and_discards_errored_gemini(self):
        """[QUOTA-GEMINI-EDGE-001] save_cache strips legacy claude sub-keys and discards accounts lacking valid gemini."""
        incoming = {
            "accounts": {
                "acc_mixed": {
                    "gemini": {"quota": 85, "reset_time": 5000},
                    "claude": {"quota": 90, "reset_time": 6000},
                },
                "acc_claude_only": {
                    "gemini": {"error": "Quota error"},
                    "claude": {"quota": 90, "reset_time": 6000},
                }
            }
        }
        self.client.save_cache(incoming, merge=False)
        loaded = self.client.load_cache()
        self.assertIn("acc_mixed", loaded["accounts"])
        self.assertIn("gemini", loaded["accounts"]["acc_mixed"])
        self.assertEqual(loaded["accounts"]["acc_mixed"]["gemini"]["quota"], 85)
        self.assertNotIn("claude", loaded["accounts"]["acc_mixed"])
        self.assertNotIn("acc_claude_only", loaded["accounts"])

    def test_save_cache_custom_cache_file_as_string_path(self):
        """save_cache seamlessly handles cache_file set as a string path."""
        dir_distinct = tempfile.TemporaryDirectory()
        try:
            custom_path_str = os.path.join(dir_distinct.name, "nested_dir", "quota_str.json")
            self.client.cache_file = custom_path_str

            self.client.save_cache({"accounts": {"acc_str_path": {"gemini": {"quota": 77}}}})

            self.assertTrue(os.path.isfile(custom_path_str))
            loaded = self.client.load_cache()
            self.assertIn("acc_str_path", loaded["accounts"])
            self.assertEqual(loaded["accounts"]["acc_str_path"]["gemini"]["quota"], 77)
        finally:
            dir_distinct.cleanup()

    def test_save_cache_all_models_errored_discards_account(self):
        """save_cache completely drops account if all models in payload return errors."""
        incoming = {
            "accounts": {
                "acc_all_fail": {
                    "gemini": {"error": "Gemini quota exhausted"},
                    "claude": {"error": "Claude not provisioned"},
                },
                "acc_healthy": {
                    "gemini": {"quota": 88},
                }
            }
        }
        self.client.save_cache(incoming, merge=False)
        loaded = self.client.load_cache()
        self.assertNotIn("acc_all_fail", loaded["accounts"])
        self.assertIn("acc_healthy", loaded["accounts"])

    def test_save_cache_strips_legacy_claude_and_invalid_model_entries(self):
        """[QUOTA-GEMINI-EDGE-001] save_cache strips legacy claude/string entries and discards accounts lacking valid gemini."""
        incoming = {
            "accounts": {
                "acc_str_err": {
                    "gemini": {"quota": 92},
                    "claude": "500 Internal Server Error",
                },
                "acc_none_err": {
                    "gemini": None,
                    "claude": {"quota": 75},
                }
            }
        }
        self.client.save_cache(incoming, merge=False)
        loaded = self.client.load_cache()
        self.assertIn("acc_str_err", loaded["accounts"])
        self.assertIn("gemini", loaded["accounts"]["acc_str_err"])
        self.assertNotIn("claude", loaded["accounts"]["acc_str_err"])

        self.assertNotIn("acc_none_err", loaded["accounts"])



    @patch("urllib.request.urlopen")
    def test_refresh_access_token_success(self, mock_urlopen):
        """refresh_access_token returns dict with access_token and expires_in."""
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "access_token": "ya29.refreshed_token",
            "expires_in": 7200,
        }).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        res = self.client.refresh_access_token(self.refresh_token)
        self.assertEqual(res, {
            "access_token": "ya29.refreshed_token",
            "expires_in": 7200,
        })

    @patch("urllib.request.urlopen")
    def test_refresh_access_token_default_expires_in(self, mock_urlopen):
        """refresh_access_token defaults expires_in to 3600 when omitted in response."""
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "access_token": "ya29.refreshed_token",
        }).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        res = self.client.refresh_access_token(self.refresh_token)
        self.assertEqual(res, {
            "access_token": "ya29.refreshed_token",
            "expires_in": 3600,
        })

    @patch("urllib.request.urlopen")
    def test_refresh_access_token_string_and_invalid_expires_in(self, mock_urlopen):
        """refresh_access_token parses string expires_in and defaults invalid/negative values to 3600."""
        # String integer
        mock_resp1 = MagicMock()
        mock_resp1.read.return_value = json.dumps({
            "access_token": "ya29.tok1",
            "expires_in": "1800",
        }).encode("utf-8")
        mock_resp1.__enter__.return_value = mock_resp1
        mock_urlopen.return_value = mock_resp1

        res1 = self.client.refresh_access_token(self.refresh_token)
        self.assertEqual(res1, {"access_token": "ya29.tok1", "expires_in": 1800})

        # Negative number -> defaults to 3600
        mock_resp2 = MagicMock()
        mock_resp2.read.return_value = json.dumps({
            "access_token": "ya29.tok2",
            "expires_in": -100,
        }).encode("utf-8")
        mock_resp2.__enter__.return_value = mock_resp2
        mock_urlopen.return_value = mock_resp2

        res2 = self.client.refresh_access_token(self.refresh_token)
        self.assertEqual(res2, {"access_token": "ya29.tok2", "expires_in": 3600})

        # Non-numeric string -> defaults to 3600
        mock_resp3 = MagicMock()
        mock_resp3.read.return_value = json.dumps({
            "access_token": "ya29.tok3",
            "expires_in": "not-a-number",
        }).encode("utf-8")
        mock_resp3.__enter__.return_value = mock_resp3
        mock_urlopen.return_value = mock_resp3

        res3 = self.client.refresh_access_token(self.refresh_token)
        self.assertEqual(res3, {"access_token": "ya29.tok3", "expires_in": 3600})

    @patch("urllib.request.urlopen")
    def test_refresh_access_token_error_or_missing_token(self, mock_urlopen):
        """refresh_access_token returns None on error response or missing/empty token."""
        for error_payload in [
            {"error": "invalid_grant", "error_description": "Token revoked"},
            {"access_token": ""},
            {"access_token": "   "},
            {"access_token": None},
            {"access_token": 12345},
            {},
        ]:
            mock_resp = MagicMock()
            mock_resp.read.return_value = json.dumps(error_payload).encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp
            mock_urlopen.return_value = mock_resp

            res = self.client.refresh_access_token(self.refresh_token)
            self.assertIsNone(res, f"Expected None for payload {error_payload}")

    @patch("urllib.request.urlopen")
    def test_refresh_access_token_revoked_http_error(self, mock_urlopen):
        """refresh_access_token returns None on HTTP 400 Bad Request."""
        mock_urlopen.side_effect = urllib.error.HTTPError(
            self.client.token_endpoint, 400, "Bad Request", {}, None
        )
        res = self.client.refresh_access_token(self.refresh_token)
        self.assertIsNone(res)

    @patch("urllib.request.urlopen")
    def test_fetch_quota_refresh_unpacks_dict_and_passes_string_token(self, mock_urlopen):
        """fetch_quota unpacks the string token from refresh dict before recursive call and forwards dict to callback."""
        mock_401 = urllib.error.HTTPError(self.client.quota_endpoint, 401, "Unauthorized", {}, None)

        mock_refresh_resp = MagicMock()
        mock_refresh_resp.read.return_value = json.dumps({
            "access_token": "ya29.unpacked_token",
            "expires_in": 3600,
        }).encode("utf-8")
        mock_refresh_resp.__enter__.return_value = mock_refresh_resp

        mock_quota_success = MagicMock()
        mock_quota_success.read.return_value = json.dumps(self.mock_quota_resp).encode("utf-8")
        mock_quota_success.__enter__.return_value = mock_quota_success

        mock_urlopen.side_effect = [mock_401, mock_refresh_resp, mock_quota_success]

        callback_received = []

        def on_refresh_callback(tok_data):
            callback_received.append(tok_data)

        res = self.client.fetch_quota(
            self.access_token,
            refresh_token=self.refresh_token,
            on_refresh=on_refresh_callback,
        )
        self.assertEqual(res, self.expected_parsed_resp)
        self.assertEqual(mock_urlopen.call_count, 3)

        # Verify callback received full dictionary
        self.assertEqual(len(callback_received), 1)
        self.assertEqual(callback_received[0], {
            "access_token": "ya29.unpacked_token",
            "expires_in": 3600,
        })

        # Verify second quota request received string token, not dict
        second_quota_call_req = mock_urlopen.call_args_list[2][0][0]
        self.assertEqual(
            second_quota_call_req.headers.get("Authorization"),
            "Bearer ya29.unpacked_token",
        )

    def test_refresh_access_token_empty_or_none_refresh_token(self):
        """refresh_access_token returns None immediately for empty or non-string refresh token without network call."""
        with patch("urllib.request.urlopen") as mock_urlopen:
            self.assertIsNone(self.client.refresh_access_token(""))
            self.assertIsNone(self.client.refresh_access_token("   "))
            self.assertIsNone(self.client.refresh_access_token(None))  # type: ignore
            self.assertIsNone(self.client.refresh_access_token(12345))  # type: ignore
            mock_urlopen.assert_not_called()

    @patch("urllib.request.urlopen")
    def test_refresh_access_token_non_finite_and_bool_expires_in(self, mock_urlopen):
        """refresh_access_token handles inf, -inf, nan, and bool without crashing, defaulting to 3600."""
        for tricky_exp in ["inf", "-inf", float("inf"), float("-inf"), float("nan"), True, False]:
            mock_resp = MagicMock()
            mock_resp.read.return_value = json.dumps({
                "access_token": "ya29.tricky",
                "expires_in": tricky_exp,
            }).encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp
            mock_urlopen.return_value = mock_resp

            res = self.client.refresh_access_token(self.refresh_token)
            self.assertIsNotNone(res)
            self.assertEqual(res["expires_in"], 3600, f"Failed for expires_in={tricky_exp}")

    @patch("urllib.request.urlopen")
    def test_fetch_quota_dict_access_token_at_entry(self, mock_urlopen):
        """fetch_quota unpacks access_token if passed as a dictionary at function entry."""
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(self.mock_quota_resp).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        res = self.client.fetch_quota({"access_token": "ya29.entry_dict_token"})
        self.assertEqual(res, self.expected_parsed_resp)

        req_arg = mock_urlopen.call_args[0][0]
        self.assertEqual(req_arg.headers.get("Authorization"), "Bearer ya29.entry_dict_token")

    @patch("urllib.request.urlopen")
    def test_fetch_quota_unicode_decode_error_fails_gracefully(self, mock_urlopen):
        """fetch_quota returns empty dict on UnicodeDecodeError without crashing."""
        mock_resp = MagicMock()
        mock_resp.read.return_value = b"\xff\xfe\x00\x00"  # Invalid utf-8
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        res = self.client.fetch_quota(self.access_token)
        self.assertEqual(res, {})

    def test_save_cache_with_evict_keys(self):
        """save_cache permanently evicts specified accounts from disk and memory."""
        # Initial save with 2 accounts
        initial_data = {
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {"cached_at": 1000.0, "gemini": {"quota": 80, "reset_time": 1700000000}},
                "acc2": {"cached_at": 1000.0, "gemini": {"quota": 50, "reset_time": 1700000000}},
            }
        }
        self.client.save_cache(initial_data, merge=False)
        loaded = self.client.load_cache()
        self.assertIn("acc1", loaded.get("accounts", {}))
        self.assertIn("acc2", loaded.get("accounts", {}))

        # Evict acc2 with merge=True
        self.client.save_cache(
            {"accounts": {"acc1": {"cached_at": 1100.0, "gemini": {"quota": 85, "reset_time": 1700000000}}}},
            merge=True,
            evict_keys=["acc2"],
        )
        loaded_after_evict = self.client.load_cache()
        self.assertIn("acc1", loaded_after_evict.get("accounts", {}))
        self.assertNotIn("acc2", loaded_after_evict.get("accounts", {}))

        # Evict acc1 with merge=False
        self.client.save_cache(
            {"accounts": {"acc1": {"cached_at": 1200.0, "gemini": {"quota": 90, "reset_time": 1700000000}}}},
            merge=False,
            evict_keys=["acc1"],
        )
        loaded_empty = self.client.load_cache()
        self.assertNotIn("acc1", loaded_empty.get("accounts", {}))

    def test_error_classification_authoritative_nameserver_is_network_not_auth(self):
        """Authoritative nameserver unreachable is classified as network, not auth."""
        err_msg = "Authoritative nameserver unreachable"
        self.assertFalse(_is_auth_error(err_msg))
        self.assertTrue(_is_network_error(err_msg))

        # Dict with error_type
        self.assertFalse(_is_auth_error({"error": err_msg, "error_type": "network"}))
        self.assertTrue(_is_network_error({"error": err_msg, "error_type": "network"}))

        # Auth error classification
        auth_msg = "Token refresh rejected"
        self.assertTrue(_is_auth_error(auth_msg))
        self.assertFalse(_is_network_error(auth_msg))

    def test_is_network_error_disambiguates_httperror_from_urlerror(self):
        """HTTPError 401/403 are NOT network errors; HTTP 5xx are network errors."""
        err_401 = urllib.error.HTTPError("https://example.com", 401, "Unauthorized", {}, None)
        err_403 = urllib.error.HTTPError("https://example.com", 403, "Forbidden", {}, None)
        err_500 = urllib.error.HTTPError("https://example.com", 500, "Internal Server Error", {}, None)
        err_502 = urllib.error.HTTPError("https://example.com", 502, "Bad Gateway", {}, None)
        err_503 = urllib.error.HTTPError("https://example.com", 503, "Service Unavailable", {}, None)
        err_504 = urllib.error.HTTPError("https://example.com", 504, "Gateway Timeout", {}, None)

        self.assertFalse(_is_network_error(err_401))
        self.assertFalse(_is_network_error(err_403))
        self.assertTrue(_is_network_error(err_500))
        self.assertTrue(_is_network_error(err_502))
        self.assertTrue(_is_network_error(err_503))
        self.assertTrue(_is_network_error(err_504))

        # Pure URLError remains network error
        url_err = urllib.error.URLError("Connection refused")
        self.assertTrue(_is_network_error(url_err))

    def test_is_auth_error_explicit_non_auth_error_type_ignores_client_state(self):
        """If q_data has error_type != 'auth', _is_auth_error returns False regardless of client state."""
        auth_client = MagicMock()
        auth_client.last_error_type = "auth"
        auth_client.last_error = "HTTP Error 401: Unauthorized"

        self.assertFalse(_is_auth_error({"error": "Timed out", "error_type": "network"}, client=auth_client))
        self.assertFalse(_is_auth_error({"error": "Server error", "error_type": "http"}, client=auth_client))
        self.assertFalse(_is_auth_error({"error": "General failure", "error_type": "general"}, client=auth_client))

    def test_is_auth_error_http_status_code_precedence_and_expanded_phrases(self):
        """_is_auth_error evaluates HTTP 401/403 status codes before non-auth error_type and supports expanded auth phrases."""
        # 1. Status code precedence when error_type is 'http'
        self.assertTrue(_is_auth_error({"error_type": "http", "code": 401}))
        self.assertTrue(_is_auth_error({"error_type": "http", "code": 403}))
        self.assertTrue(_is_auth_error({"error_type": "http", "status_code": 401}))
        self.assertTrue(_is_auth_error({"error_type": "http", "status_code": 403}))
        self.assertTrue(_is_auth_error({"error_type": "http", "code": "401"}))
        self.assertTrue(_is_auth_error({"error_type": "http", "status_code": "403"}))

        # 5xx must not be auth errors
        self.assertFalse(_is_auth_error({"error_type": "http", "code": 500}))
        self.assertFalse(_is_auth_error({"error_type": "http", "code": 502}))

        # Other HTTP codes (e.g. 404, 400) without auth phrase should not be auth errors
        self.assertFalse(_is_auth_error({"error_type": "http", "code": 404}))

        # 2. Expanded AUTH_PHRASES presence
        self.assertIn("forbidden", AUTH_PHRASES)
        self.assertIn("access_denied", AUTH_PHRASES)
        self.assertIn("invalid_client", AUTH_PHRASES)

        # 3. String & message auth classification with expanded phrases
        self.assertTrue(_is_auth_error("Access Forbidden"))
        self.assertTrue(_is_auth_error("OAuth error: access_denied"))
        self.assertTrue(_is_auth_error("Client rejected: invalid_client"))
        self.assertTrue(_is_auth_error({"error": "Access Forbidden"}))
        self.assertTrue(_is_auth_error({"error": "OAuth error: access_denied"}))
        self.assertTrue(_is_auth_error({"error": "Client rejected: invalid_client"}))

        # 4. Error dict with error_type == 'http' and auth indicator in error string
        self.assertTrue(_is_auth_error({"error_type": "http", "error": "Access Forbidden"}))
        self.assertTrue(_is_auth_error({"error_type": "http", "error": "HTTP Error 401: Unauthorized"}))
        self.assertTrue(_is_auth_error({"error_type": "http", "error": "OAuth error: access_denied"}))

    def test_fetch_account_quota_hardening_token_endpoint_and_5xx(self):
        """fetch_account_quota classifies token endpoint timeout and HTTP 5xx as network errors."""
        mock_engine = MagicMock()
        mock_engine.get_account_tokens.return_value = {"access_token": "tok_123"}

        mock_client = MagicMock()
        mock_client.fetch_quota.return_value = {}

        # Bare token in endpoint timeout must not be misclassified as auth
        mock_client.last_error = "Failed to reach token endpoint: timeout"
        mock_client.last_error_type = None
        _, res_timeout = fetch_account_quota(mock_engine, "acc1", client=mock_client)
        self.assertEqual(res_timeout.get("error_type"), "network")

        # HTTP 5xx server error must be classified as network
        mock_client.last_error = "HTTP Error 503: Service Unavailable"
        mock_client.last_error_type = "http"
        _, res_503 = fetch_account_quota(mock_engine, "acc1", client=mock_client)
        self.assertEqual(res_503.get("error_type"), "network")

    def test_quota_client_thread_local_error_isolation(self):
        """QuotaClient last_error and last_error_type maintain isolated thread-local state."""
        import threading

        client = QuotaClient(timeout=1.0, cache_dir=self.cache_dir)
        results = {}

        def worker_auth():
            client.last_error = "HTTP Error 401: Unauthorized"
            client.last_error_type = "auth"
            time.sleep(0.01)
            results["auth"] = (client.last_error, client.last_error_type)

        def worker_net():
            client.last_error = "Timed out"
            client.last_error_type = "network"
            time.sleep(0.01)
            results["net"] = (client.last_error, client.last_error_type)

        t1 = threading.Thread(target=worker_auth)
        t2 = threading.Thread(target=worker_net)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(results["auth"], ("HTTP Error 401: Unauthorized", "auth"))
        self.assertEqual(results["net"], ("Timed out", "network"))

    def test_fetch_all_accounts_quota_concurrent_error_type_isolation(self):
        """fetch_all_accounts_quota isolates error types across concurrent worker threads."""
        mock_engine = MagicMock()
        mock_engine.get_account_tokens.side_effect = lambda name: {
            "access_token": f"tok_{name}",
            "refresh_token": f"ref_{name}",
        }

        client = QuotaClient(timeout=1.0, cache_dir=self.cache_dir)

        def fake_fetch_quota(tok, refresh_token=None, on_refresh=None):
            if "auth_fail" in tok:
                client.last_error = "HTTP Error 401: Unauthorized"
                client.last_error_type = "auth"
                return {}
            elif "net_fail" in tok:
                client.last_error = "Connection reset by peer"
                client.last_error_type = "network"
                return {}
            return {"gemini": {"quota": 80, "reset_time": 1700000000}}

        with patch.object(client, "fetch_quota", side_effect=fake_fetch_quota):
            accounts = [
                {"name": "acc_auth_fail"},
                {"name": "acc_net_fail"},
                {"name": "acc_success"},
            ]
            results = fetch_all_accounts_quota(mock_engine, accounts, client=client, max_workers=3)

        self.assertEqual(results["acc_auth_fail"].get("error_type"), "auth")
        self.assertEqual(results["acc_net_fail"].get("error_type"), "network")
        self.assertIn("gemini", results["acc_success"])


    def test_numeric_error_codes_word_boundary_isolation(self):
        """_is_auth_error and _is_network_error enforce word boundaries on 401/403 numeric codes."""
        from agy_switch import _is_auth_error, _is_network_error

        # Latency strings must NOT match 401/403 auth errors
        self.assertFalse(_is_auth_error("Timed out after 401ms"))
        self.assertTrue(_is_network_error("Timed out after 401ms"))

        # Port numbers must NOT match 401/403 auth errors
        self.assertFalse(_is_auth_error("Connection refused on port 4018"))
        self.assertTrue(_is_network_error("Connection refused on port 4018"))

        # Metric size strings must NOT match 401/403 auth errors
        self.assertFalse(_is_auth_error("Payload 403KB exceeded"))

        # Real auth errors must match
        self.assertTrue(_is_auth_error("HTTP Error 401: Unauthorized"))
        self.assertFalse(_is_network_error("HTTP Error 401: Unauthorized"))

        self.assertTrue(_is_auth_error("HTTP Error 403: Forbidden"))
        self.assertFalse(_is_network_error("HTTP Error 403: Forbidden"))

        self.assertTrue(_is_auth_error("Failed with error code 401"))
        self.assertTrue(_is_auth_error("Access denied (403)"))

    def test_fetch_account_quota_word_boundary_error_classification(self):
        """fetch_account_quota does not classify 401ms or port 4018 as auth error when raw_type is omitted."""
        mock_engine = MagicMock()
        mock_engine.get_account_tokens.return_value = {
            "access_token": "valid_token",
            "refresh_token": "valid_refresh",
        }

        mock_client = MagicMock(spec=QuotaClient)
        mock_client.fetch_quota.return_value = {}
        mock_client.last_error_type = None

        # 401ms latency message
        mock_client.last_error = "Timed out after 401ms"
        _, res_401ms = fetch_account_quota(mock_engine, "acc1", client=mock_client)
        self.assertEqual(res_401ms.get("error_type"), "network")

        # Port 4018 message
        mock_client.last_error = "Connection failed on port 4018"
        _, res_4018 = fetch_account_quota(mock_engine, "acc1", client=mock_client)
        self.assertEqual(res_4018.get("error_type"), "network")

    def test_sanitize_expires_in_helper(self):
        """_sanitize_expires_in extracts positive finite integer seconds with fallback to default."""
        from agy_switch import _sanitize_expires_in

        self.assertEqual(_sanitize_expires_in(3600), 3600)
        self.assertEqual(_sanitize_expires_in("1800"), 1800)
        self.assertEqual(_sanitize_expires_in(1800.9), 1800)
        self.assertEqual(_sanitize_expires_in(True), 3600)
        self.assertEqual(_sanitize_expires_in(False), 3600)
        self.assertEqual(_sanitize_expires_in(-50), 3600)
        self.assertEqual(_sanitize_expires_in(0), 3600)
        self.assertEqual(_sanitize_expires_in(float("inf")), 3600)
        self.assertEqual(_sanitize_expires_in(float("nan")), 3600)
        self.assertEqual(_sanitize_expires_in("invalid"), 3600)
        self.assertEqual(_sanitize_expires_in(None), 3600)
        self.assertEqual(_sanitize_expires_in("bad", default=7200), 7200)
        self.assertEqual(_sanitize_expires_in(100000000), 3600)

    def test_save_cache_deep_merge_strips_claude_when_updating_gemini(self):
        """[QUOTA-GEMINI-EDGE-001] save_cache(merge=True) strips legacy Claude data when incoming update has Gemini."""
        initial_data = {
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {
                    "cached_at": 1000.0,
                    "gemini": {"quota": 80, "reset_time": 1700000000},
                    "claude": {"quota": 50, "reset_time": 1700000000},
                }
            }
        }
        self.client.save_cache(initial_data, merge=False)

        # Update acc1 with only Gemini data
        self.client.save_cache({
            "accounts": {
                "acc1": {
                    "cached_at": 1100.0,
                    "gemini": {"quota": 85, "reset_time": 1700005000},
                }
            }
        }, merge=True)

        loaded = self.client.load_cache()
        self.assertIn("acc1", loaded["accounts"])
        acc1 = loaded["accounts"]["acc1"]
        self.assertEqual(acc1["cached_at"], 1100.0)
        self.assertEqual(acc1["gemini"]["quota"], 85)
        self.assertEqual(acc1["gemini"]["reset_time"], 1700005000)
        # Claude data must be stripped adhering to Gemini-Exclusive schema
        self.assertNotIn("claude", acc1)

    def test_save_cache_deep_merge_ignores_claude_update_and_preserves_gemini(self):
        """[QUOTA-GEMINI-EDGE-001] save_cache(merge=True) ignores incoming Claude-only update and retains Gemini."""
        initial_data = {
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {
                    "cached_at": 1000.0,
                    "gemini": {"quota": 80, "reset_time": 1700000000},
                    "claude": {"quota": 50, "reset_time": 1700000000},
                }
            }
        }
        self.client.save_cache(initial_data, merge=False)

        # Update acc1 with only Claude data (legacy non-gemini update)
        self.client.save_cache({
            "accounts": {
                "acc1": {
                    "cached_at": 1200.0,
                    "claude": {"quota": 65, "reset_time": 1700006000},
                }
            }
        }, merge=True)

        loaded = self.client.load_cache()
        self.assertIn("acc1", loaded["accounts"])
        acc1 = loaded["accounts"]["acc1"]
        # Legacy Claude is stripped, Gemini remains intact
        self.assertNotIn("claude", acc1)
        self.assertIn("gemini", acc1)
        self.assertEqual(acc1["gemini"]["quota"], 80)
        self.assertEqual(acc1["gemini"]["reset_time"], 1700000000)

    def test_save_cache_deep_merge_respects_evict_keys(self):
        """save_cache(merge=True) permanently removes accounts in evict_keys even with deep model merge."""
        initial_data = {
            "timestamp": 1000.0,
            "accounts": {
                "acc1": {
                    "cached_at": 1000.0,
                    "gemini": {"quota": 80, "reset_time": 1700000000},
                    "claude": {"quota": 50, "reset_time": 1700000000},
                },
                "acc2": {
                    "cached_at": 1000.0,
                    "gemini": {"quota": 70, "reset_time": 1700000000},
                }
            }
        }
        self.client.save_cache(initial_data, merge=False)

        # Update acc1 while evicting acc1 and acc2
        self.client.save_cache({
            "accounts": {
                "acc1": {
                    "cached_at": 1300.0,
                    "gemini": {"quota": 95, "reset_time": 1700009000},
                }
            }
        }, merge=True, evict_keys=["acc1", "acc2"])

        loaded = self.client.load_cache()
        self.assertNotIn("acc1", loaded.get("accounts", {}))
        self.assertNotIn("acc2", loaded.get("accounts", {}))

    def test_orphaned_is_valid_entry_purged_from_source(self):
        """Verify orphaned _is_valid_entry helper has been purged from scripts/agy_switch.py."""
        import inspect
        import agy_switch
        source = inspect.getsource(agy_switch)
        self.assertNotIn("def _is_valid_entry", source)

    def test_modular_telemetry_compatibility(self):
        """Verify agy_switcher.telemetry QuotaClient compatibility with tests."""
        from agy_switcher.telemetry import QuotaClient as ModQuotaClient
        mod_client = ModQuotaClient(cache_dir=self.cache_dir)
        self.assertEqual(mod_client.client_id, self.client.client_id)
        self.assertEqual(mod_client.client_secret, self.client.client_secret)
        self.assertTrue(hasattr(mod_client, "parse_quota_response"))
        self.assertTrue(hasattr(mod_client, "save_cache"))
        self.assertTrue(hasattr(mod_client, "load_cache"))

    def test_default_quota_endpoint_constants(self):
        """Verify default quota endpoints point to daily service with fallback."""
        self.assertEqual(DEFAULT_CLOUDCODE_ENDPOINT, "https://daily-cloudcode-pa.googleapis.com")
        self.assertEqual(DEFAULT_FALLBACK_CLOUDCODE_ENDPOINT, "https://cloudcode-pa.googleapis.com")
        self.assertEqual(QUOTA_SUMMARY_PATH, "/v1internal:retrieveUserQuotaSummary")
        self.assertEqual(DEFAULT_QUOTA_ENDPOINT, "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary")
        self.assertEqual(DEFAULT_FALLBACK_QUOTA_ENDPOINT, "https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary")

    def test_resolve_quota_endpoint_precedence(self):
        """Verify resolve_quota_endpoint precedence: custom > env > supervisor > default."""
        # 1. Custom endpoint explicit
        self.assertEqual(
            resolve_quota_endpoint("https://custom.endpoint.com/v1internal:retrieveUserQuotaSummary"),
            "https://custom.endpoint.com/v1internal:retrieveUserQuotaSummary",
        )
        # 1b. Custom base URL appends path
        self.assertEqual(
            resolve_quota_endpoint("https://custom.endpoint.com"),
            "https://custom.endpoint.com/v1internal:retrieveUserQuotaSummary",
        )
        self.assertEqual(
            resolve_quota_endpoint("https://custom.endpoint.com/"),
            "https://custom.endpoint.com/v1internal:retrieveUserQuotaSummary",
        )

        # 2. AGY_CLOUD_CODE_ENDPOINT env var
        with patch.dict(os.environ, {"AGY_CLOUD_CODE_ENDPOINT": "https://env-agy.endpoint.com"}):
            self.assertEqual(
                resolve_quota_endpoint(),
                "https://env-agy.endpoint.com/v1internal:retrieveUserQuotaSummary",
            )

        # 2b. CLOUD_CODE_ENDPOINT env var
        with patch.dict(os.environ, {"CLOUD_CODE_ENDPOINT": "https://env-cc.endpoint.com"}, clear=False):
            with patch.dict(os.environ, {"AGY_CLOUD_CODE_ENDPOINT": ""}):
                self.assertEqual(
                    resolve_quota_endpoint(),
                    "https://env-cc.endpoint.com/v1internal:retrieveUserQuotaSummary",
                )

        # 3. Dynamic detection via supervisor
        mock_sup = MagicMock()
        mock_sup.get_cloud_code_endpoint.return_value = "https://supervisor-detected.endpoint.com"
        with patch.dict(os.environ, {"AGY_CLOUD_CODE_ENDPOINT": "", "CLOUD_CODE_ENDPOINT": ""}):
            self.assertEqual(
                resolve_quota_endpoint(supervisor=mock_sup),
                "https://supervisor-detected.endpoint.com/v1internal:retrieveUserQuotaSummary",
            )

        # 4. Default fallback when no custom, no env, no supervisor
        mock_empty_sup = MagicMock()
        mock_empty_sup.get_cloud_code_endpoint.return_value = None
        with patch.dict(os.environ, {"AGY_CLOUD_CODE_ENDPOINT": "", "CLOUD_CODE_ENDPOINT": ""}):
            self.assertEqual(
                resolve_quota_endpoint(supervisor=mock_empty_sup),
                DEFAULT_QUOTA_ENDPOINT,
            )

    def test_quota_client_init_endpoints(self):
        """Verify QuotaClient.__init__ wires primary and fallback endpoints correctly."""
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in {
                "AGY_CLOUD_CODE_ENDPOINT",
                "CLOUD_CODE_ENDPOINT",
                "AGY_FALLBACK_CLOUD_CODE_ENDPOINT",
            }
        }
        # Default client uses daily primary and disables cross-env fallback (None)
        with patch.dict(os.environ, clean_env, clear=True):
            qc = QuotaClient(cache_dir=self.cache_dir)
            self.assertEqual(qc.quota_endpoint, DEFAULT_QUOTA_ENDPOINT)
            self.assertIsNone(qc.fallback_quota_endpoint)
            self.assertEqual(
                DEFAULT_FALLBACK_QUOTA_ENDPOINT,
                "https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
            )

            # Explicit opt-in with DEFAULT_FALLBACK_QUOTA_ENDPOINT retains cross-env fallback
            qc_opt_in = QuotaClient(
                cache_dir=self.cache_dir,
                fallback_quota_endpoint=DEFAULT_FALLBACK_QUOTA_ENDPOINT,
            )
            self.assertEqual(qc_opt_in.quota_endpoint, DEFAULT_QUOTA_ENDPOINT)
            self.assertEqual(qc_opt_in.fallback_quota_endpoint, DEFAULT_FALLBACK_QUOTA_ENDPOINT)

        # When primary matches fallback, fallback is disabled (None)
        qc_same = QuotaClient(
            cache_dir=self.cache_dir,
            quota_endpoint=DEFAULT_FALLBACK_QUOTA_ENDPOINT,
            fallback_quota_endpoint=DEFAULT_FALLBACK_QUOTA_ENDPOINT,
        )
        self.assertEqual(qc_same.quota_endpoint, DEFAULT_FALLBACK_QUOTA_ENDPOINT)
        self.assertIsNone(qc_same.fallback_quota_endpoint)

        # Custom explicit endpoints
        qc_custom = QuotaClient(
            cache_dir=self.cache_dir,
            quota_endpoint="https://my-custom.com",
            fallback_quota_endpoint="https://my-fallback.com",
        )
        self.assertEqual(qc_custom.quota_endpoint, "https://my-custom.com/v1internal:retrieveUserQuotaSummary")
        self.assertEqual(qc_custom.fallback_quota_endpoint, "https://my-fallback.com/v1internal:retrieveUserQuotaSummary")

    @patch("urllib.request.urlopen")
    def test_fetch_quota_fallback_on_server_error(self, mock_urlopen):
        """Verify fetch_quota falls back to secondary endpoint on 503 error."""
        qc = QuotaClient(
            cache_dir=self.cache_dir,
            quota_endpoint="https://daily-cloudcode-pa.googleapis.com",
            fallback_quota_endpoint="https://cloudcode-pa.googleapis.com",
        )
        mock_503 = urllib.error.HTTPError(qc.quota_endpoint, 503, "Service Unavailable", {}, None)
        mock_success = MagicMock()
        mock_success.read.return_value = json.dumps(self.mock_quota_resp).encode("utf-8")
        mock_success.__enter__.return_value = mock_success

        mock_urlopen.side_effect = [mock_503, mock_success]

        res = qc.fetch_quota(self.access_token)
        self.assertEqual(res, self.expected_parsed_resp)
        self.assertEqual(mock_urlopen.call_count, 2)
        req1 = mock_urlopen.call_args_list[0][0][0]
        req2 = mock_urlopen.call_args_list[1][0][0]
        self.assertEqual(req1.full_url, qc.quota_endpoint)
        self.assertEqual(req2.full_url, qc.fallback_quota_endpoint)

    @patch("urllib.request.urlopen")
    def test_fetch_quota_fallback_on_network_error(self, mock_urlopen):
        """Verify fetch_quota falls back to secondary endpoint on URLError."""
        qc = QuotaClient(
            cache_dir=self.cache_dir,
            quota_endpoint="https://daily-cloudcode-pa.googleapis.com",
            fallback_quota_endpoint="https://cloudcode-pa.googleapis.com",
        )
        mock_net_err = urllib.error.URLError("Connection reset")
        mock_success = MagicMock()
        mock_success.read.return_value = json.dumps(self.mock_quota_resp).encode("utf-8")
        mock_success.__enter__.return_value = mock_success

        mock_urlopen.side_effect = [mock_net_err, mock_success]

        res = qc.fetch_quota(self.access_token)
        self.assertEqual(res, self.expected_parsed_resp)
        self.assertEqual(mock_urlopen.call_count, 2)

    @patch("urllib.request.urlopen")
    def test_fetch_quota_no_fallback_on_401_unauthorized(self, mock_urlopen):
        """Verify fetch_quota does NOT attempt fallback endpoint on 401 (auth error)."""
        qc = QuotaClient(
            cache_dir=self.cache_dir,
            quota_endpoint="https://daily-cloudcode-pa.googleapis.com",
            fallback_quota_endpoint="https://cloudcode-pa.googleapis.com",
        )
        mock_401 = urllib.error.HTTPError(qc.quota_endpoint, 401, "Unauthorized", {}, None)
        mock_urlopen.side_effect = mock_401

        res = qc.fetch_quota(self.access_token)
        self.assertEqual(res, {})
        self.assertEqual(mock_urlopen.call_count, 1)
        self.assertEqual(qc.last_error_type, "auth")

    @patch("urllib.request.urlopen")
    def test_fetch_quota_disabled_fallback(self, mock_urlopen):
        """Verify fetch_quota does not retry when fallback_quota_endpoint is None."""
        qc = QuotaClient(
            cache_dir=self.cache_dir,
            quota_endpoint="https://daily-cloudcode-pa.googleapis.com",
            fallback_quota_endpoint=None,
        )
        mock_500 = urllib.error.HTTPError(qc.quota_endpoint, 500, "Internal Server Error", {}, None)
        mock_urlopen.side_effect = mock_500

        res = qc.fetch_quota(self.access_token)
        self.assertEqual(res, {})
        self.assertEqual(mock_urlopen.call_count, 1)
        self.assertEqual(qc.last_error_type, "http")

    def test_resolve_quota_endpoint_trailing_slash_preserves_path(self):
        """Verify resolve_quota_endpoint does not duplicate path when candidate has trailing slash."""
        candidate_with_slash = "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary/"
        self.assertEqual(
            resolve_quota_endpoint(candidate_with_slash),
            "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
        )

        base_with_slash = "https://daily-cloudcode-pa.googleapis.com/"
        self.assertEqual(
            resolve_quota_endpoint(base_with_slash),
            "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
        )

    def test_resolve_quota_endpoint_missing_scheme_adds_https(self):
        """Verify resolve_quota_endpoint prepends https:// if scheme is missing."""
        self.assertEqual(
            resolve_quota_endpoint("daily-cloudcode-pa.googleapis.com"),
            "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
        )
        self.assertEqual(
            resolve_quota_endpoint("127.0.0.1:9000"),
            "https://127.0.0.1:9000/v1internal:retrieveUserQuotaSummary",
        )
        self.assertEqual(
            resolve_fallback_quota_endpoint("http://127.0.0.1:9000"),
            "http://127.0.0.1:9000/v1internal:retrieveUserQuotaSummary",
        )

    def test_resolve_quota_endpoint_rejects_disallowed_schemes_and_empty_netloc(self):
        """Verify SSRF URL validation rejects non-http/https schemes and empty netloc URLs."""
        invalid_urls = [
            "ftp://example.com",
            "file:///etc/passwd",
            "file:/etc/passwd",
            "javascript:alert(1)",
            "data:text/plain,payload",
            "https://",
            "http:///path",
            "://example.com",
            "//evil.com/path",
            "/etc/passwd",
            "https://:8080",
            "https://user@",
        ]
        for bad_url in invalid_urls:
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(ValueError):
                    resolve_quota_endpoint(bad_url)
                with self.assertRaises(ValueError):
                    resolve_fallback_quota_endpoint(bad_url)
                with self.assertRaises(ValueError):
                    QuotaClient(cache_dir=self.cache_dir, quota_endpoint=bad_url)
                with self.assertRaises(ValueError):
                    QuotaClient(cache_dir=self.cache_dir, fallback_quota_endpoint=bad_url)

    @patch("urllib.request.urlopen")
    def test_execute_quota_request_blocks_disallowed_url_before_urlopen(self, mock_urlopen):
        """Verify _execute_quota_request and fetch_quota validate scheme/netloc before urlopen."""
        qc = QuotaClient(cache_dir=self.cache_dir)
        for bad_url in ("ftp://example.com/q", "file:///etc/passwd", "https://", "http:///path"):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(ValueError):
                    qc._execute_quota_request(bad_url, self.access_token)
                qc.quota_endpoint = bad_url
                with self.assertRaises(ValueError):
                    qc.fetch_quota(self.access_token)
        mock_urlopen.assert_not_called()

    @patch("urllib.request.urlopen")
    def test_fetch_quota_fallback_on_429_too_many_requests(self, mock_urlopen):
        """Verify fetch_quota falls back to secondary endpoint on HTTP 429 rate limit."""
        qc = QuotaClient(
            cache_dir=self.cache_dir,
            quota_endpoint="https://daily-cloudcode-pa.googleapis.com",
            fallback_quota_endpoint="https://cloudcode-pa.googleapis.com",
        )
        mock_429 = urllib.error.HTTPError(qc.quota_endpoint, 429, "Too Many Requests", {}, None)
        mock_success = MagicMock()
        mock_success.read.return_value = json.dumps(self.mock_quota_resp).encode("utf-8")
        mock_success.__enter__.return_value = mock_success

        mock_urlopen.side_effect = [mock_429, mock_success]

        res = qc.fetch_quota(self.access_token)
        self.assertEqual(res, self.expected_parsed_resp)
        self.assertEqual(mock_urlopen.call_count, 2)

    @patch("urllib.request.urlopen")
    def test_fetch_quota_closes_http_error_response(self, mock_urlopen):
        """Verify fetch_quota calls close() on HTTPError to prevent socket/file descriptor leaks."""
        qc = QuotaClient(cache_dir=self.cache_dir, fallback_quota_endpoint=None)
        mock_fp = MagicMock()
        err = urllib.error.HTTPError(qc.quota_endpoint, 500, "Internal Server Error", {}, mock_fp)
        mock_urlopen.side_effect = err

        res = qc.fetch_quota(self.access_token)
        self.assertEqual(res, {})
        mock_fp.close.assert_called_once()


class TestPreflightAuthProbe(unittest.TestCase):
    """Tests for AccountAuthError and probe_account_auth pre-flight auth gate."""

    def setUp(self):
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
        self.quota_ok_payload = {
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

    def tearDown(self):
        self.temp_dir.cleanup()

    def _write_account_token(
        self,
        alias: str,
        *,
        access_token: str = "ya29.expired_tok",
        refresh_token: str = "1//valid_refresh_tok",
        expiry: str = "2020-01-01T00:00:00Z",
    ) -> Path:
        acc_dir = self.engine.accounts_dir / alias
        acc_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        token_path = acc_dir / "token.json"
        payload = {
            "token": {
                "access_token": access_token,
                "refresh_token": refresh_token,
                "token_type": "Bearer",
                "expiry": expiry,
            },
            "auth_method": "oauth",
            "id_token_email": f"{alias}@example.com",
        }
        token_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return token_path

    def test_preflight_auth_account_auth_error_exports(self):
        """AccountAuthError subclasses AgySwitchError and is re-exported across Layer 0/4 facades."""
        import agy_switch
        import agy_switcher
        from agy_switcher.exceptions import AccountAuthError, AgySwitchError

        self.assertTrue(issubclass(AccountAuthError, AgySwitchError))
        self.assertIs(agy_switcher.AccountAuthError, AccountAuthError)
        self.assertIs(agy_switch.AccountAuthError, AccountAuthError)

    @patch("urllib.request.urlopen")
    def test_preflight_auth_expired_token_refreshes_once_and_persists(self, mock_urlopen):
        """[AUTH-GATE-002] Expired access_token returning 401 refreshes 1x, persists token.json, and returns ok."""
        from agy_switcher.telemetry import probe_account_auth

        token_path = self._write_account_token(
            "work-acc",
            access_token="ya29.expired_work",
            refresh_token="1//work_refresh",
        )
        client = QuotaClient(timeout=0.5, engine=self.engine, fallback_quota_endpoint=None)

        mock_401 = urllib.error.HTTPError(client.quota_endpoint, 401, "Unauthorized", {}, None)
        mock_refresh_resp = MagicMock()
        mock_refresh_resp.read.return_value = json.dumps({
            "access_token": "ya29.fresh_work",
            "expires_in": 3600,
        }).encode("utf-8")
        mock_refresh_resp.__enter__.return_value = mock_refresh_resp

        mock_quota_ok = MagicMock()
        mock_quota_ok.read.return_value = json.dumps(self.quota_ok_payload).encode("utf-8")
        mock_quota_ok.__enter__.return_value = mock_quota_ok

        mock_urlopen.side_effect = [mock_401, mock_refresh_resp, mock_quota_ok]

        verdict = probe_account_auth(self.engine, "work-acc", client=client)

        self.assertTrue(verdict.get("ok"))
        self.assertTrue(verdict.get("refreshed"))
        self.assertFalse(verdict.get("fail_open"))
        self.assertNotIn("error", verdict)

        saved_data = json.loads(token_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_data["token"]["access_token"], "ya29.fresh_work")
        self.assertEqual(mock_urlopen.call_count, 3)

        third_req = mock_urlopen.call_args_list[2][0][0]
        self.assertEqual(third_req.headers.get("Authorization"), "Bearer ya29.fresh_work")

    @patch("urllib.request.urlopen")
    def test_preflight_auth_missing_refresh_token_skips_refresh_and_fails_closed(self, mock_urlopen):
        """[AUTH-GATE-EDGE-002] Empty or whitespace-only refresh_token on 401/403 skips refresh and fails closed."""
        from agy_switcher.telemetry import probe_account_auth

        for bad_refresh in ("", "   "):
            for status_code, reason in ((401, "Unauthorized"), (403, "Forbidden")):
                with self.subTest(refresh_token=bad_refresh, status_code=status_code):
                    mock_urlopen.reset_mock()
                    self._write_account_token(
                        "no-refresh-acc",
                        access_token="ya29.revoked_tok",
                        refresh_token=bad_refresh,
                    )
                    client = QuotaClient(timeout=0.5, engine=self.engine, fallback_quota_endpoint=None)
                    mock_urlopen.side_effect = urllib.error.HTTPError(
                        client.quota_endpoint, status_code, reason, {}, None
                    )
                    with patch.object(
                        client, "refresh_access_token", wraps=client.refresh_access_token
                    ) as spy_refresh:
                        verdict = probe_account_auth(self.engine, "no-refresh-acc", client=client)

                    spy_refresh.assert_not_called()
                    self.assertEqual(mock_urlopen.call_count, 1)
                    self.assertFalse(verdict.get("ok"))
                    self.assertEqual(verdict.get("error_type"), "auth")
                    self.assertFalse(verdict.get("refreshed"))
                    self.assertFalse(verdict.get("fail_open"))

    @patch("urllib.request.urlopen")
    def test_preflight_auth_invalid_grant_and_403_retry_fail_closed(self, mock_urlopen):
        """Confirmed invalid_grant or repeated 403 after 1x refresh fails closed with error_type='auth'."""
        import io
        from agy_switcher.telemetry import probe_account_auth

        self._write_account_token(
            "revoked-acc",
            access_token="ya29.expired_revoked",
            refresh_token="1//revoked_refresh",
        )
        client = QuotaClient(timeout=0.5, engine=self.engine, fallback_quota_endpoint=None)

        # Case A: 401 followed by 400 invalid_grant from token endpoint
        mock_401 = urllib.error.HTTPError(client.quota_endpoint, 401, "Unauthorized", {}, None)
        mock_400 = urllib.error.HTTPError(
            client.token_endpoint,
            400,
            "Bad Request",
            {},
            io.BytesIO(b'{"error": "invalid_grant", "error_description": "Token has been revoked."}'),
        )
        mock_urlopen.side_effect = [mock_401, mock_400]

        verdict_grant = probe_account_auth(self.engine, "revoked-acc", client=client)
        self.assertFalse(verdict_grant.get("ok"))
        self.assertEqual(verdict_grant.get("error_type"), "auth")
        self.assertIn("invalid_grant", str(verdict_grant.get("error", "")))
        self.assertFalse(verdict_grant.get("refreshed"))
        self.assertFalse(verdict_grant.get("fail_open"))

        # Case B: 403 -> 1x refresh -> re-probe still 403 -> fail closed without looping
        mock_urlopen.reset_mock()
        mock_403_first = urllib.error.HTTPError(client.quota_endpoint, 403, "Forbidden", {}, None)
        mock_refresh_ok = MagicMock()
        mock_refresh_ok.read.return_value = json.dumps({
            "access_token": "ya29.still_forbidden",
            "expires_in": 3600,
        }).encode("utf-8")
        mock_refresh_ok.__enter__.return_value = mock_refresh_ok
        mock_403_second = urllib.error.HTTPError(client.quota_endpoint, 403, "Forbidden", {}, None)
        mock_urlopen.side_effect = [mock_403_first, mock_refresh_ok, mock_403_second]

        verdict_403 = probe_account_auth(self.engine, "revoked-acc", client=client)
        self.assertFalse(verdict_403.get("ok"))
        self.assertEqual(verdict_403.get("error_type"), "auth")
        self.assertTrue(verdict_403.get("refreshed"))
        self.assertFalse(verdict_403.get("fail_open"))
        self.assertEqual(mock_urlopen.call_count, 3)

    @patch("urllib.request.urlopen")
    def test_preflight_auth_default_client_ok_does_not_mutate_quota_cache(self, mock_urlopen):
        """probe_account_auth with client=None succeeds on HTTP 200 without writing last_known_quota.json."""
        import agy_switch

        self._write_account_token(
            "healthy-acc",
            access_token="ya29.healthy",
            refresh_token="1//healthy_refresh",
        )
        mock_ok = MagicMock()
        mock_ok.read.return_value = json.dumps(self.quota_ok_payload).encode("utf-8")
        mock_ok.__enter__.return_value = mock_ok
        mock_urlopen.return_value = mock_ok

        verdict = agy_switch.probe_account_auth(self.engine, "healthy-acc")
        self.assertTrue(verdict.get("ok"))
        self.assertFalse(verdict.get("refreshed"))
        self.assertFalse(verdict.get("fail_open"))
        self.assertNotIn("error", verdict)
        self.assertFalse(self.engine.cache_file.exists())

    @patch("urllib.request.urlopen")
    def test_preflight_auth_refresh_does_not_leak_prior_network_error(self, mock_urlopen):
        """Prior network failure on QuotaClient must not leak into a subsequent empty-token refresh rejection."""
        from agy_switcher.telemetry import probe_account_auth

        self._write_account_token(
            "stale-client-acc",
            access_token="ya29.expired",
            refresh_token="1//valid_refresh",
        )
        client = QuotaClient(timeout=0.5, engine=self.engine, fallback_quota_endpoint=None)

        # Prior call leaves last_error_type = "network" on client
        mock_urlopen.side_effect = urllib.error.URLError("Temporary DNS hiccup")
        self.assertEqual(client.fetch_quota("ya29.other"), {})
        self.assertEqual(client.last_error_type, "network")

        # Mock fetch_quota directly to simulate an auth failure without clearing client.last_error,
        # followed by a 200 token endpoint payload lacking access_token.
        mock_refresh_empty = MagicMock()
        mock_refresh_empty.read.return_value = json.dumps({"token_type": "Bearer"}).encode("utf-8")
        mock_refresh_empty.__enter__.return_value = mock_refresh_empty
        mock_urlopen.side_effect = [mock_refresh_empty]

        with patch.object(client, "fetch_quota", side_effect=urllib.error.HTTPError(
            client.quota_endpoint, 401, "Unauthorized", {}, None
        )):
            verdict = probe_account_auth(self.engine, "stale-client-acc", client=client)

        self.assertFalse(verdict.get("ok"))
        self.assertEqual(verdict.get("error_type"), "auth")
        self.assertFalse(verdict.get("fail_open"))

    def test_preflight_auth_persist_rejects_none_and_non_string_access_token(self):
        """Refreshed payload with access_token=None or non-string must not persist 'None' to token.json."""
        from agy_switcher.telemetry import probe_account_auth

        for bad_payload in ({"access_token": None}, {"access_token": 12345}, None):
            with self.subTest(bad_payload=bad_payload):
                token_path = self._write_account_token(
                    "bad-refresh-payload",
                    access_token="ya29.original_tok",
                    refresh_token="1//valid_refresh",
                )
                client = MagicMock(spec=QuotaClient)
                client.fetch_quota.side_effect = urllib.error.HTTPError(
                    "https://example.com", 401, "Unauthorized", {}, None
                )
                client.refresh_access_token.return_value = bad_payload
                client.last_error = None
                client.last_error_type = None

                verdict = probe_account_auth(self.engine, "bad-refresh-payload", client=client)
                self.assertFalse(verdict.get("ok"))
                self.assertEqual(verdict.get("error_type"), "auth")
                self.assertFalse(verdict.get("refreshed"))
                saved = json.loads(token_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["token"]["access_token"], "ya29.original_tok")

    @patch("urllib.request.urlopen")
    def test_preflight_auth_transient_refresh_429_and_captive_portal_fail_open(self, mock_urlopen):
        """HTTP 429 or captive-portal HTML during token refresh emits stderr warning and fails open."""
        import io
        from agy_switcher.telemetry import probe_account_auth

        self._write_account_token(
            "transient-refresh-acc",
            access_token="ya29.expired",
            refresh_token="1//valid_refresh",
        )
        client = QuotaClient(timeout=0.5, engine=self.engine, fallback_quota_endpoint=None)

        # Case 1: 401 -> 429 Too Many Requests on token endpoint
        mock_401 = urllib.error.HTTPError(client.quota_endpoint, 401, "Unauthorized", {}, None)
        mock_429 = urllib.error.HTTPError(client.token_endpoint, 429, "Too Many Requests", {}, None)
        mock_urlopen.side_effect = [mock_401, mock_429]

        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf):
            verdict_429 = probe_account_auth(self.engine, "transient-refresh-acc", client=client)

        self.assertTrue(verdict_429.get("ok"))
        self.assertTrue(verdict_429.get("fail_open"))
        self.assertFalse(verdict_429.get("refreshed"))
        self.assertIn("failing open", stderr_buf.getvalue())

        # Case 2: 401 -> captive portal HTML (JSONDecodeError) on token endpoint
        mock_401_b = urllib.error.HTTPError(client.quota_endpoint, 401, "Unauthorized", {}, None)
        mock_html = MagicMock()
        mock_html.read.return_value = b"<html><body>Sign in to Wi-Fi</body></html>"
        mock_html.__enter__.return_value = mock_html
        mock_urlopen.side_effect = [mock_401_b, mock_html]

        stderr_buf2 = io.StringIO()
        with patch("sys.stderr", stderr_buf2):
            verdict_html = probe_account_auth(self.engine, "transient-refresh-acc", client=client)

        self.assertTrue(verdict_html.get("ok"))
        self.assertTrue(verdict_html.get("fail_open"))
        self.assertFalse(verdict_html.get("refreshed"))
        self.assertIn("failing open", stderr_buf2.getvalue())

    def test_preflight_auth_stale_auth_state_does_not_contaminate_refresh_exception(self):
        """Stale client.last_error_type='auth' must not misclassify non-auth refresh exceptions."""
        import io
        from agy_switcher.telemetry import probe_account_auth

        self._write_account_token(
            "ssl-fail-acc",
            access_token="ya29.expired",
            refresh_token="1//valid_refresh",
        )
        client = MagicMock(spec=QuotaClient)
        client.last_error = "HTTP Error 401: Unauthorized"
        client.last_error_type = "auth"
        client.fetch_quota.return_value = {}
        client.refresh_access_token.side_effect = OSError("SSL handshake EOF")

        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf):
            verdict = probe_account_auth(self.engine, "ssl-fail-acc", client=client)

        self.assertTrue(verdict.get("ok"))
        self.assertTrue(verdict.get("fail_open"))
        self.assertFalse(verdict.get("refreshed"))
        self.assertIn("failing open", stderr_buf.getvalue())

    def test_preflight_auth_missing_malformed_and_invalid_account_names(self):
        """Missing/malformed token.json and invalid/traversal account names fail closed cleanly."""
        from agy_switcher.telemetry import probe_account_auth

        # Empty and path-traversal names
        for bad_name in ("", "   ", "../escape", "a/b", "a\\b", ".."):
            with self.subTest(bad_name=bad_name):
                verdict = probe_account_auth(self.engine, bad_name)
                self.assertFalse(verdict.get("ok"))
                self.assertEqual(verdict.get("error_type"), "validation")

        # Missing account
        verdict_missing = probe_account_auth(self.engine, "does-not-exist")
        self.assertFalse(verdict_missing.get("ok"))
        self.assertEqual(verdict_missing.get("error_type"), "auth")

        # Malformed token.json
        bad_dir = self.engine.accounts_dir / "corrupt-acc"
        bad_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        (bad_dir / "token.json").write_text("{not valid json", encoding="utf-8")
        verdict_corrupt = probe_account_auth(self.engine, "corrupt-acc")
        self.assertFalse(verdict_corrupt.get("ok"))
        self.assertEqual(verdict_corrupt.get("error_type"), "auth")

    @patch("urllib.request.urlopen")
    def test_preflight_network_fail_open_urlerror_timeout_and_5xx(self, mock_urlopen):
        """[AUTH-GATE-EDGE-001] URLError, TimeoutError, and HTTP 5xx emit stderr warning and fail open."""
        import io
        from agy_switcher.telemetry import probe_account_auth

        self._write_account_token(
            "work-acc",
            access_token="ya29.valid_local",
            refresh_token="1//valid_refresh",
        )

        transient_cases = [
            ("urlerror", urllib.error.URLError("Network unreachable")),
            ("timeout", TimeoutError("Request timed out")),
            (
                "http_503",
                urllib.error.HTTPError(
                    "https://daily-cloudcode-pa.googleapis.com",
                    503,
                    "Service Unavailable",
                    {},
                    None,
                ),
            ),
            (
                "http_501",
                urllib.error.HTTPError(
                    "https://daily-cloudcode-pa.googleapis.com",
                    501,
                    "Not Implemented",
                    {},
                    None,
                ),
            ),
        ]

        for label, side_exc in transient_cases:
            with self.subTest(case=label):
                mock_urlopen.reset_mock()
                mock_urlopen.side_effect = side_exc
                stderr_buf = io.StringIO()
                with patch("sys.stderr", stderr_buf):
                    verdict = probe_account_auth(self.engine, "work-acc")

                self.assertTrue(verdict.get("ok"))
                self.assertTrue(verdict.get("fail_open"))
                self.assertFalse(verdict.get("refreshed"))
                self.assertEqual(verdict.get("error_type"), "network")
                self.assertTrue(verdict.get("error"))
                stderr_out = stderr_buf.getvalue()
                self.assertIn("Warning:", stderr_out)
                self.assertIn("work-acc", stderr_out)
                self.assertIn("failing open", stderr_out)
                self.assertFalse(self.engine.cache_file.exists())

    @patch("urllib.request.urlopen")
    def test_preflight_network_fail_open_direct_exceptions_and_refresh_5xx(self, mock_urlopen):
        """Transient network/5xx errors raised directly or during 1x refresh emit warning and fail open."""
        import io
        from agy_switcher.telemetry import probe_account_auth

        self._write_account_token(
            "work-acc",
            access_token="ya29.valid_local",
            refresh_token="1//valid_refresh",
        )

        # Case 1: Direct exceptions raised by client.fetch_quota
        for label, exc in (
            ("direct_urlerror", urllib.error.URLError("DNS lookup failed")),
            ("direct_timeout", TimeoutError("Socket read timed out")),
            (
                "direct_http_503",
                urllib.error.HTTPError(
                    "https://daily-cloudcode-pa.googleapis.com",
                    503,
                    "Service Unavailable",
                    {},
                    None,
                ),
            ),
        ):
            with self.subTest(case=label):
                client = MagicMock(spec=QuotaClient)
                client.fetch_quota.side_effect = exc
                stderr_buf = io.StringIO()
                with patch("sys.stderr", stderr_buf):
                    verdict = probe_account_auth(self.engine, "work-acc", client=client)

                self.assertTrue(verdict.get("ok"))
                self.assertTrue(verdict.get("fail_open"))
                self.assertFalse(verdict.get("refreshed"))
                self.assertEqual(verdict.get("error_type"), "network")
                stderr_out = stderr_buf.getvalue()
                self.assertIn("Warning:", stderr_out)
                self.assertIn("failing open", stderr_out)

        # Case 2: 401 initial probe -> transient URLError / TimeoutError / HTTP 503 during refresh
        refresh_client = QuotaClient(timeout=0.5, engine=self.engine, fallback_quota_endpoint=None)
        for label, refresh_exc in (
            ("refresh_urlerror", urllib.error.URLError("Token endpoint unreachable")),
            ("refresh_timeout", TimeoutError("Token endpoint timed out")),
            (
                "refresh_503_proxy_text",
                urllib.error.HTTPError(
                    refresh_client.token_endpoint,
                    503,
                    "Service Unavailable (upstream unauthorized)",
                    {},
                    None,
                ),
            ),
        ):
            with self.subTest(case=label):
                mock_401 = urllib.error.HTTPError(
                    refresh_client.quota_endpoint, 401, "Unauthorized", {}, None
                )
                mock_urlopen.reset_mock()
                mock_urlopen.side_effect = [mock_401, refresh_exc]
                stderr_buf = io.StringIO()
                with patch("sys.stderr", stderr_buf):
                    verdict = probe_account_auth(self.engine, "work-acc", client=refresh_client)

                self.assertTrue(verdict.get("ok"))
                self.assertTrue(verdict.get("fail_open"))
                self.assertFalse(verdict.get("refreshed"))
                self.assertEqual(verdict.get("error_type"), "network")
                stderr_out = stderr_buf.getvalue()
                self.assertIn("Warning:", stderr_out)
                self.assertIn("work-acc", stderr_out)
                self.assertIn("failing open", stderr_out)

    @patch("urllib.request.urlopen")
    def test_preflight_auth_401_403_with_5xx_tokens_in_message_must_fail_closed(self, mock_urlopen):
        """HTTP 401/403 errors containing 5xx numbers (e.g. req=503, 500 ms) must NEVER fail open."""
        from agy_switcher.telemetry import probe_account_auth

        self._write_account_token(
            "revoked-acc",
            access_token="ya29.revoked",
            refresh_token="1//valid_refresh",
        )

        # Case 1: Mock client returning {} with last_error_type="http" and 401/403 + 5xx numbers
        for err_msg in (
            "HTTP Error 403: Forbidden (req=503)",
            "HTTP Error 401: Unauthorized (latency 500 ms, port 502)",
            "HTTP Error 400: Bad Request (invalid_grant, req=503)",
            "Access Forbidden (req=503)",
        ):
            with self.subTest(client_http_msg=err_msg):
                client = MagicMock(spec=QuotaClient)
                client.fetch_quota.return_value = {}
                client.last_error = err_msg
                client.last_error_type = "http"
                client.refresh_access_token.return_value = None

                verdict = probe_account_auth(self.engine, "revoked-acc", client=client)
                self.assertFalse(verdict.get("ok"))
                self.assertFalse(verdict.get("fail_open"))
                self.assertEqual(verdict.get("error_type"), "auth")

        # Case 2: Direct exception containing 403 + req=503
        client_exc = MagicMock(spec=QuotaClient)
        client_exc.fetch_quota.side_effect = RuntimeError("HTTP Error 403: Forbidden (req=503)")
        client_exc.refresh_access_token.return_value = None
        client_exc.last_error = None
        client_exc.last_error_type = None
        verdict_exc = probe_account_auth(self.engine, "revoked-acc", client=client_exc)
        self.assertFalse(verdict_exc.get("ok"))
        self.assertFalse(verdict_exc.get("fail_open"))
        self.assertEqual(verdict_exc.get("error_type"), "auth")

        # Case 3: Real QuotaClient receiving HTTPError 403 with req=503 in reason -> 403 on refresh
        real_client = QuotaClient(timeout=0.5, engine=self.engine, fallback_quota_endpoint=None)
        mock_403_probe = urllib.error.HTTPError(
            real_client.quota_endpoint, 403, "Forbidden (req=503)", {}, None
        )
        mock_403_refresh = urllib.error.HTTPError(
            real_client.token_endpoint, 403, "Forbidden (req=500)", {}, None
        )
        mock_urlopen.side_effect = [mock_403_probe, mock_403_refresh]
        verdict_real = probe_account_auth(self.engine, "revoked-acc", client=real_client)
        self.assertFalse(verdict_real.get("ok"))
        self.assertFalse(verdict_real.get("fail_open"))
        self.assertEqual(verdict_real.get("error_type"), "auth")

    @patch("urllib.request.urlopen")
    def test_preflight_network_fail_open_5xx_all_codes_socket_and_retry_paths(self, mock_urlopen):
        """All 5xx codes, socket.timeout, OSError/HTTPException, and post-refresh retry failures fail open with stderr warning."""
        import http.client
        import io
        import socket
        import ssl
        from agy_switcher.telemetry import probe_account_auth

        self._write_account_token(
            "work-acc",
            access_token="ya29.valid_local",
            refresh_token="1//valid_refresh",
        )

        # 1. Direct socket.timeout, OSError, ssl.SSLError, RemoteDisconnected, IncompleteRead
        for label, exc in (
            ("socket_timeout", socket.timeout("timed out")),
            ("oserror_net", OSError(101, "Network is unreachable")),
            ("ssl_eof", ssl.SSLError("EOF occurred in violation of protocol")),
            ("remote_disconnected", http.client.RemoteDisconnected("Remote end closed connection")),
            ("incomplete_read", http.client.IncompleteRead(b'{"groups":')),
        ):
            with self.subTest(direct_exc=label):
                mock_urlopen.reset_mock()
                mock_urlopen.side_effect = exc
                stderr_buf = io.StringIO()
                with patch("sys.stderr", stderr_buf):
                    verdict = probe_account_auth(self.engine, "work-acc")
                self.assertTrue(verdict.get("ok"))
                self.assertTrue(verdict.get("fail_open"))
                self.assertEqual(verdict.get("error_type"), "network")
                self.assertIn("Warning:", stderr_buf.getvalue())

        # 2. HTTP 500/501/502/503/504 during 1x refresh (both plain and with auth-like proxy wording)
        refresh_client = QuotaClient(timeout=0.5, engine=self.engine, fallback_quota_endpoint=None)
        for code in (500, 501, 502, 503, 504):
            for body_bytes in (b"upstream timeout", b'{"error": "unauthorized proxy"}'):
                with self.subTest(refresh_code=code, body=body_bytes):
                    mock_401 = urllib.error.HTTPError(
                        refresh_client.quota_endpoint, 401, "Unauthorized", {}, None
                    )
                    mock_5xx = urllib.error.HTTPError(
                        refresh_client.token_endpoint,
                        code,
                        "Server Error",
                        {},
                        io.BytesIO(body_bytes),
                    )
                    mock_urlopen.reset_mock()
                    mock_urlopen.side_effect = [mock_401, mock_5xx]
                    stderr_buf = io.StringIO()
                    with patch("sys.stderr", stderr_buf):
                        verdict = probe_account_auth(self.engine, "work-acc", client=refresh_client)
                    self.assertTrue(verdict.get("ok"))
                    self.assertTrue(verdict.get("fail_open"))
                    self.assertFalse(verdict.get("refreshed"))
                    self.assertEqual(verdict.get("error_type"), "network")
                    self.assertIn("Warning:", stderr_buf.getvalue())

        # 3. Mock client refresh returns None with last_error_type="http" + 503 proxy text, or None + timeout text
        for err_msg, err_type in (
            ("HTTP Error 503: Service Unavailable (upstream unauthorized)", "http"),
            ("Token endpoint timed out", None),
        ):
            with self.subTest(mock_refresh_err=err_msg, mock_refresh_type=err_type):
                m_client = MagicMock(spec=QuotaClient)
                m_client.fetch_quota.side_effect = urllib.error.HTTPError(
                    "https://daily-cloudcode-pa.googleapis.com", 401, "Unauthorized", {}, None
                )

                def _fail_refresh(_rt: str, _msg: str = err_msg, _typ: str | None = err_type) -> None:
                    m_client.last_error = _msg
                    m_client.last_error_type = _typ
                    return None

                m_client.refresh_access_token.side_effect = _fail_refresh
                stderr_buf = io.StringIO()
                with patch("sys.stderr", stderr_buf):
                    verdict = probe_account_auth(self.engine, "work-acc", client=m_client)
                self.assertTrue(verdict.get("ok"))
                self.assertTrue(verdict.get("fail_open"))
                self.assertEqual(verdict.get("error_type"), "network")
                self.assertIn("Warning:", stderr_buf.getvalue())

        # 4. 401 -> refresh succeeds -> retry probe hits URLError / TimeoutError / HTTP 503
        for retry_exc in (
            urllib.error.URLError("Retry DNS failed"),
            TimeoutError("Retry timed out"),
            urllib.error.HTTPError(
                refresh_client.quota_endpoint, 503, "Service Unavailable", {}, None
            ),
        ):
            with self.subTest(retry_exc=type(retry_exc).__name__):
                mock_401 = urllib.error.HTTPError(
                    refresh_client.quota_endpoint, 401, "Unauthorized", {}, None
                )
                mock_refresh_ok = MagicMock()
                mock_refresh_ok.read.return_value = json.dumps({
                    "access_token": "ya29.refreshed_for_retry",
                    "expires_in": 3600,
                }).encode("utf-8")
                mock_refresh_ok.__enter__.return_value = mock_refresh_ok

                mock_urlopen.reset_mock()
                mock_urlopen.side_effect = [mock_401, mock_refresh_ok, retry_exc]
                stderr_buf = io.StringIO()
                with patch("sys.stderr", stderr_buf):
                    verdict = probe_account_auth(self.engine, "work-acc", client=refresh_client)
                self.assertTrue(verdict.get("ok"))
                self.assertTrue(verdict.get("fail_open"))
                self.assertTrue(verdict.get("refreshed"))
                self.assertEqual(verdict.get("error_type"), "network")
                self.assertIn("Warning:", stderr_buf.getvalue())

    def test_quarantine_auto_clear_and_status_window_fetch_account_quota_recovery(self) -> None:
        """[AUDIT-HOOK-005] Healthy fetch_account_quota() clears auth_errors[alias] atomically while error responses preserve quarantine."""
        self._write_account_token(
            "automator",
            access_token="ya29.automator_tok",
            refresh_token="1//automator_refresh",
            expiry="2099-01-01T00:00:00Z",
        )
        self._write_account_token(
            "other-acc",
            access_token="ya29.other_tok",
            refresh_token="1//other_refresh",
            expiry="2099-01-01T00:00:00Z",
        )
        self.engine.record_auth_error(
            "automator",
            error="HTTP 403 Forbidden",
            error_type="auth",
            timestamp=1791201000.0,
        )
        self.engine.record_auth_error(
            "other-acc",
            error="HTTP 401 Unauthorized",
            error_type="auth",
            timestamp=1791201005.0,
        )

        # 1. Errored quota fetch (dict with "error" key) preserves auth_errors["automator"]
        class _ErrorReturningClient(QuotaClient):
            def fetch_quota(
                self,
                access_token: str | dict[str, Any],
                refresh_token: str | None = None,
                on_refresh: Any | None = None,
            ) -> dict[str, Any]:
                return {"error": "HTTP 403 Forbidden", "error_type": "auth"}

        err_client = _ErrorReturningClient(timeout=0.5, engine=self.engine, fallback_quota_endpoint=None)
        acc_name, err_quota = fetch_account_quota(self.engine, "automator", client=err_client)
        self.assertEqual(acc_name, "automator")
        self.assertIn("error", err_quota)
        self.assertIn("automator", self.engine.load_failover_state()["auth_errors"])
        listed_errored = {acc["name"]: acc for acc in self.engine.list_accounts()["accounts"]}
        self.assertIn("auth_error", listed_errored["automator"])

        # 2. Empty {} response from QuotaClient (e.g., empty models payload) also preserves auth_errors["automator"]
        empty_models_resp = MagicMock()
        empty_models_resp.read.return_value = json.dumps({"models": {}}).encode("utf-8")
        empty_models_resp.__enter__.return_value = empty_models_resp
        empty_client = QuotaClient(timeout=0.5, engine=self.engine, fallback_quota_endpoint=None)
        with patch("urllib.request.urlopen", return_value=empty_models_resp):
            _, empty_quota = fetch_account_quota(self.engine, "automator", client=empty_client)
        self.assertIn("error", empty_quota)
        self.assertIn("automator", self.engine.load_failover_state()["auth_errors"])

        # 3. HTTP 403 exception probe also preserves auth_errors["automator"]
        with patch(
            "urllib.request.urlopen",
            side_effect=urllib.error.HTTPError(
                empty_client.quota_endpoint, 403, "Forbidden", {}, io.BytesIO(b"Forbidden")
            ),
        ):
            _, exc_quota = fetch_account_quota(self.engine, "automator", client=empty_client)
        self.assertIn("error", exc_quota)
        self.assertIn("automator", self.engine.load_failover_state()["auth_errors"])

        # 3. Healthy live quota probe (no "error" key) clears auth_errors["automator"] atomically at 0600
        ok_response = MagicMock()
        ok_response.read.return_value = json.dumps(self.quota_ok_payload).encode("utf-8")
        ok_response.__enter__.return_value = ok_response

        ok_client = QuotaClient(timeout=0.5, engine=self.engine, fallback_quota_endpoint=None)
        with patch("urllib.request.urlopen", return_value=ok_response):
            ok_name, ok_quota = fetch_account_quota(self.engine, "automator", client=ok_client)

        self.assertEqual(ok_name, "automator")
        self.assertNotIn("error", ok_quota)
        self.assertIn("gemini", ok_quota)
        state_after = self.engine.load_failover_state()
        self.assertNotIn("automator", state_after["auth_errors"])
        self.assertIn("other-acc", state_after["auth_errors"])
        self.assertEqual(stat.S_IMODE(self.engine.failover_state_file.stat().st_mode), 0o600)

        listed_recovered = {acc["name"]: acc for acc in self.engine.list_accounts()["accounts"]}
        self.assertNotIn("auth_error", listed_recovered["automator"])
        self.assertIn("auth_error", listed_recovered["other-acc"])


class TestQuotaUaAffinityAndCachePropagation(unittest.TestCase):
    """Behavior tests for configurable User-Agent, endpoint affinity, and cached_at propagation."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.temp_dir.name)
        self.vault_dir = self.base_path / ".antigravity-vault"
        self.gemini_dir = self.base_path / ".gemini"
        self.legacy_root = self.base_path / ".agy-cli-manager"
        self.proc_dir = self.base_path / "proc"
        self.cache_dir = self.vault_dir / "cache"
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
        self.valid_quota_payload = {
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

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _clean_env(self) -> dict[str, str]:
        return {
            k: v
            for k, v in os.environ.items()
            if k not in {
                "AGY_QUOTA_USER_AGENT",
                "AGY_FALLBACK_CLOUD_CODE_ENDPOINT",
                "AGY_CLOUD_CODE_ENDPOINT",
                "CLOUD_CODE_ENDPOINT",
            }
        }

    def _write_account_token(
        self,
        alias: str,
        *,
        access_token: str = "ya29.valid_tok",
        refresh_token: str = "1//valid_refresh_tok",
        expiry: str = "2099-01-01T00:00:00Z",
    ) -> None:
        acc_dir = self.engine.accounts_dir / alias
        acc_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        token_payload: dict[str, Any] = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": "Bearer",
            "expiry": expiry,
        }
        payload = {
            "token": token_payload,
            "auth_method": "oauth",
            "id_token_email": f"{alias}@example.com",
        }
        (acc_dir / "token.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _mock_http_ok(self, payload: dict[str, Any] | None = None) -> MagicMock:
        resp = MagicMock()
        resp.read.return_value = json.dumps(payload or self.valid_quota_payload).encode("utf-8")
        resp.__enter__.return_value = resp
        return resp

    def test_ua_affinity_001_default_user_agent_zero_subprocess(self) -> None:
        """[UA-AFFINITY-001] Default User-Agent antigravity/hub/2.24.0 transmitted with zero subprocess overhead."""
        self.assertEqual(DEFAULT_QUOTA_USER_AGENT, "antigravity/hub/2.24.0")
        with patch.dict(os.environ, self._clean_env(), clear=True):
            with (
                patch("subprocess.run", side_effect=AssertionError("subprocess.run must not be called")),
                patch("subprocess.Popen", side_effect=AssertionError("subprocess.Popen must not be called")),
                patch("subprocess.check_output", side_effect=AssertionError("subprocess.check_output must not be called")),
                patch("subprocess.check_call", side_effect=AssertionError("subprocess.check_call must not be called")),
                patch("urllib.request.urlopen", return_value=self._mock_http_ok()) as mock_urlopen,
            ):
                client = QuotaClient(timeout=2.0, cache_dir=self.cache_dir)
                self.assertEqual(client.user_agent, "antigravity/hub/2.24.0")
                res = client.fetch_quota("valid-access-token")

        self.assertIn("gemini", res)
        self.assertEqual(mock_urlopen.call_count, 1)
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(req.get_header("User-agent"), "antigravity/hub/2.24.0")
        self.assertNotEqual(req.get_header("User-agent"), "Antigravity/2.5.5")

    def test_ua_affinity_002_env_and_constructor_user_agent_priority(self) -> None:
        """[UA-AFFINITY-002] AGY_QUOTA_USER_AGENT env var and explicit constructor user_agent override default."""
        base_env = self._clean_env()
        with patch.dict(os.environ, {**base_env, "AGY_QUOTA_USER_AGENT": "  antigravity/cli/1.5.18  "}, clear=True):
            self.assertEqual(resolve_quota_user_agent(), "antigravity/cli/1.5.18")
            with patch("urllib.request.urlopen", return_value=self._mock_http_ok()) as mock_urlopen:
                client_env = QuotaClient(cache_dir=self.cache_dir)
                client_env.fetch_quota("valid-access-token")
            req_env = mock_urlopen.call_args[0][0]
            self.assertEqual(req_env.get_header("User-agent"), "antigravity/cli/1.5.18")

        with patch.dict(os.environ, {**base_env, "AGY_QUOTA_USER_AGENT": "antigravity/cli/1.5.18"}, clear=True):
            self.assertEqual(
                resolve_quota_user_agent("  antigravity/hub/2.25.0  "),
                "antigravity/hub/2.25.0",
            )
            with patch("urllib.request.urlopen", return_value=self._mock_http_ok()) as mock_urlopen:
                client_arg = QuotaClient(cache_dir=self.cache_dir, user_agent="antigravity/hub/2.25.0")
                client_arg.fetch_quota("valid-access-token")
            req_arg = mock_urlopen.call_args[0][0]
            self.assertEqual(req_arg.get_header("User-agent"), "antigravity/hub/2.25.0")

    def test_ua_affinity_003_default_disables_cross_env_fallback(self) -> None:
        """[UA-AFFINITY-003] Same-Environment Endpoint Affinity disables default cross-environment fallback."""
        with patch.dict(os.environ, self._clean_env(), clear=True):
            self.assertIsNone(resolve_fallback_quota_endpoint())
            client = QuotaClient(cache_dir=self.cache_dir)
            self.assertEqual(client.quota_endpoint, DEFAULT_QUOTA_ENDPOINT)
            self.assertIsNone(client.fallback_quota_endpoint)
            self.assertEqual(
                DEFAULT_FALLBACK_QUOTA_ENDPOINT,
                "https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
            )

    def test_ua_affinity_004_opt_in_fallback_via_arg_and_env(self) -> None:
        """[UA-AFFINITY-004] Opt-in fallback enabled via constructor arg or AGY_FALLBACK_CLOUD_CODE_ENDPOINT."""
        base_env = self._clean_env()

        # Case 1: explicit constructor arg with HTTP 503 on primary
        with patch.dict(os.environ, base_env, clear=True):
            client_arg = QuotaClient(
                cache_dir=self.cache_dir,
                fallback_quota_endpoint="https://cloudcode-pa.googleapis.com",
            )
            err_503 = urllib.error.HTTPError(client_arg.quota_endpoint, 503, "Service Unavailable", {}, None)
            with patch("urllib.request.urlopen", side_effect=[err_503, self._mock_http_ok()]) as mock_urlopen:
                res_arg = client_arg.fetch_quota("valid-access-token")
            self.assertEqual(res_arg.get("gemini", {}).get("quota"), 90)
            self.assertEqual(mock_urlopen.call_count, 2)
            self.assertEqual(
                mock_urlopen.call_args_list[1][0][0].full_url,
                "https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
            )

        # Case 2: AGY_FALLBACK_CLOUD_CODE_ENDPOINT env var with TimeoutError on primary
        with patch.dict(
            os.environ,
            {**base_env, "AGY_FALLBACK_CLOUD_CODE_ENDPOINT": "https://custom-fallback.example.com"},
            clear=True,
        ):
            client_env = QuotaClient(cache_dir=self.cache_dir)
            with patch(
                "urllib.request.urlopen",
                side_effect=[TimeoutError("timed out"), self._mock_http_ok()],
            ) as mock_urlopen:
                res_env = client_env.fetch_quota("valid-access-token")
            self.assertEqual(res_env.get("gemini", {}).get("quota"), 90)
            self.assertEqual(mock_urlopen.call_count, 2)
            self.assertEqual(
                mock_urlopen.call_args_list[1][0][0].full_url,
                "https://custom-fallback.example.com/v1internal:retrieveUserQuotaSummary",
            )

    def test_ua_affinity_err_001_primary_failure_fails_honestly_to_cache(self) -> None:
        """[UA-AFFINITY-ERR-001] Primary timeout/503 under default affinity makes 1 call and falls back to disk cache."""
        self._write_account_token("work-acc", access_token="ya29.work_tok")
        with patch.dict(os.environ, self._clean_env(), clear=True):
            client = QuotaClient(timeout=0.5, engine=self.engine)
            client.save_cache(
                {
                    "timestamp": 1700000000.0,
                    "accounts": {
                        "work-acc": {
                            "cached_at": 1700000000.0,
                            "gemini": {"quota": 18, "reset_time": 1700200000},
                        }
                    },
                },
                merge=False,
            )

            for failure in (
                TimeoutError("primary timeout"),
                urllib.error.HTTPError(client.quota_endpoint, 503, "Service Unavailable", {}, None),
            ):
                with self.subTest(failure=type(failure).__name__):
                    with patch("urllib.request.urlopen", side_effect=failure) as mock_urlopen:
                        direct_res = client.fetch_quota("valid-access-token")
                        self.assertEqual(direct_res, {})
                        self.assertEqual(mock_urlopen.call_count, 1)
                        self.assertEqual(mock_urlopen.call_args[0][0].full_url, DEFAULT_QUOTA_ENDPOINT)

                    with patch("urllib.request.urlopen", side_effect=failure) as mock_urlopen:
                        _, acc_res = fetch_account_quota(self.engine, "work-acc", client=client)
                        self.assertEqual(acc_res.get("error_type"), "network")
                        self.assertEqual(mock_urlopen.call_count, 1)

                    data = {"active": "work-acc", "accounts": [{"name": "work-acc"}]}
                    with patch("urllib.request.urlopen", side_effect=failure) as mock_urlopen:
                        pipeline_res = run_quota_pipeline(self.engine, data, client=client)
                        self.assertEqual(mock_urlopen.call_count, 1)

                    work_entry = pipeline_res["accounts"][0]["quota"]["gemini"]
                    self.assertEqual(work_entry["quota"], 18)
                    self.assertTrue(work_entry["cached"])
                    self.assertEqual(work_entry["cached_at"], 1700000000.0)

    def test_ua_affinity_err_002_rejects_unsafe_or_empty_user_agent(self) -> None:
        """[UA-AFFINITY-ERR-002] CR/LF header-injection, whitespace-only, empty, or non-string user_agent falls back safely."""
        base_env = self._clean_env()
        invalid_candidates: list[Any] = [
            "antigravity/hub/2.24.0\r\nX-Injected: 1",
            "antigravity/hub/2.24.0\nX-Injected: 1",
            "antigravity/hub/2.24.0\rX-Injected: 1",
            "   ",
            "",
            12345,
        ]
        # Invalid arg falls back to valid env var
        with patch.dict(os.environ, {**base_env, "AGY_QUOTA_USER_AGENT": "antigravity/cli/1.5.18"}, clear=True):
            for bad in invalid_candidates:
                with self.subTest(bad=repr(bad), with_env=True):
                    self.assertEqual(resolve_quota_user_agent(bad), "antigravity/cli/1.5.18")

        # Invalid arg with unset env falls back to default
        with patch.dict(os.environ, base_env, clear=True):
            for bad in invalid_candidates:
                with self.subTest(bad=repr(bad), with_env=False):
                    self.assertEqual(resolve_quota_user_agent(bad), DEFAULT_QUOTA_USER_AGENT)

        # Invalid env var falls back cleanly to default
        for bad_env in ("bad\r\nX-Injected: 1", "bad\nline", "   ", ""):
            with patch.dict(os.environ, {**base_env, "AGY_QUOTA_USER_AGENT": bad_env}, clear=True):
                self.assertEqual(resolve_quota_user_agent(), DEFAULT_QUOTA_USER_AGENT)

    def test_ua_affinity_err_003_opted_in_fallback_also_failing_degrades_to_cache(self) -> None:
        """[UA-AFFINITY-ERR-003] Opted-in fallback failing alongside primary attempts 2 calls and degrades to cache."""
        self._write_account_token("work-acc", access_token="ya29.work_tok")
        base_env = self._clean_env()
        with patch.dict(
            os.environ,
            {**base_env, "AGY_FALLBACK_CLOUD_CODE_ENDPOINT": "https://custom-fallback.example.com"},
            clear=True,
        ):
            client = QuotaClient(timeout=0.5, engine=self.engine)
            client.save_cache(
                {
                    "timestamp": 1700000000.0,
                    "accounts": {
                        "work-acc": {
                            "cached_at": 1700000000.0,
                            "gemini": {"quota": 27, "reset_time": 1700200000},
                        }
                    },
                },
                merge=False,
            )

            for secondary_err, expected_err_type in (
                (TimeoutError("fallback timeout"), "network"),
                (
                    urllib.error.HTTPError(
                        "https://custom-fallback.example.com/v1internal:retrieveUserQuotaSummary",
                        502,
                        "Bad Gateway",
                        {},
                        None,
                    ),
                    "http",
                ),
            ):
                with self.subTest(secondary=expected_err_type):
                    primary_503 = urllib.error.HTTPError(
                        client.quota_endpoint, 503, "Service Unavailable", {}, None
                    )
                    with patch("urllib.request.urlopen", side_effect=[primary_503, secondary_err]) as mock_urlopen:
                        res = client.fetch_quota("valid-access-token")
                    self.assertEqual(res, {})
                    self.assertEqual(mock_urlopen.call_count, 2)
                    self.assertEqual(client.last_error_type, expected_err_type)

                    primary_503_pipe = urllib.error.HTTPError(
                        client.quota_endpoint, 503, "Service Unavailable", {}, None
                    )
                    data = {"active": "work-acc", "accounts": [{"name": "work-acc"}]}
                    with patch("urllib.request.urlopen", side_effect=[primary_503_pipe, secondary_err]) as mock_urlopen:
                        pipeline_res = run_quota_pipeline(self.engine, data, client=client)
                    self.assertEqual(mock_urlopen.call_count, 2)
                    self.assertEqual(pipeline_res["accounts"][0]["quota"]["gemini"]["quota"], 27)
                    self.assertTrue(pipeline_res["accounts"][0]["quota"]["gemini"]["cached"])

            on_disk = json.loads(client.cache_file.read_text(encoding="utf-8"))
            self.assertEqual(on_disk["accounts"]["work-acc"]["gemini"]["quota"], 27)
            self.assertNotIn("cached_at", on_disk["accounts"]["work-acc"]["gemini"])

    def test_ua_affinity_edge_001_identical_url_dedup_and_empty_string_suppression(self) -> None:
        """[UA-AFFINITY-EDGE-001] Identical URLs deduplicate to None and explicit '' suppresses env fallback."""
        base_env = self._clean_env()
        with patch.dict(
            os.environ,
            {**base_env, "AGY_FALLBACK_CLOUD_CODE_ENDPOINT": "https://cloudcode-pa.googleapis.com"},
            clear=True,
        ):
            qc_same = QuotaClient(
                cache_dir=self.cache_dir,
                quota_endpoint="https://cloudcode-pa.googleapis.com",
                fallback_quota_endpoint="https://cloudcode-pa.googleapis.com/",
            )
            self.assertIsNone(qc_same.fallback_quota_endpoint)

            qc_suppressed = QuotaClient(cache_dir=self.cache_dir, fallback_quota_endpoint="")
            self.assertIsNone(qc_suppressed.fallback_quota_endpoint)

            qc_ws_suppressed = QuotaClient(cache_dir=self.cache_dir, fallback_quota_endpoint="   ")
            self.assertIsNone(qc_ws_suppressed.fallback_quota_endpoint)

    def test_ua_affinity_edge_002_no_fallback_on_401_or_403(self) -> None:
        """[UA-AFFINITY-EDGE-002] Explicit opt-in fallback does NOT retry on HTTP 401 (no refresh) or 403."""
        with patch.dict(os.environ, self._clean_env(), clear=True):
            client = QuotaClient(
                cache_dir=self.cache_dir,
                fallback_quota_endpoint="https://cloudcode-pa.googleapis.com",
            )
            for status_code, reason in ((403, "Forbidden"), (401, "Unauthorized")):
                with self.subTest(status_code=status_code):
                    err = urllib.error.HTTPError(client.quota_endpoint, status_code, reason, {}, None)
                    with patch("urllib.request.urlopen", side_effect=err) as mock_urlopen:
                        res = client.fetch_quota("revoked-token")
                    self.assertEqual(res, {})
                    self.assertEqual(mock_urlopen.call_count, 1)
                    self.assertEqual(client.last_error_type, "auth")

    def test_cached_tel_001_pipeline_propagates_cached_at_without_mutating_disk_schema(self) -> None:
        """[CACHED-TEL-001] run_quota_pipeline() propagates cached_at onto fallback model dict without mutating disk schema."""
        self._write_account_token("standby-acc", access_token="ya29.standby")
        with patch.dict(os.environ, self._clean_env(), clear=True):
            client = QuotaClient(timeout=0.5, engine=self.engine)
            on_disk_payload = {
                "timestamp": 1700000000.0,
                "accounts": {
                    "standby-acc": {
                        "cached_at": 1700000000.0,
                        "gemini": {
                            "quota": 18,
                            "reset_time": 1700200000,
                            "buckets": {
                                "5h": {"quota": 100, "reset_time": 1700010000},
                                "weekly": {"quota": 18, "reset_time": 1700200000},
                            },
                        },
                    }
                },
            }
            client.save_cache(on_disk_payload, merge=False)

            data = {"active": "standby-acc", "accounts": [{"name": "standby-acc"}]}
            with patch("urllib.request.urlopen", side_effect=TimeoutError("network down")):
                res = run_quota_pipeline(self.engine, data, client=client)

            gemini = res["accounts"][0]["quota"]["gemini"]
            self.assertTrue(gemini["cached"])
            self.assertEqual(gemini["cached_at"], 1700000000.0)
            self.assertEqual(gemini["buckets"]["5h"]["quota"], 100)
            self.assertEqual(gemini["buckets"]["weekly"]["quota"], 18)

            disk_after = json.loads(client.cache_file.read_text(encoding="utf-8"))
            self.assertEqual(disk_after["accounts"]["standby-acc"]["cached_at"], 1700000000.0)
            self.assertNotIn("cached_at", disk_after["accounts"]["standby-acc"]["gemini"])

            # Legacy flat cache fallback path also propagates valid cached_at
            legacy_payload = {
                "timestamp": 1700000000.0,
                "accounts": {
                    "standby-acc": {
                        "cached_at": 1700000500.0,
                        "quota": 35,
                        "reset_time": 1700200000,
                    }
                },
            }
            client.cache_file.write_text(json.dumps(legacy_payload), encoding="utf-8")
            with patch("urllib.request.urlopen", side_effect=TimeoutError("network down")):
                legacy_res = run_quota_pipeline(self.engine, data, client=client)
            legacy_gemini = legacy_res["accounts"][0]["quota"]["gemini"]
            self.assertTrue(legacy_gemini["cached"])
            self.assertEqual(legacy_gemini["quota"], 35)
            self.assertEqual(legacy_gemini["cached_at"], 1700000500.0)

            # Invalid cached_at values (None, bool, non-numeric, <= 0, NaN, Inf) are rejected
            for bad_cached_at in (None, True, False, "not-a-number", 0, -100, float("nan"), float("inf")):
                with self.subTest(bad_cached_at=repr(bad_cached_at)):
                    class _StaticCacheClient(QuotaClient):
                        def load_cache(self) -> dict[str, Any]:
                            return {
                                "timestamp": 1700000000.0,
                                "accounts": {
                                    "standby-acc": {
                                        "cached_at": bad_cached_at,
                                        "gemini": {"quota": 18, "reset_time": 1700200000},
                                    }
                                },
                            }

                    bad_client = _StaticCacheClient(timeout=0.5, engine=self.engine)
                    with patch("urllib.request.urlopen", side_effect=TimeoutError("network down")):
                        bad_res = run_quota_pipeline(self.engine, data, client=bad_client)
                    self.assertNotIn("cached_at", bad_res["accounts"][0]["quota"]["gemini"])

    def test_cached_tel_edge_002_mixed_live_and_cached_preserves_historical_cached_at_and_caller_input(self) -> None:
        """[CACHED-TEL-EDGE-002] Mixed live-and-cached preserves independent cached_at and leaves caller data unmutated."""
        self._write_account_token("acc1", access_token="ya29.acc1_tok")
        self._write_account_token("acc2", access_token="ya29.acc2_tok")

        with patch.dict(os.environ, self._clean_env(), clear=True):
            client = QuotaClient(timeout=0.5, engine=self.engine)
            client.save_cache(
                {
                    "timestamp": 1700000000.0,
                    "accounts": {
                        "acc2": {
                            "cached_at": 1700000000.0,
                            "gemini": {"quota": 40, "reset_time": 1700200000},
                        }
                    },
                },
                merge=False,
            )

            original_acc1 = {"name": "acc1", "extra": "keep1"}
            original_acc2 = {"name": "acc2", "extra": "keep2"}
            caller_data: dict[str, Any] = {
                "active": "acc1",
                "accounts": [original_acc1, original_acc2],
            }

            def _selective_urlopen(req: urllib.request.Request, timeout: float = 2.0) -> MagicMock:
                auth_header = req.get_header("Authorization") or ""
                if "ya29.acc1_tok" in auth_header:
                    return self._mock_http_ok()
                raise TimeoutError("acc2 timed out")

            with patch("urllib.request.urlopen", side_effect=_selective_urlopen):
                res = run_quota_pipeline(self.engine, caller_data, client=client)

            by_name = {acc["name"]: acc for acc in res["accounts"]}
            self.assertFalse(by_name["acc1"]["quota"]["gemini"]["cached"])
            self.assertEqual(by_name["acc1"]["quota"]["gemini"]["quota"], 90)

            self.assertTrue(by_name["acc2"]["quota"]["gemini"]["cached"])
            self.assertEqual(by_name["acc2"]["quota"]["gemini"]["quota"], 40)
            self.assertEqual(by_name["acc2"]["quota"]["gemini"]["cached_at"], 1700000000.0)

            # Caller's original input dicts remain unmutated
            self.assertEqual(original_acc1, {"name": "acc1", "extra": "keep1"})
            self.assertEqual(original_acc2, {"name": "acc2", "extra": "keep2"})


class TestQuotaGatingDriftAndAuthGateSchema(unittest.TestCase):
    """Behavior tests for Quota Gating Drift detection and Pre-Flight Auth Gate schema fail-open."""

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

    def _clean_env(self) -> dict[str, str]:
        return {
            k: v
            for k, v in os.environ.items()
            if k not in {
                "AGY_QUOTA_USER_AGENT",
                "AGY_FALLBACK_CLOUD_CODE_ENDPOINT",
                "AGY_CLOUD_CODE_ENDPOINT",
                "CLOUD_CODE_ENDPOINT",
            }
        }

    def _write_account_token(
        self,
        alias: str,
        *,
        access_token: str = "ya29.valid_tok",
        refresh_token: str = "1//valid_refresh_tok",
        expiry: str = "2099-01-01T00:00:00Z",
    ) -> Path:
        acc_dir = self.engine.accounts_dir / alias
        acc_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        token_path = acc_dir / "token.json"
        payload = {
            "token": {
                "access_token": access_token,
                "refresh_token": refresh_token,
                "token_type": "Bearer",
                "expiry": expiry,
            },
            "auth_method": "oauth",
            "id_token_email": f"{alias}@example.com",
        }
        token_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return token_path

    def _mock_http_json(self, payload: object) -> MagicMock:
        resp = MagicMock()
        resp.read.return_value = json.dumps(payload).encode("utf-8")
        resp.__enter__.return_value = resp
        return resp

    def test_drift_det_001_non_gemini_only_groups_classified_as_schema_with_stderr(self) -> None:
        """[DRIFT-DET-001] HTTP 200 JSON omitting 'Gemini Models' sets error_type='schema' and stderr hint."""
        non_gemini_payload = {
            "groups": [
                {
                    "displayName": "Claude and GPT models",
                    "buckets": [{"bucketId": "claude-5h", "remainingFraction": 1.0}],
                }
            ]
        }
        client = QuotaClient(timeout=0.5, engine=self.engine)
        stderr_buf = io.StringIO()
        with patch("urllib.request.urlopen", return_value=self._mock_http_json(non_gemini_payload)), \
             patch("sys.stderr", stderr_buf):
            res = client.fetch_quota("valid-access-token")

        self.assertEqual(res, {})
        self.assertEqual(client.last_error_type, "schema")
        self.assertIsNotNone(client.last_error)
        assert client.last_error is not None
        self.assertIn("Gemini Models", client.last_error)
        self.assertIn("User-Agent", client.last_error)
        self.assertIn("AGY_QUOTA_USER_AGENT", client.last_error)
        self.assertIn("AGY_QUOTA_USER_AGENT", stderr_buf.getvalue())
        self.assertFalse(_is_auth_error({"error": client.last_error, "error_type": client.last_error_type}, client=client))
        self.assertFalse(_is_network_error({"error": client.last_error, "error_type": client.last_error_type}, client=client))
        self.assertFalse(_is_auth_error(client.last_error, client=client))
        self.assertFalse(_is_network_error(client.last_error, client=client))

    def test_drift_det_002_empty_groups_classified_as_schema_with_stderr(self) -> None:
        """[DRIFT-DET-002] HTTP 200 JSON with 'groups': [] reports Quota Gating Drift and AGY_QUOTA_USER_AGENT."""
        client = QuotaClient(timeout=0.5, engine=self.engine)
        stderr_buf = io.StringIO()
        with patch("urllib.request.urlopen", return_value=self._mock_http_json({"groups": []})), \
             patch("sys.stderr", stderr_buf):
            res = client.fetch_quota("valid-access-token")

        self.assertEqual(res, {})
        self.assertEqual(client.last_error_type, "schema")
        self.assertIsNotNone(client.last_error)
        assert client.last_error is not None
        self.assertIn("Quota Gating Drift", client.last_error)
        self.assertIn("AGY_QUOTA_USER_AGENT", client.last_error)
        stderr_text = stderr_buf.getvalue()
        self.assertIn("Quota Gating Drift", stderr_text)
        self.assertIn("AGY_QUOTA_USER_AGENT", stderr_text)

    def test_drift_det_003_public_telemetry_boundaries_surface_schema_without_quarantine_or_refresh(self) -> None:
        """[DRIFT-DET-003] fetch_account_quota and probe_account_auth preserve schema without quarantine or refresh."""
        self._write_account_token("work-acc", access_token="ya29.work", refresh_token="1//work_refresh")
        client = QuotaClient(timeout=0.5, engine=self.engine)

        with patch("urllib.request.urlopen", return_value=self._mock_http_json({"groups": []})), \
             patch.object(self.engine, "clear_auth_error", wraps=self.engine.clear_auth_error) as spy_clear, \
             patch.object(self.engine, "record_auth_error", wraps=self.engine.record_auth_error) as spy_record:
            acc_name, quota_payload = fetch_account_quota(self.engine, "work-acc", client=client)

        self.assertEqual(acc_name, "work-acc")
        self.assertEqual(quota_payload.get("error_type"), "schema")
        self.assertIn("AGY_QUOTA_USER_AGENT", str(quota_payload.get("error")))
        spy_clear.assert_not_called()
        spy_record.assert_not_called()
        self.assertEqual(self.engine.load_failover_state()["auth_errors"], {})

        stderr_buf = io.StringIO()
        with patch("urllib.request.urlopen", return_value=self._mock_http_json({"groups": []})) as mock_urlopen, \
             patch.object(client, "refresh_access_token", wraps=client.refresh_access_token) as spy_refresh, \
             patch("sys.stderr", stderr_buf):
            verdict = probe_account_auth(self.engine, "work-acc", client=client)

        self.assertEqual(mock_urlopen.call_count, 1)
        spy_refresh.assert_not_called()
        self.assertTrue(verdict["ok"])
        self.assertTrue(verdict["fail_open"])
        self.assertFalse(verdict["refreshed"])
        self.assertEqual(verdict.get("error_type"), "schema")
        self.assertIn("AGY_QUOTA_USER_AGENT", stderr_buf.getvalue())

    def test_drift_det_err_001_non_dict_root_or_empty_gemini_buckets_classified_as_schema(self) -> None:
        """[DRIFT-DET-ERR-001] Valid JSON non-dict roots ([], null, str, int) or empty Gemini buckets classify as 'schema'."""
        client = QuotaClient(timeout=0.5, engine=self.engine)
        cases: list[object] = [
            [],
            None,
            "unexpected-string",
            123,
            {"groups": [{"displayName": "Gemini Models", "buckets": []}]},
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                self.assertEqual(client.parse_quota_response(payload), {})
                stderr_buf = io.StringIO()
                with patch("urllib.request.urlopen", return_value=self._mock_http_json(payload)), \
                     patch("sys.stderr", stderr_buf):
                    res = client.fetch_quota("valid-access-token")
                self.assertEqual(res, {})
                self.assertEqual(client.last_error_type, "schema")
                self.assertIn("AGY_QUOTA_USER_AGENT", str(client.last_error))
                self.assertIn("AGY_QUOTA_USER_AGENT", stderr_buf.getvalue())

    def test_drift_det_err_002_malformed_non_json_retains_parse_error_type(self) -> None:
        """[DRIFT-DET-ERR-002] Truncated non-JSON, empty, HTML, or invalid UTF-8 HTTP 200 body retains 'parse'."""
        client = QuotaClient(timeout=0.5, engine=self.engine)
        for bad_body in (b"{broken json", b"<html>502</html>", b"", b"\xff\xfe"):
            with self.subTest(bad_body=bad_body):
                resp = MagicMock()
                resp.read.return_value = bad_body
                resp.__enter__.return_value = resp
                with patch("urllib.request.urlopen", return_value=resp):
                    res = client.fetch_quota("valid-access-token")
                self.assertEqual(res, {})
                self.assertEqual(client.last_error_type, "parse")

    def test_drift_det_edge_001_opt_in_fallback_not_retried_on_schema_drift(self) -> None:
        """[DRIFT-DET-EDGE-001] Opt-in fallback_quota_endpoint is NOT retried on HTTP 200 schema drift."""
        with patch.dict(os.environ, self._clean_env(), clear=True):
            client = QuotaClient(
                timeout=0.5,
                engine=self.engine,
                fallback_quota_endpoint="https://cloudcode-pa.googleapis.com",
            )
            self.assertIsNotNone(client.fallback_quota_endpoint)
            stderr_buf = io.StringIO()
            with patch("urllib.request.urlopen", return_value=self._mock_http_json({"groups": []})) as mock_urlopen, \
                 patch("sys.stderr", stderr_buf):
                res = client.fetch_quota("valid-access-token")

            self.assertEqual(res, {})
            self.assertEqual(mock_urlopen.call_count, 1)
            called_url = mock_urlopen.call_args[0][0].full_url
            self.assertEqual(called_url, client.quota_endpoint)
            self.assertEqual(client.last_error_type, "schema")

    def test_drift_det_edge_002_concurrent_threads_isolate_schema_auth_and_ok(self) -> None:
        """[DRIFT-DET-EDGE-002] Concurrent fetch_all_accounts_quota isolates schema, auth, and ok via threading.local."""
        self._write_account_token("acc-schema", access_token="ya29.tok_schema")
        self._write_account_token("acc-auth", access_token="ya29.tok_auth")
        self._write_account_token("acc-ok", access_token="ya29.tok_ok")

        client = QuotaClient(timeout=0.5, engine=self.engine)
        accounts = [{"name": "acc-schema"}, {"name": "acc-auth"}, {"name": "acc-ok"}]

        ok_payload = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {"bucketId": "five_hour", "remainingFraction": 0.85, "resetTime": "2026-12-01T12:00:00Z"},
                    ],
                }
            ]
        }

        def _selective_urlopen(req: urllib.request.Request, timeout: float = 2.0) -> MagicMock:
            auth = req.get_header("Authorization") or ""
            if "tok_schema" in auth:
                time.sleep(0.01)
                return self._mock_http_json({"groups": []})
            if "tok_auth" in auth:
                time.sleep(0.01)
                raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b"Forbidden"))
            return self._mock_http_json(ok_payload)

        with patch("urllib.request.urlopen", side_effect=_selective_urlopen):
            results = fetch_all_accounts_quota(self.engine, accounts, client=client, max_workers=3)

        self.assertEqual(results["acc-schema"]["error_type"], "schema")
        self.assertEqual(results["acc-auth"]["error_type"], "auth")
        self.assertEqual(results["acc-ok"]["gemini"]["quota"], 85)
        self.assertIsNone(client.last_error_type)

    def test_drift_det_edge_003_401_refresh_then_schema_drift_preserves_schema_and_token(self) -> None:
        """[DRIFT-DET-EDGE-003] 401 -> refresh -> 200 schema drift preserves error_type='schema' and persists token."""
        token_path = self._write_account_token(
            "work-acc",
            access_token="ya29.expired",
            refresh_token="1//valid_refresh",
        )
        client = QuotaClient(timeout=0.5, engine=self.engine)
        err_401 = urllib.error.HTTPError(
            client.quota_endpoint, 401, "Unauthorized", {}, io.BytesIO(b"Unauthorized")
        )
        refresh_ok = self._mock_http_json({"access_token": "ya29.refreshed_tok", "expires_in": 3600})
        drift_200 = self._mock_http_json({"groups": []})

        with patch("urllib.request.urlopen", side_effect=[err_401, refresh_ok, drift_200]):
            acc_name, payload = fetch_account_quota(self.engine, "work-acc", client=client)

        self.assertEqual(acc_name, "work-acc")
        self.assertEqual(payload.get("error_type"), "schema")
        self.assertNotIn("Token refresh rejected", str(payload.get("error")))
        persisted = json.loads(token_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["token"]["access_token"], "ya29.refreshed_tok")
        self.assertEqual(self.engine.load_failover_state()["auth_errors"], {})

    def test_auth_gate_schema_001_probe_fails_open_without_refresh(self) -> None:
        """[AUTH-GATE-SCHEMA-001] probe_account_auth fails open on error_type='schema' without refresh via real fetch_quota."""
        self._write_account_token("work-acc", access_token="ya29.work", refresh_token="1//work_refresh")
        client = QuotaClient(timeout=0.5, engine=self.engine)
        non_gemini_payload = {
            "groups": [
                {
                    "displayName": "Claude and GPT models",
                    "buckets": [{"bucketId": "claude-5h", "remainingFraction": 1.0}],
                }
            ]
        }

        stderr_buf = io.StringIO()
        with patch("urllib.request.urlopen", return_value=self._mock_http_json(non_gemini_payload)) as mock_urlopen, \
             patch.object(client, "refresh_access_token", wraps=client.refresh_access_token) as spy_refresh, \
             patch("sys.stderr", stderr_buf):
            verdict = probe_account_auth(self.engine, "work-acc", client=client)

        self.assertEqual(mock_urlopen.call_count, 1)
        spy_refresh.assert_not_called()
        self.assertEqual(
            verdict,
            {
                "ok": True,
                "account": "work-acc",
                "error": client.last_error,
                "error_type": "schema",
                "refreshed": False,
                "fail_open": True,
            },
        )
        self.assertIn("AGY_QUOTA_USER_AGENT", stderr_buf.getvalue())

    def test_auth_gate_schema_002_switch_tokens_succeeds_without_quarantine_during_schema_drift(self) -> None:
        """[AUTH-GATE-SCHEMA-002] switch_tokens(..., verify_auth=True) activates account without quarantine on schema drift."""
        self._write_account_token("primary-acc", access_token="ya29.primary")
        self._write_account_token("work-acc", access_token="ya29.work")
        self.engine.set_active_name("primary-acc")

        stderr_buf = io.StringIO()
        with patch("urllib.request.urlopen", return_value=self._mock_http_json({"groups": []})), \
             patch.object(self.engine, "restart_language_server", return_value=True), \
             patch("sys.stderr", stderr_buf):
            result = self.engine.switch_tokens("work-acc", restart_server=True, verify_auth=True)

        self.assertEqual(result["active"], "work-acc")
        self.assertEqual(self.engine.get_active_name(), "work-acc")
        self.assertEqual(self.engine.load_failover_state()["auth_errors"], {})
        self.assertIn("AGY_QUOTA_USER_AGENT", stderr_buf.getvalue())

    def test_auth_gate_schema_err_001_post_refresh_reprobe_schema_fails_open(self) -> None:
        """[AUTH-GATE-SCHEMA-ERR-001] 401 -> 1x refresh -> post-refresh schema drift fails open with refreshed=True."""
        self._write_account_token("primary-acc", access_token="ya29.primary")
        work_token_path = self._write_account_token(
            "work-acc",
            access_token="ya29.expired",
            refresh_token="1//valid_refresh",
        )
        self.engine.set_active_name("primary-acc")

        client = QuotaClient(timeout=0.5, engine=self.engine)
        err_401 = urllib.error.HTTPError(
            client.quota_endpoint, 401, "Unauthorized", {}, io.BytesIO(b"Unauthorized")
        )
        refresh_ok = self._mock_http_json({"access_token": "ya29.fresh_tok", "expires_in": 3600})
        drift_200 = self._mock_http_json({"groups": []})

        stderr_buf = io.StringIO()
        with patch("urllib.request.urlopen", side_effect=[err_401, refresh_ok, drift_200]), \
             patch("sys.stderr", stderr_buf):
            verdict = probe_account_auth(self.engine, "work-acc", client=client)

        self.assertTrue(verdict["ok"])
        self.assertEqual(verdict["account"], "work-acc")
        self.assertEqual(verdict.get("error_type"), "schema")
        self.assertTrue(verdict["refreshed"])
        self.assertTrue(verdict["fail_open"])
        self.assertIn("AGY_QUOTA_USER_AGENT", stderr_buf.getvalue())
        persisted = json.loads(work_token_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["token"]["access_token"], "ya29.fresh_tok")

        # Also verify full switch_tokens(..., verify_auth=True) activates refreshed token without quarantine
        work_token_path2 = self._write_account_token(
            "work-acc-switch",
            access_token="ya29.expired2",
            refresh_token="1//valid_refresh2",
        )
        err_401_2 = urllib.error.HTTPError(
            client.quota_endpoint, 401, "Unauthorized", {}, io.BytesIO(b"Unauthorized")
        )
        refresh_ok_2 = self._mock_http_json({"access_token": "ya29.fresh_tok2", "expires_in": 3600})
        drift_200_2 = self._mock_http_json({"groups": []})

        with patch("urllib.request.urlopen", side_effect=[err_401_2, refresh_ok_2, drift_200_2]), \
             patch.object(self.engine, "restart_language_server", return_value=True):
            res = self.engine.switch_tokens("work-acc-switch", restart_server=True, verify_auth=True)

        self.assertEqual(res["active"], "work-acc-switch")
        self.assertEqual(self.engine.load_failover_state()["auth_errors"], {})
        live_desktop = json.loads(self.engine.desktop_token_file.read_text(encoding="utf-8"))
        self.assertEqual(live_desktop["token"]["access_token"], "ya29.fresh_tok2")
        self.assertEqual(
            json.loads(work_token_path2.read_text(encoding="utf-8"))["token"]["access_token"],
            "ya29.fresh_tok2",
        )

    def test_auth_gate_schema_edge_001_custom_ua_still_fails_closed_on_403(self) -> None:
        """[AUTH-GATE-SCHEMA-EDGE-001] Confirmed HTTP 401/403 stays fail-closed even with custom AGY_QUOTA_USER_AGENT."""
        from agy_switcher.exceptions import AccountAuthError

        self._write_account_token("primary-acc", access_token="ya29.primary")
        self._write_account_token("revoked-acc", access_token="ya29.revoked", refresh_token="1//revoked_ref")
        self.engine.set_active_name("primary-acc")

        env_with_ua = self._clean_env()
        env_with_ua["AGY_QUOTA_USER_AGENT"] = "antigravity/hub/2.99.0"

        with patch.dict(os.environ, env_with_ua, clear=True):
            err_403 = urllib.error.HTTPError(
                "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
                403,
                "Forbidden",
                {},
                io.BytesIO(b"Forbidden"),
            )
            with patch("urllib.request.urlopen", side_effect=err_403):
                verdict = probe_account_auth(self.engine, "revoked-acc")

            self.assertFalse(verdict["ok"])
            self.assertEqual(verdict.get("error_type"), "auth")
            self.assertFalse(verdict["fail_open"])

            err_403_switch = urllib.error.HTTPError(
                "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
                403,
                "Forbidden",
                {},
                io.BytesIO(b"Forbidden"),
            )
            with patch("urllib.request.urlopen", side_effect=err_403_switch), \
                 patch.object(self.engine, "restart_language_server") as mock_restart:
                with self.assertRaises(AccountAuthError):
                    self.engine.switch_tokens("revoked-acc", restart_server=True, verify_auth=True)
                mock_restart.assert_not_called()

            self.assertIn("revoked-acc", self.engine.load_failover_state()["auth_errors"])
            self.assertEqual(self.engine.get_active_name(), "primary-acc")

    def test_auth_gate_schema_edge_002_normalized_error_type_and_missing_last_error_type(self) -> None:
        """[AUTH-GATE-SCHEMA-EDGE-002] Padded ' SCHEMA ' normalizes to 'schema', missing last_error_type fails open, and schema blocks c_err auth bleed."""
        self._write_account_token("work-acc", access_token="ya29.work", refresh_token="1//work_refresh")

        class _StubClient:
            def __init__(self, err: str | None, err_type: str | None) -> None:
                self.last_error = err
                self.last_error_type = err_type
                self.refresh_called = False

            def fetch_quota(self, _access_token: str) -> dict[str, Any]:
                return {}

            def refresh_access_token(self, _refresh_token: str) -> dict[str, Any] | None:
                self.refresh_called = True
                return None

        padded_client = _StubClient("Missing Gemini Models", " SCHEMA ")
        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf):
            verdict_schema = probe_account_auth(self.engine, "work-acc", client=padded_client)  # type: ignore[arg-type]
        self.assertTrue(verdict_schema["ok"])
        self.assertTrue(verdict_schema["fail_open"])
        self.assertEqual(verdict_schema.get("error_type"), "schema")
        self.assertFalse(padded_client.refresh_called)
        self.assertIn("AGY_QUOTA_USER_AGENT", stderr_buf.getvalue())

        # Schema error_type must prevent stale/ambiguous client.last_error text from triggering auth bleed
        padded_client.last_error = "unrelated 401 token phrase"
        self.assertFalse(_is_auth_error("unclassified string", client=padded_client))

        missing_type_client = _StubClient("Temporary empty response", None)
        with patch("sys.stderr", io.StringIO()):
            verdict_missing = probe_account_auth(self.engine, "work-acc", client=missing_type_client)  # type: ignore[arg-type]
        self.assertTrue(verdict_missing["ok"])
        self.assertTrue(verdict_missing["fail_open"])
        self.assertEqual(verdict_missing.get("error_type"), "network")
        self.assertFalse(missing_type_client.refresh_called)


class TestValidationRequiredParsingAndCache(unittest.TestCase):
    """[VERIFY-PARSE-* / VERIFY-EPHEM-003] HTTP 403 VALIDATION_REQUIRED parsing and ephemeral cache exclusion."""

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
        access_token: str = "ya29.valid_tok",
        refresh_token: str = "1//valid_refresh_tok",
    ) -> Path:
        acc_dir = self.engine.accounts_dir / alias
        acc_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        token_path = acc_dir / "token.json"
        payload: dict[str, Any] = {
            "token": {
                "access_token": access_token,
                "refresh_token": refresh_token,
                "token_type": "Bearer",
                "expiry": "2099-01-01T00:00:00Z",
            },
            "auth_method": "oauth",
            "id_token_email": email if email is not None else f"{alias}@example.com",
        }
        token_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return token_path

    def _make_403_error(self, url: str, body: bytes, reason: str = "Forbidden") -> tuple[urllib.error.HTTPError, Any]:
        read_sizes: list[int | None] = []
        state = {"closed": False, "bytes_read": 0}

        class _TrackedStream:
            def __init__(self, raw: bytes) -> None:
                self._buf = io.BytesIO(raw)

            def read(self, size: int | None = -1) -> bytes:
                read_sizes.append(size)
                chunk = self._buf.read(size)
                state["bytes_read"] += len(chunk)
                return chunk

            def close(self) -> None:
                state["closed"] = True
                self._buf.close()

        stream = _TrackedStream(body)
        err = urllib.error.HTTPError(url, 403, reason, {}, stream)  # type: ignore[arg-type]
        return err, (read_sizes, state)

    def test_reexport_identity_and_constant(self) -> None:
        """Layer 0 constants/normalizer and MAX_HTTP_ERROR_BODY_BYTES maintain exact object identity in telemetry."""
        from agy_switcher import models, security, telemetry

        self.assertIs(telemetry.VALIDATION_REQUIRED_REASON, models.VALIDATION_REQUIRED_REASON)
        self.assertIs(telemetry.ALLOWED_VALIDATION_HOST, models.ALLOWED_VALIDATION_HOST)
        self.assertIs(telemetry.normalize_validation_url, security.normalize_validation_url)
        self.assertEqual(telemetry.MAX_HTTP_ERROR_BODY_BYTES, 8192)

    def test_verify_parse_001_http_403_error_info_bounded_read_and_reset(self) -> None:
        """[VERIFY-PARSE-001] HTTP 403 google.rpc.ErrorInfo VALIDATION_REQUIRED parses safely and resets on subsequent calls."""
        validation_url = (
            "https://accounts.google.com/signin/continue"
            "?sarp=1&scc=1&plt=AKgnsbtToken123"
            "&continue=https%3A%2F%2Faccounts.google.com%2F"
            "&flowName=GlifWebSignIn&authuser"
        )
        body = json.dumps(
            {
                "error": {
                    "code": 403,
                    "message": "Verification required",
                    "status": "PERMISSION_DENIED",
                    "details": [
                        {
                            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                            "reason": "VALIDATION_REQUIRED",
                            "domain": "cloudcode-pa.googleapis.com",
                            "metadata": {"validation_url": validation_url},
                        }
                    ],
                }
            }
        ).encode("utf-8")

        client = QuotaClient(timeout=0.5, engine=self.engine)
        err, (read_sizes, state) = self._make_403_error(client.quota_endpoint, body)
        stderr_buf = io.StringIO()
        with patch("urllib.request.urlopen", side_effect=err), patch("sys.stderr", stderr_buf):
            res = client.fetch_quota("valid-access-token")

        self.assertEqual(res, {})
        self.assertTrue(state["closed"])
        self.assertTrue(read_sizes)
        self.assertTrue(all(s is not None and s <= 8192 for s in read_sizes))
        self.assertEqual(client.last_error_type, "auth")
        self.assertEqual(client.last_error_reason, "VALIDATION_REQUIRED")
        self.assertIsNotNone(client.last_error)
        assert client.last_error is not None
        self.assertIn("HTTP Error 403", client.last_error)
        self.assertIn("VALIDATION_REQUIRED", client.last_error)
        self.assertEqual(client.last_validation_url, validation_url)
        self.assertNotIn("accounts.google.com", stderr_buf.getvalue())
        self.assertNotIn("AKgnsbtToken123", stderr_buf.getvalue())

        # Subsequent fetch_quota() must reset last_error_reason and last_validation_url
        ok_resp = MagicMock()
        ok_resp.read.return_value = json.dumps(
            {
                "groups": [
                    {
                        "displayName": "Gemini Models",
                        "buckets": [{"bucketId": "five_hour", "remainingFraction": 0.9}],
                    }
                ]
            }
        ).encode("utf-8")
        ok_resp.__enter__.return_value = ok_resp
        with patch("urllib.request.urlopen", return_value=ok_resp):
            ok_res = client.fetch_quota("valid-access-token")
        self.assertEqual(ok_res["gemini"]["quota"], 90)
        self.assertIsNone(client.last_error_reason)
        self.assertIsNone(client.last_validation_url)

        # Re-populate via 403, then verify refresh_access_token() resets both fields too
        err2, _ = self._make_403_error(client.quota_endpoint, body)
        with patch("urllib.request.urlopen", side_effect=err2), patch("sys.stderr", io.StringIO()):
            client.fetch_quota("valid-access-token")
        self.assertEqual(client.last_error_reason, "VALIDATION_REQUIRED")
        self.assertIsNotNone(client.last_validation_url)

        refresh_resp = MagicMock()
        refresh_resp.read.return_value = json.dumps({"access_token": "ya29.fresh", "expires_in": 3600}).encode("utf-8")
        refresh_resp.__enter__.return_value = refresh_resp
        with patch("urllib.request.urlopen", return_value=refresh_resp):
            client.refresh_access_token("1//refresh")
        self.assertIsNone(client.last_error_reason)
        self.assertIsNone(client.last_validation_url)

        # Also verify empty access_token early return resets both fields
        err3, _ = self._make_403_error(client.quota_endpoint, body)
        with patch("urllib.request.urlopen", side_effect=err3), patch("sys.stderr", io.StringIO()):
            client.fetch_quota("valid-access-token")
        self.assertEqual(client.last_error_reason, "VALIDATION_REQUIRED")
        client.fetch_quota("")
        self.assertIsNone(client.last_error_reason)
        self.assertIsNone(client.last_validation_url)

    def test_verify_parse_003_help_links_fallback(self) -> None:
        """[VERIFY-PARSE-003] Falls back to first allowlisted accounts.google.com URL in google.rpc.Help.links."""
        help_url = "https://accounts.google.com/signin/continue?plt=HelpToken99&authuser"
        metadata_variants: list[dict[str, Any]] = [
            {},
            {"validation_url": ""},
            {"validation_url": "https://evil.example.com/phish?plt=Bad"},
        ]
        client = QuotaClient(timeout=0.5, engine=self.engine)

        for idx, metadata in enumerate(metadata_variants):
            with self.subTest(case=idx, metadata=metadata):
                body = json.dumps(
                    {
                        "error": {
                            "code": 403,
                            "details": [
                                {
                                    "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                                    "reason": "VALIDATION_REQUIRED",
                                    "metadata": metadata,
                                },
                                {
                                    "@type": "type.googleapis.com/google.rpc.Help",
                                    "links": [
                                        {"description": "Docs", "url": "https://support.google.com/help"},
                                        {"description": "Verify", "url": help_url},
                                    ],
                                },
                            ],
                        }
                    }
                ).encode("utf-8")
                err, _ = self._make_403_error(client.quota_endpoint, body)
                with patch("urllib.request.urlopen", side_effect=err), patch("sys.stderr", io.StringIO()):
                    res = client.fetch_quota("valid-access-token")
                self.assertEqual(res, {})
                self.assertEqual(client.last_error_reason, "VALIDATION_REQUIRED")
                self.assertEqual(client.last_validation_url, help_url)

    def test_verify_parse_004_fetch_account_quota_binds_token_identity_email(self) -> None:
        """[VERIFY-PARSE-004] fetch_account_quota resolves Token Identity email and binds authuser in validation_url."""
        self._write_account_token("new-acc", email="new-acc@gmail.com")
        raw_url = "https://accounts.google.com/signin/continue?plt=LivePlt1&flowName=GlifWebSignIn&authuser"
        body = json.dumps(
            {
                "error": {
                    "code": 403,
                    "details": [
                        {
                            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                            "reason": "VALIDATION_REQUIRED",
                            "metadata": {"validation_url": raw_url},
                        }
                    ],
                }
            }
        ).encode("utf-8")

        client = QuotaClient(timeout=0.5, engine=self.engine)
        err_str, _ = self._make_403_error(client.quota_endpoint, body)
        with patch("urllib.request.urlopen", side_effect=err_str), patch("sys.stderr", io.StringIO()):
            acc_name, payload = fetch_account_quota(self.engine, "new-acc", client=client)

        self.assertEqual(acc_name, "new-acc")
        self.assertEqual(payload.get("error_type"), "auth")
        self.assertEqual(payload.get("error_reason"), "VALIDATION_REQUIRED")
        v_url = payload.get("validation_url", "")
        self.assertIn("plt=LivePlt1", v_url)
        self.assertTrue(v_url.endswith("authuser=new-acc%40gmail.com"))

        # Also verify dict account input carrying explicit email
        err_dict, _ = self._make_403_error(client.quota_endpoint, body)
        with patch("urllib.request.urlopen", side_effect=err_dict), patch("sys.stderr", io.StringIO()):
            acc_name2, payload2 = fetch_account_quota(
                self.engine,
                {"name": "new-acc", "email": "alice+work@example.com"},
                client=client,
            )
        self.assertEqual(acc_name2, "new-acc")
        self.assertEqual(payload2.get("error_reason"), "VALIDATION_REQUIRED")
        self.assertIn("plt=LivePlt1", payload2.get("validation_url", ""))
        self.assertTrue(payload2.get("validation_url", "").endswith("authuser=alice%2Bwork%40example.com"))

        # Also verify JWT id_token resolution when id_token_email is absent
        import base64

        jwt_header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').decode("ascii").rstrip("=")
        jwt_payload = base64.urlsafe_b64encode(b'{"email":"jwt-user@gmail.com"}').decode("ascii").rstrip("=")
        jwt_token_path = self._write_account_token("jwt-acc", email="")
        jwt_data = json.loads(jwt_token_path.read_text(encoding="utf-8"))
        jwt_data.pop("id_token_email", None)
        jwt_data["id_token"] = f"{jwt_header}.{jwt_payload}.sig"
        jwt_token_path.write_text(json.dumps(jwt_data, indent=2), encoding="utf-8")

        err_jwt, _ = self._make_403_error(client.quota_endpoint, body)
        with patch("urllib.request.urlopen", side_effect=err_jwt), patch("sys.stderr", io.StringIO()):
            acc_jwt, payload_jwt = fetch_account_quota(self.engine, "jwt-acc", client=client)
        self.assertEqual(acc_jwt, "jwt-acc")
        self.assertEqual(payload_jwt.get("error_reason"), "VALIDATION_REQUIRED")
        self.assertTrue(payload_jwt.get("validation_url", "").endswith("authuser=jwt-user%40gmail.com"))

    def test_verify_parse_err_002_oversized_malformed_html_and_oserror_fail_safely(self) -> None:
        """[VERIFY-PARSE-ERR-002] Oversized, truncated JSON, HTML, and OSError 403 bodies cap reads, close stream, and fail safely."""
        client = QuotaClient(timeout=0.5, engine=self.engine)
        oversized = (
            b'{"error":{"details":[{"@type":"google.rpc.ErrorInfo","reason":"VALIDATION_REQUIRED","padding":"'
            + (b"x" * 65536)
            + b'"}]}}'
        )
        truncated = b'{"error": {"details": ['
        proxy_html = b"<html>403 Forbidden</html>"

        for label, body in (
            ("oversized_64kb", oversized),
            ("truncated_json", truncated),
            ("proxy_html", proxy_html),
        ):
            with self.subTest(case=label):
                err, (read_sizes, state) = self._make_403_error(client.quota_endpoint, body)
                with patch("urllib.request.urlopen", side_effect=err), patch("sys.stderr", io.StringIO()):
                    res = client.fetch_quota("token")
                self.assertEqual(res, {})
                self.assertTrue(state["closed"])
                self.assertTrue(read_sizes)
                self.assertTrue(all(s is not None and s <= 8192 for s in read_sizes))
                self.assertLessEqual(state["bytes_read"], 8192)
                self.assertEqual(client.last_error_type, "auth")
                self.assertIsNone(client.last_error_reason)
                self.assertIsNone(client.last_validation_url)
                self.assertIn("HTTP Error 403", str(client.last_error))

        with self.subTest(case="oserror_on_read"):
            os_state = {"closed": False}

            class _FailingStream:
                def read(self, _size: int = -1) -> bytes:
                    raise OSError("broken pipe")

                def close(self) -> None:
                    os_state["closed"] = True

            err_os = urllib.error.HTTPError(
                client.quota_endpoint, 403, "Forbidden", {}, _FailingStream()  # type: ignore[arg-type]
            )
            with patch("urllib.request.urlopen", side_effect=err_os), patch("sys.stderr", io.StringIO()):
                res = client.fetch_quota("token")
            self.assertEqual(res, {})
            self.assertTrue(os_state["closed"])
            self.assertEqual(client.last_error_type, "auth")
            self.assertIsNone(client.last_error_reason)
            self.assertIsNone(client.last_validation_url)
            self.assertIn("HTTP Error 403", str(client.last_error))

    def test_verify_parse_err_003_spoofed_foreign_url_dropped(self) -> None:
        """[VERIFY-PARSE-ERR-003] Spoofed foreign validation_url retains error_reason but drops unsafe URL."""
        self._write_account_token("acc1", email="acc1@example.com")
        body = json.dumps(
            {
                "error": {
                    "code": 403,
                    "details": [
                        {
                            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                            "reason": "VALIDATION_REQUIRED",
                            "metadata": {"validation_url": "https://phishing.example.com/verify?plt=abc"},
                        }
                    ],
                }
            }
        ).encode("utf-8")

        client = QuotaClient(timeout=0.5, engine=self.engine)
        err1, _ = self._make_403_error(client.quota_endpoint, body)
        with patch("urllib.request.urlopen", side_effect=err1), patch("sys.stderr", io.StringIO()):
            res = client.fetch_quota("token")
        self.assertEqual(res, {})
        self.assertEqual(client.last_error_reason, "VALIDATION_REQUIRED")
        self.assertIsNone(client.last_validation_url)

        err2, _ = self._make_403_error(client.quota_endpoint, body)
        with patch("urllib.request.urlopen", side_effect=err2), patch("sys.stderr", io.StringIO()):
            acc_name, payload = fetch_account_quota(self.engine, "acc1", client=client)
        self.assertEqual(acc_name, "acc1")
        self.assertEqual(payload.get("error_reason"), "VALIDATION_REQUIRED")
        self.assertNotIn("validation_url", payload)

    def test_verify_parse_edge_002_concurrent_threads_isolate_validation_state(self) -> None:
        """[VERIFY-PARSE-EDGE-002] Concurrent fetch_all_accounts_quota isolates thread-local validation metadata."""
        self._write_account_token("acc_verify_a", email="a@example.com", access_token="tok-a")
        self._write_account_token("acc_verify_b", email="b@example.com", access_token="tok-b")
        self._write_account_token("acc_generic_403", email="g@example.com", access_token="tok-403")
        self._write_account_token("acc_ok", email="ok@example.com", access_token="tok-ok")

        client = QuotaClient(timeout=0.5, engine=self.engine)
        barrier = threading.Barrier(4, timeout=5.0)

        def _body_for(plt: str) -> bytes:
            return json.dumps(
                {
                    "error": {
                        "code": 403,
                        "details": [
                            {
                                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                                "reason": "VALIDATION_REQUIRED",
                                "metadata": {
                                    "validation_url": f"https://accounts.google.com/signin/continue?plt={plt}&authuser"
                                },
                            }
                        ],
                    }
                }
            ).encode("utf-8")

        def _mock_urlopen(req: urllib.request.Request, timeout: float = 0.5) -> Any:
            auth = req.headers.get("Authorization", "")
            barrier.wait()
            if auth == "Bearer tok-a":
                err, _ = self._make_403_error(req.full_url, _body_for("PltA"))
                raise err
            if auth == "Bearer tok-b":
                err, _ = self._make_403_error(req.full_url, _body_for("PltB"))
                raise err
            if auth == "Bearer tok-403":
                err, _ = self._make_403_error(req.full_url, b"Forbidden")
                raise err
            if auth == "Bearer tok-ok":
                resp = MagicMock()
                resp.read.return_value = json.dumps(
                    {
                        "groups": [
                            {
                                "displayName": "Gemini Models",
                                "buckets": [{"bucketId": "five_hour", "remainingFraction": 0.9}],
                            }
                        ]
                    }
                ).encode("utf-8")
                resp.__enter__.return_value = resp
                return resp
            raise AssertionError(f"Unexpected auth header: {auth}")

        accounts: list[dict[str, Any]] = [
            {"name": "acc_verify_a"},
            {"name": "acc_verify_b"},
            {"name": "acc_generic_403"},
            {"name": "acc_ok"},
        ]
        with patch("urllib.request.urlopen", side_effect=_mock_urlopen), patch("sys.stderr", io.StringIO()):
            results = fetch_all_accounts_quota(self.engine, accounts, client=client, max_workers=4)

        self.assertEqual(results["acc_verify_a"].get("error_reason"), "VALIDATION_REQUIRED")
        self.assertIn("plt=PltA", results["acc_verify_a"].get("validation_url", ""))
        self.assertIn("authuser=a%40example.com", results["acc_verify_a"].get("validation_url", ""))

        self.assertEqual(results["acc_verify_b"].get("error_reason"), "VALIDATION_REQUIRED")
        self.assertIn("plt=PltB", results["acc_verify_b"].get("validation_url", ""))
        self.assertIn("authuser=b%40example.com", results["acc_verify_b"].get("validation_url", ""))

        self.assertEqual(results["acc_generic_403"].get("error_type"), "auth")
        self.assertNotIn("error_reason", results["acc_generic_403"])
        self.assertNotIn("validation_url", results["acc_generic_403"])

        self.assertEqual(results["acc_ok"]["gemini"]["quota"], 90)

    def test_verify_ephem_003_save_and_load_cache_exclude_validation_errors_and_urls(self) -> None:
        """[VERIFY-EPHEM-003] save_cache and load_cache exclude VALIDATION_REQUIRED entries and strip validation_url."""
        client = QuotaClient(timeout=0.5, engine=self.engine)
        payload = {
            "validation_url": "https://accounts.google.com/signin/continue?plt=TopLeak",
            "meta": [{"validation_url": "https://accounts.google.com/signin/continue?plt=ListLeak"}],
            "accounts": {
                "ok-acc": {
                    "gemini": {"quota": 90, "reset_time": 1700000000},
                    "validation_url": "https://accounts.google.com/signin/continue?plt=NestedLeak",
                },
                "verify-acc": {
                    "error": "HTTP Error 403: Forbidden (VALIDATION_REQUIRED)",
                    "error_type": "auth",
                    "error_reason": "VALIDATION_REQUIRED",
                    "validation_url": "https://accounts.google.com/signin/continue?plt=SecretPlt1&authuser=v%40example.com",
                },
                "reason-only-acc": {
                    "error_reason": "VALIDATION_REQUIRED",
                    "gemini": {"quota": 40, "reset_time": 1700000000},
                },
            },
        }

        client.save_cache(payload, merge=True)
        raw_bytes = Path(client.cache_file).read_bytes()
        raw_text = raw_bytes.decode("utf-8")
        self.assertNotIn("validation_url", raw_text)
        self.assertNotIn("accounts.google.com", raw_text)
        self.assertNotIn("plt=", raw_text)

        loaded = client.load_cache()
        self.assertIn("ok-acc", loaded["accounts"])
        self.assertEqual(loaded["accounts"]["ok-acc"]["gemini"]["quota"], 90)
        self.assertNotIn("verify-acc", loaded["accounts"])
        self.assertNotIn("reason-only-acc", loaded["accounts"])
        self.assertNotIn("validation_url", loaded)
        self.assertNotIn("validation_url", loaded["accounts"]["ok-acc"])

        # Tampered cache file on disk must also be stripped on load_cache()
        tampered = {
            "timestamp": 1700000000.0,
            "validation_url": "https://accounts.google.com/signin/continue?plt=DiskTop",
            "accounts": {
                "ok-acc": {
                    "cached_at": 1700000000.0,
                    "gemini": {"quota": 85, "reset_time": 1700000000},
                    "validation_url": "https://accounts.google.com/signin/continue?plt=DiskAcc",
                },
                "bad-acc": {
                    "error_reason": "VALIDATION_REQUIRED",
                    "gemini": {"quota": 10, "reset_time": 1700000000},
                },
            },
        }
        Path(client.cache_file).write_text(json.dumps(tampered, indent=2), encoding="utf-8")
        cleaned = client.load_cache()
        self.assertNotIn("validation_url", cleaned)
        self.assertIn("ok-acc", cleaned["accounts"])
        self.assertNotIn("validation_url", cleaned["accounts"]["ok-acc"])
        self.assertNotIn("bad-acc", cleaned["accounts"])
        cleaned_disk_text = Path(client.cache_file).read_text(encoding="utf-8")
        self.assertNotIn("validation_url", cleaned_disk_text)
        self.assertNotIn("accounts.google.com", cleaned_disk_text)
        self.assertNotIn("plt=", cleaned_disk_text)


if __name__ == "__main__":
    unittest.main()


