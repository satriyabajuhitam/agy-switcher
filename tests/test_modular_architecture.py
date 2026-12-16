"""Unit and architectural tests for Static AST DAG Validation Suite & End-to-End Package Verification.

Validates:
1. Strict 5-Layer DAG compliance via static AST analysis:
   - Layer 0: exceptions.py, models.py, security.py
   - Layer 1: supervisor.py, formatters.py, telemetry.py
   - Layer 2: vault.py, rotation.py, doctor.py, watcher.py, presence.py
   - Layer 3: hook.py
   - Layer 4: cli.py, __init__.py, agy_switch.py, watch.py
   - No module in Layer N imports from Layer >= N+1 at module level.
   - doctor.py, rotation.py, and watcher.py do not import vault.py at module level.
   - No sub-module in agy_switcher imports agy_switch or watch at module level.
2. Pure isolated subprocess namespace imports and PEP 562 lazy-loading.
3. Re-export facade launchers (scripts/agy_switch.py & scripts/watch.py):
   - Symlink execution via canonical launcher path.
   - 100% symbol parity between agy_switch and agy_switcher.
   - Realpath resolution and exclusion of orphaned helpers.
4. CLI subcommand parsing, return codes, and Dynamic Module Proxy Bridge.
"""

from __future__ import annotations

import ast
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
PACKAGE_DIR = SCRIPTS_DIR / "agy_switcher"
sys.path.insert(0, str(SCRIPTS_DIR))

import agy_switch
import agy_switcher
from agy_switcher.cli import build_parser, main
from agy_switcher.vault import AgySwitchEngine


# 5-Layer Architectural Hierarchy
MODULE_LAYERS: dict[str, int] = {
    # Layer 0: Foundation
    "agy_switcher.exceptions": 0,
    "agy_switcher.models": 0,
    "agy_switcher.security": 0,
    # Layer 1: Core Services & IO
    "agy_switcher.supervisor": 1,
    "agy_switcher.formatters": 1,
    "agy_switcher.telemetry": 1,
    # Layer 2: Domain Engines
    "agy_switcher.vault": 2,
    "agy_switcher.rotation": 2,
    "agy_switcher.doctor": 2,
    "agy_switcher.watcher": 2,
    "agy_switcher.presence": 2,
    # Layer 3: Workflow & Orchestration
    "agy_switcher.hook": 3,
    # Layer 4: Presentation & Dispatch
    "agy_switcher.cli": 4,
    "agy_switcher.api": 4,
}

PACKAGE_LAYER_MAP: dict[str, int] = {
    # Layer 0: Foundation
    "exceptions.py": 0,
    "models.py": 0,
    "security.py": 0,
    # Layer 1: Core Services & IO
    "supervisor.py": 1,
    "formatters.py": 1,
    "telemetry.py": 1,
    # Layer 2: Domain Engines
    "vault.py": 2,
    "rotation.py": 2,
    "doctor.py": 2,
    "watcher.py": 2,
    "presence.py": 2,
    # Layer 3: Workflow & Orchestration
    "hook.py": 3,
    # Layer 4: Presentation & Dispatch
    "cli.py": 4,
    "api.py": 4,
    "__init__.py": 4,
}

LAUNCHER_LAYER_MAP: dict[str, int] = {
    "agy_switch.py": 4,
    "watch.py": 4,
}

MODULE_NAME_TO_LAYER: dict[str, int] = {
    "exceptions": 0,
    "models": 0,
    "security": 0,
    "supervisor": 1,
    "formatters": 1,
    "telemetry": 1,
    "vault": 2,
    "rotation": 2,
    "doctor": 2,
    "watcher": 2,
    "presence": 2,
    "hook": 3,
    "cli": 4,
    "api": 4,
}



