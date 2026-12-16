"""Unit tests for Layer 0 Verification Gate models, URL normalizer, and scrubber."""

from __future__ import annotations

import ast
from pathlib import Path
import sys
import unittest
from typing import get_type_hints
from urllib.parse import parse_qs, urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_switcher import models, security


class TestLayer0VerificationGate(unittest.TestCase):
    """Behavior tests for Layer 0 verification gate models, normalizer, and scrubber."""

    def test_verify_parse_002_binds_authuser_across_variants(self) -> None:
        """[VERIFY-PARSE-002] normalize_validation_url binds authuser=<encoded email> across all variants."""
        base_params = (
            "sarp=1&scc=1&plt=AKgnsbtToken123"
            "&continue=https%3A%2F%2Fexample.test%2F"
            "&flowName=GlifWebSignIn"
        )
        variants = {
            "trailing_blank_authuser": f"https://accounts.google.com/signin/continue?{base_params}&authuser#step1",
            "empty_authuser": f"https://accounts.google.com/signin/continue?{base_params}&authuser=#step1",
            "numeric_authuser": f"https://accounts.google.com/signin/continue?{base_params}&authuser=0#step1",
            "duplicate_authuser": f"https://accounts.google.com/signin/continue?{base_params}&authuser=0&authuser=1#step1",
            "missing_authuser": f"https://accounts.google.com/signin/continue?{base_params}#step1",
            "explicit_port_443": f"https://accounts.google.com:443/signin/continue?{base_params}&authuser=0#step1",
        }

        target_email = "alice+work@example.com"
        for case_name, raw_url in variants.items():
            with self.subTest(case=case_name):
                normalized = security.normalize_validation_url(raw_url, email=target_email)
                self.assertIsNotNone(normalized)
                assert normalized is not None
                self.assertTrue(
                    normalized.startswith("https://accounts.google.com"),
                    f"Unexpected prefix in {normalized!r}",
                )
                self.assertEqual(normalized.count("authuser="), 1)
                self.assertIn("authuser=alice%2Bwork%40example.com", normalized)
                self.assertIn("plt=AKgnsbtToken123", normalized)
                self.assertIn("sarp=1", normalized)
                self.assertIn("scc=1", normalized)
                self.assertIn("flowName=GlifWebSignIn", normalized)

                parsed = urlsplit(normalized)
                self.assertEqual(parsed.scheme, "https")
                self.assertEqual(parsed.hostname, "accounts.google.com")
                self.assertEqual(parsed.path, "/signin/continue")
                self.assertEqual(parsed.fragment, "step1")
                query = parse_qs(parsed.query, keep_blank_values=True)
                self.assertEqual(query.get("authuser"), [target_email])
                self.assertEqual(query.get("plt"), ["AKgnsbtToken123"])
                self.assertEqual(query.get("continue"), ["https://example.test/"])
                self.assertEqual(query.get("sarp"), ["1"])
                self.assertEqual(query.get("scc"), ["1"])
                self.assertEqual(query.get("flowName"), ["GlifWebSignIn"])

    def test_verify_parse_err_001_rejects_unsafe_and_malformed_urls(self) -> None:
        """[VERIFY-PARSE-ERR-001] normalize_validation_url strictly returns None on unsafe/malformed URLs."""
        candidates: dict[str, object] = {
            "http_scheme": "http://accounts.google.com/signin?plt=1",
            "foreign_host": "https://evil.com/signin?plt=1",
            "suffix_spoof": "https://accounts.google.com.evil.com/signin",
            "subdomain_spoof": "https://evil.accounts.google.com/signin",
            "userinfo_foreign": "https://accounts.google.com@evil.com/signin",
            "userinfo_same_host": "https://user:pass@accounts.google.com/signin",
            "non_443_port_8443": "https://accounts.google.com:8443/signin",
            "non_443_port_80": "https://accounts.google.com:80/signin",
            "invalid_port": "https://accounts.google.com:notaport/signin",
            "javascript_scheme": "javascript:alert(1)",
            "data_scheme": "data:text/html,<script>alert(1)</script>",
            "crlf_injection": "https://accounts.google.com/signin\r\nX-Injected: 1",
            "del_control_char": "https://accounts.google.com/signin\x7f",
            "empty_string": "",
            "whitespace_only": "   ",
            "none_value": None,
            "non_string_int": 12345,
        }

        for case_name, candidate in candidates.items():
            with self.subTest(case=case_name):
                result = security.normalize_validation_url(
                    candidate,  # type: ignore[arg-type]
                    email="user@example.com",
                )
                self.assertIsNone(result)

    def test_verify_parse_edge_001_absent_or_invalid_email_returns_url_unchanged(self) -> None:
        """[VERIFY-PARSE-EDGE-001] Absent, blank, non-str, or control-char email returns allowlisted URL unchanged."""
        allowlisted_url = "https://accounts.google.com/signin/continue?plt=Tok77&authuser"
        invalid_emails: dict[str, object] = {
            "none": None,
            "empty": "",
            "whitespace": "   ",
            "newline": "bad\n@example.com",
            "carriage_return": "bad\r@example.com",
            "del_char": "bad\x7f@example.com",
            "non_string": 42,
        }

        for case_name, bad_email in invalid_emails.items():
            with self.subTest(case=case_name):
                result = security.normalize_validation_url(
                    allowlisted_url,
                    email=bad_email,  # type: ignore[arg-type]
                )
                self.assertEqual(result, allowlisted_url)

    def test_layer0_scrub_001_scrubber_models_and_dag(self) -> None:
        """[LAYER0-SCRUB-001] Scrubber strips validation URLs/plt=, models define schemas, Layer 0 DAG holds."""
        self.assertEqual(models.VALIDATION_REQUIRED_REASON, "VALIDATION_REQUIRED")
        self.assertEqual(models.ALLOWED_VALIDATION_HOST, "accounts.google.com")
        self.assertIn("VALIDATION_REQUIRED_REASON", models.__all__)
        self.assertIn("ALLOWED_VALIDATION_HOST", models.__all__)
        self.assertIn("normalize_validation_url", security.__all__)
        self.assertIn("scrub_validation_urls", security.__all__)

        auth_error_hints = get_type_hints(models.AuthErrorEntry)
        self.assertIn("error_reason", auth_error_hints)
        self.assertIs(auth_error_hints["error_reason"], str)
        self.assertNotIn("validation_url", auth_error_hints)
        self.assertIn("error_reason", models.AuthErrorEntry.__optional_keys__)

        auth_probe_hints = get_type_hints(models.AuthProbeResult)
        self.assertIn("error_reason", auth_probe_hints)
        self.assertIn("validation_url", auth_probe_hints)
        self.assertIs(auth_probe_hints["error_reason"], str)
        self.assertIs(auth_probe_hints["validation_url"], str)
        self.assertIn("error_reason", models.AuthProbeResult.__optional_keys__)
        self.assertIn("validation_url", models.AuthProbeResult.__optional_keys__)

        self.assertEqual(security.scrub_validation_urls(""), "")
        plain = "HTTP Error 403: Forbidden (VALIDATION_REQUIRED)"
        self.assertEqual(security.scrub_validation_urls(plain), plain)

        with_https = (
            "Auth failed (VALIDATION_REQUIRED): visit "
            "https://accounts.google.com/signin/continue?sarp=1&plt=SecretPlt123&authuser=a%40b.com "
            "to unlock"
        )
        scrubbed_https = security.scrub_validation_urls(with_https)
        self.assertNotIn("accounts.google.com", scrubbed_https)
        self.assertNotIn("plt=", scrubbed_https)
        self.assertNotIn("SecretPlt123", scrubbed_https)
        self.assertIn("Auth failed (VALIDATION_REQUIRED): visit", scrubbed_https)
        self.assertIn("to unlock", scrubbed_https)

        with_http = "Redirected to http://accounts.google.com/signin?plt=HttpTok99 during probe"
        scrubbed_http = security.scrub_validation_urls(with_http)
        self.assertNotIn("accounts.google.com", scrubbed_http)
        self.assertNotIn("plt=", scrubbed_http)
        self.assertNotIn("HttpTok99", scrubbed_http)
        self.assertIn("Redirected to", scrubbed_http)
        self.assertIn("during probe", scrubbed_http)

        with_plt = "Failover aborted on token ?plt=StandalonePlt88&flowName=GlifWebSignIn before retry"
        scrubbed_plt = security.scrub_validation_urls(with_plt)
        self.assertNotIn("plt=", scrubbed_plt)
        self.assertNotIn("StandalonePlt88", scrubbed_plt)
        self.assertIn("Failover aborted on token", scrubbed_plt)
        self.assertIn("before retry", scrubbed_plt)

        # Verify Layer 0 AST DAG invariants on models.py and security.py
        pkg_dir = REPO_ROOT / "scripts" / "agy_switcher"
        models_tree = ast.parse((pkg_dir / "models.py").read_text(encoding="utf-8"))
        for node in ast.walk(models_tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(alias.name.startswith("agy_switcher"))
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertFalse(node.module.startswith("agy_switcher"))

        security_tree = ast.parse((pkg_dir / "security.py").read_text(encoding="utf-8"))
        allowed_security_internal = {"agy_switcher.exceptions", "agy_switcher.models"}
        for node in ast.walk(security_tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("agy_switcher"):
                        self.assertIn(alias.name, allowed_security_internal)
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.startswith("agy_switcher"):
                    self.assertIn(node.module, allowed_security_internal)

    def test_adversarial_uppercase_ports_and_whitespace(self) -> None:
        """Adversarial: uppercase scheme/host, explicit :443 vs invalid ports, and whitespace trimming."""
        # Uppercase scheme/host canonicalizes cleanly both with and without email
        upper_url = "HTTPS://ACCOUNTS.GOOGLE.COM:443/signin/continue?plt=Tok1&authuser"
        self.assertEqual(
            security.normalize_validation_url(upper_url),
            "https://accounts.google.com/signin/continue?plt=Tok1&authuser",
        )
        self.assertEqual(
            security.normalize_validation_url(upper_url, email="  alice@example.com  "),
            "https://accounts.google.com/signin/continue?plt=Tok1&authuser=alice%40example.com",
        )

        # Leading/trailing ASCII spaces on raw_url are trimmed cleanly
        padded_url = "   https://accounts.google.com/signin/continue?plt=Tok1   "
        self.assertEqual(
            security.normalize_validation_url(padded_url),
            "https://accounts.google.com/signin/continue?plt=Tok1",
        )
        self.assertEqual(
            security.normalize_validation_url(padded_url, email="alice@example.com"),
            "https://accounts.google.com/signin/continue?plt=Tok1&authuser=alice%40example.com",
        )

        # Non-443 and malformed ports must all return None
        bad_ports = [
            "https://accounts.google.com:8443/signin?plt=1",
            "https://accounts.google.com:0/signin?plt=1",
            "https://accounts.google.com:99999/signin?plt=1",
            "https://accounts.google.com:-1/signin?plt=1",
            "https://accounts.google.com:abc/signin?plt=1",
            "https://accounts.google.com:/signin?plt=1",
            "https://accounts.google.com:443:443/signin?plt=1",
            "https://accounts.google.com./signin?plt=1",
            "https://accounts.google.com\\@evil.com/signin?plt=1",
        ]
        for candidate in bad_ports:
            with self.subTest(candidate=candidate):
                self.assertIsNone(security.normalize_validation_url(candidate, email="alice@example.com"))
                self.assertIsNone(security.normalize_validation_url(candidate))

    def test_adversarial_percent_encoding_and_case_variant_authuser(self) -> None:
        """Adversarial: percent-encoding of continue/plt, path/fragment, and case-variant authuser keys."""
        raw_url = (
            "https://accounts.google.com/signin/v2%2Fchallenge"
            "?sarp=1&plt=Tok%2B1%2F2%203"
            "&continue=https%3a%2f%2fexample.test%2fa%20b%2Bc"
            "&flag&AuthUser=0&AUTHUSER=1&%61uthuser=2"
            "#step%202"
        )
        normalized = security.normalize_validation_url(raw_url, email="alice+work@example.com")
        self.assertEqual(
            normalized,
            "https://accounts.google.com/signin/v2%2Fchallenge"
            "?sarp=1&plt=Tok%2B1%2F2%203"
            "&continue=https%3a%2f%2fexample.test%2fa%20b%2Bc"
            "&flag&authuser=alice%2Bwork%40example.com"
            "#step%202",
        )

    def test_adversarial_control_chars_in_url_and_email(self) -> None:
        """Adversarial: NUL, TAB, CR, LF, DEL anywhere in raw_url or email."""
        valid_url = "https://accounts.google.com/signin/continue?plt=Tok77&authuser"
        for ctrl in ("\x00", "\t", "\r", "\n", "\x7f"):
            with self.subTest(ctrl=repr(ctrl)):
                self.assertIsNone(security.normalize_validation_url(f"{valid_url}{ctrl}", email="a@b.com"))
                self.assertIsNone(security.normalize_validation_url(f"{ctrl}{valid_url}", email="a@b.com"))
                self.assertEqual(
                    security.normalize_validation_url(valid_url, email=f"user{ctrl}@example.com"),
                    valid_url,
                )
                self.assertEqual(
                    security.normalize_validation_url(valid_url, email=f"{ctrl}user@example.com"),
                    valid_url,
                )

    def test_adversarial_scrubber_punctuation_and_non_google_plt(self) -> None:
        """Adversarial: scrub_validation_urls preserves surrounding punctuation and non-plt identifiers."""
        cases = [
            (
                "Visit (https://accounts.google.com/signin?plt=Secret123&authuser=0).",
                "Visit ([REDACTED]).",
            ),
            (
                'Visit "https://accounts.google.com/signin?plt=Secret123", please.',
                'Visit "[REDACTED]", please.',
            ),
            (
                "Visit https://accounts.google.com/signin?plt=Secret123, then retry.",
                "Visit [REDACTED], then retry.",
            ),
            (
                "Link: `https://accounts.google.com/signin?plt=Secret123`; done!",
                "Link: `[REDACTED]`; done!",
            ),
            (
                "Error on plt=SecretPlt99.",
                "Error on [REDACTED].",
            ),
            (
                "Proxy callback https://proxy.example.com/cb?foo=1&plt=SecretPlt99&bar=2, failed!",
                "Proxy callback https://proxy.example.com/cb?foo=1[REDACTED], failed!",
            ),
            (
                "Preserves safe identifier my_plt=harmless_value without false redaction.",
                "Preserves safe identifier my_plt=harmless_value without false redaction.",
            ),
        ]
        for raw_text, expected in cases:
            with self.subTest(raw_text=raw_text):
                scrubbed = security.scrub_validation_urls(raw_text)
                self.assertEqual(scrubbed, expected)
                self.assertNotIn("accounts.google.com", scrubbed)
                self.assertNotIn("Secret123", scrubbed)
                self.assertNotIn("SecretPlt99", scrubbed)

    def test_adversarial_typeddict_python310_compatibility(self) -> None:
        """Adversarial: AuthErrorEntry and AuthProbeResult avoid NotRequired and work at runtime."""
        models_source = (REPO_ROOT / "scripts" / "agy_switcher" / "models.py").read_text(encoding="utf-8")
        self.assertNotIn("NotRequired", models_source)

        err_entry: models.AuthErrorEntry = {
            "timestamp": 1700000000.0,
            "error": "HTTP Error 403",
            "error_type": "auth",
            "error_reason": models.VALIDATION_REQUIRED_REASON,
        }
        self.assertEqual(err_entry["error_reason"], "VALIDATION_REQUIRED")

        probe_res: models.AuthProbeResult = {
            "ok": False,
            "account": "acc1",
            "refreshed": False,
            "fail_open": False,
            "error_reason": models.VALIDATION_REQUIRED_REASON,
            "validation_url": "https://accounts.google.com/signin?plt=1",
        }
        self.assertEqual(probe_res["validation_url"], "https://accounts.google.com/signin?plt=1")


if __name__ == "__main__":
    unittest.main()
