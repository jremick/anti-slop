"""Offline contracts for preparing and running upstream test dependencies."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from benchmarks.realworld import environments as replay


class TestReplayEnvironment(unittest.TestCase):
    def test_stdlib_runs_with_isolated_imports_and_home(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"GITHUB_TOKEN": "fake", "NODE_OPTIONS": "ignored", "PYTHONPATH": "/ignored"}
        ):
            root = Path(tmp)
            env = replay.test_environment("stdlib", root / "cache", root / "home")
            data = subprocess.check_output(
                ["python", "-c",
                 "import json,os,site,sys; print(json.dumps([site.ENABLE_USER_SITE, "
                 "sys.prefix != sys.base_prefix, os.getenv('GITHUB_TOKEN'), os.getenv('NODE_OPTIONS'), "
                 "os.path.expanduser('~')]))"],
                env=env, cwd=tmp, text=True,
            )
            self.assertEqual(json.loads(data), [False, True, None, None, str((root / "home").resolve())])
            self.assertEqual(env["PIP_NO_INDEX"], "1")
            self.assertEqual(env["npm_config_offline"], "true")
            self.assertNotIn("/ignored", env["PYTHONPATH"])

    def test_missing_profile_and_missing_preparation_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(ValueError, "Unknown"):
                replay.prepare_environment("../outside", root)
            with self.assertRaisesRegex(RuntimeError, "prepare"):
                replay.test_environment("click-pytest", root, root / "home")

    def test_failed_preparation_does_not_publish_a_partial_environment(self):
        calls = []

        def install(profile, destination, scratch):
            calls.append(profile)
            site = destination / "site"
            site.mkdir()
            if len(calls) == 1:
                raise RuntimeError("interrupted")
            (site / "pytest").mkdir()
            (site / "pytest" / "__init__.py").write_text("", encoding="utf-8")
            for line in (replay.LOCKS / "click-pytest.txt").read_text(encoding="utf-8").splitlines():
                if not line or line.startswith("#") or ('sys_platform' in line and os.name != "nt"):
                    continue
                name, version = line.split()[0].split("==")
                dist = site / f"{name}-{version}.dist-info"
                dist.mkdir()
                (dist / "METADATA").write_text(f"Name: {name}\nVersion: {version}\n", encoding="utf-8")

        with tempfile.TemporaryDirectory() as tmp, patch.object(replay, "_install", install):
            root = Path(tmp)
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                replay.prepare_environment("click-pytest", root)
            with self.assertRaisesRegex(RuntimeError, "prepare"):
                replay.test_environment("click-pytest", root, root / "home")
            replay.prepare_environment("click-pytest", root)
            replay.prepare_environment("click-pytest", root)
            self.assertEqual(len(calls), 2)
            env = replay.test_environment("click-pytest", root, root / "home")
            self.assertEqual(env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"], "1")
            site = Path(env["PYTHONPATH"].split(os.pathsep)[-1])
            self.assertTrue((site / "pytest").is_dir())
            installed = replay._installed("click-pytest", replay._cache_root("click-pytest", root))
            (installed / "site" / "pytest" / "__init__.py").unlink()
            with self.assertRaisesRegex(RuntimeError, "prepare"):
                replay.test_environment("click-pytest", root, root / "home")
            replay.prepare_environment("click-pytest", root)
            self.assertEqual(len(calls), 3)

    def test_mutating_imported_dependencies_is_private_to_one_test_phase(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            prepared = root / "prepared"
            for profile, dirname in (("click-pytest", "site"), ("fastify-v6", "node_modules")):
                with self.subTest(profile=profile):
                    template = prepared / dirname
                    template.mkdir(parents=True)
                    (template / "data").write_text("original", encoding="utf-8")
                    if dirname == "node_modules":
                        (template / ".bin").mkdir()
                        (template / ".bin" / "tool").symlink_to("../data")
                    with patch.object(replay, "_installed", return_value=prepared), patch.object(
                        replay.shutil, "which", return_value=sys.executable
                    ):
                        for phase in ("first", "second"):
                            home = root / profile / phase
                            env = replay.test_environment(profile, root, home)
                            path = Path(env.get("NODE_PATH") or env["PYTHONPATH"].split(os.pathsep)[-1])
                            self.assertTrue(path.is_relative_to(home))
                            data = path / "data"
                            if dirname == "node_modules":
                                data = path / ".bin" / "tool"
                                self.assertTrue(data.is_symlink())
                            self.assertEqual(data.read_text(encoding="utf-8"), "original")
                            data.write_text("changed by upstream test", encoding="utf-8")
                    self.assertEqual((template / "data").read_text(encoding="utf-8"), "original")

    def test_javascript_locks_pin_registry_tarballs(self):
        for lock in replay.LOCKS.glob("*.json"):
            data = json.loads(lock.read_text(encoding="utf-8"))
            self.assertEqual(data["lockfileVersion"], 3)
            for path, package in data["packages"].items():
                if path:
                    with self.subTest(profile=lock.stem, package=path):
                        self.assertTrue(package["resolved"].startswith("https://registry.npmjs.org/"))
                        self.assertRegex(package["integrity"], r"^sha512-[A-Za-z0-9+/]{86}==$")

    def test_pytest_checkout_requires_declared_version_file_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            (source / "pyproject.toml").write_text(
                '[project]\nname="pytest"\n[tool.setuptools_scm]\nwrite_to="unexpected.py"\n',
                encoding="utf-8",
            )
            self.assertEqual(replay.upstream_tags("stdlib"), {})
            self.assertEqual(set(replay.upstream_tags("pytest-self")), {"9.1.0.dev0", "9.2.0.dev0"})
            replay.configure_checkout("stdlib", source, {})
            with self.assertRaisesRegex(RuntimeError, "version file"):
                replay.configure_checkout("pytest-self", source, {})
            self.assertFalse((source / "unexpected.py").exists())
