"""Adversarial QA verification suite for AuraSeed v1.3.0 (TG5, Rule 17).

Covers all 8 adversarial invariants:
1. Zero third-party runtime imports anywhere under ``auraseed/`` (AST guard).
2. Zero orphaned transitive dependencies across immutable generations (real offline wheelhouse).
3. Cross-app conflict fail-fast, smoke-test failure isolation, and transactional
   ``on_relink`` compensation across build/promote/rollback (zero split-brain).
4. Concurrent ``ProfileFileLock`` cross-process non-blocking GC, AST guard forbidding
   ``msvcrt.LK_LOCK``, and simulated >10s contention tolerance without ``EDEADLK``.
5. Windows read-only cleanup, explicit Python 3.11 ``onerror`` and 3.12+ ``onexc``
   branches, and ``WinError 32`` deferred GC recovery.
6. Stale ``gateway.json`` port-reuse rejection (non-PEP 503 Content-Type and wrong
   ``cell_id``) with fallback plus ``AURASPROUT_*`` env-var precedence.
7. 1-byte tampered wheel SHA-256 hash rejection over a real PEP 503 HTTP/1.1 loopback
   server, offline ``PipBackend`` contract, and ``UvBackend`` command/env generation.
8. Zero tracked binary artifacts in git, Rule 18 integer epoch-ms / 64-hex SHA-256
   telemetry, and wheel packaging metadata in ``pyproject.toml``.
"""

from __future__ import annotations

import ast
import base64
import errno
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
import tomllib
import zipfile
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Sequence, Tuple
from unittest.mock import patch

import pytest

from auraseed.mvenv import (
    GenerationalMvenvEngine,
    ProfileFileLock,
    ProfileLockBusyError,
)
from auraseed.mvenv import generations as gen_mod
from auraseed.mvenv.models import (
    GenerationRecord,
    GenerationState,
    ProfileGenerationRegistry,
)
from auraseed.provision import backend as backend_mod
from auraseed.provision.backend import (
    IndexSpec,
    PackageBackend,
    PackageBackendError,
    PipBackend,
    UvBackend,
    compute_file_sha256,
    discover_uv_binary,
    probe_uv_binary,
    resolve_offline_mode,
    venv_python_path,
)
from auraseed.provision.resolver import IndexResolver

REPO_ROOT = Path(__file__).resolve().parent.parent
_SHA256_LOWER_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_FORBIDDEN_GIT_SUFFIXES = frozenset({".exe", ".dll", ".so", ".whl", ".pyd"})


