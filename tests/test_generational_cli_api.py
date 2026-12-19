"""Tests for TG4: MvenvManager generational wiring, CLI, REST API, MCP, and OpenAPI parity."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import venv
from pathlib import Path
from typing import Dict, List, Optional, Sequence
from unittest import mock

from auraseed.api.mcp import AuraSeedMcpServer
from auraseed.api.server import create_api_server
from auraseed.mvenv.manager import MvenvManager
from auraseed.provision.backend import (
    BackendVersionInfo,
    IndexSpec,
    LockCompileResult,
    SyncResult,
    canonical_lock_sha256,
    venv_python_path,
)
from auraseed.provision.resolver import IndexResolver

REPO_ROOT = Path(__file__).resolve().parent.parent

CONTRACT_4_3_TOP_KEYS = {
    "backend_kind",
    "backend_path",
    "backend_version",
    "uv_cache_dir",
    "cache_same_volume",
    "active_index_source",
    "active_index_url",
    "warnings",
    "profiles",
}
CONTRACT_4_3_PROFILE_KEYS = {
    "profile_name",
    "active_generation_id",
    "retired_count",
    "tombstoned_count",
    "gc_deferred_count",
    "relink_drift",
    "hash_enforced",
    "lock_mode",
}
CONTRACT_4_2_REGISTRY_KEYS = {
    "schema_version",
    "profile_name",
    "active_generation_id",
    "retain_retired_count",
    "generations",
}
CONTRACT_4_2_GENERATION_KEYS = {
    "generation_id",
    "path",
    "state",
    "lock_sha256",
    "apps",
    "backend",
    "index_source",
    "created_at_ms",
    "promoted_at_ms",
    "retired_at_ms",
    "gc_deferred",
    "last_gc_error",
    "hash_enforced",
    "lock_mode",
}


class FakePackageBackend:
    """Fast deterministic PackageBackend fake for generational wiring tests."""

    kind = "uv"

    def __init__(self, *, real_venv: bool = False) -> None:
        self.executable_path = Path(sys.executable)
        self.real_venv = real_venv
        self.created_base_pythons: List[Optional[Path]] = []
        self.seen_indexes: List[Optional[IndexSpec]] = []

    def version_info(self) -> BackendVersionInfo:
        return BackendVersionInfo(kind=self.kind, path=str(self.executable_path), version="0.9.0")

    def create_venv(
        self, venv_path: Path, base_python: Optional[Path] = None, *, seed: bool = True
    ) -> Path:
        del seed
        self.created_base_pythons.append(base_python)
        target = Path(venv_path)
        if self.real_venv:
            venv.EnvBuilder(with_pip=False, system_site_packages=False).create(target)
            return venv_python_path(target)
        py_exe = venv_python_path(target)
        py_exe.parent.mkdir(parents=True, exist_ok=True)
        py_exe.write_bytes(b"fake-python")
        (target / "pyvenv.cfg").write_text(
            f"home = {Path(sys.executable).parent}\nversion = 3.12.0\n",
            encoding="utf-8",
        )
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
        del target_python, refresh_packages
        self.seen_indexes.append(index)
        parts = sorted(requirements) + [f"#c:{c}" for c in sorted(constraints)]
        fake_hash = canonical_lock_sha256("\n".join(parts))
        if include_hashes:
            lines = [f"{r} \\\n    --hash=sha256:{fake_hash}" for r in sorted(requirements)]
            mode = "uv-hashed"
        else:
            lines = list(sorted(requirements))
            mode = "uv-pinned"
        content = ("\n".join(lines) + "\n") if lines else ""
        return LockCompileResult(
            lock_content=content,
            lock_sha256=canonical_lock_sha256(content),
            hash_enforced=bool(include_hashes),
            lock_mode=mode,
            packages=tuple(sorted(requirements)),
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
        del venv_path, lock_file, only_binary_all, refresh_packages
        self.seen_indexes.append(index)
        return SyncResult(
            success=True,
            backend_kind=self.kind,
            hash_enforced=bool(require_hashes),
            lock_mode="uv-hashed" if require_hashes else "uv-pinned",
            command=("fake-uv", "pip", "sync"),
            returncode=0,
        )

    def install_editable_no_deps(
        self,
        venv_path: Path,
        project_paths: Sequence[Path],
        *,
        no_build_isolation: bool = True,
    ) -> SyncResult:
        del venv_path, project_paths, no_build_isolation
        return SyncResult(
            success=True,
            backend_kind=self.kind,
            hash_enforced=False,
            lock_mode="editable-no-deps",
            command=("fake-uv", "pip", "install", "-e"),
            returncode=0,
        )


def _assert_matches_schema(
    tc: unittest.TestCase,
    payload: Dict[str, object],
    schema_name: str,
    spec: Dict[str, object],
) -> None:
    schemas = spec["components"]["schemas"]
    schema = schemas[schema_name]
    required = set(schema.get("required", ()))
    props = set(schema.get("properties", {}).keys())
    keys = set(payload.keys())
    tc.assertTrue(
        required.issubset(keys),
        f"{schema_name} missing required keys: {sorted(required - keys)}",
    )
    tc.assertTrue(
        keys.issubset(props),
        f"{schema_name} returned undocumented keys: {sorted(keys - props)}",
    )


class TestGenerationalCliApi(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="auraseed_tg4_test_"))
        self.mvenv_root = self.tmp_dir / "mvenvs"
        self.mvenv_root.mkdir(parents=True, exist_ok=True)
        self.wheelhouse = self.tmp_dir / "wheelhouse"
        self.wheelhouse.mkdir(parents=True, exist_ok=True)
        self.openapi = json.loads((REPO_ROOT / "auraseed" / "openapi.json").read_text("utf-8"))
        self.sub_env = os.environ.copy()
        self.sub_env["PYTHONPATH"] = str(REPO_ROOT)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _run_cli(self, *args: str, timeout: int = 90) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "auraseed", *args],
            cwd=str(REPO_ROOT),
            env=self.sub_env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def _make_manager(self, *, real_venv: bool = False, retain_retired_count: int = 1):
        backend = FakePackageBackend(real_venv=real_venv)
        resolver = IndexResolver(
            local_wheelhouse=self.wheelhouse,
            beacon_path=self.tmp_dir / "missing-gateway.json",
            offline=True,
        )
        mgr = MvenvManager(
            root_path=self.mvenv_root,
            backend=backend,
            index_resolver=resolver,
            retain_retired_count=retain_retired_count,
        )
        return mgr, backend, resolver

    def test_manager_backward_compat_and_full_generational_lifecycle(self) -> None:
        # Backward-compatible constructor
        plain_mgr = MvenvManager(root_path=self.mvenv_root)
        self.assertIsNone(plain_mgr.list_generations("missing-profile"))

        mgr, backend, _resolver = self._make_manager(real_venv=False, retain_retired_count=1)
        relinked: List[str] = []

        # Create a real outer venv to verify base_python string unwrapping
        outer_venv = self.tmp_dir / "outer_venv"
        venv.EnvBuilder(with_pip=False, system_site_packages=False).create(outer_venv)
        outer_py = venv_python_path(outer_venv)

        # Build generation 1
        res1 = mgr.build_generation(
            "geo",
            requirements=["alpha==1.0.0"],
            apps=["app-a"],
            base_python=str(outer_py),
            on_relink=lambda rec: relinked.append(rec.generation_id),
            offline=True,
        )
        self.assertEqual(res1.action, "created")
        self.assertEqual(res1.generation.state, "active")
        self.assertEqual(relinked, [res1.generation.generation_id])
        self.assertEqual(backend.seen_indexes[0].source, "local_wheelhouse")
        self.assertIsNotNone(backend.created_base_pythons[0])
        self.assertNotEqual(backend.created_base_pythons[0].resolve(), outer_py.resolve())

        # Catalog stays synced with active generation
        rec_after_1 = mgr.get_venv("geo")
        self.assertIsNotNone(rec_after_1)
        self.assertEqual(rec_after_1.active_generation_id, res1.generation.generation_id)
        self.assertEqual(rec_after_1.lock_sha256, res1.lock_sha256)
        self.assertEqual(Path(rec_after_1.python_path).resolve(), Path(res1.python_path).resolve())
        listed = {v.name: v for v in mgr.list_venvs()}
        self.assertIn("geo", listed)
        self.assertEqual(listed["geo"].active_generation_id, res1.generation.generation_id)

        # Short-circuit when lock matches
        res1_dup = mgr.build_generation("geo", requirements=["alpha==1.0.0"], offline=True)
        self.assertEqual(res1_dup.action, "up_to_date")
        self.assertEqual(res1_dup.generation.generation_id, res1.generation.generation_id)

        # Build generation 2 and generation 3
        res2 = mgr.build_generation(
            "geo", requirements=["alpha==2.0.0"], offline=True, run_gc=False
        )
        res3 = mgr.build_generation(
            "geo", requirements=["alpha==3.0.0"], offline=True, run_gc=False
        )
        self.assertEqual(res3.generation.state, "active")
        self.assertEqual(mgr.get_venv("geo").active_generation_id, res3.generation.generation_id)

        # list_generations reflects all 3
        reg = mgr.list_generations("geo")
        self.assertIsNotNone(reg)
        self.assertEqual(reg.active_generation_id, res3.generation.generation_id)
        self.assertEqual(len(reg.generations), 3)

        # Rollback explicitly to gen 2, then promote gen 3 back
        rb = mgr.rollback_generation("geo", target_generation_id=res2.generation.generation_id)
        self.assertEqual(rb.action, "rolled_back")
        self.assertEqual(rb.generation.generation_id, res2.generation.generation_id)
        self.assertEqual(mgr.get_venv("geo").active_generation_id, res2.generation.generation_id)

        promoted = mgr.promote_generation("geo", res3.generation.generation_id)
        self.assertEqual(promoted.generation_id, res3.generation.generation_id)
        self.assertEqual(mgr.get_venv("geo").active_generation_id, res3.generation.generation_id)

        # GC single profile with retain_retired_count=0 removes both retired generations
        gc_single = mgr.gc_generations("geo", retain_retired_count=0, blocking=True)
        self.assertEqual(len(gc_single), 1)
        self.assertEqual(gc_single[0].profile_name, "geo")
        self.assertEqual(
            set(gc_single[0].deleted),
            {res1.generation.generation_id, res2.generation.generation_id},
        )

        # Build second profile and test GC all profiles with retain_retired_count override
        other1 = mgr.build_generation(
            "ml", requirements=["beta==1.0.0"], offline=True, run_gc=False
        )
        mgr.build_generation("ml", requirements=["beta==2.0.0"], offline=True, run_gc=False)
        gc_all = mgr.gc_generations(None, retain_retired_count=0)
        by_profile = {item.profile_name: item for item in gc_all}
        self.assertEqual(set(by_profile.keys()), {"geo", "ml"})
        self.assertIn(other1.generation.generation_id, by_profile["ml"].deleted)

        # Runtime diagnostics snapshot matches Contract 4.3 + applies relink_drift_by_profile
        diag = mgr.get_runtime_diagnostics(offline=True, relink_drift_by_profile={"geo": 2})
        payload = diag.to_dict()
        self.assertEqual(set(payload.keys()), CONTRACT_4_3_TOP_KEYS)
        self.assertEqual(payload["backend_kind"], "uv")
        self.assertEqual(payload["active_index_source"], "local_wheelhouse")
        profiles_map = {p["profile_name"]: p for p in payload["profiles"]}
        self.assertEqual(set(profiles_map["geo"].keys()), CONTRACT_4_3_PROFILE_KEYS)
        self.assertEqual(profiles_map["geo"]["relink_drift"], 2)
        self.assertEqual(profiles_map["ml"]["relink_drift"], 0)

    def test_cli_generational_commands_json_and_errors(self) -> None:
        # Build 2 real-venv generations via FakePackageBackend so smoke_imports=['json'] runs genuinely
        mgr, _backend, _resolver = self._make_manager(real_venv=True, retain_retired_count=2)
        gen1 = mgr.build_generation("cli-prof", requirements=["pkg==1.0.0"], offline=True)
        gen2 = mgr.build_generation("cli-prof", requirements=["pkg==2.0.0"], offline=True)

        # mvenv generations --json
        proc_gens = self._run_cli(
            "mvenv", "generations", "cli-prof", "--root", str(self.mvenv_root), "--json"
        )
        self.assertEqual(proc_gens.returncode, 0, proc_gens.stderr)
        gens_json = json.loads(proc_gens.stdout)
        self.assertEqual(set(gens_json.keys()), CONTRACT_4_2_REGISTRY_KEYS)
        self.assertEqual(gens_json["active_generation_id"], gen2.generation.generation_id)
        for rec in gens_json["generations"].values():
            self.assertEqual(set(rec.keys()), CONTRACT_4_2_GENERATION_KEYS)

        # missing profile fails cleanly
        proc_missing = self._run_cli(
            "mvenv", "generations", "no-such", "--root", str(self.mvenv_root), "--json"
        )
        self.assertNotEqual(proc_missing.returncode, 0)

        # mvenv rollback --to <gen1> --smoke-import json --json
        proc_rb = self._run_cli(
            "mvenv",
            "rollback",
            "cli-prof",
            "--to",
            gen1.generation.generation_id,
            "--smoke-import",
            "json",
            "--root",
            str(self.mvenv_root),
            "--json",
        )
        self.assertEqual(proc_rb.returncode, 0, proc_rb.stderr)
        rb_json = json.loads(proc_rb.stdout)
        self.assertEqual(rb_json["action"], "rolled_back")
        self.assertEqual(rb_json["generation"]["generation_id"], gen1.generation.generation_id)

        # mvenv gc cli-prof --retain-retired 0 --blocking --json
        proc_gc = self._run_cli(
            "mvenv",
            "gc",
            "cli-prof",
            "--retain-retired",
            "0",
            "--blocking",
            "--root",
            str(self.mvenv_root),
            "--json",
        )
        self.assertEqual(proc_gc.returncode, 0, proc_gc.stderr)
        gc_json = json.loads(proc_gc.stdout)
        self.assertEqual(gc_json["results"][0]["profile_name"], "cli-prof")
        self.assertIn(gen2.generation.generation_id, gc_json["results"][0]["deleted"])

        # mvenv build-gen with empty lockfile + local wheelhouse + offline works end-to-end
        empty_lock = self.tmp_dir / "empty.lock"
        empty_lock.write_text("", encoding="utf-8")
        proc_bg = self._run_cli(
            "mvenv",
            "build-gen",
            "built-cli",
            "--lock-file",
            str(empty_lock),
            "--wheelhouse",
            str(self.wheelhouse),
            "--offline",
            "--smoke-import",
            "json",
            "--root",
            str(self.mvenv_root),
            "--json",
        )
        self.assertEqual(proc_bg.returncode, 0, proc_bg.stderr)
        bg_json = json.loads(proc_bg.stdout)
        self.assertEqual(bg_json["profile_name"], "built-cli")
        self.assertEqual(bg_json["action"], "created")
        self.assertTrue(Path(bg_json["python_path"]).is_file())

        # mvenv diagnostics --json and top-level alias diagnostics --json
        proc_diag = self._run_cli("mvenv", "diagnostics", "--root", str(self.mvenv_root), "--json")
        self.assertEqual(proc_diag.returncode, 0, proc_diag.stderr)
        diag_json = json.loads(proc_diag.stdout)
        self.assertEqual(set(diag_json.keys()), CONTRACT_4_3_TOP_KEYS)

        proc_alias = self._run_cli("diagnostics", "--root", str(self.mvenv_root), "--json")
        self.assertEqual(proc_alias.returncode, 0, proc_alias.stderr)
        alias_json = json.loads(proc_alias.stdout)
        self.assertEqual(set(alias_json.keys()), CONTRACT_4_3_TOP_KEYS)

        # invalid retain-retired fails cleanly
        proc_bad_gc = self._run_cli(
            "mvenv", "gc", "--retain-retired", "-1", "--root", str(self.mvenv_root)
        )
        self.assertNotEqual(proc_bad_gc.returncode, 0)

    def test_http_endpoints_and_openapi_schema_parity(self) -> None:
        self.assertEqual(self.openapi["info"]["version"], "1.3.0")
        expected_paths = {
            "/api/v1/mvenvs/diagnostics",
            "/api/v1/mvenvs/gc",
            "/api/v1/mvenvs/{name}/generations",
            "/api/v1/mvenvs/{name}/rollback",
            "/api/v1/mvenvs/{name}/gc",
        }
        self.assertTrue(expected_paths.issubset(set(self.openapi["paths"].keys())))

        mgr, _backend, _resolver = self._make_manager(real_venv=True, retain_retired_count=2)
        gen1 = mgr.build_generation("api-prof", requirements=["lib==1.0.0"], offline=True)
        gen2 = mgr.build_generation("api-prof", requirements=["lib==2.0.0"], offline=True)

        server = create_api_server(host="127.0.0.1", port=0, manager=mgr)
        base_url = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def http_json(method: str, path: str, body: Optional[dict] = None):
            data = json.dumps(body).encode("utf-8") if body is not None else None
            headers = {"Content-Type": "application/json"} if body is not None else {}
            req = urllib.request.Request(
                f"{base_url}{path}", data=data, headers=headers, method=method
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        try:
            # GET /api/v1/mvenvs/diagnostics (both default and ?offline=true)
            st, diag = http_json("GET", "/api/v1/mvenvs/diagnostics?offline=true")
            self.assertEqual(st, 200)
            _assert_matches_schema(self, diag, "RuntimeDiagnosticsSnapshot", self.openapi)
            self.assertEqual(diag["active_index_source"], "local_wheelhouse")
            self.assertEqual(len(diag["profiles"]), 1)
            _assert_matches_schema(
                self, diag["profiles"][0], "ProfileDiagnosticsSummary", self.openapi
            )

            # GET /api/v1/mvenvs/{name}/generations
            st, reg = http_json("GET", "/api/v1/mvenvs/api-prof/generations")
            self.assertEqual(st, 200)
            _assert_matches_schema(self, reg, "ProfileGenerationRegistry", self.openapi)
            self.assertEqual(reg["active_generation_id"], gen2.generation.generation_id)
            for g_rec in reg["generations"].values():
                _assert_matches_schema(self, g_rec, "GenerationRecord", self.openapi)

            # 404 for unknown profile
            st, err = http_json("GET", "/api/v1/mvenvs/missing/generations")
            self.assertEqual(st, 404)
            _assert_matches_schema(self, err, "ErrorResponse", self.openapi)

            # POST /api/v1/mvenvs/{name}/rollback
            st, rb = http_json(
                "POST",
                "/api/v1/mvenvs/api-prof/rollback",
                {"target_generation_id": gen1.generation.generation_id, "smoke_imports": ["json"]},
            )
            self.assertEqual(st, 200, rb)
            _assert_matches_schema(self, rb, "GenerationBuildResult", self.openapi)
            _assert_matches_schema(self, rb["generation"], "GenerationRecord", self.openapi)
            self.assertEqual(rb["action"], "rolled_back")
            self.assertEqual(rb["generation"]["generation_id"], gen1.generation.generation_id)

            # 400 on invalid rollback payload
            st, err = http_json(
                "POST", "/api/v1/mvenvs/api-prof/rollback", {"smoke_imports": "bad"}
            )
            self.assertEqual(st, 400)
            _assert_matches_schema(self, err, "ErrorResponse", self.openapi)

            # POST /api/v1/mvenvs/gc (global route must NOT be caught by {name})
            st, gc_all = http_json(
                "POST", "/api/v1/mvenvs/gc", {"retain_retired_count": 1, "blocking": True}
            )
            self.assertEqual(st, 200, gc_all)
            _assert_matches_schema(self, gc_all, "GcResponse", self.openapi)
            _assert_matches_schema(self, gc_all["results"][0], "GcResult", self.openapi)

            # POST /api/v1/mvenvs/{name}/gc
            st, gc_one = http_json(
                "POST", "/api/v1/mvenvs/api-prof/gc", {"retain_retired_count": 0}
            )
            self.assertEqual(st, 200, gc_one)
            _assert_matches_schema(self, gc_one, "GcResponse", self.openapi)
            self.assertIn(gen2.generation.generation_id, gc_one["results"][0]["deleted"])

            # 400 on negative retain_retired_count
            st, err = http_json("POST", "/api/v1/mvenvs/gc", {"retain_retired_count": -2})
            self.assertEqual(st, 400)
            _assert_matches_schema(self, err, "ErrorResponse", self.openapi)
        finally:
            server.shutdown()
            server.server_close()

    def test_mcp_tools_list_delegation_and_execution(self) -> None:
        mgr, _backend, _resolver = self._make_manager(real_venv=True, retain_retired_count=2)
        gen1 = mgr.build_generation("mcp-prof", requirements=["pkg==1.0.0"], offline=True)
        gen2 = mgr.build_generation("mcp-prof", requirements=["pkg==2.0.0"], offline=True)

        srv = AuraSeedMcpServer(mgr)
        tool_names = {t["name"] for t in srv.list_tools()}
        self.assertTrue(
            {
                "auraseed_mvenv_diagnostics",
                "auraseed_mvenv_generations",
                "auraseed_mvenv_rollback",
                "auraseed_mvenv_gc",
            }.issubset(tool_names)
        )

        called_clis: List[List[str]] = []
        orig_run_cli = srv._run_cli

        def spy_run_cli(cli_args: List[str], timeout: int = 300):
            called_clis.append(list(cli_args))
            return orig_run_cli(cli_args, timeout=timeout)

        with mock.patch.object(srv, "_run_cli", side_effect=spy_run_cli):
            r_diag = srv.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "auraseed_mvenv_diagnostics", "arguments": {}},
                }
            )
            r_gens = srv.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "auraseed_mvenv_generations",
                        "arguments": {"name": "mcp-prof"},
                    },
                }
            )
            r_rb = srv.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "auraseed_mvenv_rollback",
                        "arguments": {
                            "name": "mcp-prof",
                            "target_generation_id": gen1.generation.generation_id,
                            "smoke_imports": ["json"],
                        },
                    },
                }
            )
            r_gc = srv.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "auraseed_mvenv_gc",
                        "arguments": {
                            "name": "mcp-prof",
                            "retain_retired_count": 0,
                            "blocking": True,
                        },
                    },
                }
            )

        self.assertEqual(called_clis[0][:2], ["mvenv", "diagnostics"])
        self.assertEqual(called_clis[1][:3], ["mvenv", "generations", "mcp-prof"])
        self.assertEqual(called_clis[2][:3], ["mvenv", "rollback", "mcp-prof"])
        self.assertIn("--to", called_clis[2])
        self.assertEqual(called_clis[3][:3], ["mvenv", "gc", "mcp-prof"])
        self.assertIn("--retain-retired", called_clis[3])
        self.assertIn("--blocking", called_clis[3])

        self.assertFalse(r_diag["result"]["isError"], r_diag)
        diag_payload = json.loads(r_diag["result"]["content"][0]["text"])
        self.assertEqual(set(diag_payload.keys()), CONTRACT_4_3_TOP_KEYS)

        self.assertFalse(r_gens["result"]["isError"], r_gens)
        gens_payload = json.loads(r_gens["result"]["content"][0]["text"])
        self.assertEqual(gens_payload["active_generation_id"], gen2.generation.generation_id)

        self.assertFalse(r_rb["result"]["isError"], r_rb)
        rb_payload = json.loads(r_rb["result"]["content"][0]["text"])
        self.assertEqual(rb_payload["generation"]["generation_id"], gen1.generation.generation_id)

        self.assertFalse(r_gc["result"]["isError"], r_gc)
        gc_payload = json.loads(r_gc["result"]["content"][0]["text"])
        self.assertIn(gen2.generation.generation_id, gc_payload["results"][0]["deleted"])

        # Flag-injection guard in smoke_imports and negative retain_retired_count rejected
        r_bad_rb = srv.call_tool(
            "auraseed_mvenv_rollback", {"name": "mcp-prof", "smoke_imports": ["--bad"]}
        )
        self.assertTrue(r_bad_rb["isError"])
        r_bad_gc = srv.call_tool("auraseed_mvenv_gc", {"retain_retired_count": -1})
        self.assertTrue(r_bad_gc["isError"])


if __name__ == "__main__":
    unittest.main()