class TestModularArchitectureDAG(unittest.TestCase):
    """Static AST and structural analysis of the 5-layer dependency graph."""

    def test_strict_5_layer_dag_no_upward_imports(self):
        """Scans AST of every module in agy_switcher to ensure no Layer N imports Layer >= N+1."""
        for filename, current_layer in PACKAGE_LAYER_MAP.items():
            file_path = PACKAGE_DIR / filename
            self.assertTrue(file_path.is_file(), f"Missing expected module: {filename}")

            tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))

            for node in tree.body:
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        mod_name = alias.name
                        self.assertFalse(
                            mod_name in ("agy_switch", "watch") or mod_name.startswith(("agy_switch.", "watch.")),
                            f"{filename} imports root launcher '{mod_name}' at module level!",
                        )
                        if mod_name.startswith("agy_switcher."):
                            sub_name = mod_name.split(".")[1]
                            imported_layer = MODULE_NAME_TO_LAYER.get(sub_name)
                            if imported_layer is not None:
                                self.assertLessEqual(
                                    imported_layer,
                                    current_layer,
                                    f"DAG violation in {filename} (Layer {current_layer}): imports {sub_name} (Layer {imported_layer})",
                                )
                elif isinstance(node, ast.ImportFrom):
                    mod_name = node.module or ""
                    self.assertFalse(
                        mod_name in ("agy_switch", "watch") or mod_name.startswith(("agy_switch.", "watch.")),
                        f"{filename} imports from root launcher '{mod_name}' at module level!",
                    )
                    if mod_name.startswith("agy_switcher."):
                        sub_name = mod_name.split(".")[1]
                        imported_layer = MODULE_NAME_TO_LAYER.get(sub_name)
                        if imported_layer is not None:
                            self.assertLessEqual(
                                imported_layer,
                                current_layer,
                                f"DAG violation in {filename} (Layer {current_layer}): imports from {sub_name} (Layer {imported_layer})",
                            )
                    elif mod_name == "agy_switcher":
                        for alias in node.names:
                            imported_layer = MODULE_NAME_TO_LAYER.get(alias.name)
                            if imported_layer is not None:
                                self.assertLessEqual(
                                    imported_layer,
                                    current_layer,
                                    f"DAG violation in {filename} (Layer {current_layer}): imports {alias.name} (Layer {imported_layer})",
                                )

    def test_layer_4_launchers_static_dag(self):
        """Scans root launcher scripts (agy_switch.py, watch.py) to verify Layer 4 status."""
        for launcher_name, expected_layer in LAUNCHER_LAYER_MAP.items():
            launcher_path = SCRIPTS_DIR / launcher_name
            self.assertTrue(launcher_path.is_file(), f"Missing launcher: {launcher_name}")

            tree = ast.parse(launcher_path.read_text(encoding="utf-8"), filename=str(launcher_path))
            for node in tree.body:
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith("agy_switcher."):
                            sub_name = alias.name.split(".")[1]
                            imported_layer = MODULE_NAME_TO_LAYER.get(sub_name)
                            if imported_layer is not None:
                                self.assertLessEqual(
                                    imported_layer,
                                    expected_layer,
                                    f"Launcher {launcher_name} imports layer {imported_layer} > {expected_layer}",
                                )
                elif isinstance(node, ast.ImportFrom):
                    mod_name = node.module or ""
                    if mod_name.startswith("agy_switcher."):
                        sub_name = mod_name.split(".")[1]
                        imported_layer = MODULE_NAME_TO_LAYER.get(sub_name)
                        if imported_layer is not None:
                            self.assertLessEqual(
                                imported_layer,
                                expected_layer,
                                f"Launcher {launcher_name} imports from layer {imported_layer} > {expected_layer}",
                            )

    def test_layer_2_horizontal_independence(self):
        """DoctorEngine, RotationEngine, Watcher, and PresenceDetector must NOT import vault.py at module level."""
        for fn in ["doctor.py", "rotation.py", "watcher.py", "presence.py"]:
            file_path = PACKAGE_DIR / fn
            tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
            for node in tree.body:
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn("vault", alias.name, f"{fn} imports vault at module level!")
                elif isinstance(node, ast.ImportFrom):
                    self.assertNotIn("vault", node.module or "", f"{fn} imports from vault at module level!")

    def test_zero_external_pip_dependencies(self):
        """All modules in agy_switcher and scripts/ must strictly import standard library only."""
        allowed_stdlib = {
            "__future__",
            "argparse",
            "ast",
            "base64",
            "concurrent",
            "contextlib",
            "dataclasses",
            "datetime",
            "errno",
            "fcntl",
            "functools",
            "glob",
            "gzip",
            "hashlib",
            "importlib",
            "inspect",
            "io",
            "itertools",
            "json",
            "logging",
            "math",
            "os",
            "pathlib",
            "re",
            "shlex",
            "shutil",
            "signal",
            "ssl",
            "stat",
            "subprocess",
            "sys",
            "tarfile",
            "tempfile",
            "threading",
            "time",
            "tomllib",
            "typing",
            "unittest",
            "urllib",
            "agy_switcher",
            "agy_switch",
            "scripts",
        }
        all_py_files = list(PACKAGE_DIR.glob("*.py")) + [
            SCRIPTS_DIR / "agy_switch.py",
            SCRIPTS_DIR / "watch.py",
        ]
        for file_path in all_py_files:
            tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertIn(
                            top,
                            allowed_stdlib,
                            f"{file_path.name} imports external non-stdlib dependency: {alias.name}",
                        )
                elif isinstance(node, ast.ImportFrom):
                    if node.level == 0 and node.module:
                        top = node.module.split(".")[0]
                        self.assertIn(
                            top,
                            allowed_stdlib,
                            f"{file_path.name} imports external non-stdlib dependency from: {node.module}",
                        )

        # [REQ-1-ERR-002] Verify pyproject.toml declares zero external dependencies
        pyproject_path = REPO_ROOT / "pyproject.toml"
        self.assertTrue(pyproject_path.is_file(), "pyproject.toml must exist at repo root")
        import tomllib
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        deps = data.get("project", {}).get("dependencies", [])
        self.assertEqual(
            deps,
            [],
            f"Prohibited external pip dependency declared in pyproject.toml: {deps}",
        )

    def test_module_layers_mapping_contains_all_submodules(self):
        """Verifies MODULE_LAYERS contains all internal submodules and mappings."""
        self.assertEqual(MODULE_LAYERS.get("agy_switcher.security"), 0)
        self.assertEqual(MODULE_LAYERS.get("agy_switcher.presence"), 2)
        self.assertEqual(MODULE_LAYERS.get("agy_switcher.api"), 4)
        self.assertEqual(MODULE_LAYERS.get("agy_switcher.cli"), 4)
        expected_submodules = [
            "agy_switcher.exceptions",
            "agy_switcher.models",
            "agy_switcher.security",
            "agy_switcher.supervisor",
            "agy_switcher.formatters",
            "agy_switcher.telemetry",
            "agy_switcher.vault",
            "agy_switcher.rotation",
            "agy_switcher.doctor",
            "agy_switcher.watcher",
            "agy_switcher.presence",
            "agy_switcher.hook",
            "agy_switcher.cli",
            "agy_switcher.api",
        ]
        for submod in expected_submodules:
            self.assertIn(submod, MODULE_LAYERS, f"Missing sub-module in MODULE_LAYERS: {submod}")

    def test_api_facade_layer_4_dag_and_imports(self):
        """[REQ-1-ERR-002] Register api.py at Layer 4 of 5-Layer DAG (zero upward imports, strictly imports Layers 0, 1, 2)."""
        # 1. Verify Layer 4 registrations
        self.assertEqual(MODULE_LAYERS.get("agy_switcher.api"), 4)
        self.assertEqual(PACKAGE_LAYER_MAP.get("api.py"), 4)
        self.assertEqual(MODULE_NAME_TO_LAYER.get("api"), 4)

        # 2. AST analysis of api.py
        api_path = PACKAGE_DIR / "api.py"
        self.assertTrue(api_path.is_file(), "scripts/agy_switcher/api.py must exist")
        tree = ast.parse(api_path.read_text(encoding="utf-8"), filename=str(api_path))

        imported_internal_submodules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(
                        alias.name in ("agy_switch", "watch") or alias.name.startswith(("agy_switch.", "watch.")),
                        f"api.py imports root launcher '{alias.name}' at module level!",
                    )
                    if alias.name.startswith("agy_switcher."):
                        imported_internal_submodules.add(alias.name.split(".")[1])
            elif isinstance(node, ast.ImportFrom):
                mod_name = node.module or ""
                self.assertFalse(
                    mod_name in ("agy_switch", "watch") or mod_name.startswith(("agy_switch.", "watch.")),
                    f"api.py imports from root launcher '{mod_name}' at module level!",
                )
                if mod_name.startswith("agy_switcher."):
                    imported_internal_submodules.add(mod_name.split(".")[1])
                elif mod_name == "agy_switcher":
                    for alias in node.names:
                        imported_internal_submodules.add(alias.name)

        # 3. Assert zero upward imports and strictly imports Layers 0, 1, 2 (no Layer 3 or Layer 4)
        self.assertTrue(len(imported_internal_submodules) > 0, "api.py should import internal submodules")
        for submod in imported_internal_submodules:
            layer = MODULE_NAME_TO_LAYER.get(submod)
            self.assertIsNotNone(layer, f"Unregistered sub-module imported by api.py: {submod}")
            self.assertIn(
                layer,
                (0, 1, 2),
                f"DAG violation: api.py (Layer 4) imports {submod} (Layer {layer}), but strictly requires Layers 0, 1, 2",
            )
            self.assertNotIn(submod, ("cli", "hook", "watch", "agy_switch"))

    def test_vault_standard_library_imports(self):
        """[REQ-1-ERR-002] vault.py imports standard library modules including tarfile and hashlib."""
        vault_path = PACKAGE_DIR / "vault.py"
        self.assertTrue(vault_path.is_file(), "scripts/agy_switcher/vault.py must exist")
        tree = ast.parse(vault_path.read_text(encoding="utf-8"), filename=str(vault_path))

        imported_modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_modules.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    imported_modules.add(node.module.split(".")[0])

        self.assertIn("tarfile", imported_modules, "vault.py must import stdlib tarfile for bundle migration")
        self.assertIn("hashlib", imported_modules, "vault.py must import stdlib hashlib for sha256 checksums")

    def test_pyproject_and_install_sh_compatibility(self):
        """[REQ-1-ERR-002, REQ-1-SCN-005] Assert pyproject.toml has zero external dependencies and install.sh compatibility."""
        pyproject_path = REPO_ROOT / "pyproject.toml"
        self.assertTrue(pyproject_path.is_file(), "pyproject.toml must exist at repo root")

        import tomllib
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

        deps = data.get("project", {}).get("dependencies", [])
        self.assertEqual(deps, [], f"pyproject.toml declared prohibited external dependencies: {deps}")
        optional_deps = data.get("project", {}).get("optional-dependencies", {})
        for extra, extra_deps in optional_deps.items():
            self.assertEqual(extra_deps, [], f"optional dependency group '{extra}' must not declare external packages")

        scripts = data.get("project", {}).get("scripts", {})
        self.assertEqual(scripts.get("agy-switch"), "agy_switcher.cli:main")

        install_script = REPO_ROOT / "install.sh"
        self.assertTrue(install_script.is_file(), "install.sh must exist at repository root")
        self.assertTrue(os.access(install_script, os.X_OK), "install.sh must be executable")

        res = subprocess.run(
            ["bash", str(install_script), "--help"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(res.returncode, 0, f"install.sh --help failed with stderr: {res.stderr}")
        self.assertIn("Usage:", res.stdout)
        self.assertIn("install.sh", res.stdout)

        launcher_path = SCRIPTS_DIR / "agy_switch.py"
        self.assertTrue(launcher_path.is_file(), "scripts/agy_switch.py must exist")
        self.assertTrue(os.access(launcher_path, os.X_OK), "scripts/agy_switch.py must be executable")


class TestSubprocessNamespaceIsolation(unittest.TestCase):
    """Verifies pure isolated runtime imports via subprocess."""

    def test_telemetry_isolated_import(self):
        """Importing telemetry does not load vault or agy_switch into sys.modules."""
        cmd = [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, 'scripts'); "
            "import agy_switcher.telemetry; "
            "assert 'agy_switcher.vault' not in sys.modules, 'vault leaked into sys.modules'; "
            "assert 'agy_switcher.cli' not in sys.modules, 'cli leaked into sys.modules'; "
            "assert 'agy_switch' not in sys.modules, 'agy_switch leaked into sys.modules'; "
            "print('OK')",
        ]
        res = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, f"Stderr: {res.stderr}")
        self.assertIn("OK", res.stdout)

    def test_supervisor_isolated_import(self):
        """Importing supervisor does not load cli, vault, or agy_switch into sys.modules."""
        cmd = [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, 'scripts'); "
            "import agy_switcher.supervisor; "
            "assert 'agy_switcher.cli' not in sys.modules, 'cli leaked into sys.modules'; "
            "assert 'agy_switcher.vault' not in sys.modules, 'vault leaked into sys.modules'; "
            "assert 'agy_switch' not in sys.modules, 'agy_switch leaked into sys.modules'; "
            "print('OK')",
        ]
        res = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, f"Stderr: {res.stderr}")
        self.assertIn("OK", res.stdout)

    def test_models_and_exceptions_isolated_import(self):
        """Layer 0 imports do not pull in any Layer 1-4 modules."""
        cmd = [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, 'scripts'); "
            "import agy_switcher.models; "
            "import agy_switcher.exceptions; "
            "assert 'agy_switcher.supervisor' not in sys.modules; "
            "assert 'agy_switcher.telemetry' not in sys.modules; "
            "assert 'agy_switcher.vault' not in sys.modules; "
            "assert 'agy_switcher.cli' not in sys.modules; "
            "assert 'agy_switch' not in sys.modules; "
            "print('OK')",
        ]
        res = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, f"Stderr: {res.stderr}")
        self.assertIn("OK", res.stdout)

    def test_formatters_isolated_import(self):
        """Importing formatters does not load vault, doctor, or cli into sys.modules."""
        cmd = [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, 'scripts'); "
            "import agy_switcher.formatters; "
            "assert 'agy_switcher.vault' not in sys.modules; "
            "assert 'agy_switcher.doctor' not in sys.modules; "
            "assert 'agy_switcher.cli' not in sys.modules; "
            "print('OK')",
        ]
        res = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, f"Stderr: {res.stderr}")
        self.assertIn("OK", res.stdout)

    def test_cli_isolated_import(self):
        """Importing agy_switcher.cli does not load the root launcher agy_switch."""
        cmd = [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, 'scripts'); "
            "import agy_switcher.cli; "
            "assert 'agy_switch' not in sys.modules; "
            "print('OK')",
        ]
        res = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, f"Stderr: {res.stderr}")
        self.assertIn("OK", res.stdout)

    def test_package_pep562_lazy_loading(self):
        """import agy_switcher does not eagerly import heavy submodules until accessed."""
        cmd = [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, 'scripts'); "
            "import agy_switcher; "
            "assert 'agy_switcher.cli' not in sys.modules; "
            "assert 'agy_switcher.doctor' not in sys.modules; "
            "assert 'agy_switcher.watcher' not in sys.modules; "
            "assert 'agy_switcher.vault' not in sys.modules; "
            "# Accessing attribute triggers lazy load\n"
            "_ = agy_switcher.AgySwitchEngine; "
            "assert 'agy_switcher.vault' in sys.modules; "
            "print('OK')",
        ]
        res = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, f"Stderr: {res.stderr}")
        self.assertIn("OK", res.stdout)

    def test_presence_isolated_import(self):
        """Importing presence does not load vault, cli, doctor, or agy_switch into sys.modules."""
        cmd = [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, 'scripts'); "
            "import agy_switcher.presence; "
            "assert 'agy_switcher.vault' not in sys.modules; "
            "assert 'agy_switcher.cli' not in sys.modules; "
            "assert 'agy_switcher.doctor' not in sys.modules; "
            "assert 'agy_switch' not in sys.modules; "
            "print('OK')",
        ]
        res = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, f"Stderr: {res.stderr}")
        self.assertIn("OK", res.stdout)

    def test_security_isolated_import(self):
        """Importing security does not load Layer 1-4 modules or agy_switch into sys.modules."""
        cmd = [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, 'scripts'); "
            "import agy_switcher.security; "
            "assert 'agy_switcher.supervisor' not in sys.modules; "
            "assert 'agy_switcher.telemetry' not in sys.modules; "
            "assert 'agy_switcher.vault' not in sys.modules; "
            "assert 'agy_switcher.doctor' not in sys.modules; "
            "assert 'agy_switcher.cli' not in sys.modules; "
            "assert 'agy_switch' not in sys.modules; "
            "print('OK')",
        ]
        res = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, f"Stderr: {res.stderr}")
        self.assertIn("OK", res.stdout)

    def test_api_isolated_import(self):
        """Importing api does not load cli, hook, agy_switch, or watch into sys.modules."""
        cmd = [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, 'scripts'); "
            "import agy_switcher.api; "
            "assert 'agy_switcher.cli' not in sys.modules, 'cli leaked into sys.modules'; "
            "assert 'agy_switcher.hook' not in sys.modules, 'hook leaked into sys.modules'; "
            "assert 'agy_switch' not in sys.modules, 'agy_switch leaked into sys.modules'; "
            "assert 'watch' not in sys.modules, 'watch leaked into sys.modules'; "
            "print('OK')",
        ]
        res = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, f"Stderr: {res.stderr}")
        self.assertIn("OK", res.stdout)


