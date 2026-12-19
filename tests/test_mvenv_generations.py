"""Tests for the immutable generational MVenv engine, OS locking, and lazy Windows GC."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Sequence
from unittest.mock import patch

from auraseed.mvenv import (
    GcResult,
    GenerationalMvenvEngine,
    GenerationBuildResult,
    MvenvCatalog,
    ProfileFileLock,
    ProfileLockBusyError,
)
from auraseed.mvenv import generations as gen_mod
from auraseed.mvenv.models import GenerationRecord, GenerationState
from auraseed.provision.backend import (
    BackendVersionInfo,
    IndexSpec,
    LockCompileResult,
    PackageBackendError,
    PipBackend,
    SyncResult,
    canonical_lock_sha256,
    venv_python_path,
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _write_dummy_wheel(
    wheelhouse: Path,
    name: str,
    version: str,
    *,
    module_name: Optional[str] = None,
    requires_dist: Sequence[str] = (),
) -> tuple[Path, str]:
    """Create a minimal pure-Python wheel in ``wheelhouse`` and return ``(path, sha256)``."""
    dist_name = name.replace("-", "_")
    mod = module_name or dist_name
    whl_path = wheelhouse / f"{dist_name}-{version}-py3-none-any.whl"
    dist_info = f"{dist_name}-{version}.dist-info"

    meta_lines = [
        "Metadata-Version: 2.1",
        f"Name: {name}",
        f"Version: {version}",
    ]
    for req in requires_dist:
        meta_lines.append(f"Requires-Dist: {req}")
    metadata = ("\n".join(meta_lines) + "\n").encode("utf-8")
    wheel_txt = (
        "Wheel-Version: 1.0\nGenerator: auraseed-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    ).encode("utf-8")
    module_src = f'VERSION = "{version}"\n'.encode("utf-8")

    files = {
        f"{mod}.py": module_src,
        f"{dist_info}/METADATA": metadata,
        f"{dist_info}/WHEEL": wheel_txt,
    }
    record_lines: List[str] = []
    with zipfile.ZipFile(whl_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, payload in files.items():
            zf.writestr(arcname, payload)
            digest = (
                base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).rstrip(b"=").decode()
            )
            record_lines.append(f"{arcname},sha256={digest},{len(payload)}")
        record_path = f"{dist_info}/RECORD"
        record_lines.append(f"{record_path},,")
        zf.writestr(record_path, ("\n".join(record_lines) + "\n").encode("utf-8"))

    sha256_hex = hashlib.sha256(whl_path.read_bytes()).hexdigest()
    return whl_path, sha256_hex


class _StubBackend:
    """Fast deterministic PackageBackend stub for lifecycle, locking, and rollback tests."""

    kind = "uv"

    def __init__(
        self,
        *,
        hash_enforced: bool = True,
        lock_mode: str = "uv-hashed",
        fail_compile: bool = False,
        fail_sync: bool = False,
    ) -> None:
        self.executable_path: Optional[Path] = Path("uv-stub")
        self.hash_enforced = hash_enforced
        self.lock_mode = lock_mode
        self.fail_compile = fail_compile
        self.fail_sync = fail_sync
        self.compile_calls: List[List[str]] = []
        self.sync_require_hashes: List[bool] = []
        self.editable_calls: List[List[str]] = []
        self.created_venvs: List[Path] = []
        self._pkg_map: Dict[str, List[str]] = {}

    def _lock_text_for(self, requirements: Sequence[str]) -> str:
        lines: List[str] = []
        for req in sorted(requirements):
            fake_hash = hashlib.sha256(req.encode("utf-8")).hexdigest()
            if self.hash_enforced:
                lines.append(f"{req} \\\n    --hash=sha256:{fake_hash}")
            else:
                lines.append(req)
        return "\n".join(lines) + ("\n" if lines else "")

    def version_info(self) -> BackendVersionInfo:
        return BackendVersionInfo(kind=self.kind, path="uv-stub", version="0.0.0-stub")

    def create_venv(
        self, venv_path: Path, base_python: Optional[Path] = None, *, seed: bool = True
    ) -> Path:
        del base_python, seed
        venv_path = Path(venv_path)
        py_exe = venv_python_path(venv_path)
        py_exe.parent.mkdir(parents=True, exist_ok=True)
        # Write a real runnable shim/copy? We only copy sys.executable? On Windows Python's
        # venv launcher requires DLLs alongside, so for smoke tests we mock _run_smoke_imports
        # when using _StubBackend; real PipBackend test executes real python subprocesses.
        py_exe.write_bytes(b"stub-python")
        (venv_path / "pyvenv.cfg").write_text(
            "home = /stub/python\nversion = 3.12.0\n", encoding="utf-8"
        )
        self.created_venvs.append(venv_path)
        return py_exe

    def compile_lock(
        self,
        requirements: Sequence[str],
        *,
        index: Optional[IndexSpec] = None,
        constraints: Sequence[str] = (),
        target_python: Optional[Path] = None,
        include_hashes: bool = True,
        refresh_packages: Sequence[str] = (),
    ) -> LockCompileResult:
        del index, constraints, target_python, refresh_packages
        self.compile_calls.append(list(requirements))
        if self.fail_compile:
            raise PackageBackendError("Simulated cross-app version conflict")
        if not include_hashes:
            self.hash_enforced = False
        lock_content = self._lock_text_for(requirements)
        warnings: tuple[str, ...] = ()
        if not self.hash_enforced:
            warnings = ("Recorded without hash verification.",)
        return LockCompileResult(
            lock_content=lock_content,
            lock_sha256=canonical_lock_sha256(lock_content),
            hash_enforced=self.hash_enforced,
            lock_mode=self.lock_mode,
            packages=tuple(sorted(requirements)),
            warnings=warnings,
        )

    def sync_lock(
        self,
        venv_path: Path,
        lock_file: Path,
        *,
        index: Optional[IndexSpec] = None,
        require_hashes: bool = True,
        only_binary_all: bool = False,
        refresh_packages: Sequence[str] = (),
    ) -> SyncResult:
        del index, only_binary_all, refresh_packages
        self.sync_require_hashes.append(bool(require_hashes))
        if self.fail_sync:
            raise PackageBackendError("Simulated sync failure")
        text = Path(lock_file).read_text(encoding="utf-8")
        pkgs = [
            line.strip().rstrip("\\").strip()
            for line in text.splitlines()
            if line.strip() and not line.strip().startswith("--")
        ]
        self._pkg_map[str(venv_path)] = pkgs
        marker = Path(venv_path) / "installed.json"
        marker.write_text(json.dumps(pkgs), encoding="utf-8")
        return SyncResult(
            success=True,
            backend_kind=self.kind,
            hash_enforced=bool(require_hashes),
            lock_mode=self.lock_mode if require_hashes else "pip-unpinned",
            command=("uv-stub", "pip", "sync"),
            returncode=0,
        )

    def install_editable_no_deps(
        self,
        venv_path: Path,
        project_paths: Sequence[Path],
        *,
        no_build_isolation: bool = True,
    ) -> SyncResult:
        del venv_path, no_build_isolation
        self.editable_calls.append([str(p) for p in project_paths])
        return SyncResult(
            success=True,
            backend_kind=self.kind,
            hash_enforced=False,
            lock_mode="editable-no-deps",
            command=("uv-stub", "pip", "install", "--no-deps", "-e"),
            returncode=0,
        )


class TestGenerationalMvenvEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="auraseed_gen_test_"))
        self.mvenvs_root = self.tmp_dir / "mvenvs"
        self.mvenvs_root.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        # Ensure any read-only flags left by tests don't block cleanup.
        for root, dirs, files in os.walk(self.tmp_dir):
            for name in (*dirs, *files):
                try:
                    os.chmod(os.path.join(root, name), stat.S_IREAD | stat.S_IWRITE | stat.S_IEXEC)
                except OSError:
                    pass
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_full_lifecycle_short_circuit_and_rule18_metadata(self) -> None:
        backend = _StubBackend()
        engine = GenerationalMvenvEngine(self.mvenvs_root, backend, retain_retired_count=1)

        with patch.object(gen_mod, "_run_smoke_imports"):
            res1 = engine.build_generation(
                "worker",
                requirements=["pkg-a==1.0.0"],
                apps=["app1"],
            )
            self.assertIsInstance(res1, GenerationBuildResult)
            self.assertEqual(res1.action, "created")
            self.assertTrue(res1.generation.generation_id.startswith("gen-0001-"))
            self.assertEqual(res1.generation.state, GenerationState.ACTIVE.value)
            self.assertRegex(res1.lock_sha256, _SHA256_HEX_RE)
            self.assertIsInstance(res1.generation.created_at_ms, int)
            self.assertIsInstance(res1.generation.promoted_at_ms, int)
            self.assertIsNone(res1.generation.retired_at_ms)

            # Verify receipt and lockfile persisted on disk with Rule 18 integer ms + 64-hex sha.
            gen1_dir = Path(res1.generation.path)
            receipt1 = json.loads((gen1_dir / ".generation.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt1["generation_id"], res1.generation.generation_id)
            self.assertRegex(receipt1["lock_sha256"], _SHA256_HEX_RE)
            self.assertIsInstance(receipt1["created_at_ms"], int)
            self.assertIsInstance(receipt1["promoted_at_ms"], int)
            self.assertTrue((gen1_dir / "profile.lock").is_file())

            # Matching lock_sha256 short-circuits cleanly without creating a new generation.
            res1_dup = engine.build_generation(
                "worker",
                requirements=["pkg-a==1.0.0"],
                apps=["app1"],
            )
            self.assertEqual(res1_dup.action, "up_to_date")
            self.assertEqual(res1_dup.generation.generation_id, res1.generation.generation_id)
            self.assertEqual(len(backend.created_venvs), 1)

            # Build gen-0002 -> gen-0001 becomes retired (kept because retain_retired_count=1).
            res2 = engine.build_generation(
                "worker",
                requirements=["pkg-a==2.0.0"],
                apps=["app1"],
            )
            self.assertEqual(res2.action, "created")
            self.assertTrue(res2.generation.generation_id.startswith("gen-0002-"))
            reg = engine.list_generations("worker")
            assert reg is not None
            self.assertEqual(reg.active_generation_id, res2.generation.generation_id)
            self.assertEqual(
                reg.generations[res1.generation.generation_id].state,
                GenerationState.RETIRED.value,
            )
            self.assertIsInstance(reg.generations[res1.generation.generation_id].retired_at_ms, int)
            self.assertTrue(gen1_dir.is_dir())

            # Build gen-0003 -> gen-0002 retired, gen-0001 tombstoned & deleted by GC.
            res3 = engine.build_generation(
                "worker",
                requirements=["pkg-a==3.0.0"],
                apps=["app1"],
            )
            self.assertIsNotNone(res3.gc_result)
            assert res3.gc_result is not None
            self.assertIn(res1.generation.generation_id, res3.gc_result.deleted)
            self.assertFalse(gen1_dir.exists())

            reg3 = engine.list_generations("worker")
            assert reg3 is not None
            self.assertNotIn(res1.generation.generation_id, reg3.generations)
            self.assertEqual(
                reg3.generations[res2.generation.generation_id].state,
                GenerationState.RETIRED.value,
            )
            self.assertEqual(
                reg3.generations[res3.generation.generation_id].state,
                GenerationState.ACTIVE.value,
            )

            summary = engine.summarize_profile("worker", relink_drift=2)
            self.assertEqual(summary.active_generation_id, res3.generation.generation_id)
            self.assertEqual(summary.retired_count, 1)
            self.assertEqual(summary.tombstoned_count, 0)
            self.assertEqual(summary.gc_deferred_count, 0)
            self.assertEqual(summary.relink_drift, 2)
            self.assertTrue(summary.hash_enforced)
            self.assertEqual(summary.lock_mode, "uv-hashed")
            self.assertEqual(len(engine.list_profile_summaries()), 1)

    def test_compile_failure_fails_fast_with_zero_side_effects(self) -> None:
        backend = _StubBackend(fail_compile=True)
        engine = GenerationalMvenvEngine(self.mvenvs_root, backend)

        with self.assertRaises(PackageBackendError):
            engine.build_generation("conflict-prof", requirements=["a==1.0", "a==2.0"])

        self.assertFalse((self.mvenvs_root / "conflict-prof").exists())
        self.assertEqual(len(backend.created_venvs), 0)

    def test_smoke_test_failure_marks_failed_leaving_active_untouched(self) -> None:
        backend = _StubBackend()
        engine = GenerationalMvenvEngine(self.mvenvs_root, backend)

        with patch.object(gen_mod, "_run_smoke_imports"):
            res1 = engine.build_generation("svc", requirements=["good==1.0.0"])

        with (
            patch.object(
                gen_mod,
                "_run_smoke_imports",
                side_effect=PackageBackendError("ImportError: broken"),
            ),
            self.assertRaises(PackageBackendError),
        ):
            engine.build_generation(
                "svc",
                requirements=["bad==2.0.0"],
                smoke_imports=["broken_mod"],
            )

        reg = engine.list_generations("svc")
        assert reg is not None
        self.assertEqual(reg.active_generation_id, res1.generation.generation_id)
        failed_gens = [g for g in reg.generations.values() if g.state == "failed"]
        self.assertEqual(len(failed_gens), 1)
        self.assertTrue(failed_gens[0].generation_id.startswith("gen-0002-"))

    def test_unpinned_pip_fallback_preserves_hash_enforced_false(self) -> None:
        backend = _StubBackend(hash_enforced=False, lock_mode="pip-unpinned")
        backend.kind = "pip"
        engine = GenerationalMvenvEngine(self.mvenvs_root, backend)

        with patch.object(gen_mod, "_run_smoke_imports"):
            res = engine.build_generation(
                "unpinned",
                requirements=["pkg-x==1.0.0"],
                require_hashes=True,
            )

        self.assertEqual(backend.sync_require_hashes, [False])
        self.assertFalse(res.hash_enforced)
        self.assertEqual(res.lock_mode, "pip-unpinned")
        receipt = json.loads(
            (Path(res.generation.path) / ".generation.json").read_text(encoding="utf-8")
        )
        self.assertFalse(receipt["hash_enforced"])
        self.assertEqual(receipt["lock_mode"], "pip-unpinned")
        summary = engine.summarize_profile("unpinned")
        self.assertFalse(summary.hash_enforced)
        self.assertEqual(summary.lock_mode, "pip-unpinned")

    def test_transactional_on_relink_failure_compensates_and_avoids_split_brain(self) -> None:
        backend = _StubBackend()
        engine = GenerationalMvenvEngine(self.mvenvs_root, backend)

        with patch.object(gen_mod, "_run_smoke_imports"):
            res1 = engine.build_generation("relink-prof", requirements=["pkg==1.0.0"])

        relink_calls: List[str] = []
        fail_once = {"armed": True}

        def flaky_relink(rec: GenerationRecord) -> None:
            relink_calls.append(rec.generation_id)
            if fail_once["armed"]:
                fail_once["armed"] = False
                raise RuntimeError("shortcut swap failed")

        with patch.object(gen_mod, "_run_smoke_imports"):
            with self.assertRaisesRegex(RuntimeError, "shortcut swap failed"):
                engine.build_generation(
                    "relink-prof",
                    requirements=["pkg==2.0.0"],
                    on_relink=flaky_relink,
                )

        reg = engine.list_generations("relink-prof")
        assert reg is not None
        # Active generation NEVER flipped; compensating relink restored prior active gen.
        self.assertEqual(reg.active_generation_id, res1.generation.generation_id)
        self.assertEqual(len(relink_calls), 2)
        self.assertTrue(relink_calls[0].startswith("gen-0002-"))
        self.assertEqual(relink_calls[1], res1.generation.generation_id)
        self.assertEqual(reg.generations[relink_calls[0]].state, GenerationState.FAILED.value)
        self.assertEqual(
            reg.generations[res1.generation.generation_id].state,
            GenerationState.ACTIVE.value,
        )

    def test_rollback_and_rollback_on_relink_compensation(self) -> None:
        backend = _StubBackend()
        engine = GenerationalMvenvEngine(self.mvenvs_root, backend, retain_retired_count=1)

        with patch.object(gen_mod, "_run_smoke_imports"):
            res1 = engine.build_generation("rb-prof", requirements=["pkg==1.0.0"])
            res2 = engine.build_generation("rb-prof", requirements=["pkg==2.0.0"])

            # Failed rollback on_relink compensates back to res2 and leaves active unchanged.
            calls: List[str] = []
            armed = {"flag": True}

            def fail_rollback_relink(rec: GenerationRecord) -> None:
                calls.append(rec.generation_id)
                if armed["flag"]:
                    armed["flag"] = False
                    raise RuntimeError("rollback relink error")

            with self.assertRaisesRegex(RuntimeError, "rollback relink error"):
                engine.rollback_generation("rb-prof", on_relink=fail_rollback_relink)

            self.assertEqual(calls, [res1.generation.generation_id, res2.generation.generation_id])
            reg_after_fail = engine.list_generations("rb-prof")
            assert reg_after_fail is not None
            self.assertEqual(reg_after_fail.active_generation_id, res2.generation.generation_id)
            self.assertEqual(
                reg_after_fail.generations[res1.generation.generation_id].state,
                GenerationState.RETIRED.value,
            )

            # Successful rollback restores res1 and updates .mvenv.json / catalog.
            ok_calls: List[str] = []
            rb = engine.rollback_generation(
                "rb-prof", on_relink=lambda r: ok_calls.append(r.generation_id)
            )
            self.assertEqual(rb.action, "rolled_back")
            self.assertEqual(rb.generation.generation_id, res1.generation.generation_id)
            self.assertEqual(ok_calls, [res1.generation.generation_id])
            reg_ok = engine.list_generations("rb-prof")
            assert reg_ok is not None
            self.assertEqual(reg_ok.active_generation_id, res1.generation.generation_id)
            self.assertEqual(
                reg_ok.generations[res2.generation.generation_id].state,
                GenerationState.RETIRED.value,
            )

    def test_profile_file_lock_uses_nonblocking_and_gc_skips_when_busy(self) -> None:
        backend = _StubBackend()
        engine = GenerationalMvenvEngine(self.mvenvs_root, backend)
        with patch.object(gen_mod, "_run_smoke_imports"):
            engine.build_generation("lock-prof", requirements=["pkg==1.0.0"])

        profile_dir = self.mvenvs_root / "lock-prof"

        if os.name == "nt":
            import msvcrt

            recorded_modes: List[int] = []
            recorded_seeks: List[tuple[int, int]] = []
            real_locking = msvcrt.locking
            real_lseek = os.lseek

            def spy_locking(fd: int, mode: int, nbytes: int) -> None:
                recorded_modes.append(mode)
                return real_locking(fd, mode, nbytes)

            def spy_lseek(fd: int, pos: int, whence: int) -> int:
                recorded_seeks.append((pos, whence))
                return real_lseek(fd, pos, whence)

            with (
                patch.object(gen_mod.msvcrt, "locking", side_effect=spy_locking),
                patch.object(gen_mod.os, "lseek", side_effect=spy_lseek),
            ):
                with ProfileFileLock(profile_dir, timeout_s=1.0) as lk:
                    self.assertTrue(lk.is_locked)
                    self.assertGreaterEqual(lk.lock_path.stat().st_size, 1)

            self.assertIn(msvcrt.LK_NBLCK, recorded_modes)
            self.assertIn(msvcrt.LK_UNLCK, recorded_modes)
            self.assertNotIn(msvcrt.LK_LOCK, recorded_modes)
            self.assertGreaterEqual(recorded_seeks.count((0, os.SEEK_SET)), 2)

        # Hold lock in main thread and verify background GC skips silently from another thread.
        gc_results: List[GcResult] = []
        with ProfileFileLock(profile_dir, timeout_s=1.0):
            with self.assertRaises(ProfileLockBusyError):
                ProfileFileLock(profile_dir).try_acquire()

            worker = threading.Thread(
                target=lambda: gc_results.append(engine.gc_generations("lock-prof", blocking=False))
            )
            worker.start()
            worker.join(timeout=5.0)
            self.assertFalse(worker.is_alive())

        self.assertEqual(len(gc_results), 1)
        self.assertTrue(gc_results[0].skipped_busy)

    def test_rmtree_resilient_clears_readonly_on_py311_and_py312_paths(self) -> None:
        # Test current interpreter path (3.12+ onexc on Python 3.14).
        d1 = self.tmp_dir / "ro_tree_cur"
        d1.mkdir()
        ro_file1 = d1 / "readonly.txt"
        ro_file1.write_text("locked-bit", encoding="utf-8")
        os.chmod(ro_file1, stat.S_IREAD)
        gen_mod._rmtree_resilient(d1)
        self.assertFalse(d1.exists())

        # Explicitly exercise Python 3.11 (onerror) branch regardless of runtime version.
        d2 = self.tmp_dir / "ro_tree_311"
        d2.mkdir()
        ro_file2 = d2 / "readonly.txt"
        ro_file2.write_text("locked-bit-311", encoding="utf-8")
        os.chmod(ro_file2, stat.S_IREAD)
        real_rmtree = shutil.rmtree
        saw_onerror = {"ok": False}

        def rmtree_311_shim(path: Path, **kwargs: object) -> None:
            self.assertIn("onerror", kwargs)
            self.assertNotIn("onexc", kwargs)
            saw_onerror["ok"] = True
            onerror_cb = kwargs["onerror"]
            try:
                os.unlink(ro_file2)
            except PermissionError:
                exc_info = sys.exc_info()
                assert callable(onerror_cb)
                onerror_cb(os.unlink, str(ro_file2), exc_info)
            real_rmtree(path)

        with (
            patch.object(gen_mod.sys, "version_info", (3, 11, 9, "final", 0)),
            patch.object(gen_mod.shutil, "rmtree", side_effect=rmtree_311_shim),
        ):
            gen_mod._rmtree_resilient(d2)

        self.assertTrue(saw_onerror["ok"])
        self.assertFalse(d2.exists())

    def test_gc_deferred_on_winerror_32_then_cleans_up_when_unlocked(self) -> None:
        backend = _StubBackend()
        engine = GenerationalMvenvEngine(self.mvenvs_root, backend, retain_retired_count=0)

        with patch.object(gen_mod, "_run_smoke_imports"):
            res1 = engine.build_generation("gc-prof", requirements=["pkg==1.0.0"])
            gen1_id = res1.generation.generation_id
            gen1_dir = Path(res1.generation.path)

            locked_exc = PermissionError(13, "Sharing violation", str(gen1_dir), 32)
            with patch.object(gen_mod, "_rmtree_resilient", side_effect=locked_exc):
                res2 = engine.build_generation("gc-prof", requirements=["pkg==2.0.0"])

            self.assertIsNotNone(res2.gc_result)
            assert res2.gc_result is not None
            self.assertEqual(res2.gc_result.deferred, [gen1_id])
            self.assertIn(gen1_id, res2.gc_result.errors)

            reg = engine.list_generations("gc-prof")
            assert reg is not None
            self.assertEqual(reg.generations[gen1_id].state, GenerationState.TOMBSTONED.value)
            self.assertTrue(reg.generations[gen1_id].gc_deferred)
            self.assertIn("Sharing violation", reg.generations[gen1_id].last_gc_error or "")

            summary = engine.summarize_profile("gc-prof")
            self.assertEqual(summary.tombstoned_count, 1)
            self.assertEqual(summary.gc_deferred_count, 1)

            # Once unlocked, gc_all_profiles deletes the deferred tombstone cleanly.
            all_gc = engine.gc_all_profiles(blocking=False)
            self.assertEqual(len(all_gc), 1)
            self.assertEqual(all_gc[0].deleted, [gen1_id])
            self.assertFalse(gen1_dir.exists())

            reg_after = engine.list_generations("gc-prof")
            assert reg_after is not None
            self.assertNotIn(gen1_id, reg_after.generations)

    def test_legacy_mvenv_adoption_and_catalog_compat(self) -> None:
        profile_dir = self.mvenvs_root / "legacy-app"
        legacy_py = venv_python_path(profile_dir)
        legacy_py.parent.mkdir(parents=True, exist_ok=True)
        legacy_py.write_bytes(b"legacy-python")
        (profile_dir / "pyvenv.cfg").write_text("home = /old/py\n", encoding="utf-8")
        (profile_dir / ".mvenv.json").write_text(
            json.dumps(
                {
                    "name": "legacy-app",
                    "pythonVersion": "3.11.8",
                    "pythonPath": str(legacy_py),
                    "pipPath": "",
                    "baseInterpreter": "/old/py",
                    "createdAt": "2026-01-01T00:00:00Z",
                    "updatedAt": "2026-01-01T00:00:00Z",
                    "packages": ["oldpkg==0.1.0"],
                    "sizeBytes": 42,
                    "isSovereign": True,
                    "metadata": {"owner": "legacy"},
                }
            ),
            encoding="utf-8",
        )

        backend = _StubBackend()
        engine = GenerationalMvenvEngine(self.mvenvs_root, backend)

        with patch.object(gen_mod, "_run_smoke_imports"):
            res = engine.build_generation(
                "legacy-app",
                requirements=["newpkg==1.0.0"],
                apps=["legacy-app"],
                run_gc=False,
            )

        self.assertEqual(res.action, "adopted")
        self.assertTrue(res.generation.generation_id.startswith("gen-0001-"))

        reg = engine.list_generations("legacy-app")
        assert reg is not None
        self.assertEqual(reg.active_generation_id, res.generation.generation_id)
        self.assertIn("legacy-0000", reg.generations)
        self.assertEqual(reg.generations["legacy-0000"].state, GenerationState.TOMBSTONED.value)
        self.assertFalse(reg.generations["legacy-0000"].gc_deferred)

        # Catalog resolves active generation interpreter while keeping record.path as profile_dir.
        catalog = MvenvCatalog(self.mvenvs_root)
        cat_rec = catalog.get_record("legacy-app")
        self.assertIsNotNone(cat_rec)
        assert cat_rec is not None
        self.assertEqual(Path(cat_rec.path).resolve(), profile_dir.resolve())
        self.assertEqual(
            Path(cat_rec.python_path).resolve(),
            venv_python_path(Path(res.generation.path)).resolve(),
        )
        self.assertEqual(cat_rec.active_generation_id, res.generation.generation_id)
        self.assertEqual(cat_rec.lock_sha256, res.lock_sha256)

        # Running GC removes only legacy-0000, never registry.json or active generation.
        gc_res = engine.gc_generations("legacy-app", blocking=True)
        self.assertIn("legacy-0000", gc_res.deleted)
        self.assertTrue((profile_dir / "registry.json").is_file())
        self.assertTrue(Path(res.generation.path).is_dir())
        self.assertTrue(venv_python_path(Path(res.generation.path)).is_file())

    def test_real_pip_backend_zero_orphaned_transitives(self) -> None:
        wheelhouse = self.tmp_dir / "wheelhouse"
        wheelhouse.mkdir()
        _write_dummy_wheel(wheelhouse, "old-dep", "1.0.0", module_name="old_dep")
        _write_dummy_wheel(
            wheelhouse,
            "alpha",
            "1.0.0",
            module_name="alpha",
            requires_dist=("old-dep==1.0.0",),
        )
        _write_dummy_wheel(wheelhouse, "alpha", "2.0.0", module_name="alpha")

        index = IndexSpec(source="local_wheelhouse", find_links=wheelhouse, offline=True)
        backend = PipBackend(python_exe=Path(sys.executable))
        engine = GenerationalMvenvEngine(self.mvenvs_root, backend, retain_retired_count=1)

        res1 = engine.build_generation(
            "real-pip",
            requirements=["alpha==1.0.0"],
            apps=["app-a"],
            index=index,
            smoke_imports=["alpha", "old_dep"],
        )
        self.assertEqual(res1.action, "created")

        # Upgrade alpha to 2.0.0 (no longer depends on old_dep): fresh gen has zero orphan old_dep!
        res2 = engine.build_generation(
            "real-pip",
            requirements=["alpha==2.0.0"],
            apps=["app-a"],
            index=index,
            smoke_imports=["alpha"],
        )
        self.assertEqual(res2.action, "created")
        self.assertNotEqual(res2.generation.generation_id, res1.generation.generation_id)

        with self.assertRaises(PackageBackendError):
            gen_mod._run_smoke_imports(Path(res2.python_path), ["old_dep"])


if __name__ == "__main__":
    unittest.main()
