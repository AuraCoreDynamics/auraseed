import json
import os
import sys
import shutil
import tempfile
import unittest
from pathlib import Path

from auraseed.mvenv.manager import MvenvManager
from auraseed.mvenv.models import MvenvCreateRequest, MvenvRecord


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
        outer_py = (
            outer_venv / ("Scripts" if is_win else "bin") / ("python.exe" if is_win else "python")
        )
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

        with patch.dict(
            os.environ, {"LOCALAPPDATA": str(fake_local), "PATH": "", "PYTHONHOME": ""}
        ):
            found = list(WindowsDiscoverer().discover())
        found_paths = {str(e.executable.resolve()).lower() for e in found}
        self.assertIn(str(boot_py.resolve()).lower(), found_paths)

    @unittest.skipUnless(sys.platform == "win32", "Windows-specific venv PATH discovery test")
    def test_windows_discoverer_skips_venv_scripts_python(self):
        import os
        import venv
        from unittest.mock import patch
        from auraseed.discovery.os.windows import WindowsDiscoverer

        outer_venv = Path(self.temp_dir) / "path_venv"
        venv.EnvBuilder(with_pip=False, system_site_packages=False).create(outer_venv)
        venv_scripts = outer_venv / "Scripts"
        venv_py = venv_scripts / "python.exe"
        self.assertTrue((outer_venv / "pyvenv.cfg").is_file())
        self.assertTrue(venv_py.is_file())

        fake_local = Path(self.temp_dir) / "EmptyLocalAppData"
        with patch.dict(
            os.environ,
            {"LOCALAPPDATA": str(fake_local), "PATH": str(venv_scripts), "PYTHONHOME": ""},
        ):
            found = list(WindowsDiscoverer().discover())
        found_paths = {str(e.executable.resolve()).lower() for e in found}
        self.assertNotIn(str(venv_py.resolve()).lower(), found_paths)

    def test_create_venv_unwraps_discovered_venv_interpreter(self):
        import subprocess
        import venv
        from unittest.mock import patch
        from auraseed.models import DiscoveredEnvironment

        outer_venv = Path(self.temp_dir) / "discovered_outer_venv"
        venv.EnvBuilder(with_pip=False, system_site_packages=False).create(outer_venv)
        is_win = sys.platform == "win32"
        outer_py = (
            outer_venv / ("Scripts" if is_win else "bin") / ("python.exe" if is_win else "python")
        )
        if not outer_py.exists() and not is_win:
            outer_py = outer_venv / "bin" / "python3"
        self.assertTrue(outer_py.exists())

        fake_discovered = DiscoveredEnvironment(
            id=str(outer_py),
            name="Fake Venv Python",
            executable=outer_py,
            version="3.12.0",
            source_type="windows_path",
            site_packages=[outer_venv / "Lib" / "site-packages"],
            metadata={"parent_bin_dir": str(outer_py.parent), "bin_dirs": [str(outer_py.parent)]},
        )

        seen_targets = []
        orig_create_venv = __import__(
            "auraseed.seed.sovereign", fromlist=["SovereignVenvEngine"]
        ).SovereignVenvEngine.create_venv
        orig_isolate = __import__(
            "auraseed.seed.isolation", fromlist=["HostIsolationEngine"]
        ).HostIsolationEngine.isolate

        def spy_create_venv(self_eng, target_env, destination_path):
            seen_targets.append(("seeder", Path(target_env.executable).resolve()))
            return orig_create_venv(self_eng, target_env, destination_path)

        def spy_isolate(self_iso, target_env, venv_path):
            seen_targets.append(("isolator", Path(target_env.executable).resolve()))
            return orig_isolate(self_iso, target_env, venv_path)

        with (
            patch.object(self.manager, "_discover_best_interpreter", return_value=fake_discovered),
            patch("auraseed.seed.sovereign.SovereignVenvEngine.create_venv", spy_create_venv),
            patch("auraseed.seed.isolation.HostIsolationEngine.isolate", spy_isolate),
        ):
            rec = self.manager.create_venv(
                MvenvCreateRequest(
                    name="sovereign-from-discovered-venv",
                    sovereign=True,
                    force=True,
                )
            )

        self.assertEqual(len(seen_targets), 2)
        for stage, exe_path in seen_targets:
            self.assertNotEqual(exe_path, outer_py.resolve(), f"{stage} received venv stub")
            self.assertFalse((exe_path.parent.parent / "pyvenv.cfg").is_file())
        self.assertNotEqual(Path(rec.base_interpreter).resolve(), outer_py.resolve())

        run_res = subprocess.run(
            [rec.python_path, "-c", "import encodings, json; print('SOV_DISCOVER_OK')"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(run_res.returncode, 0, run_res.stderr or run_res.stdout)
        self.assertIn("SOV_DISCOVER_OK", run_res.stdout)

    def test_run_pip_without_seeded_pip_raises_instead_of_host_fallback(self) -> None:
        root = Path(self.temp_dir)
        env_dir = root / "uv-no-pip"
        scripts_dir = env_dir / ("Scripts" if os.name == "nt" else "bin")
        scripts_dir.mkdir(parents=True, exist_ok=True)
        py_name = "python.exe" if os.name == "nt" else "python"
        uv_name = "uv.exe" if os.name == "nt" else "uv"
        py_path = scripts_dir / py_name
        uv_path = scripts_dir / uv_name
        py_path.write_bytes(b"")
        uv_path.write_bytes(b"")

        rec = MvenvRecord(
            name="uv-no-pip",
            path=str(env_dir),
            python_path=str(py_path),
            pip_path="",
            python_version="3.14.0",
            base_interpreter=sys.executable,
            created_at="2026-12-29T00:00:00+00:00",
            updated_at="2026-12-29T00:00:00+00:00",
            packages=[],
            size_bytes=0,
            is_sovereign=True,
        )
        self.manager.catalog.save_record(rec)

        with self.assertRaises(RuntimeError) as ctx:
            self.manager.run_in_venv("uv-no-pip", command=["pip", "list"])
        self.assertIn("managed via uv", str(ctx.exception))
        self.assertIn("auraseed mvenv install uv-no-pip", str(ctx.exception))

    def test_mvenv_info_cli_reports_uv_when_pip_not_seeded(self) -> None:
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch
        from auraseed.__main__ import main as auraseed_main

        root = Path(self.temp_dir)
        env_dir = root / "uv-info-env"
        scripts_dir = env_dir / ("Scripts" if os.name == "nt" else "bin")
        scripts_dir.mkdir(parents=True, exist_ok=True)
        py_name = "python.exe" if os.name == "nt" else "python"
        uv_name = "uv.exe" if os.name == "nt" else "uv"
        py_path = scripts_dir / py_name
        uv_path = scripts_dir / uv_name
        py_path.write_bytes(b"")
        uv_path.write_bytes(b"")

        rec = MvenvRecord(
            name="uv-info-env",
            path=str(env_dir),
            python_path=str(py_path),
            pip_path="",
            python_version="3.14.0",
            base_interpreter=sys.executable,
            created_at="2026-12-29T00:00:00+00:00",
            updated_at="2026-12-29T00:00:00+00:00",
            packages=[],
            size_bytes=0,
            is_sovereign=True,
        )
        self.manager.catalog.save_record(rec)

        buf_json = io.StringIO()
        with (
            patch.object(
                sys,
                "argv",
                ["auraseed", "mvenv", "info", "uv-info-env", "--root", str(root), "--json"],
            ),
            redirect_stdout(buf_json),
        ):
            rc_json = auraseed_main()
        self.assertEqual(rc_json, 0)
        payload = json.loads(buf_json.getvalue())
        self.assertEqual(payload["pip_path"], "")
        self.assertEqual(payload["package_manager"], "uv")
        self.assertEqual(payload["uv_path"], str(uv_path))

        buf_txt = io.StringIO()
        with (
            patch.object(
                sys, "argv", ["auraseed", "mvenv", "info", "uv-info-env", "--root", str(root)]
            ),
            redirect_stdout(buf_txt),
        ):
            rc_txt = auraseed_main()
        self.assertEqual(rc_txt, 0)
        self.assertIn("not seeded; managed via uv", buf_txt.getvalue())


if __name__ == "__main__":
    unittest.main()
