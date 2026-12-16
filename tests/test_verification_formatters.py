"""Hermetic unit tests for Verification Gate CLI formatters and doctor clauses."""

from __future__ import annotations

import ast
import copy
from pathlib import Path
import sys
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_switcher.formatters import (
    format_accounts_listicle,
    format_accounts_table,
    format_diagnostic_report,
)
from agy_switcher.models import (
    VALIDATION_REQUIRED_REASON,
    DiagnosticItem,
    DiagnosticReport,
)


class TestVerificationFormatters(unittest.TestCase):
    """Public-seam tests for Verification Required rendering, URL footers, and doctor clauses."""

    def test_verify_cli_002_live_validation_required_renders_403_and_targeted_url_footer(self) -> None:
        """[VERIFY-CLI-002] Live VALIDATION_REQUIRED renders 'Verification Required (403)' and Targeted URL footer."""
        target_url = (
            "https://accounts.google.com/signin/continue"
            "?plt=Tok42&authuser=new%40example.com"
        )
        data = {
            "active": "healthy",
            "accounts": [
                {
                    "name": "healthy",
                    "email": "healthy@example.com",
                    "is_active": True,
                    "valid": True,
                    "quota": {"gemini": {"quota": 90, "cached": False}},
                },
                {
                    "name": "new-acc",
                    "email": "new@example.com",
                    "is_active": False,
                    "valid": True,
                    "quota": {
                        "gemini": None,
                        "claude": None,
                        "error": "HTTP Error 403: Forbidden (VALIDATION_REQUIRED)",
                        "error_type": "auth",
                        "error_reason": VALIDATION_REQUIRED_REASON,
                        "validation_url": target_url,
                    },
                },
            ],
        }
        snapshot = copy.deepcopy(data)

        table_out = format_accounts_table(data, show_quota=True)
        listicle_out = format_accounts_listicle(data, show_quota=True)

        # Ensure inputs are not mutated
        self.assertEqual(data, snapshot)

        for view_name, out in (("table", table_out), ("listicle", listicle_out)):
            with self.subTest(view=view_name):
                self.assertIn("Verification Required (403)", out)
                self.assertNotIn("Error / Unreachable", out)
                self.assertIn(target_url, out)

                url_lines = [line for line in out.splitlines() if target_url in line]
                self.assertEqual(len(url_lines), 1)
                footer_line = url_lines[0]
                self.assertIn("new-acc", footer_line)
                # Verbatim URL with no trailing punctuation
                self.assertTrue(
                    footer_line.endswith(target_url),
                    f"URL must not have trailing punctuation: {footer_line!r}",
                )
                lowered = footer_line.lower()
                self.assertIn("incognito", lowered)
                self.assertTrue(
                    "new@example.com" in footer_line or "target google account" in lowered,
                    f"Expected target Google account profile guidance in {footer_line!r}",
                )

    def test_verify_cli_003_missing_email_emits_allowlisted_url_with_incognito_advisory(self) -> None:
        """[VERIFY-CLI-003] Live VALIDATION_REQUIRED with email=None emits allowlisted URL and Incognito advisory."""
        allowlisted_url = "https://accounts.google.com/signin/continue?plt=Tok88&authuser"
        data = {
            "active": "no-email-acc",
            "accounts": [
                {
                    "name": "no-email-acc",
                    "email": None,
                    "is_active": True,
                    "valid": True,
                    "quota": {
                        "gemini": None,
                        "claude": None,
                        "error": "HTTP Error 403: Forbidden (VALIDATION_REQUIRED)",
                        "error_type": "auth",
                        "error_reason": VALIDATION_REQUIRED_REASON,
                        "validation_url": allowlisted_url,
                    },
                }
            ],
        }

        for view_name, out in (
            ("table", format_accounts_table(data, show_quota=True)),
            ("listicle", format_accounts_listicle(data, show_quota=True)),
        ):
            with self.subTest(view=view_name):
                self.assertIn("Verification Required (403)", out)
                self.assertNotIn("Error / Unreachable", out)
                url_lines = [line for line in out.splitlines() if allowlisted_url in line]
                self.assertEqual(len(url_lines), 1)
                footer_line = url_lines[0]
                self.assertIn("no-email-acc", footer_line)
                self.assertTrue(footer_line.endswith(allowlisted_url))
                lowered = footer_line.lower()
                self.assertIn("incognito", lowered)
                self.assertTrue(
                    "email" in lowered and ("absent" in lowered or "unavailable" in lowered or "missing" in lowered),
                    f"Expected explicit absent-email advisory in {footer_line!r}",
                )

    def test_verify_cli_err_001_untrusted_non_string_or_none_url_suppressed_safely(self) -> None:
        """[VERIFY-CLI-ERR-001] Untrusted foreign URLs, non-string values, or None are suppressed safely."""
        bad_urls: list[tuple[str, object]] = [
            ("foreign_host", "https://evil.example.com/phish"),
            ("http_scheme", "http://accounts.google.com/signin/continue?plt=Bad1"),
            ("non_string_int", 12345),
            ("none_value", None),
        ]

        for case_name, bad_url in bad_urls:
            data = {
                "active": "spoof-acc",
                "accounts": [
                    {
                        "name": "spoof-acc",
                        "email": "spoof@example.com",
                        "is_active": True,
                        "valid": True,
                        "quota": {
                            "gemini": None,
                            "error": "HTTP Error 403: Forbidden (VALIDATION_REQUIRED)",
                            "error_type": "auth",
                            "error_reason": VALIDATION_REQUIRED_REASON,
                            "validation_url": bad_url,
                        },
                    }
                ],
            }
            for view_name, out in (
                ("table", format_accounts_table(data, show_quota=True)),
                ("listicle", format_accounts_listicle(data, show_quota=True)),
            ):
                with self.subTest(case=case_name, view=view_name):
                    self.assertIn("Verification Required (403)", out)
                    self.assertNotIn("Error / Unreachable", out)
                    self.assertNotIn("https://evil.example.com/phish", out)
                    self.assertNotIn("http://accounts.google.com", out)
                    self.assertNotIn("12345", out)
                    self.assertNotIn("https://", out)
                    self.assertIn("spoof-acc", out)
                    self.assertIn("verify", out.lower())

    def test_verify_cli_edge_001_multiple_verification_accounts_render_deterministic_footer_order(self) -> None:
        """[VERIFY-CLI-EDGE-001] Multiple verification-blocked accounts render deterministic per-account footer lines."""
        url_a = "https://accounts.google.com/signin/continue?plt=A&authuser=a%40example.com"
        url_b = "https://accounts.google.com/signin/continue?plt=B&authuser=b%40example.com"
        data = {
            "active": "healthy",
            "accounts": [
                {
                    "name": "healthy",
                    "email": "healthy@example.com",
                    "is_active": True,
                    "valid": True,
                    "quota": {"gemini": {"quota": 80, "cached": False}},
                },
                {
                    "name": "verify-a",
                    "email": "a@example.com",
                    "is_active": False,
                    "valid": True,
                    "quota": {
                        "gemini": None,
                        "error": "HTTP Error 403: Forbidden (VALIDATION_REQUIRED)",
                        "error_type": "auth",
                        "error_reason": VALIDATION_REQUIRED_REASON,
                        "validation_url": url_a,
                    },
                },
                {
                    "name": "verify-b",
                    "email": "b@example.com",
                    "is_active": False,
                    "valid": True,
                    "quota": {
                        "gemini": None,
                        "error": "HTTP Error 403: Forbidden (VALIDATION_REQUIRED)",
                        "error_type": "auth",
                        "error_reason": VALIDATION_REQUIRED_REASON,
                        "validation_url": url_b,
                    },
                },
            ],
        }

        for view_name, out in (
            ("table", format_accounts_table(data, show_quota=True)),
            ("listicle", format_accounts_listicle(data, show_quota=True)),
        ):
            with self.subTest(view=view_name):
                self.assertIn(url_a, out)
                self.assertIn(url_b, out)
                self.assertLess(out.index(url_a), out.index(url_b))

    def test_verify_cli_edge_002_non_quota_mode_renders_verification_badge_and_zero_urls(self) -> None:
        """[VERIFY-CLI-EDGE-002] Non-quota mode renders (Verification Required) badge, zero URLs, and list --quota footer."""
        injected_url = "https://accounts.google.com/signin/continue?plt=StalePlt9&authuser=blocked%40example.com"
        data = {
            "active": "healthy",
            "accounts": [
                {
                    "name": "healthy",
                    "email": "healthy@example.com",
                    "is_active": True,
                    "valid": True,
                },
                {
                    "name": "blocked-acc",
                    "email": "blocked@example.com",
                    "is_active": False,
                    "valid": True,
                    "auth_error": {
                        "timestamp": 1700000000.0,
                        "error": "HTTP Error 403: Forbidden (VALIDATION_REQUIRED)",
                        "error_type": "auth",
                        "error_reason": VALIDATION_REQUIRED_REASON,
                        "validation_url": injected_url,
                    },
                    "quota": {
                        "error_reason": VALIDATION_REQUIRED_REASON,
                        "validation_url": injected_url,
                    },
                },
                {
                    "name": "revoked-acc",
                    "email": "revoked@example.com",
                    "is_active": False,
                    "valid": True,
                    "auth_error": {
                        "timestamp": 1700000000.0,
                        "error": "HTTP Error 401: Unauthorized",
                        "error_type": "auth",
                    },
                },
            ],
        }

        for view_name, out in (
            ("table", format_accounts_table(data, show_quota=False)),
            ("listicle", format_accounts_listicle(data, show_quota=False)),
        ):
            with self.subTest(view=view_name):
                blocked_lines = [line for line in out.splitlines() if "blocked-acc" in line]
                self.assertEqual(len(blocked_lines), 1)
                self.assertIn("(Verification Required)", blocked_lines[0])
                self.assertNotIn("(Auth Error)", blocked_lines[0])

                revoked_lines = [line for line in out.splitlines() if "revoked-acc" in line]
                self.assertEqual(len(revoked_lines), 1)
                self.assertIn("(Auth Error)", revoked_lines[0])
                self.assertNotIn("(Verification Required)", revoked_lines[0])

                self.assertNotIn("accounts.google.com", out)
                self.assertNotIn("plt=", out)
                self.assertNotIn("https://", out)
                self.assertIn("Run 'agy-switch list --quota' to obtain a fresh verification link.", out)

    def test_format_doctor_verify_001_separates_validation_required_from_login_clauses(self) -> None:
        """[FORMAT-DOCTOR-VERIFY-001] format_diagnostic_report separates VALIDATION_REQUIRED from login clauses."""
        # Case 1: Active account quarantined with VALIDATION_REQUIRED ([DOCTOR-VERIFY-001])
        active_verify_report = DiagnosticReport(
            items=[
                DiagnosticItem(
                    category="token_integrity",
                    name="OAuth Token & JWT Identity Integrity",
                    status="FAIL",
                    message=(
                        "Active account 'new-acc' requires Google account verification (VALIDATION_REQUIRED). "
                        "Run 'agy-switch list --quota' to obtain a fresh verification link."
                    ),
                    can_fix=False,
                )
            ]
        )
        out_active = format_diagnostic_report(active_verify_report)
        self.assertIn(
            "   -> Action required: Run 'agy-switch list --quota' to obtain a fresh verification link.",
            out_active,
        )
        self.assertIn(
            "  • Run 'agy-switch list --quota' to obtain a fresh verification link for 'new-acc'.",
            out_active,
        )
        self.assertNotIn("agy-switch login", out_active)

        # Case 2: Standby account quarantined with VALIDATION_REQUIRED ([DOCTOR-VERIFY-002])
        standby_verify_report = DiagnosticReport(
            items=[
                DiagnosticItem(
                    category="token_integrity",
                    name="OAuth Token & JWT Identity Integrity",
                    status="WARN",
                    message=(
                        "Standby account 'verify-standby' requires Google account verification (VALIDATION_REQUIRED). "
                        "Run 'agy-switch list --quota' to obtain a fresh verification link."
                    ),
                    can_fix=False,
                )
            ]
        )
        out_standby = format_diagnostic_report(standby_verify_report)
        self.assertIn(
            "   -> Action required: Run 'agy-switch list --quota' to obtain a fresh verification link.",
            out_standby,
        )
        self.assertIn(
            "  • Run 'agy-switch list --quota' to obtain a fresh verification link for 'verify-standby'.",
            out_standby,
        )
        self.assertNotIn("agy-switch login", out_standby)

        # Case 3: Mixed standby quarantine ([DOCTOR-VERIFY-EDGE-001])
        mixed_report = DiagnosticReport(
            items=[
                DiagnosticItem(
                    category="token_integrity",
                    name="OAuth Token & JWT Identity Integrity",
                    status="WARN",
                    message=(
                        "Standby account 'verify-acc' requires Google account verification (VALIDATION_REQUIRED). "
                        "Run 'agy-switch list --quota' to obtain a fresh verification link. "
                        "Standby account 'revoked-acc' is quarantined due to authentication failure. "
                        "Re-authenticate with 'agy-switch login revoked-acc'."
                    ),
                    can_fix=False,
                )
            ]
        )
        out_mixed = format_diagnostic_report(mixed_report)
        self.assertIn(
            "   -> Action required: Run 'agy-switch list --quota' to obtain a fresh verification link.",
            out_mixed,
        )
        self.assertIn(
            "   -> Action required: Run 'agy-switch login revoked-acc' to re-authenticate.",
            out_mixed,
        )
        self.assertIn(
            "  • Run 'agy-switch list --quota' to obtain a fresh verification link for 'verify-acc'.",
            out_mixed,
        )
        self.assertIn(
            "  • Run 'agy-switch login revoked-acc' to re-authenticate or restore credentials.",
            out_mixed,
        )
        self.assertNotIn("agy-switch login verify-acc", out_mixed)

        # Case 4: Standard non-verification auth failure remains unchanged
        standard_report = DiagnosticReport(
            items=[
                DiagnosticItem(
                    category="token_integrity",
                    name="OAuth Token & JWT Identity Integrity",
                    status="FAIL",
                    message=(
                        "Active account 'automator' is quarantined due to authentication failure. "
                        "Re-authenticate with 'agy-switch login automator'."
                    ),
                    can_fix=False,
                )
            ]
        )
        out_standard = format_diagnostic_report(standard_report)
        self.assertIn(
            "   -> Action required: Run 'agy-switch login automator' to re-authenticate.",
            out_standard,
        )
        self.assertIn(
            "  • Run 'agy-switch login automator' to re-authenticate or restore credentials.",
            out_standard,
        )
        self.assertNotIn("agy-switch list --quota", out_standard)

    def test_formatters_layer1_dag_imports_layer0_only(self) -> None:
        """Guardrail: formatters.py imports Layer 0 models/security and never imports telemetry.py."""
        source = (REPO_ROOT / "scripts" / "agy_switcher" / "formatters.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        allowed_internal = {"agy_switcher.models", "agy_switcher.security", "agy_switcher.exceptions"}
        imported_symbols: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("agy_switcher"):
                        self.assertIn(alias.name, allowed_internal)
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.startswith("agy_switcher"):
                    self.assertIn(node.module, allowed_internal)
                    for alias in node.names:
                        imported_symbols.add(f"{node.module}.{alias.name}")

        self.assertIn("agy_switcher.models.VALIDATION_REQUIRED_REASON", imported_symbols)
        self.assertIn("agy_switcher.security.normalize_validation_url", imported_symbols)

    def test_adversarial_unbound_url_non_string_reasons_and_mixed_doctor_clauses(self) -> None:
        """Adversarial: unbound authuser normalization, non-string error_reason, and complex doctor clauses."""
        # 1. Unbound authuser URL in formatter input is normalized via Layer 0 normalize_validation_url
        unbound_data = {
            "active": "bind-acc",
            "accounts": [
                {
                    "name": "bind-acc",
                    "email": "bind+work@example.com",
                    "is_active": True,
                    "valid": True,
                    "auth_error": {
                        "timestamp": 1700000000.0,
                        "error": "HTTP 403",
                        "error_type": "auth",
                        "error_reason": VALIDATION_REQUIRED_REASON,
                    },
                    "quota": {
                        "gemini": None,
                        "error": "HTTP 403",
                        "error_type": "auth",
                        "error_reason": VALIDATION_REQUIRED_REASON,
                        "validation_url": "https://accounts.google.com/signin/continue?plt=Bind1&authuser",
                    },
                },
                {
                    "name": "weird-reason-acc",
                    "email": "weird@example.com",
                    "is_active": False,
                    "valid": True,
                    "auth_error": {
                        "timestamp": 1700000000.0,
                        "error": "HTTP 403",
                        "error_type": "auth",
                        "error_reason": 12345,
                    },
                    "quota": {
                        "gemini": None,
                        "error": "HTTP 403",
                        "error_type": "auth",
                        "error_reason": 12345,
                    },
                },
            ],
        }
        expected_bound_url = (
            "https://accounts.google.com/signin/continue?plt=Bind1&authuser=bind%2Bwork%40example.com"
        )
        for view_name, out in (
            ("table", format_accounts_table(unbound_data, show_quota=True)),
            ("listicle", format_accounts_listicle(unbound_data, show_quota=True)),
        ):
            with self.subTest(case="unbound_and_weird_reason", view=view_name):
                self.assertIn(expected_bound_url, out)
                bind_row = [line for line in out.splitlines() if "bind-acc" in line and "Verification Required (403)" in line]
                self.assertEqual(len(bind_row), 1)
                self.assertIn("(Verification Required)", bind_row[0])
                self.assertNotIn("(Auth Error)", bind_row[0])

                weird_row = [line for line in out.splitlines() if "weird-reason-acc" in line]
                self.assertEqual(len(weird_row), 1)
                self.assertIn("(Auth Error)", weird_row[0])
                self.assertIn("Error / Unreachable", weird_row[0])

        # 2. Untrusted URL with absent email degrades safely with Incognito advisory
        no_email_spoof = {
            "active": "spoof-no-mail",
            "accounts": [
                {
                    "name": "spoof-no-mail",
                    "email": None,
                    "is_active": True,
                    "valid": True,
                    "quota": {
                        "gemini": None,
                        "error": "403",
                        "error_reason": VALIDATION_REQUIRED_REASON,
                        "validation_url": "https://evil.example.com/phish",
                    },
                }
            ],
        }
        for view_name, out in (
            ("table", format_accounts_table(no_email_spoof, show_quota=True)),
            ("listicle", format_accounts_listicle(no_email_spoof, show_quota=True)),
        ):
            with self.subTest(case="no_email_spoof", view=view_name):
                self.assertIn("Verification Required (403)", out)
                self.assertNotIn("evil.example.com", out)
                self.assertIn("incognito", out.lower())

        # 3. Doctor clauses: quoted 'VALIDATION_REQUIRED', multiple aliases, semicolon-separated, aliasless, reversed order
        multi_verify = DiagnosticReport(
            items=[
                DiagnosticItem(
                    category="token_integrity",
                    name="OAuth Token & JWT Identity Integrity",
                    status="WARN",
                    message=(
                        "Standby account 'revoked-acc' is quarantined due to authentication failure; "
                        "Standby accounts 'verify-a', 'verify-b' require verification ('VALIDATION_REQUIRED')."
                    ),
                    can_fix=False,
                )
            ]
        )
        out_multi = format_diagnostic_report(multi_verify)
        self.assertIn(
            "  • Run 'agy-switch list --quota' to obtain a fresh verification link for 'verify-a'.",
            out_multi,
        )
        self.assertIn(
            "  • Run 'agy-switch list --quota' to obtain a fresh verification link for 'verify-b'.",
            out_multi,
        )
        self.assertIn(
            "  • Run 'agy-switch login revoked-acc' to re-authenticate or restore credentials.",
            out_multi,
        )
        self.assertNotIn("agy-switch login verify-a", out_multi)
        self.assertNotIn("agy-switch login verify-b", out_multi)
        self.assertNotIn("for 'VALIDATION_REQUIRED'", out_multi)
        self.assertNotIn("agy-switch login VALIDATION_REQUIRED", out_multi)

        # 4. Doctor clause: aliasless VALIDATION_REQUIRED never falls back to login <alias>
        aliasless_verify = DiagnosticReport(
            items=[
                DiagnosticItem(
                    category="token_integrity",
                    name="OAuth Token & JWT Identity Integrity",
                    status="FAIL",
                    message="Active account requires Google account verification (VALIDATION_REQUIRED).",
                    can_fix=False,
                )
            ]
        )
        out_aliasless = format_diagnostic_report(aliasless_verify)
        self.assertIn(
            "   -> Action required: Run 'agy-switch list --quota' to obtain a fresh verification link.",
            out_aliasless,
        )
        self.assertIn(
            "  • Run 'agy-switch list --quota' to obtain a fresh verification link.",
            out_aliasless,
        )
        self.assertNotIn("agy-switch login", out_aliasless)


if __name__ == "__main__":
    unittest.main()
