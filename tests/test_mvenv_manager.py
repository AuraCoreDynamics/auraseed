import sys
import shutil
import tempfile
import unittest
from pathlib import Path

from auraseed.mvenv.manager import MvenvManager
from auraseed.mvenv.models import MvenvCreateRequest


class TestMvenvManager(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="auraseed_test_mvenv_")
        self.manager = MvenvManager(Path(self.temp_dir))

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_create_and_catalog_venv(self):
        # Create an mvenv using the current interpreter
        req = MvenvCreateRequest(
            name="unit-test-env",
            base_python=sys.executable,
            sovereign=False,  # faster test without full DLL copies
            force=True,
        )

        record = self.manager.create_venv(req)
        self.assertEqual(record.name, "unit-test-env")
        self.assertTrue(Path(record.path).exists())
        self.assertTrue(Path(record.python_path).exists())

        # Verify .mvenv.json was written
        meta_file = Path(record.path) / ".mvenv.json"
        self.assertTrue(meta_file.exists())

        # Verify catalog lookup
        fetched = self.manager.get_venv("unit-test-env")
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched.name, "unit-test-env")

        # Verify list
        venvs = self.manager.list_venvs()
        self.assertEqual(len(venvs), 1)
        self.assertEqual(venvs[0].name, "unit-test-env")

    def test_verify_venv(self):
        req = MvenvCreateRequest(
            name="verify-env", base_python=sys.executable, sovereign=False, force=True
        )
        self.manager.create_venv(req)

        verify_res = self.manager.verify_venv("verify-env")
        self.assertTrue(verify_res.get("valid"))
        self.assertIn("python_version", verify_res)

    def test_export_and_import_bundle(self):
        req = MvenvCreateRequest(
            name="export-env", base_python=sys.executable, sovereign=False, force=True
        )
        self.manager.create_venv(req)

        # Export bundle
        bundle_file = self.manager.export_bundle("export-env")
        self.assertTrue(bundle_file.exists())
        self.assertTrue(bundle_file.name.endswith(".tar.gz"))

        # Import bundle under a new name
        imported_rec = self.manager.import_bundle(
            bundle_file, target_name="imported-env", force=True
        )
        self.assertEqual(imported_rec.name, "imported-env")
        self.assertTrue(Path(imported_rec.path).exists())
        self.assertTrue(Path(imported_rec.python_path).exists())

        # Verify both exist in catalog
        all_venvs = self.manager.list_venvs()
        names = [v.name for v in all_venvs]
        self.assertIn("export-env", names)
        self.assertIn("imported-env", names)

    def test_delete_venv(self):
        req = MvenvCreateRequest(
            name="del-env", base_python=sys.executable, sovereign=False, force=True
        )
        rec = self.manager.create_venv(req)
        env_dir = Path(rec.path)
        self.assertTrue(env_dir.exists())

        # Delete
        success = self.manager.delete_venv("del-env")
        self.assertTrue(success)
        self.assertFalse(env_dir.exists())
        self.assertIsNone(self.manager.get_venv("del-env"))

    def test_import_bundle_rejects_dot_and_traversal_target_names(self):
        req = MvenvCreateRequest(
            name="valid.env",
            base_python=sys.executable,
            sovereign=False,
            force=True,
        )
        rec = self.manager.create_venv(req)
        self.assertEqual(rec.name, "valid_env")
        # Lookup via either sanitized or original name works symmetrically
        self.assertIsNotNone(self.manager.get_venv("valid.env"))
        self.assertIsNone(self.manager.catalog.get_record(".."))

        bundle_file = self.manager.export_bundle("valid_env")
        for bad_target in (".", "..", "../escape", "sub/dir"):
            with self.assertRaises(ValueError):
                self.manager.import_bundle(bundle_file, target_name=bad_target, force=True)
        # Ensure mvenv root directory and existing env still intact
        self.assertTrue(Path(rec.path).exists())

    def test_sovereign_mvenv_unwraps_venv_base_python(self):
        import subprocess
        import venv

        outer_venv = Path(self.temp_dir) / "outer_standalone_venv"
        venv.EnvBuilder(with_pip=False, system_site_packages=False).create(outer_venv)
        is_win = sys.platform == "win32"
        outer_py = outer_venv / ("Scripts" if is_win else "bin") / ("python.exe" if is_win else "python")
        if not outer_py.exists() and not is_win:
            outer_py = outer_venv / "bin" / "python3"
        self.assertTrue(outer_py.exists())

        rec = self.manager.create_venv(
            MvenvCreateRequest(
                name="sovereign-from-venv",
                base_python=str(outer_py),
                sovereign=True,
                force=True,
            )
        )
        self.assertNotEqual(
            Path(rec.base_interpreter).resolve(),
            outer_py.resolve(),
        )
        run_res = subprocess.run(
            [rec.python_path, "-c", "import encodings, json, sqlite3; print('SOV_OK')"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(run_res.returncode, 0, run_res.stderr or run_res.stdout)
        self.assertIn("SOV_OK", run_res.stdout)

    @unittest.skipUnless(sys.platform == "win32", "Windows-specific AuraSeed bootstrap path")
    def test_windows_discoverer_finds_auraseed_bootstrap_python(self):
        import os
        import shutil
        from unittest.mock import patch
        from auraseed.discovery.os.windows import WindowsDiscoverer

        fake_local = Path(self.temp_dir) / "LocalAppData"
        boot_py = fake_local / "AuraSeed" / "base_python" / "python.exe"
        boot_py.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sys.executable, boot_py)
        for dll in Path(sys.executable).resolve().parent.glob("python*.dll"):
            shutil.copy2(dll, boot_py.parent / dll.name)

        with patch.dict(os.environ, {"LOCALAPPDATA": str(fake_local), "PATH": "", "PYTHONHOME": ""}):
            found = list(WindowsDiscoverer().discover())
        found_paths = {str(e.executable.resolve()).lower() for e in found}
        self.assertIn(str(boot_py.resolve()).lower(), found_paths)


if __name__ == "__main__":
    unittest.main()