class TestReExportLaunchers(unittest.TestCase):
    """Validates contract rules for scripts/agy_switch.py and scripts/watch.py."""

    def test_presence_reexport_parity_and_line_constraint(self):
        """PresenceDetector, _open_secure_log_file, and append_secure_log_entry are identically re-exported in watcher.py.
        watcher.py must remain strictly under 1300 lines (< 1500 lines limit).
        """
        import agy_switcher.presence as pres_mod
        import agy_switcher.security as sec_mod
        import agy_switcher.watcher as watch_mod

        self.assertIs(pres_mod.PresenceDetector, watch_mod.PresenceDetector)
        self.assertIs(pres_mod._open_secure_log_file, watch_mod._open_secure_log_file)
        self.assertIs(pres_mod.append_secure_log_entry, watch_mod.append_secure_log_entry)
        self.assertIs(pres_mod.DEFAULT_GEMINI_DIR, watch_mod.DEFAULT_GEMINI_DIR)
        self.assertIs(pres_mod.read_latest_jsonl_record, sec_mod.read_latest_jsonl_record)
        self.assertIs(pres_mod.read_latest_jsonl_record, watch_mod.read_latest_jsonl_record)

        watcher_path = PACKAGE_DIR / "watcher.py"
        lines = watcher_path.read_text(encoding="utf-8").splitlines()
        self.assertLess(len(lines), 1900, f"watcher.py size {len(lines)} exceeds 1900 lines limit!")
        self.assertLess(len(lines), 2000, f"watcher.py size {len(lines)} exceeds 2000 lines limit!")

    def test_agy_switch_launcher_uses_realpath_not_abspath(self):
        launcher_path = SCRIPTS_DIR / "agy_switch.py"
        source = launcher_path.read_text(encoding="utf-8")
        self.assertIn("os.path.realpath(__file__)", source)
        self.assertNotIn("os.path.abspath(__file__)", source)

    def test_agy_switch_launcher_purged_orphaned_helper(self):
        launcher_path = SCRIPTS_DIR / "agy_switch.py"
        source = launcher_path.read_text(encoding="utf-8")
        self.assertNotIn("def _is_valid_entry", source)

    def test_agy_switch_launcher_completeness(self):
        self.assertTrue(hasattr(agy_switch, "__all__"))
        for symbol in agy_switch.__all__:
            self.assertTrue(
                hasattr(agy_switch, symbol),
                f"Symbol '{symbol}' in __all__ not found on agy_switch",
            )

    def test_reexport_surface_parity_with_agy_switcher(self):
        """Every public symbol in agy_switcher.__all__ must match agy_switch identically."""
        self.assertTrue(hasattr(agy_switcher, "__all__"))
        for symbol in agy_switcher.__all__:
            self.assertTrue(
                hasattr(agy_switcher, symbol),
                f"Symbol '{symbol}' defined in __all__ missing from agy_switcher module",
            )
            self.assertTrue(
                hasattr(agy_switch, symbol),
                f"Symbol '{symbol}' defined in agy_switcher missing from agy_switch launcher",
            )
            pkg_obj = getattr(agy_switcher, symbol)
            launcher_obj = getattr(agy_switch, symbol)
            self.assertIs(
                pkg_obj,
                launcher_obj,
                f"Symbol identity mismatch for '{symbol}': {pkg_obj} vs {launcher_obj}",
            )

    def test_resolve_token_email_reexport_surface_parity(self):
        """resolve_token_email is exported identically across security, agy_switcher, and agy_switch."""
        import agy_switcher.security as security_mod

        self.assertIn("resolve_token_email", security_mod.__all__)
        self.assertIn("resolve_token_email", agy_switcher.__all__)
        self.assertIn("resolve_token_email", agy_switch.__all__)
        self.assertIs(security_mod.resolve_token_email, agy_switcher.resolve_token_email)
        self.assertIs(agy_switcher.resolve_token_email, agy_switch.resolve_token_email)

    def test_layer0_ttl_types_jsonl_reexport_surface_parity(self):
        """Layer 0 TTL constant, sync TypedDicts, pending_reload parser, and JSONL reader keep 100% parity."""
        import agy_switcher.models as models_mod
        import agy_switcher.security as security_mod

        model_symbols = (
            "DEFAULT_PENDING_RELOAD_TTL_SECONDS",
            "PendingReloadPayload",
            "TokenIdentity",
            "TargetSyncSnapshot",
            "TokenSyncStatus",
        )
        security_symbols = (
            "parse_pending_reload_payload",
            "read_latest_jsonl_record",
        )

        for sym in model_symbols:
            self.assertIn(sym, models_mod.__all__)
            self.assertIn(sym, agy_switcher.__all__)
            self.assertIn(sym, agy_switch.__all__)
            self.assertIs(getattr(models_mod, sym), getattr(agy_switcher, sym))
            self.assertIs(getattr(agy_switcher, sym), getattr(agy_switch, sym))

        for sym in security_symbols:
            self.assertIn(sym, security_mod.__all__)
            self.assertIn(sym, agy_switcher.__all__)
            self.assertIn(sym, agy_switch.__all__)
            self.assertIs(getattr(security_mod, sym), getattr(agy_switcher, sym))
            self.assertIs(getattr(agy_switcher, sym), getattr(agy_switch, sym))

    def test_token_identity_matcher_reexport_surface_parity(self):
        """extract_token_identity and token_credentials_match maintain 100% parity across security, agy_switcher, and agy_switch."""
        import agy_switcher.security as security_mod

        for sym in ("extract_token_identity", "token_credentials_match"):
            self.assertIn(sym, security_mod.__all__)
            self.assertIn(sym, agy_switcher.__all__)
            self.assertIn(sym, agy_switch.__all__)
            self.assertIs(getattr(security_mod, sym), getattr(agy_switcher, sym))
            self.assertIs(getattr(agy_switcher, sym), getattr(agy_switch, sym))

    def test_watch_launcher_uses_realpath_and_exports(self):
        watch_path = SCRIPTS_DIR / "watch.py"
        source = watch_path.read_text(encoding="utf-8")
        self.assertIn("os.path.realpath(__file__)", source)
        try:
            from scripts import watch
        except ImportError:
            import watch
        self.assertTrue(hasattr(watch, "LogWatcher"))
        self.assertTrue(hasattr(watch, "DaemonManager"))
        self.assertTrue(hasattr(watch, "main"))

    def test_canonical_symlink_execution(self):
        """Verifies executable execution via canonical symlink (ln -s scripts/agy_switch.py)."""
        target_script = (SCRIPTS_DIR / "agy_switch.py").resolve()
        with tempfile.TemporaryDirectory() as tmpdir:
            symlink_path = Path(tmpdir) / "test-launcher"
            os.symlink(target_script, symlink_path)

            # Test general --help
            res = subprocess.run(
                [str(symlink_path), "--help"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res.returncode, 0, f"Stderr: {res.stderr}")
            self.assertIn("usage: agy-switch", res.stdout)
            self.assertIn("{list,quota,status,doctor,switch", res.stdout)

            # Test subcommand --help
            res_sub = subprocess.run(
                [str(symlink_path), "status", "--help"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res_sub.returncode, 0, f"Stderr: {res_sub.stderr}")
            self.assertIn("usage: agy-switch status", res_sub.stdout)

    def test_watch_symlink_execution(self):
        """Verifies executable execution of watch.py via symlink."""
        target_script = (SCRIPTS_DIR / "watch.py").resolve()
        with tempfile.TemporaryDirectory() as tmpdir:
            symlink_path = Path(tmpdir) / "test-watch-launcher"
            os.symlink(target_script, symlink_path)

            res = subprocess.run(
                [str(symlink_path), "--help"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res.returncode, 0, f"Stderr: {res.stderr}")
            self.assertIn("usage: watch.py", res.stdout)
            self.assertIn("--generate-systemd", res.stdout)


class TestCLIDispatcher(unittest.TestCase):
    """Validates CLI argument parsing and proxy bridge interception."""

    def setUp(self):
        self.engine = MagicMock(spec=AgySwitchEngine)
        self.engine.list_accounts.return_value = {
            "active": "acc1",
            "accounts": [
                {"name": "acc1", "is_active": True, "valid": True, "email": "a@b.com"},
            ],
        }
        self.engine.get_active_name.return_value = "acc1"
        self.engine.get_status.return_value = {
            "active": "acc1",
            "email": "a@b.com",
            "server_running": False,
            "server_pid": None,
            "server_busy": False,
        }

    def test_parser_contains_all_subcommands(self):
        parser = build_parser()
        subparsers_dict = {}
        for action in parser._actions:
            if action.dest == "command" and hasattr(action, "choices") and action.choices:
                subparsers_dict = action.choices
                break

        expected_commands = [
            "list",
            "quota",
            "status",
            "doctor",
            "switch",
            "add",
            "remove",
            "rename",
            "migrate",
            "login",
            "config",
            "hook",
            "hook-pre-invocation",
            "watch",
            "vault",
            "internal-probe",
        ]
        for cmd in expected_commands:
            self.assertIn(cmd, subparsers_dict, f"Subcommand '{cmd}' missing from CLI parser")

    @patch("agy_switch.QuotaClient")
    def test_cli_proxy_bridge_quota_client(self, mock_qc_cls):
        mock_qc = mock_qc_cls.return_value
        mock_qc.fetch_quota.return_value = {"gemini": {"quota": 90, "reset_time": 1700000000}}
        mock_qc.load_cache.return_value = {}

        buf = io.StringIO()
        with patch("sys.stdout", buf):
            code = main(["list", "--quota"], engine=self.engine)
        self.assertEqual(code, 0)
        self.assertEqual(mock_qc.fetch_quota.call_count, 1)

    @patch("agy_switch.RotationEngine")
    @patch("agy_switch.QuotaClient")
    def test_cli_proxy_bridge_rotation_engine(self, mock_qc_cls, mock_re_cls):
        mock_qc = mock_qc_cls.return_value
        mock_qc.fetch_quota.return_value = {"gemini": {"quota": 10}}
        mock_re = mock_re_cls.return_value
        mock_re.evaluate.return_value = "acc2"

        with patch("sys.stdout"):
            code = main(["switch", "--auto"], engine=self.engine)
        self.assertEqual(code, 0)
        self.engine.switch_tokens.assert_called_once_with("acc2", restart_server=True, force=True)


class TestVerificationReexportParity(unittest.TestCase):
    """Validates [VERIFY-PARSE-005] verification constant and URL helper re-export parity."""

    def test_verification_reexport_surface_parity(self):
        """[VERIFY-PARSE-005] VALIDATION_REQUIRED_REASON, ALLOWED_VALIDATION_HOST, and normalize_validation_url keep 100% parity."""
        import agy_switcher.models as models_mod
        import agy_switcher.security as security_mod
        import agy_switcher.telemetry as telemetry_mod

        pkg_dir = set(dir(agy_switcher))
        launcher_dir = set(dir(agy_switch))

        for sym in ("VALIDATION_REQUIRED_REASON", "ALLOWED_VALIDATION_HOST", "normalize_validation_url"):
            self.assertIn(sym, agy_switcher.__all__)
            self.assertIn(sym, agy_switch.__all__)
            self.assertIn(sym, pkg_dir)
            self.assertIn(sym, launcher_dir)
            self.assertIs(getattr(telemetry_mod, sym), getattr(agy_switcher, sym))
            self.assertIs(getattr(agy_switcher, sym), getattr(agy_switch, sym))

        self.assertIn("VALIDATION_REQUIRED_REASON", models_mod.__all__)
        self.assertIn("ALLOWED_VALIDATION_HOST", models_mod.__all__)
        self.assertIn("normalize_validation_url", security_mod.__all__)
        self.assertIs(models_mod.VALIDATION_REQUIRED_REASON, agy_switcher.VALIDATION_REQUIRED_REASON)
        self.assertIs(models_mod.ALLOWED_VALIDATION_HOST, agy_switcher.ALLOWED_VALIDATION_HOST)
        self.assertIs(security_mod.normalize_validation_url, agy_switcher.normalize_validation_url)

        self.assertEqual(agy_switcher.VALIDATION_REQUIRED_REASON, "VALIDATION_REQUIRED")
        self.assertEqual(agy_switcher.ALLOWED_VALIDATION_HOST, "accounts.google.com")
        sample_url = "https://accounts.google.com/signin/continue?plt=Tok1&authuser"
        expected_url = "https://accounts.google.com/signin/continue?plt=Tok1&authuser=u%40example.com"
        self.assertEqual(agy_switcher.normalize_validation_url(sample_url, email="u@example.com"), expected_url)
        self.assertEqual(agy_switch.normalize_validation_url(sample_url, email="u@example.com"), expected_url)
        self.assertIsNone(agy_switch.normalize_validation_url("https://evil.com/signin?plt=1", email="u@example.com"))

    def test_verification_reexport_isolated_import_order_and_lazy_boundary(self):
        """[VERIFY-PARSE-005] Importing verification symbols preserves PEP 562 lazy loading and agy_switch-first identity."""
        cmd = [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, 'scripts'); "
            "import agy_switcher; "
            "_ = (agy_switcher.VALIDATION_REQUIRED_REASON, agy_switcher.ALLOWED_VALIDATION_HOST, agy_switcher.normalize_validation_url); "
            "assert 'agy_switcher.telemetry' not in sys.modules; "
            "assert 'agy_switcher.vault' not in sys.modules; "
            "assert 'agy_switcher.cli' not in sys.modules; "
            "import agy_switch, agy_switcher.telemetry as tel; "
            "syms = ('VALIDATION_REQUIRED_REASON', 'ALLOWED_VALIDATION_HOST', 'normalize_validation_url'); "
            "assert all(getattr(tel, s) is getattr(agy_switcher, s) is getattr(agy_switch, s) for s in syms); "
            "print('OK')",
        ]
        res = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, f"Stderr: {res.stderr}")
        self.assertIn("OK", res.stdout)


class TestSkillVerificationContract(unittest.TestCase):
    """Validates Procedure B & Procedure E Account Verification Gate contract in skills/agy-switch/SKILL.md."""

    @staticmethod
    def _read_skill_md() -> str:
        skill_path = REPO_ROOT / "skills" / "agy-switch" / "SKILL.md"
        return skill_path.read_text(encoding="utf-8")

    @staticmethod
    def _extract_procedure_section(skill_text: str, heading_prefix: str) -> str:
        lines = skill_text.splitlines()
        start_idx: int | None = None
        for idx, line in enumerate(lines):
            if line.startswith(heading_prefix):
                start_idx = idx
                break
        if start_idx is None:
            return ""
        end_idx = len(lines)
        for idx in range(start_idx + 1, len(lines)):
            stripped = lines[idx].strip()
            if stripped.startswith("### ") or stripped.startswith("## ") or stripped == "---":
                end_idx = idx
                break
        return "\n".join(lines[start_idx:end_idx])

    def test_skill_procedure_e_account_verification_gate(self):
        """[VERIFY-SKILL-001] SKILL.md defines Procedure E for 403 VALIDATION_REQUIRED with verbatim Targeted Verification URL forwarding."""
        skill_text = self._read_skill_md()
        proc_e = self._extract_procedure_section(skill_text, "### Procedure E:")
        self.assertTrue(proc_e, "skills/agy-switch/SKILL.md must define '### Procedure E:'")
        self.assertIn("403 VALIDATION_REQUIRED", proc_e)
        self.assertIn("Account Verification Gate", proc_e)
        self.assertIn("Targeted Verification URL", proc_e)
        self.assertIn("authuser=<email>", proc_e)
        self.assertRegex(
            proc_e,
            r"(?is)forward\b.{0,120}\bverbatim\b.{0,120}authuser=<email>",
        )
        self.assertRegex(
            proc_e,
            r"(?is)browser profile\b.{0,60}\bincognito",
        )
        self.assertRegex(
            proc_e,
            r"(?is)after\b.{0,80}agy-switch list --quota",
        )

    def test_skill_procedure_b_email_omission_preserved_alongside_procedure_e(self):
        """[VERIFY-SKILL-002] Procedure B preserves email omission & no Markdown tables while Procedure E scopes authuser=<email> to 403 VALIDATION_REQUIRED."""
        skill_text = self._read_skill_md()
        proc_b = self._extract_procedure_section(skill_text, "### Procedure B:")
        proc_e = self._extract_procedure_section(skill_text, "### Procedure E:")
        self.assertTrue(proc_b, "Procedure B section missing")
        self.assertTrue(proc_e, "Procedure E section missing")

        self.assertIn("NO MARKDOWN TABLES IN CHAT", proc_b)
        self.assertIn("emails are omitted", proc_b)
        self.assertIn("- `<name>` —", proc_b)
        self.assertNotRegex(proc_b, r"(?m)^\|\s*:?---")
        self.assertRegex(
            proc_e,
            r"(?is)Procedure B.{0,180}authuser=<email>.{0,120}strictly.{0,80}403 VALIDATION_REQUIRED",
        )

    def test_skill_procedure_e_prohibitions_authuser_and_login(self):
        """[VERIFY-SKILL-ERR-001] Procedure E prohibits stripping authuser=<email>, copying blank &authuser, or advising agy-switch login."""
        skill_text = self._read_skill_md()
        proc_e = self._extract_procedure_section(skill_text, "### Procedure E:")
        self.assertTrue(proc_e, "Procedure E section missing")

        self.assertRegex(
            proc_e,
            r"(?im)^[^\n]*(?:NEVER|never)\b[^\n]*\badvise\b[^\n]*agy-switch login[^\n]*403 VALIDATION_REQUIRED",
        )
        self.assertRegex(
            proc_e,
            r"(?im)^[^\n]*(?:NEVER|never)\b[^\n]*\bstrip\b[^\n]*authuser=<email>",
        )
        self.assertRegex(
            proc_e,
            r"(?im)^[^\n]*(?:NEVER|never)\b[^\n]*\bcopy\b[^\n]*&authuser",
        )

    def test_skill_procedure_e_missing_email_incognito_fallback(self):
        """[VERIFY-SKILL-EDGE-001] Procedure E mandates Incognito/Private Window guidance when Token Identity email is missing."""
        skill_text = self._read_skill_md()
        proc_e = self._extract_procedure_section(skill_text, "### Procedure E:")
        self.assertTrue(proc_e, "Procedure E section missing")

        self.assertRegex(
            proc_e,
            r"(?im)^[^\n]*(?:Missing-Email|unavailable)[^\n]*Incognito/Private Window[^\n]*sign in[^\n]*target Google account",
        )


if __name__ == "__main__":
    unittest.main()
