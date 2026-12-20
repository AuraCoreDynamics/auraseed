"""Unit and integration tests for AuraSeed TG1 contracts and pluggable uv/pip backend."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from auraseed.mvenv.models import (
    GenerationRecord,
    GenerationState,
    MvenvRecord,
    ProfileDiagnosticsSummary,
    ProfileGenerationRegistry,
    RuntimeDiagnosticsSnapshot,
    can_transition_generation,
)
from auraseed.mvenv.generations import GenerationalMvenvEngine
from auraseed.mvenv.manager import MvenvManager
from auraseed.provision.backend import (
    IndexSpec,
    PackageBackendError,
    PipBackend,
    UvBackend,
    WheelhouseDigestTracker,
    canonical_lock_sha256,
    check_same_volume,
    compute_file_sha256,
    default_uv_cache_dir,
    discover_package_backend,
    discover_uv_binary,
    last_uv_probe_warning,
    normalize_pkg_name,
    probe_uv_binary,
    resolve_offline_mode,
    sync_two_phase,
    venv_python_path,
)
from auraseed.provision.resolver import IndexResolver, runtime_diagnostics


def _make_dummy_wheel(out_dir: Path, pkg_name: str, version: str, module_code: str) -> Path:
    """Create a valid pure-Python wheel using only stdlib zipfile."""
    out_dir.mkdir(parents=True, exist_ok=True)
    dist_name = pkg_name.replace("-", "_")
    whl_path = out_dir / f"{dist_name}-{version}-py3-none-any.whl"
    dist_info = f"{dist_name}-{version}.dist-info"
    files = {
        f"{dist_name}/__init__.py": module_code.encode("utf-8"),
        f"{dist_info}/METADATA": (
            f"Metadata-Version: 2.1\nName: {pkg_name}\nVersion: {version}\n"
        ).encode("utf-8"),
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ).encode("utf-8"),
    }
    record_lines = []
    with zipfile.ZipFile(whl_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, content in files.items():
            zf.writestr(rel, content)
            digest = (
                base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode()
            )
            record_lines.append(f"{rel},sha256={digest},{len(content)}")
        record_lines.append(f"{dist_info}/RECORD,,")
        zf.writestr(f"{dist_info}/RECORD", ("\n".join(record_lines) + "\n").encode("utf-8"))
    return whl_path


def test_pyproject_and_ci_baseline_python_311_zero_deps() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    data = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]
    assert project["version"] == "1.3.0"
    assert project["requires-python"] == ">=3.11"
    assert project["dependencies"] == []
    optional = project["optional-dependencies"]
    assert "uv>=0.11,<1.0" in optional["fast"]
    assert "uv>=0.11,<1.0" in optional["dev"]

    ci_text = (repo_root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert '"3.10"' not in ci_text
    assert '"3.11"' in ci_text
    assert '"3.14"' in ci_text


def test_generation_state_machine_and_contract_models() -> None:
    assert can_transition_generation(GenerationState.STAGING, GenerationState.VERIFIED)
    assert can_transition_generation(GenerationState.STAGING, GenerationState.FAILED)
    assert can_transition_generation(GenerationState.VERIFIED, GenerationState.ACTIVE)
    assert can_transition_generation(GenerationState.ACTIVE, GenerationState.RETIRED)
    assert can_transition_generation(GenerationState.RETIRED, GenerationState.ACTIVE)
    assert can_transition_generation(GenerationState.RETIRED, GenerationState.TOMBSTONED)
    assert can_transition_generation(GenerationState.FAILED, GenerationState.TOMBSTONED)
    assert not can_transition_generation(GenerationState.STAGING, GenerationState.ACTIVE)
    assert not can_transition_generation(GenerationState.FAILED, GenerationState.ACTIVE)
    assert not can_transition_generation(GenerationState.TOMBSTONED, GenerationState.ACTIVE)

    sha = "a" * 64
    rec = GenerationRecord(
        generation_id="gen-0002-aaaaaaaaaaaa",
        path="/mvenvs/core/gen-0002-aaaaaaaaaaaa",
        state=GenerationState.ACTIVE.value,
        lock_sha256=sha,
        apps=["aurarouter", "auracode"],
        backend="uv",
        index_source="local_wheelhouse",
        created_at_ms=1766180000000,
        promoted_at_ms=1766180005000,
        hash_enforced=True,
        lock_mode="uv-hashed",
    )
    reg = ProfileGenerationRegistry(
        profile_name="auracore-default",
        active_generation_id=rec.generation_id,
        retain_retired_count=1,
        generations={rec.generation_id: rec},
    )
    restored = ProfileGenerationRegistry.from_dict(reg.to_dict())
    assert restored.schema_version == 1
    assert restored.active_generation_id == rec.generation_id
    assert restored.generations[rec.generation_id].created_at_ms == 1766180000000
    assert restored.generations[rec.generation_id].hash_enforced is True
    assert restored.generations[rec.generation_id].lock_mode == "uv-hashed"

    mv = MvenvRecord.from_dict(
        {
            "name": "legacy",
            "path": "/legacy",
            "python_path": "/legacy/bin/python",
            "pip_path": "/legacy/bin/pip",
            "python_version": "3.12.0",
            "base_interpreter": "/usr/bin/python3",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
    )
    assert mv.active_generation_id is None
    assert mv.lock_sha256 is None

    diag = RuntimeDiagnosticsSnapshot(
        backend_kind="pip",
        backend_path=sys.executable,
        backend_version="25.0",
        uv_cache_dir="/tmp/uv-cache",
        cache_same_volume=True,
        active_index_source="local_wheelhouse",
        active_index_url=None,
        warnings=["fallback to pip"],
        profiles=[
            ProfileDiagnosticsSummary(
                profile_name="auracore-default",
                active_generation_id=rec.generation_id,
                relink_drift=0,
            )
        ],
    )
    rt = diag.to_runtime_dict()
    assert set(rt.keys()) == {
        "backend_kind",
        "backend_path",
        "backend_version",
        "uv_cache_dir",
        "cache_same_volume",
        "active_index_source",
        "active_index_url",
        "warnings",
    }
    full = RuntimeDiagnosticsSnapshot.from_dict(diag.to_dict())
    assert full.profiles[0].profile_name == "auracore-default"


def test_env_precedence_and_uv_discovery_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AURASPROUT_OFFLINE", raising=False)
    monkeypatch.delenv("AURASEED_OFFLINE", raising=False)
    assert resolve_offline_mode() is False

    monkeypatch.setenv("AURASEED_OFFLINE", "1")
    assert resolve_offline_mode() is True
    monkeypatch.setenv("AURASPROUT_OFFLINE", "0")
    assert resolve_offline_mode() is False
    assert resolve_offline_mode(explicit=True) is True

    exe_name = "uv.exe" if os.name == "nt" else "uv"
    sprout_uv = tmp_path / "sprout" / exe_name
    seed_uv = tmp_path / "seed" / exe_name
    shared_root = tmp_path / "auracore"
    shared_uv = shared_root / "tools" / exe_name
    venv_root = tmp_path / "venv"
    venv_uv = venv_root / ("Scripts" if os.name == "nt" else "bin") / exe_name
    path_uv = tmp_path / "sysbin" / exe_name

    for p in (sprout_uv, seed_uv, shared_uv, venv_uv, path_uv):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"uv")

    monkeypatch.delenv("AURASPROUT_UV_PATH", raising=False)
    monkeypatch.delenv("AURASEED_UV_PATH", raising=False)

    with (
        patch("auraseed.provision.backend.default_auracore_data_dir", return_value=shared_root),
        patch("auraseed.provision.backend.sys.prefix", str(venv_root)),
        patch("auraseed.provision.backend.shutil.which", return_value=str(path_uv)),
    ):
        monkeypatch.setenv("AURASPROUT_UV_PATH", str(sprout_uv))
        monkeypatch.setenv("AURASEED_UV_PATH", str(seed_uv))
        assert discover_uv_binary() == sprout_uv.resolve()

        monkeypatch.delenv("AURASPROUT_UV_PATH", raising=False)
        assert discover_uv_binary() == seed_uv.resolve()

        monkeypatch.delenv("AURASEED_UV_PATH", raising=False)
        assert discover_uv_binary() == shared_uv.resolve()

        shared_uv.unlink()
        assert discover_uv_binary() == venv_uv.resolve()

        venv_uv.unlink()
        assert discover_uv_binary() == path_uv.resolve()

    with (
        patch("auraseed.provision.backend.discover_uv_binary", return_value=None),
        patch("auraseed.provision.backend._LOG.warning") as mock_warn,
    ):
        backend = discover_package_backend()
        assert isinstance(backend, PipBackend)
        assert mock_warn.called


def test_uv_cache_dir_and_same_volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom = tmp_path / "my-uv-cache"
    monkeypatch.setenv("UV_CACHE_DIR", str(custom))
    assert default_uv_cache_dir() == custom
    assert check_same_volume(tmp_path / "nonexistent-a" / "sub", tmp_path / "nonexistent-b")


def test_wheelhouse_digest_tracker_detects_same_filename_rebuild(tmp_path: Path) -> None:
    wh = tmp_path / "wheelhouse"
    state = tmp_path / "state" / "digests.json"
    tracker = WheelhouseDigestTracker(state_path=state)

    whl = _make_dummy_wheel(wh, "aura_demo", "1.0.0", "VALUE = 1\n")
    changed, snap = tracker.scan_changed(wh)
    assert changed == []
    tracker.commit(wh, snap)

    # Rebuild identical filename/version with different content.
    _make_dummy_wheel(wh, "aura_demo", "1.0.0", "VALUE = 2\n")
    changed2, snap2 = tracker.scan_changed(wh)
    assert changed2 == ["aura-demo"]
    assert snap2[str(whl.resolve())]["sha256"] == compute_file_sha256(whl)
    tracker.commit(wh, snap2)

    changed3, _ = tracker.scan_changed(wh)
    assert changed3 == []


def test_uv_backend_uses_uv_default_index_refresh_and_propagates_errors(tmp_path: Path) -> None:
    uv_bin = tmp_path / "uv.exe"
    uv_bin.write_bytes(b"uv")
    wh = tmp_path / "wheels"
    whl = _make_dummy_wheel(wh, "aura_pkg", "0.1.0", "X = 1\n")
    tracker = WheelhouseDigestTracker(state_path=tmp_path / "digests.json")
    _, snap = tracker.scan_changed(wh)
    tracker.commit(wh, snap)
    _make_dummy_wheel(wh, "aura_pkg", "0.1.0", "X = 2\n")

    backend = UvBackend(uv_bin, cache_dir=tmp_path / "cache", digest_tracker=tracker)
    captured_calls = []

    def fake_run(cmd, *, env=None, timeout=None):
        captured_calls.append((list(cmd), dict(env or {})))
        if "compile" in cmd:
            out_idx = cmd.index("--output-file") + 1
            Path(cmd[out_idx]).write_text(
                f"aura-pkg==0.1.0 \\\n    --hash=sha256:{compute_file_sha256(whl)}\n",
                encoding="utf-8",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="uv 0.6.0\n", stderr="")

    with (
        patch.dict(os.environ, {"UV_INDEX_URL": "https://deprecated.invalid/simple"}, clear=False),
        patch("auraseed.provision.backend._run_subprocess", side_effect=fake_run),
    ):
        idx = IndexSpec(source="grid_gateway", index_url="http://127.0.0.1:18503/simple/")
        res = backend.compile_lock(["aura-pkg"], index=idx, include_hashes=True)
        assert res.hash_enforced is True
        assert res.lock_mode == "uv-hashed"
        assert res.lock_sha256 == canonical_lock_sha256(res.lock_content)
        compile_cmd, compile_env = captured_calls[-1]
        assert "--generate-hashes" in compile_cmd
        assert "--default-index" in compile_cmd
        assert compile_env["UV_DEFAULT_INDEX"] == "http://127.0.0.1:18503/simple/"
        assert "UV_INDEX_URL" not in compile_env

        lock_file = tmp_path / "profile.lock"
        lock_file.write_text(res.lock_content, encoding="utf-8")
        wh_idx = IndexSpec(
            source="local_wheelhouse", find_links=wh, offline=True, only_binary_all=True
        )
        sync_res = backend.sync_lock(
            tmp_path / "venv", lock_file, index=wh_idx, require_hashes=True
        )
        assert sync_res.success is True
        assert sync_res.refreshed_packages == ("aura-pkg",)
        sync_cmd, _ = captured_calls[-1]
        assert "--require-hashes" in sync_cmd
        assert "--refresh-package" in sync_cmd
        assert "aura-pkg" in sync_cmd
        assert "--only-binary" in sync_cmd

        phase1, phase2 = sync_two_phase(
            backend,
            tmp_path / "venv",
            lock_file,
            editable_projects=[tmp_path / "local_pkg"],
            index=wh_idx,
            require_hashes=True,
        )
        assert phase1.hash_enforced is True
        assert phase2 is not None
        edit_cmd, _ = captured_calls[-1]
        assert "--no-deps" in edit_cmd
        assert "--no-build-isolation" in edit_cmd
        assert "-e" in edit_cmd

    with patch(
        "auraseed.provision.backend._run_subprocess",
        return_value=subprocess.CompletedProcess(["uv"], 2, stdout="", stderr="boom conflict"),
    ):
        with pytest.raises(PackageBackendError, match="boom conflict"):
            backend.compile_lock(["bad-pkg"])


def test_pip_backend_dry_run_report_and_unpinned_contracts(tmp_path: Path) -> None:
    backend = PipBackend(python_exe=Path(sys.executable))
    sha = "b" * 64
    report_payload = {
        "install": [
            {
                "metadata": {"name": "Foo_Bar", "version": "1.2.3"},
                "download_info": {"archive_info": {"hashes": {"sha256": sha}}},
            }
        ]
    }
    with patch(
        "auraseed.provision.backend._run_subprocess",
        return_value=subprocess.CompletedProcess(
            ["pip"], 0, stdout=json.dumps(report_payload), stderr=""
        ),
    ):
        res = backend.compile_lock(["foo-bar"], include_hashes=True)
        assert res.hash_enforced is True
        assert res.lock_mode == "pip-dry-run-hashed"
        assert f"foo-bar==1.2.3 \\\n    --hash=sha256:{sha}" in res.lock_content

    missing_hash_report = {"install": [{"metadata": {"name": "localpkg", "version": "0.1.0"}}]}
    with patch(
        "auraseed.provision.backend._run_subprocess",
        return_value=subprocess.CompletedProcess(
            ["pip"], 0, stdout=json.dumps(missing_hash_report), stderr=""
        ),
    ):
        res_unpinned = backend.compile_lock(["localpkg"], include_hashes=True)
        assert res_unpinned.hash_enforced is False
        assert res_unpinned.lock_mode == "pip-unpinned"
        assert res_unpinned.warnings

    unhashed_lock = tmp_path / "unhashed.lock"
    unhashed_lock.write_text("localpkg==0.1.0\n", encoding="utf-8")
    with pytest.raises(PackageBackendError, match="lacks --hash=sha256"):
        backend.sync_lock(tmp_path / "venv", unhashed_lock, require_hashes=True)


def test_pip_backend_real_offline_wheelhouse_hash_verification(tmp_path: Path) -> None:
    wh = tmp_path / "wheelhouse"
    whl = _make_dummy_wheel(wh, "auraseed-tiny-probe", "0.1.0", "PING = 'pong'\n")
    backend = PipBackend(python_exe=Path(sys.executable))
    idx = IndexSpec(source="local_wheelhouse", find_links=wh, offline=True, only_binary_all=True)

    compiled = backend.compile_lock(["auraseed-tiny-probe==0.1.0"], index=idx, include_hashes=True)
    assert compiled.hash_enforced is True
    assert compiled.lock_mode == "pip-dry-run-hashed"
    assert compute_file_sha256(whl) in compiled.lock_content

    lock_file = tmp_path / "profile.lock"
    lock_file.write_text(compiled.lock_content, encoding="utf-8")
    venv_dir = tmp_path / "venv"
    py_exe = backend.create_venv(venv_dir, base_python=Path(sys.executable), seed=True)
    assert py_exe == venv_python_path(venv_dir)

    synced = backend.sync_lock(venv_dir, lock_file, index=idx, require_hashes=True)
    assert synced.success is True
    assert synced.hash_enforced is True
    assert synced.lock_mode == "pip-hashed"

    chk = subprocess.run(
        [str(py_exe), "-c", "import auraseed_tiny_probe; print(auraseed_tiny_probe.PING)"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert chk.stdout.strip() == "pong"
    assert normalize_pkg_name("AuraSeed_Tiny.Probe") == "auraseed-tiny-probe"


def test_uv_active_probe_failure_degrades_to_pip_and_surfaces_warning(tmp_path: Path) -> None:
    blocked_uv = tmp_path / "uv.exe"
    blocked_uv.write_bytes(b"uv")

    # 1. PermissionError / WinError 1260 (AppLocker / WDAC block)
    blocked_err = PermissionError(13, "This program is blocked by group policy")
    blocked_err.winerror = 1260  # type: ignore[attr-defined]
    resolver = IndexResolver(
        local_wheelhouse=tmp_path,
        beacon_path=tmp_path / "missing-gateway.json",
        offline=True,
    )

    def _blocked_uv_only(cmd, *, env=None, timeout=None):
        del env, timeout
        if Path(cmd[0]) == blocked_uv:
            raise blocked_err
        return subprocess.CompletedProcess(
            cmd, 0, stdout="pip 25.0 from /site-packages/pip\n", stderr=""
        )

    with (
        patch("auraseed.provision.backend.discover_uv_binary", return_value=blocked_uv),
        patch("auraseed.provision.backend._run_subprocess", side_effect=_blocked_uv_only),
    ):
        backend = discover_package_backend()
        assert isinstance(backend, PipBackend)
        warning = last_uv_probe_warning()
        assert warning is not None and "blocked by group policy" in warning
        assert backend.probe_warning == warning

        snap_auto = runtime_diagnostics(tmp_path / "mvenvs", resolver=resolver)
        assert snap_auto.backend_kind == "pip"
        assert any("blocked by group policy" in w for w in snap_auto.warnings)

        snap_passed = runtime_diagnostics(tmp_path / "mvenvs", resolver=resolver, backend=backend)
        assert any("blocked by group policy" in w for w in snap_passed.warnings)

        mgr = MvenvManager(root_path=tmp_path / "mgr_mvenvs", index_resolver=resolver)
        snap_mgr = mgr.get_runtime_diagnostics(offline=True)
        assert snap_mgr.backend_kind == "pip"
        assert any("blocked by group policy" in w for w in snap_mgr.warnings)

        with pytest.raises(PackageBackendError, match="blocked by group policy"):
            discover_package_backend(prefer_backend="uv")

    # 2. Non-zero exit code from uv --version
    with (
        patch("auraseed.provision.backend.discover_uv_binary", return_value=blocked_uv),
        patch(
            "auraseed.provision.backend._run_subprocess",
            return_value=subprocess.CompletedProcess(
                [str(blocked_uv), "--version"], 5, stdout="", stderr="corrupt binary"
            ),
        ),
    ):
        probed_path, probed_ver, probe_warn = probe_uv_binary(blocked_uv)
        assert probed_path is None
        assert probed_ver is None
        assert probe_warn is not None and "exited with code 5" in probe_warn
        assert "corrupt binary" in probe_warn

        fallback = discover_package_backend()
        assert isinstance(fallback, PipBackend)
        assert fallback.probe_warning is not None and "exited with code 5" in fallback.probe_warning

    # 3. Healthy probe succeeds and clears stale warning
    with (
        patch("auraseed.provision.backend.discover_uv_binary", return_value=blocked_uv),
        patch(
            "auraseed.provision.backend._run_subprocess",
            return_value=subprocess.CompletedProcess(
                [str(blocked_uv), "--version"], 0, stdout="uv 0.14.0\n", stderr=""
            ),
        ),
    ):
        healthy = discover_package_backend()
        assert isinstance(healthy, UvBackend)
        assert last_uv_probe_warning() is None


def test_uv_enclave_env_defaults_and_compile_bytecode_and_prune(tmp_path: Path) -> None:
    uv_bin = tmp_path / "uv.exe"
    uv_bin.write_bytes(b"uv")
    wh = tmp_path / "wh"
    whl = _make_dummy_wheel(wh, "enclave-pkg", "1.0.0", "X = 1\n")
    backend = UvBackend(uv_bin, cache_dir=tmp_path / "cache")

    # Always force UV_PYTHON_DOWNLOADS=never; default UV_TLS_CA_STORE=system only on Linux.
    with (
        patch.dict(
            os.environ, {"UV_PYTHON_DOWNLOADS": "automatic", "UV_OFFLINE": "1"}, clear=False
        ),
        patch("auraseed.provision.backend.sys.platform", "linux"),
    ):
        os.environ.pop("UV_TLS_CA_STORE", None)
        env_linux = backend._build_env()
        assert env_linux["UV_PYTHON_DOWNLOADS"] == "never"
        assert env_linux["UV_TLS_CA_STORE"] == "system"

        # Local find_links refresh pops UV_OFFLINE so uv 0.14+ won't error out.
        wh_idx = IndexSpec(source="local_wheelhouse", find_links=wh, offline=True)
        env_refresh = backend._build_env(wh_idx, has_refresh=True)
        assert "UV_OFFLINE" not in env_refresh
        assert "UV_DEFAULT_INDEX" not in env_refresh
        idx_args = backend._index_args(wh_idx, has_refresh=True)
        assert "--offline" not in idx_args
        assert "--no-index" in idx_args and "--find-links" in idx_args

    # Respect caller override for UV_TLS_CA_STORE on Linux.
    with (
        patch.dict(os.environ, {"UV_TLS_CA_STORE": "bundled"}, clear=False),
        patch("auraseed.provision.backend.sys.platform", "linux"),
    ):
        assert backend._build_env()["UV_TLS_CA_STORE"] == "bundled"

    # Non-Linux does not inject UV_TLS_CA_STORE when unset.
    with (
        patch.dict(os.environ, {}, clear=False),
        patch("auraseed.provision.backend.sys.platform", "win32"),
    ):
        os.environ.pop("UV_TLS_CA_STORE", None)
        env_win = backend._build_env()
        assert env_win["UV_PYTHON_DOWNLOADS"] == "never"
        assert "UV_TLS_CA_STORE" not in env_win

    # --cert (not removed --native-tls) and --allow-insecure-host emitted for HTTP/HTTPS indexes.
    tls_idx = IndexSpec(
        source="upstream_index",
        index_url="https://mirror.internal/simple",
        trusted_hosts=("mirror.internal",),
        cert="/etc/ssl/corp.pem",
    )
    tls_args = backend._index_args(tls_idx)
    assert "--native-tls" not in tls_args
    assert "--cert" in tls_args and "/etc/ssl/corp.pem" in tls_args
    assert "--allow-insecure-host" in tls_args and "mirror.internal" in tls_args

    # --compile-bytecode passed by default on sync_lock, omitted when compile_bytecode=False.
    lock_file = tmp_path / "profile.lock"
    lock_file.write_text(
        f"enclave-pkg==1.0.0 \\\n    --hash=sha256:{compute_file_sha256(whl)}\n",
        encoding="utf-8",
    )
    calls: list[tuple[list[str], dict[str, str]]] = []

    def _capture(cmd, *, env=None, timeout=None):
        del timeout
        calls.append((list(cmd), dict(env or {})))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with patch("auraseed.provision.backend._run_subprocess", side_effect=_capture):
        backend.sync_lock(tmp_path / "venv", lock_file, require_hashes=True)
        assert "--compile-bytecode" in calls[-1][0]
        assert calls[-1][1]["UV_PYTHON_DOWNLOADS"] == "never"

        backend.sync_lock(tmp_path / "venv", lock_file, require_hashes=True, compile_bytecode=False)
        assert "--compile-bytecode" not in calls[-1][0]

        assert backend.prune_cache() is True
        assert calls[-1][0] == [str(uv_bin), "cache", "prune"]
        assert calls[-1][1]["UV_PYTHON_DOWNLOADS"] == "never"

    with patch(
        "auraseed.provision.backend._run_subprocess",
        return_value=subprocess.CompletedProcess(["uv", "cache", "prune"], 2, "", "busy"),
    ):
        assert backend.prune_cache() is False

    with patch("auraseed.provision.backend._run_subprocess", side_effect=OSError("locked")):
        assert backend.prune_cache() is False


def test_gc_generations_invokes_best_effort_prune_cache_without_failing(tmp_path: Path) -> None:
    mvenv_root = tmp_path / "mvenvs"
    profile = "prune-prof"
    profile_dir = mvenv_root / profile
    profile_dir.mkdir(parents=True)
    (profile_dir / "registry.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profile_name": profile,
                "active_generation_id": None,
                "retain_retired_count": 0,
                "generations": {},
            }
        ),
        encoding="utf-8",
    )

    class _PruneSpyBackend(PipBackend):
        kind = "uv"

        def __init__(self, should_raise: bool = False) -> None:
            super().__init__()
            self.prune_calls = 0
            self.should_raise = should_raise

        def prune_cache(self) -> bool:
            self.prune_calls += 1
            if self.should_raise:
                raise RuntimeError("prune exploded")
            return True

    spy = _PruneSpyBackend(should_raise=True)
    engine = GenerationalMvenvEngine(mvenv_root, spy)
    gc_res = engine.gc_generations(profile, blocking=True)
    assert gc_res.skipped_busy is False
    assert spy.prune_calls == 1

    # When profile lock is busy, prune_cache must be skipped.
    spy2 = _PruneSpyBackend(should_raise=False)
    engine2 = GenerationalMvenvEngine(mvenv_root, spy2)
    with patch.object(
        gen_mod_ref := sys.modules["auraseed.mvenv.generations"].ProfileFileLock,
        "__enter__",
        side_effect=sys.modules["auraseed.mvenv.generations"].ProfileLockBusyError(
            profile_dir, profile_dir / ".profile.lock", 0.0
        ),
    ):
        assert gen_mod_ref is not None
        busy_res = engine2.gc_generations(profile, blocking=False)
    assert busy_res.skipped_busy is True
    assert spy2.prune_calls == 0