def _build_pure_wheel(
    out_dir: Path,
    name: str,
    version: str,
    *,
    module_name: Optional[str] = None,
    module_code: Optional[str] = None,
    requires_dist: Sequence[str] = (),
    zip_comment: bytes = b"",
) -> Tuple[Path, str]:
    """Build a valid pure-Python wheel using only stdlib ``zipfile``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    dist_name = name.replace("-", "_")
    mod = module_name or dist_name
    whl_path = out_dir / f"{dist_name}-{version}-py3-none-any.whl"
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
        "Wheel-Version: 1.0\nGenerator: auraseed-tg5\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    ).encode("utf-8")
    body = (
        module_code if module_code is not None else f'NAME = "{name}"\nVERSION = "{version}"\n'
    ).encode("utf-8")

    files = {
        f"{mod}/__init__.py": body,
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
        if zip_comment:
            zf.comment = zip_comment

    return whl_path, compute_file_sha256(whl_path)


def _run_py_import(python_exe: Path, module_name: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            str(python_exe),
            "-c",
            f"import {module_name}; print(getattr({module_name}, 'VERSION', 'ok'))",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _read_json(path: Path) -> Dict[str, object]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


def _catches_import_error(handlers: Sequence[ast.ExceptHandler]) -> bool:
    for handler in handlers:
        exc_type = handler.type
        if exc_type is None:
            continue
        if isinstance(exc_type, ast.Name) and exc_type.id in {"ImportError", "ModuleNotFoundError"}:
            return True
        if isinstance(exc_type, ast.Tuple) and any(
            isinstance(elt, ast.Name) and elt.id in {"ImportError", "ModuleNotFoundError"}
            for elt in exc_type.elts
        ):
            return True
    return False


def _collect_runtime_imports(tree: ast.AST) -> List[Tuple[int, str, bool]]:
    """Collect ``(lineno, top_level_module, is_optional_try_import)`` for runtime imports."""
    found: List[Tuple[int, str, bool]] = []

    def _visit(node: ast.AST, in_optional_try: bool = False) -> None:
        if isinstance(node, ast.If) and _is_type_checking_guard(node.test):
            for stmt in node.orelse:
                _visit(stmt, in_optional_try)
            return
        if isinstance(node, ast.Try):
            optional_body = in_optional_try or _catches_import_error(node.handlers)
            for stmt in node.body:
                _visit(stmt, optional_body)
            for handler in node.handlers:
                _visit(handler, in_optional_try)
            for stmt in node.orelse:
                _visit(stmt, in_optional_try)
            for stmt in node.finalbody:
                _visit(stmt, in_optional_try)
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name.split(".", 1)[0], in_optional_try))
            return
        if isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                found.append((node.lineno, node.module.split(".", 1)[0], in_optional_try))
            return
        for child in ast.iter_child_nodes(node):
            _visit(child, in_optional_try)

    _visit(tree)
    return found


@contextmanager
def _http_server(
    handler: Callable[[str], Tuple[int, str, bytes]],
) -> Iterator[Tuple[str, List[str]]]:
    """Spin up a real HTTP/1.1 ThreadingHTTPServer on loopback port 0."""
    seen_paths: List[str] = []
    lock = threading.Lock()

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_HEAD(self) -> None:  # noqa: N802
            with lock:
                seen_paths.append(f"HEAD {self.path}")
            status, content_type, body = handler(self.path)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            with lock:
                seen_paths.append(self.path)
            status, content_type, body = handler(self.path)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", seen_paths
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _clear_env(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    for name in names:
        monkeypatch.delenv(name, raising=False)


def _assert_generation_telemetry(record: GenerationRecord, raw: Dict[str, object]) -> None:
    """Validate Rule 18 epoch-ms int timestamps and 64-char lowercase hex lock_sha256."""
    assert type(record.created_at_ms) is int
    assert type(raw["created_at_ms"]) is int
    assert record.created_at_ms > 1_000_000_000_000

    for field_name in ("promoted_at_ms", "retired_at_ms"):
        val = getattr(record, field_name)
        raw_val = raw[field_name]
        if val is not None or raw_val is not None:
            assert type(val) is int, f"{field_name} must be int, got {type(val).__name__}"
            assert type(raw_val) is int, (
                f"JSON {field_name} must be int, got {type(raw_val).__name__}"
            )
            assert val > 1_000_000_000_000

    assert isinstance(record.lock_sha256, str)
    assert _SHA256_LOWER_HEX_RE.match(record.lock_sha256), (
        f"Bad lock_sha256: {record.lock_sha256!r}"
    )
    assert raw["lock_sha256"] == record.lock_sha256


# ---------------------------------------------------------------------------
# 1. Zero Third-Party Runtime Imports (AST Guard)
# ---------------------------------------------------------------------------


def test_zero_third_party_runtime_imports_ast_guard() -> None:
    pkg_dir = REPO_ROOT / "auraseed"
    py_files = sorted(pkg_dir.rglob("*.py"))
    assert py_files, "Expected Python source files under auraseed/"

    allowed = frozenset(sys.stdlib_module_names) | frozenset({"auraseed", "__future__"})
    # Pre-existing optional MAS decorator import (commit 1000ffd8) guarded by except ImportError.
    known_optional_imports = frozenset({("auraseed/api/server.py", "auragrid")})
    offenders: List[str] = []
    unexpected_optional: List[str] = []

    for py_file in py_files:
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_file))
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        for lineno, top_mod, is_optional in _collect_runtime_imports(tree):
            if top_mod in allowed:
                continue
            if is_optional:
                if (rel, top_mod) not in known_optional_imports:
                    unexpected_optional.append(f"{rel}:{lineno} optionally imports {top_mod!r}")
            else:
                offenders.append(f"{rel}:{lineno} unconditionally imports {top_mod!r}")

    assert not offenders, "Unconditional third-party runtime imports found:\n" + "\n".join(
        offenders
    )
    assert not unexpected_optional, "Unexpected optional third-party imports found:\n" + "\n".join(
        unexpected_optional
    )


def _require_real_uv_binary() -> Path:
    uv_bin = discover_uv_binary()
    assert uv_bin is not None, (
        "Real uv binary is required for TG6 adversarial verification (no pytest.skip allowed)."
    )
    probed_path, _version, warning = probe_uv_binary(uv_bin)
    assert probed_path is not None, f"Discovered uv binary '{uv_bin}' failed probe: {warning}"
    return probed_path


def _make_live_backend(backend_kind: str, tmp_path: Path) -> PackageBackend:
    if backend_kind == "uv":
        uv_bin = _require_real_uv_binary()
        return UvBackend(uv_bin, cache_dir=tmp_path / "uv-cache")
    if backend_kind == "pip":
        return PipBackend()
    raise AssertionError(f"Unexpected backend_kind: {backend_kind!r}")


# ---------------------------------------------------------------------------
# 2. Zero Orphaned Transitives (Real Offline Wheelhouse, uv + pip)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend_kind", ["uv", "pip"])
def test_zero_orphaned_transitives_real_offline_wheelhouse(
    tmp_path: Path, backend_kind: str
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    _build_pure_wheel(wheelhouse, "b-only-dep", "1.0.0", module_name="b_only_dep")
    _build_pure_wheel(
        wheelhouse,
        "adv-app-a",
        "1.0.0",
        module_name="adv_app_a",
        module_code='VERSION = "1.0.0"\n',
    )
    _build_pure_wheel(
        wheelhouse,
        "adv-app-b",
        "1.0.0",
        module_name="adv_app_b",
        module_code='import b_only_dep\nVERSION = "1.0.0"\n',
        requires_dist=("b-only-dep==1.0.0",),
    )

    mvenv_root = tmp_path / "mvenvs"
    backend = _make_live_backend(backend_kind, tmp_path)
    engine = GenerationalMvenvEngine(mvenv_root, backend, retain_retired_count=1)
    index = IndexSpec(source="local_wheelhouse", find_links=wheelhouse, offline=True)

    # Gen 1: App A + App B (pulls b_only_dep transitively).
    res1 = engine.build_generation(
        "isolated-profile",
        requirements=["adv-app-a==1.0.0", "adv-app-b==1.0.0"],
        apps=["adv-app-a", "adv-app-b"],
        smoke_imports=["adv_app_a", "adv_app_b", "b_only_dep"],
        index=index,
        require_hashes=True,
        only_binary_all=True,
    )
    assert res1.action == "created"
    assert res1.hash_enforced is True
    assert res1.generation.backend == backend_kind
    assert res1.generation.state == GenerationState.ACTIVE.value

    if backend_kind == "uv":
        gen1_dir = Path(res1.generation.path)
        sp_dir = gen1_dir / ("Lib" if os.name == "nt" else "lib")
        assert list(sp_dir.rglob("*.pyc")), "Expected --compile-bytecode .pyc files for uv sync"

    py1 = Path(res1.python_path)
    assert _run_py_import(py1, "adv_app_a").returncode == 0
    assert _run_py_import(py1, "adv_app_b").returncode == 0
    assert _run_py_import(py1, "b_only_dep").returncode == 0

    # Gen 2: App A only -> fresh isolated generation must NOT contain b_only_dep or adv_app_b.
    res2 = engine.build_generation(
        "isolated-profile",
        requirements=["adv-app-a==1.0.0"],
        apps=["adv-app-a"],
        smoke_imports=["adv_app_a"],
        index=index,
        require_hashes=True,
        only_binary_all=True,
    )
    assert res2.action == "created"
    assert res2.generation.generation_id != res1.generation.generation_id
    assert res2.generation.state == GenerationState.ACTIVE.value

    py2 = Path(res2.python_path)
    assert _run_py_import(py2, "adv_app_a").returncode == 0
    orphan_check = _run_py_import(py2, "b_only_dep")
    assert orphan_check.returncode != 0, "Orphaned transitive b_only_dep leaked into Gen 2!"
    assert "ModuleNotFoundError" in orphan_check.stderr
    assert _run_py_import(py2, "adv_app_b").returncode != 0

    # Retired Gen 1 remains intact and immutable for rollback.
    assert _run_py_import(py1, "b_only_dep").returncode == 0
    reg = engine.list_generations("isolated-profile")
    assert reg is not None
    assert reg.active_generation_id == res2.generation.generation_id
    assert reg.generations[res1.generation.generation_id].state == GenerationState.RETIRED.value


# ---------------------------------------------------------------------------
# 3. Conflict Safety, Smoke-Test Failure & Transactional on_relink Compensation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend_kind", ["uv", "pip"])
def test_cross_app_conflict_smoke_failure_and_relink_compensation(
    tmp_path: Path, backend_kind: str
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    _build_pure_wheel(wheelhouse, "shared-lib", "1.0.0", module_name="shared_lib")
    _build_pure_wheel(wheelhouse, "shared-lib", "2.0.0", module_name="shared_lib")
    _build_pure_wheel(
        wheelhouse,
        "conflict-a",
        "1.0.0",
        module_name="conflict_a",
        requires_dist=("shared-lib==1.0.0",),
    )
    _build_pure_wheel(
        wheelhouse,
        "conflict-b",
        "1.0.0",
        module_name="conflict_b",
        requires_dist=("shared-lib==2.0.0",),
    )

    mvenv_root = tmp_path / "mvenvs"
    profile = "tx-profile"
    profile_dir = mvenv_root / profile
    backend = _make_live_backend(backend_kind, tmp_path)
    engine = GenerationalMvenvEngine(mvenv_root, backend, retain_retired_count=2)
    index = IndexSpec(source="local_wheelhouse", find_links=wheelhouse, offline=True)

    # Establish Gen 1 (active).
    gen1 = engine.build_generation(
        profile,
        requirements=["conflict-a==1.0.0"],
        apps=["conflict-a"],
        smoke_imports=["conflict_a", "shared_lib"],
        index=index,
        require_hashes=True,
        only_binary_all=True,
    )
    gen1_id = gen1.generation.generation_id
    dirs_before_conflict = sorted(
        p.name for p in profile_dir.iterdir() if p.name.startswith("gen-")
    )

    # (a) Cross-app version conflict fails fast at compile time; zero new gen-* dirs.
    with pytest.raises(PackageBackendError):
        engine.build_generation(
            profile,
            requirements=["conflict-a==1.0.0", "conflict-b==1.0.0"],
            apps=["conflict-a", "conflict-b"],
            index=index,
            require_hashes=True,
            only_binary_all=True,
        )
    dirs_after_conflict = sorted(p.name for p in profile_dir.iterdir() if p.name.startswith("gen-"))
    assert dirs_after_conflict == dirs_before_conflict
    reg = engine.list_generations(profile)
    assert reg is not None
    assert reg.active_generation_id == gen1_id
    assert list(reg.generations.keys()) == [gen1_id]

    # (b) Smoke-test failure transitions candidate to FAILED; active remains Gen 1.
    with pytest.raises(PackageBackendError, match="Smoke import check failed"):
        engine.build_generation(
            profile,
            requirements=["conflict-b==1.0.0"],
            apps=["conflict-b"],
            smoke_imports=["nonexistent_adversarial_smoke_module_xyz"],
            index=index,
            require_hashes=True,
            only_binary_all=True,
            run_gc=False,
        )
    reg = engine.list_generations(profile)
    assert reg is not None
    assert reg.active_generation_id == gen1_id
    failed_gens = [r for gid, r in reg.generations.items() if gid != gen1_id]
    assert len(failed_gens) == 1
    assert failed_gens[0].state == GenerationState.FAILED.value
    receipt = _read_json(Path(failed_gens[0].path) / ".generation.json")
    assert receipt["state"] == GenerationState.FAILED.value
    assert _read_json(profile_dir / ".mvenv.json")["activeGenerationId"] == gen1_id

    # (c) Failing on_relink during build_generation invokes compensation back to Gen 1.
    relink_calls_build: List[str] = []

    def _fail_first_relink_build(rec: GenerationRecord) -> None:
        relink_calls_build.append(rec.generation_id)
        if len(relink_calls_build) == 1:
            raise RuntimeError("simulated relink failure during build")

    with pytest.raises(RuntimeError, match="simulated relink failure during build"):
        engine.build_generation(
            profile,
            requirements=["conflict-b==1.0.0"],
            apps=["conflict-b"],
            smoke_imports=["conflict_b"],
            index=index,
            require_hashes=True,
            only_binary_all=True,
            on_relink=_fail_first_relink_build,
            run_gc=False,
        )
    assert len(relink_calls_build) == 2
    assert relink_calls_build[0] != gen1_id
    assert relink_calls_build[1] == gen1_id
    reg = engine.list_generations(profile)
    assert reg is not None
    assert reg.active_generation_id == gen1_id
    assert reg.generations[relink_calls_build[0]].state == GenerationState.FAILED.value
    assert _read_json(profile_dir / ".mvenv.json")["activeGenerationId"] == gen1_id

    # (d) Failing on_relink during promote_generation (verified candidate) compensates & fails.
    verified_id = "gen-0099-" + ("b" * 12)
    verified_dir = profile_dir / verified_id
    backend.create_venv(verified_dir, seed=(backend.kind != "uv"))
    verified_rec = GenerationRecord(
        generation_id=verified_id,
        path=str(verified_dir),
        state=GenerationState.VERIFIED.value,
        lock_sha256="b" * 64,
        apps=["conflict-b"],
        backend=backend.kind,
        index_source="local_wheelhouse",
        created_at_ms=int(time.time() * 1000),
        hash_enforced=True,
        lock_mode="uv-hashed" if backend.kind == "uv" else "pip-hashed",
    )
    reg.generations[verified_id] = verified_rec
    gen_mod._write_generation_receipt(verified_rec)
    gen_mod._write_registry(profile_dir, reg)

    relink_calls_promote: List[str] = []

    def _fail_first_relink_promote(rec: GenerationRecord) -> None:
        relink_calls_promote.append(rec.generation_id)
        if rec.generation_id == verified_id:
            raise RuntimeError("simulated relink failure during promote")

    with pytest.raises(RuntimeError, match="simulated relink failure during promote"):
        engine.promote_generation(profile, verified_id, on_relink=_fail_first_relink_promote)
    assert relink_calls_promote == [verified_id, gen1_id]
    reg = engine.list_generations(profile)
    assert reg is not None
    assert reg.active_generation_id == gen1_id
    assert reg.generations[verified_id].state == GenerationState.FAILED.value
    assert _read_json(verified_dir / ".generation.json")["state"] == GenerationState.FAILED.value
    assert _read_json(profile_dir / ".mvenv.json")["activeGenerationId"] == gen1_id

    # Build a healthy Gen 2 so Gen 1 becomes RETIRED for rollback testing.
    gen2 = engine.build_generation(
        profile,
        requirements=["conflict-b==1.0.0"],
        apps=["conflict-b"],
        smoke_imports=["conflict_b"],
        index=index,
        require_hashes=True,
        only_binary_all=True,
    )
    gen2_id = gen2.generation.generation_id
    assert gen2_id != gen1_id

    # (e) Failing on_relink during rollback_generation invokes compensation back to Gen 2.
    relink_calls_rollback: List[str] = []

    def _fail_first_relink_rollback(rec: GenerationRecord) -> None:
        relink_calls_rollback.append(rec.generation_id)
        if rec.generation_id == gen1_id:
            raise RuntimeError("simulated relink failure during rollback")

    with pytest.raises(RuntimeError, match="simulated relink failure during rollback"):
        engine.rollback_generation(profile, gen1_id, on_relink=_fail_first_relink_rollback)
    assert relink_calls_rollback == [gen1_id, gen2_id]
    reg = engine.list_generations(profile)
    assert reg is not None
    assert reg.active_generation_id == gen2_id
    assert reg.generations[gen2_id].state == GenerationState.ACTIVE.value
    assert reg.generations[gen1_id].state == GenerationState.RETIRED.value
    assert _read_json(profile_dir / ".mvenv.json")["activeGenerationId"] == gen2_id


# ---------------------------------------------------------------------------
# 4. Concurrent ProfileFileLock & LK_NBLCK Non-EDEADLK Guard
# ---------------------------------------------------------------------------


def test_generations_ast_forbids_lk_lock_and_uses_lk_nblck_with_lseek() -> None:
    gen_file = REPO_ROOT / "auraseed" / "mvenv" / "generations.py"
    tree = ast.parse(gen_file.read_text(encoding="utf-8"), filename=str(gen_file))

    lk_lock_refs: List[int] = []
    saw_lk_nblck = False
    saw_lseek_seek_set = False

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "LK_LOCK":
            lk_lock_refs.append(node.lineno)
        if isinstance(node, ast.Name) and node.id == "LK_LOCK":
            lk_lock_refs.append(node.lineno)
        if isinstance(node, ast.Attribute) and node.attr == "LK_NBLCK":
            saw_lk_nblck = True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "lseek"
            and len(node.args) == 3
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == 0
            and isinstance(node.args[2], ast.Attribute)
            and node.args[2].attr == "SEEK_SET"
        ):
            saw_lseek_seek_set = True

    assert not lk_lock_refs, f"Forbidden msvcrt.LK_LOCK referenced at lines: {lk_lock_refs}"
    assert saw_lk_nblck, "Expected msvcrt.LK_NBLCK in generations.py"
    assert saw_lseek_seek_set, "Expected os.lseek(fd, 0, os.SEEK_SET) in generations.py"


def test_gc_generations_skips_immediately_when_other_process_holds_lock(tmp_path: Path) -> None:
    mvenv_root = tmp_path / "mvenvs"
    profile = "locked-profile"
    profile_dir = mvenv_root / profile
    gen_dir = profile_dir / ("gen-0001-" + ("c" * 12))
    gen_dir.mkdir(parents=True)

    rec = GenerationRecord(
        generation_id=gen_dir.name,
        path=str(gen_dir),
        state=GenerationState.TOMBSTONED.value,
        lock_sha256="c" * 64,
        created_at_ms=int(time.time() * 1000),
    )
    reg = ProfileGenerationRegistry(profile_name=profile, generations={rec.generation_id: rec})
    gen_mod._write_registry(profile_dir, reg)

    holder_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from auraseed.mvenv.generations import ProfileFileLock\n"
        "lock = ProfileFileLock(Path(sys.argv[1]), timeout_s=5.0)\n"
        "with lock:\n"
        "    print('LOCKED', flush=True)\n"
        "    sys.stdin.readline()\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(profile_dir)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert proc.stdout is not None
        ready = proc.stdout.readline().strip()
        assert ready == "LOCKED", (
            f"Child failed to acquire lock: stderr={proc.stderr.read() if proc.stderr else ''}"
        )

        engine = GenerationalMvenvEngine(mvenv_root, PipBackend(), lock_timeout_s=5.0)
        start = time.monotonic()
        busy_res = engine.gc_generations(profile, blocking=False)
        elapsed = time.monotonic() - start
        assert busy_res.skipped_busy is True
        assert busy_res.deleted == []
        assert elapsed < 2.0, f"Non-blocking GC took too long while locked: {elapsed:.2f}s"
        assert gen_dir.is_dir()
    finally:
        if proc.stdin is not None:
            proc.stdin.write("release\n")
            proc.stdin.flush()
        proc.wait(timeout=5.0)

    clean_res = engine.gc_generations(profile, blocking=False)
    assert clean_res.skipped_busy is False
    assert clean_res.deleted == [rec.generation_id]
    assert not gen_dir.exists()


def test_profile_file_lock_tolerates_over_10s_contention_without_edeadlk(tmp_path: Path) -> None:
    profile_dir = tmp_path / "mvenvs" / "slow-lock"
    clock = [100.0]
    attempts = [0]

    def _fake_monotonic() -> float:
        return clock[0]

    def _fake_sleep(secs: float) -> None:
        clock[0] += max(secs, 0.0)

    def _fake_lock_once(self: ProfileFileLock, fd: int) -> None:
        del fd
        attempts[0] += 1
        elapsed = clock[0] - 100.0
        if elapsed < 12.0:
            err = OSError(errno.EDEADLK, "Resource deadlock avoided")
            raise err

    lock = ProfileFileLock(profile_dir, timeout_s=15.0, poll_interval_s=0.5)
    with (
        patch.object(gen_mod.time, "monotonic", side_effect=_fake_monotonic),
        patch.object(gen_mod.time, "sleep", side_effect=_fake_sleep),
        patch.object(ProfileFileLock, "_lock_once", _fake_lock_once),
    ):
        lock.acquire()
        try:
            assert lock.is_locked is True
            assert clock[0] - 100.0 >= 12.0
            assert attempts[0] > 10
        finally:
            lock.release()

    # Verify timeout produces ProfileLockBusyError rather than leaking EDEADLK.
    clock[0] = 200.0

    def _always_busy(self: ProfileFileLock, fd: int) -> None:
        del fd
        raise OSError(errno.EDEADLK, "still locked")

    busy_lock = ProfileFileLock(profile_dir, timeout_s=12.0, poll_interval_s=1.0)
    with (
        patch.object(gen_mod.time, "monotonic", side_effect=_fake_monotonic),
        patch.object(gen_mod.time, "sleep", side_effect=_fake_sleep),
        patch.object(ProfileFileLock, "_lock_once", _always_busy),
    ):
        with pytest.raises(ProfileLockBusyError):
            busy_lock.acquire()


# ---------------------------------------------------------------------------
# 5. Windows Read-Only Cleanup, Py 3.11/3.12+ Compat & WinError 32 Deferred GC
# ---------------------------------------------------------------------------


def test_gc_clears_readonly_files_and_supports_py311_onerror_and_py312_onexc(
    tmp_path: Path,
) -> None:
    # Real end-to-end GC on a tombstoned generation holding a read-only file.
    mvenv_root = tmp_path / "mvenvs"
    profile = "ro-profile"
    profile_dir = mvenv_root / profile
    gen_id = "gen-0001-" + ("d" * 12)
    gen_dir = profile_dir / gen_id
    ro_file = gen_dir / "nested" / "readonly.bin"
    ro_file.parent.mkdir(parents=True)
    ro_file.write_bytes(b"immutable")
    os.chmod(ro_file, stat.S_IREAD)

    rec = GenerationRecord(
        generation_id=gen_id,
        path=str(gen_dir),
        state=GenerationState.TOMBSTONED.value,
        lock_sha256="d" * 64,
        created_at_ms=int(time.time() * 1000),
    )
    gen_mod._write_registry(
        profile_dir,
        ProfileGenerationRegistry(profile_name=profile, generations={gen_id: rec}),
    )

    engine = GenerationalMvenvEngine(mvenv_root, PipBackend())
    res = engine.gc_generations(profile, blocking=True)
    assert res.deleted == [gen_id]
    assert not gen_dir.exists()
    reg = engine.list_generations(profile)
    assert reg is not None and gen_id not in reg.generations

    # Explicitly verify Python 3.11 `onerror` branch.
    target_311 = tmp_path / "tree_311"
    file_311 = target_311 / "locked.txt"
    target_311.mkdir()
    file_311.write_text("ro-311", encoding="utf-8")
    os.chmod(file_311, stat.S_IREAD)
    seen_kw_311: Dict[str, object] = {}

    def _fake_rmtree_311(path: Path, **kwargs: object) -> None:
        seen_kw_311.update(kwargs)
        assert "onerror" in kwargs and "onexc" not in kwargs
        cb = kwargs["onerror"]
        assert callable(cb)
        exc = PermissionError(13, "access denied")
        cb(os.unlink, str(file_311), (PermissionError, exc, None))
        Path(path).rmdir()

    with (
        patch.object(gen_mod.sys, "version_info", (3, 11, 9, "final", 0)),
        patch.object(gen_mod.shutil, "rmtree", side_effect=_fake_rmtree_311),
    ):
        gen_mod._rmtree_resilient(target_311)
    assert "onerror" in seen_kw_311
    assert not target_311.exists()

    # Explicitly verify Python 3.12+ `onexc` branch.
    target_312 = tmp_path / "tree_312"
    file_312 = target_312 / "locked.txt"
    target_312.mkdir()
    file_312.write_text("ro-312", encoding="utf-8")
    os.chmod(file_312, stat.S_IREAD)
    seen_kw_312: Dict[str, object] = {}

    def _fake_rmtree_312(path: Path, **kwargs: object) -> None:
        seen_kw_312.update(kwargs)
        assert "onexc" in kwargs and "onerror" not in kwargs
        cb = kwargs["onexc"]
        assert callable(cb)
        exc = PermissionError(13, "access denied")
        cb(os.unlink, str(file_312), exc)
        Path(path).rmdir()

    with (
        patch.object(gen_mod.sys, "version_info", (3, 12, 4, "final", 0)),
        patch.object(gen_mod.shutil, "rmtree", side_effect=_fake_rmtree_312),
    ):
        gen_mod._rmtree_resilient(target_312)
    assert "onexc" in seen_kw_312
    assert not target_312.exists()


def test_gc_winerror_32_defers_and_recovers_on_next_sweep(tmp_path: Path) -> None:
    mvenv_root = tmp_path / "mvenvs"
    profile = "winerr32-profile"
    profile_dir = mvenv_root / profile
    gen_id = "gen-0001-" + ("e" * 12)
    gen_dir = profile_dir / gen_id
    gen_dir.mkdir(parents=True)
    (gen_dir / "in_use.dll").write_bytes(b"busy")

    rec = GenerationRecord(
        generation_id=gen_id,
        path=str(gen_dir),
        state=GenerationState.TOMBSTONED.value,
        lock_sha256="e" * 64,
        created_at_ms=int(time.time() * 1000),
    )
    gen_mod._write_registry(
        profile_dir,
        ProfileGenerationRegistry(profile_name=profile, generations={gen_id: rec}),
    )

    sharing_violation = PermissionError(13, "sharing violation")
    sharing_violation.winerror = 32  # type: ignore[attr-defined]

    engine = GenerationalMvenvEngine(mvenv_root, PipBackend())
    with patch.object(gen_mod, "_rmtree_resilient", side_effect=sharing_violation):
        deferred_res = engine.gc_generations(profile, blocking=True)

    assert deferred_res.deleted == []
    assert deferred_res.deferred == [gen_id]
    assert "sharing violation" in deferred_res.errors[gen_id]
    assert gen_dir.is_dir()

    reg = engine.list_generations(profile)
    assert reg is not None
    persisted = reg.generations[gen_id]
    assert persisted.gc_deferred is True
    assert persisted.last_gc_error is not None and "sharing violation" in persisted.last_gc_error

    # Next GC call after lock clears deletes the deferred generation cleanly.
    sweep_res = engine.gc_generations(profile, blocking=True)
    assert sweep_res.deleted == [gen_id]
    assert sweep_res.deferred == []
    assert not gen_dir.exists()
    reg_after = engine.list_generations(profile)
    assert reg_after is not None and gen_id not in reg_after.generations


# ---------------------------------------------------------------------------
# 6. Stale gateway.json Port-Reuse Rejection & Env-Var Precedence
# ---------------------------------------------------------------------------


def test_stale_gateway_port_reuse_rejected_and_env_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_env(
        monkeypatch,
        "AURAGRID_WHEELHOUSE_URL",
        "AURASPROUT_WHEELHOUSE_DIR",
        "AURASEED_WHEELHOUSE_DIR",
        "AURASPROUT_INDEX_URL",
        "AURASEED_INDEX_URL",
        "AURASPROUT_OFFLINE",
        "AURASEED_OFFLINE",
        "AURASPROUT_UV_PATH",
        "AURASEED_UV_PATH",
    )

    wheelhouse = tmp_path / "local_wh"
    wheelhouse.mkdir()

    # Server A: unrelated HTTP service returning 200 OK with text/plain.
    with _http_server(lambda _path: (200, "text/plain", b"hello unrelated")) as (url_plain, _):
        beacon_plain = tmp_path / "gateway_plain.json"
        beacon_plain.write_text(
            json.dumps({"schema_version": 1, "simple_index_url": f"{url_plain}/simple/"}),
            encoding="utf-8",
        )

        # Fallback to Tier 2 local_wheelhouse.
        res_t2 = IndexResolver(
            local_wheelhouse=wheelhouse,
            upstream_index_url="https://upstream.example/simple",
            beacon_path=beacon_plain,
        ).resolve(force_probe=True)
        assert res_t2.source == "local_wheelhouse"
        assert res_t2.find_links == wheelhouse.resolve()
        assert any("PEP503" in w or "Content-Type" in w for w in res_t2.warnings)

        # Fallback to Tier 3 upstream_index when no local wheelhouse exists.
        res_t3 = IndexResolver(
            local_wheelhouse=None,
            upstream_index_url="https://upstream.example/simple",
            beacon_path=beacon_plain,
        ).resolve(force_probe=True)
        assert res_t3.source == "upstream_index"
        assert res_t3.index_url == "https://upstream.example/simple"

    # Server B: /healthz returns 200 JSON with WRONG cell_id while /simple/ looks valid HTML.
    def _wrong_cell_handler(path: str) -> Tuple[int, str, bytes]:
        if path.startswith("/healthz"):
            return (
                200,
                "application/json",
                json.dumps({"cell_id": "wrong-cell-999", "healthy": True}).encode("utf-8"),
            )
        return (200, "text/html", b"<!doctype html><html><body></body></html>")

    with _http_server(_wrong_cell_handler) as (url_wrong, _):
        beacon_wrong = tmp_path / "gateway_wrong.json"
        beacon_wrong.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "simple_index_url": f"{url_wrong}/simple/",
                    "health_url": f"{url_wrong}/healthz",
                    "cell_id": "expected-cell-001",
                }
            ),
            encoding="utf-8",
        )

        res_t2_wrong = IndexResolver(
            local_wheelhouse=wheelhouse,
            upstream_index_url="https://upstream.example/simple",
            beacon_path=beacon_wrong,
        ).resolve(force_probe=True)
        assert res_t2_wrong.source == "local_wheelhouse"
        assert any("identity" in w.lower() or "health" in w.lower() for w in res_t2_wrong.warnings)

        res_t3_wrong = IndexResolver(
            local_wheelhouse=None,
            upstream_index_url="https://upstream.example/simple",
            beacon_path=beacon_wrong,
        ).resolve(force_probe=True)
        assert res_t3_wrong.source == "upstream_index"

    # Env-var precedence: AURASPROUT_OFFLINE=0 beats AURASEED_OFFLINE=1.
    monkeypatch.setenv("AURASEED_OFFLINE", "1")
    monkeypatch.setenv("AURASPROUT_OFFLINE", "0")
    assert resolve_offline_mode() is False
    resolved_online = IndexResolver(
        local_wheelhouse=None,
        upstream_index_url="https://upstream.example/simple",
        beacon_path=tmp_path / "missing.json",
    ).resolve()
    assert resolved_online.source == "upstream_index"

    # Env-var precedence: AURASPROUT_UV_PATH beats AURASEED_UV_PATH.
    uv_seed = tmp_path / "seed_uv.exe"
    uv_sprout = tmp_path / "sprout_uv.exe"
    uv_seed.write_bytes(b"seed")
    uv_sprout.write_bytes(b"sprout")
    monkeypatch.setenv("AURASEED_UV_PATH", str(uv_seed))
    monkeypatch.setenv("AURASPROUT_UV_PATH", str(uv_sprout))
    assert discover_uv_binary() == uv_sprout.resolve()


# ---------------------------------------------------------------------------
# 7. 1-Byte Tampered Wheel Rejection (Real PEP 503 Loopback) & UvBackend Args
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend_kind", ["uv", "pip"])
def test_one_byte_tampered_wheel_rejected_over_pep503_loopback(
    tmp_path: Path, backend_kind: str
) -> None:
    src_dir = tmp_path / "wheels_src"
    whl_path, orig_sha = _build_pure_wheel(
        src_dir,
        "tamper-pkg",
        "1.0.0",
        module_name="tamper_pkg",
        zip_comment=b"original-integrity-tag",
    )
    orig_bytes = whl_path.read_bytes()
    # Flip 1 byte inside the zip comment so the wheel stays a valid zip with a different SHA-256.
    tampered_bytes = bytearray(orig_bytes)
    tampered_bytes[-1] ^= 0x01
    assert hashlib.sha256(tampered_bytes).hexdigest() != orig_sha

    serve_state = {"bytes": orig_bytes}
    whl_name = whl_path.name

    def _pep503_handler(path: str) -> Tuple[int, str, bytes]:
        if path in {"/simple", "/simple/"}:
            html = (
                "<!doctype html><html><body>"
                '<a href="/simple/tamper-pkg/">tamper-pkg</a>'
                "</body></html>"
            ).encode("utf-8")
            return 200, "text/html", html
        if path in {"/simple/tamper-pkg", "/simple/tamper-pkg/"}:
            html = (
                "<!doctype html><html><body>"
                f'<a href="/wheels/{whl_name}#sha256={orig_sha}">{whl_name}</a>'
                "</body></html>"
            ).encode("utf-8")
            return 200, "text/html", html
        if path == f"/wheels/{whl_name}":
            return 200, "application/octet-stream", bytes(serve_state["bytes"])
        return 404, "text/plain", b"not found"

    backend = _make_live_backend(backend_kind, tmp_path)
    with _http_server(_pep503_handler) as (base_url, _):
        index = IndexSpec(
            source="grid_gateway",
            index_url=f"{base_url}/simple/",
            offline=False,
            trusted_hosts=("127.0.0.1",),
            only_binary_all=True,
        )
        compiled = backend.compile_lock(
            ["tamper-pkg==1.0.0"],
            index=index,
            include_hashes=True,
        )
        assert compiled.hash_enforced is True
        assert f"--hash=sha256:{orig_sha}" in compiled.lock_content

        lock_file = tmp_path / "profile.lock"
        lock_file.write_text(compiled.lock_content, encoding="utf-8")

        # Flip 1 byte on the served wheel after lockfile compilation.
        serve_state["bytes"] = bytes(tampered_bytes)

        fresh_venv = tmp_path / "fresh_venv"
        backend.create_venv(fresh_venv, seed=(backend.kind != "uv"))

        with pytest.raises(PackageBackendError) as exc_info:
            backend.sync_lock(
                fresh_venv,
                lock_file,
                index=index,
                require_hashes=True,
                only_binary_all=True,
            )

        combined = (exc_info.value.stderr + "\n" + exc_info.value.stdout).lower()
        assert "hash" in combined or "do not match" in combined, (
            f"Expected {backend_kind} hash-mismatch rejection, got: {combined!r}"
        )
        py_exe = venv_python_path(fresh_venv)
        assert _run_py_import(py_exe, "tamper_pkg").returncode != 0


def test_real_uv_default_index_offline_refresh_and_cache_prune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uv_bin = _require_real_uv_binary()
    cache_dir = tmp_path / "uv-cache"
    monkeypatch.setenv("UV_INDEX_URL", "https://deprecated-invalid.example/simple")
    uv_backend = UvBackend(uv_bin, cache_dir=cache_dir)

    # 1. Real UV_DEFAULT_INDEX over loopback PEP 503 HTTP/1.1 -> --generate-hashes -> --require-hashes.
    http_wh = tmp_path / "http_wh"
    http_whl, http_sha = _build_pure_wheel(
        http_wh,
        "uv-http-pkg",
        "1.0.0",
        module_name="uv_http_pkg",
        module_code='VERSION = "http-ok"\n',
    )
    http_bytes = http_whl.read_bytes()

    def _http_handler(path: str) -> Tuple[int, str, bytes]:
        if path in {"/simple", "/simple/"}:
            return (
                200,
                "text/html",
                b'<!doctype html><html><body><a href="/simple/uv-http-pkg/">uv-http-pkg</a></body></html>',
            )
        if path in {"/simple/uv-http-pkg", "/simple/uv-http-pkg/"}:
            return (
                200,
                "text/html",
                (
                    "<!doctype html><html><body>"
                    f'<a href="/wheels/{http_whl.name}">{http_whl.name}</a>'
                    "</body></html>"
                ).encode("utf-8"),
            )
        if path == f"/wheels/{http_whl.name}":
            return 200, "application/octet-stream", http_bytes
        return 404, "text/plain", b"not found"

    with _http_server(_http_handler) as (base_url, _seen):
        http_idx = IndexSpec(
            source="grid_gateway",
            index_url=f"{base_url}/simple/",
            offline=False,
            trusted_hosts=("127.0.0.1",),
            only_binary_all=True,
        )
        compiled_http = uv_backend.compile_lock(
            ["uv-http-pkg==1.0.0"], index=http_idx, include_hashes=True
        )
        assert compiled_http.hash_enforced is True
        assert http_sha in compiled_http.lock_content
        http_lock = tmp_path / "http.lock"
        http_lock.write_text(compiled_http.lock_content, encoding="utf-8")
        http_venv = tmp_path / "http_venv"
        http_py = uv_backend.create_venv(http_venv, seed=False)
        sync_http = uv_backend.sync_lock(http_venv, http_lock, index=http_idx, require_hashes=True)
        assert "--compile-bytecode" in sync_http.command
        assert _run_py_import(http_py, "uv_http_pkg").stdout.strip() == "http-ok"

    # 2. Real offline --no-index --find-links + same-filename/same-size wheel rebuild refresh.
    monkeypatch.setenv("UV_OFFLINE", "1")
    wheelhouse = tmp_path / "flat_wh"
    _, sha_v1 = _build_pure_wheel(
        wheelhouse,
        "flat-refresh-pkg",
        "1.0.0",
        module_name="flat_refresh_pkg",
        module_code='VERSION = "v1"\n',
    )
    wh_idx = IndexSpec(
        source="local_wheelhouse", find_links=wheelhouse, offline=True, only_binary_all=True
    )
    engine = GenerationalMvenvEngine(tmp_path / "mvenvs", uv_backend, retain_retired_count=0)
    gen1 = engine.build_generation(
        "refresh-prof",
        requirements=["flat-refresh-pkg==1.0.0"],
        apps=["flat-refresh-pkg"],
        smoke_imports=["flat_refresh_pkg"],
        index=wh_idx,
        require_hashes=True,
        only_binary_all=True,
    )
    assert _run_py_import(Path(gen1.python_path), "flat_refresh_pkg").stdout.strip() == "v1"

    # Rebuild identical filename, version, AND payload length with new content.
    _, sha_v2 = _build_pure_wheel(
        wheelhouse,
        "flat-refresh-pkg",
        "1.0.0",
        module_name="flat_refresh_pkg",
        module_code='VERSION = "v2"\n',
    )
    assert sha_v2 != sha_v1
    gen2 = engine.build_generation(
        "refresh-prof",
        requirements=["flat-refresh-pkg==1.0.0"],
        apps=["flat-refresh-pkg"],
        smoke_imports=["flat_refresh_pkg"],
        index=wh_idx,
        require_hashes=True,
        only_binary_all=True,
    )
    assert gen2.generation.generation_id != gen1.generation.generation_id
    assert sha_v2 in (Path(gen2.generation.path) / "profile.lock").read_text(encoding="utf-8")
    assert _run_py_import(Path(gen2.python_path), "flat_refresh_pkg").stdout.strip() == "v2"

    # Also verify explicit --refresh-package on sync_lock installs a newly rebuilt wheel directly.
    _, sha_v3 = _build_pure_wheel(
        wheelhouse,
        "flat-refresh-pkg",
        "1.0.0",
        module_name="flat_refresh_pkg",
        module_code='VERSION = "v3"\n',
    )
    assert sha_v3 != sha_v2
    v3_lock = tmp_path / "v3.lock"
    v3_lock.write_text(f"flat-refresh-pkg==1.0.0 --hash=sha256:{sha_v3}\n", encoding="utf-8")
    v3_venv = tmp_path / "v3_venv"
    v3_py = uv_backend.create_venv(v3_venv, seed=False)
    sync_v3 = uv_backend.sync_lock(
        v3_venv,
        v3_lock,
        index=wh_idx,
        require_hashes=True,
        refresh_packages=["flat-refresh-pkg"],
    )
    assert sync_v3.refreshed_packages == ("flat-refresh-pkg",)
    assert "--refresh-package" in sync_v3.command
    assert "--offline" not in sync_v3.command
    assert _run_py_import(v3_py, "flat_refresh_pkg").stdout.strip() == "v3"

    # 3. Real uv cache prune executed without error.
    assert uv_backend.prune_cache() is True


def test_pip_offline_dry_run_and_uv_backend_command_env_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wheelhouse = tmp_path / "wh"
    whl_path, sha_v1 = _build_pure_wheel(wheelhouse, "alpha-lib", "1.0.0", module_name="alpha_lib")

    # Verify PipBackend offline compile uses --dry-run --quiet --report - and precompiled sync works.
    pip_backend = PipBackend()
    pip_cmds: List[List[str]] = []
    real_run = backend_mod._run_subprocess

    def _spy_pip(
        cmd: Sequence[str],
        *,
        env: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> subprocess.CompletedProcess[str]:
        pip_cmds.append(list(cmd))
        return real_run(cmd, env=env, timeout=timeout)

    wh_index = IndexSpec(source="local_wheelhouse", find_links=wheelhouse, offline=True)
    with patch.object(backend_mod, "_run_subprocess", side_effect=_spy_pip):
        compiled = pip_backend.compile_lock(
            ["alpha-lib==1.0.0"], index=wh_index, include_hashes=True
        )

    assert compiled.hash_enforced is True
    assert f"--hash=sha256:{sha_v1}" in compiled.lock_content
    assert any(
        "--dry-run" in cmd and "--quiet" in cmd and "--report" in cmd and "-" in cmd
        for cmd in pip_cmds
    )

    # Precompiled hashed lockfile sync works offline; unhashed lockfile rejected under require_hashes.
    lock_file = tmp_path / "precompiled.lock"
    lock_file.write_text(f"alpha-lib==1.0.0 --hash=sha256:{sha_v1}\n", encoding="utf-8")
    offline_venv = tmp_path / "offline_venv"
    pip_backend.create_venv(offline_venv)
    sync_res = pip_backend.sync_lock(offline_venv, lock_file, index=wh_index, require_hashes=True)
    assert sync_res.success is True
    assert "--require-hashes" in sync_res.command
    assert "--no-index" in sync_res.command
    assert _run_py_import(venv_python_path(offline_venv), "alpha_lib").returncode == 0

    unhashed_lock = tmp_path / "unhashed.lock"
    unhashed_lock.write_text("alpha-lib==1.0.0\n", encoding="utf-8")
    with pytest.raises(PackageBackendError, match="lacks --hash=sha256"):
        pip_backend.sync_lock(offline_venv, unhashed_lock, index=wh_index, require_hashes=True)

    # Verify UvBackend env and CLI flags with mocked binary and poisoned UV_INDEX_URL.
    monkeypatch.setenv("UV_INDEX_URL", "https://poisoned-deprecated.example/simple")
    fake_uv = tmp_path / "fake_uv.exe"
    fake_uv.write_bytes(b"mock")
    cache_dir = tmp_path / "uv_cache"
    uv_backend = UvBackend(fake_uv, cache_dir=cache_dir)

    uv_calls: List[Tuple[List[str], Optional[Dict[str, str]]]] = []

    def _fake_uv_run(
        cmd: Sequence[str],
        *,
        env: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> subprocess.CompletedProcess[str]:
        del timeout
        cmd_list = list(cmd)
        uv_calls.append((cmd_list, dict(env) if env is not None else None))
        if "compile" in cmd_list and "--output-file" in cmd_list:
            out_idx = cmd_list.index("--output-file") + 1
            Path(cmd_list[out_idx]).write_text(
                f"alpha-lib==1.0.0 \\\n    --hash=sha256:{sha_v1}\n",
                encoding="utf-8",
            )
        return subprocess.CompletedProcess(cmd_list, 0, "", "")

    http_index = IndexSpec(
        source="grid_gateway",
        index_url="http://127.0.0.1:41234/simple/",
        offline=False,
    )
    with patch.object(backend_mod, "_run_subprocess", side_effect=_fake_uv_run):
        uv_backend.compile_lock(["alpha-lib==1.0.0"], index=http_index, include_hashes=True)
        uv_backend.sync_lock(offline_venv, lock_file, index=http_index, require_hashes=True)

    assert len(uv_calls) == 2
    for cmd_list, env_dict in uv_calls:
        assert env_dict is not None
        assert env_dict.get("UV_DEFAULT_INDEX") == "http://127.0.0.1:41234/simple/"
        assert "UV_INDEX_URL" not in env_dict
        assert env_dict.get("UV_CACHE_DIR") == str(cache_dir)
    assert "--require-hashes" in uv_calls[1][0]

    # Seed wheelhouse digests, overwrite wheel under identical filename, verify --refresh-package.
    uv_calls.clear()
    with patch.object(backend_mod, "_run_subprocess", side_effect=_fake_uv_run):
        uv_backend.compile_lock(["alpha-lib==1.0.0"], index=wh_index, include_hashes=True)
        _, sha_v2 = _build_pure_wheel(
            wheelhouse,
            "alpha-lib",
            "1.0.0",
            module_name="alpha_lib",
            module_code='VERSION = "1.0.0-rebuilt"\n',
        )
        assert sha_v2 != sha_v1
        lock_v2 = tmp_path / "precompiled_v2.lock"
        lock_v2.write_text(f"alpha-lib==1.0.0 --hash=sha256:{sha_v2}\n", encoding="utf-8")
        sync_uv_res = uv_backend.sync_lock(
            offline_venv, lock_v2, index=wh_index, require_hashes=True
        )

    assert sync_uv_res.refreshed_packages == ("alpha-lib",)
    sync_cmd = uv_calls[-1][0]
    assert "--refresh-package" in sync_cmd
    rf_idx = sync_cmd.index("--refresh-package")
    assert sync_cmd[rf_idx + 1] == "alpha-lib"
    assert "--require-hashes" in sync_cmd


# ---------------------------------------------------------------------------
# 8. CDS Zero-Binary Git Guard, Rule 18 Telemetry & Wheel Packaging Check
# ---------------------------------------------------------------------------


def test_zero_tracked_binaries_in_git() -> None:
    proc = subprocess.run(
        ["git", "ls-files"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    tracked = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    binaries = [path for path in tracked if Path(path).suffix.lower() in _FORBIDDEN_GIT_SUFFIXES]
    assert not binaries, f"Tracked binary artifacts violate CDS zero-binary rule: {binaries}"


def test_rule18_generation_telemetry_and_wheel_packaging(tmp_path: Path) -> None:
    # Verify pyproject.toml invariants and packaged openapi.json.
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    assert project["dependencies"] == []
    assert project["requires-python"] == ">=3.11"

    pkg_data = pyproject["tool"]["setuptools"]["package-data"]["auraseed"]
    assert "openapi.json" in pkg_data
    openapi_path = REPO_ROOT / "auraseed" / "openapi.json"
    assert openapi_path.is_file()
    openapi_payload = json.loads(openapi_path.read_text(encoding="utf-8"))
    assert isinstance(openapi_payload, dict) and openapi_payload

    # Build two real generations and assert Rule 18 types in memory and persisted JSON.
    wheelhouse = tmp_path / "wh"
    _build_pure_wheel(wheelhouse, "tele-pkg", "1.0.0", module_name="tele_pkg")
    _build_pure_wheel(wheelhouse, "tele-pkg", "2.0.0", module_name="tele_pkg")
    index = IndexSpec(source="local_wheelhouse", find_links=wheelhouse, offline=True)

    mvenv_root = tmp_path / "mvenvs"
    engine = GenerationalMvenvEngine(mvenv_root, PipBackend(), retain_retired_count=1)
    g1 = engine.build_generation(
        "tele-profile",
        requirements=["tele-pkg==1.0.0"],
        apps=["tele-pkg"],
        index=index,
        require_hashes=True,
    )
    g2 = engine.build_generation(
        "tele-profile",
        requirements=["tele-pkg==2.0.0"],
        apps=["tele-pkg"],
        index=index,
        require_hashes=True,
    )

    reg_path = mvenv_root / "tele-profile" / "registry.json"
    raw_reg = _read_json(reg_path)
    raw_gens = raw_reg["generations"]
    assert isinstance(raw_gens, dict)

    reg = engine.list_generations("tele-profile")
    assert reg is not None
    for gid in (g1.generation.generation_id, g2.generation.generation_id):
        rec = reg.generations[gid]
        raw_entry = raw_gens[gid]
        assert isinstance(raw_entry, dict)
        _assert_generation_telemetry(rec, raw_entry)
        receipt = _read_json(Path(rec.path) / ".generation.json")
        _assert_generation_telemetry(rec, receipt)

    assert type(reg.generations[g1.generation.generation_id].retired_at_ms) is int
    assert type(reg.generations[g2.generation.generation_id].promoted_at_ms) is int
