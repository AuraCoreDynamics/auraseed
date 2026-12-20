"""Immutable generational MVenv engine with per-profile OS locking and lazy Windows GC.

Strictly Python 3.11+ stdlib-only so ``auraseed`` keeps ``dependencies = []``.
Implements Contract 4.2 (``registry.json`` / ``.generation.json``) and Contract 4.3
(``ProfileDiagnosticsSummary``).
"""

from __future__ import annotations

import errno
import json
import logging
import os
import random
import re
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from auraseed._win32 import windowless_creationflags
from auraseed.mvenv.models import (
    GenerationRecord,
    GenerationState,
    ProfileDiagnosticsSummary,
    ProfileGenerationRegistry,
    can_transition_generation,
)
from auraseed.provision.backend import (
    IndexSpec,
    PackageBackend,
    PackageBackendError,
    canonical_lock_sha256,
    sync_two_phase,
    venv_python_path,
)

if os.name == "nt":
    import msvcrt
else:
    import fcntl

_LOG = logging.getLogger(__name__)

_REGISTRY_FILENAME = "registry.json"
_GENERATION_RECEIPT_FILENAME = ".generation.json"
_LOCKFILE_NAME = "profile.lock"
_PROFILE_LOCK_FILENAME = ".profile.lock"
_MVENV_META_FILENAME = ".mvenv.json"
_LEGACY_TOMBSTONE_DIRNAME = "legacy-0000"
_LEGACY_TOMBSTONE_ID = "legacy-0000"

_GEN_SEQ_RE = re.compile(r"^gen-(\d+)-")
_HASH_LINE_RE = re.compile(r"--hash=sha256:[0-9a-fA-F]{64}")

_LEGACY_VENV_ENTRIES = frozenset(
    {
        "Scripts",
        "bin",
        "Lib",
        "lib",
        "lib64",
        "Include",
        "include",
        "pyvenv.cfg",
        "share",
        "base",
    }
)

_LOCK_CONTENTION_ERRNOS = (
    errno.EACCES,
    errno.EAGAIN,
    errno.EWOULDBLOCK,
    errno.EDEADLK,
)
_LOCK_CONTENTION_WINERRORS = (5, 32, 33, 36)

OnRelinkCallback = Callable[[GenerationRecord], None]


class ProfileLockBusyError(RuntimeError):
    """Raised when a profile OS file lock cannot be acquired within the timeout."""

    def __init__(self, profile_dir: Path, lock_path: Path, timeout_s: float) -> None:
        super().__init__(
            f"Profile lock busy for '{profile_dir.name}' ({lock_path}) after {timeout_s:.3f}s."
        )
        self.profile_dir = Path(profile_dir)
        self.lock_path = Path(lock_path)
        self.timeout_s = float(timeout_s)


@dataclass
class GcResult:
    """Outcome summary of garbage-collecting a profile's generational MVenvs."""

    profile_name: str
    deleted: List[str] = field(default_factory=list)
    deferred: List[str] = field(default_factory=list)
    skipped_busy: bool = False
    errors: Dict[str, str] = field(default_factory=dict)


@dataclass
class GenerationBuildResult:
    """Result of building, adopting, short-circuiting, or rolling back a profile generation."""

    profile_name: str
    generation: GenerationRecord
    python_path: str
    action: str  # "created" | "up_to_date" | "adopted" | "rolled_back"
    lock_sha256: str
    hash_enforced: bool
    lock_mode: str
    warnings: List[str] = field(default_factory=list)
    gc_result: Optional[GcResult] = None


def _now_epoch_ms() -> int:
    return int(time.time() * 1000)


def _now_iso_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_valid_profile_name(name: str) -> bool:
    return bool(
        name
        and name not in {".", ".."}
        and "/" not in name
        and "\\" not in name
        and "\x00" not in name
    )


def _is_lock_contention(exc: OSError) -> bool:
    if exc.errno in _LOCK_CONTENTION_ERRNOS:
        return True
    winerror = getattr(exc, "winerror", None)
    return winerror in _LOCK_CONTENTION_WINERRORS


class ProfileFileLock:
    """Per-profile non-blocking-loop OS file lock at ``<profile_dir>/.profile.lock``.

    Uses ``msvcrt.LK_NBLCK`` (never ``LK_LOCK``) on Windows and ``fcntl.flock(LOCK_EX | LOCK_NB)``
    on POSIX. Ensures the lockfile is at least 1 byte long and always seeks to byte 0 before
    locking and before unlocking.
    """

    def __init__(
        self,
        profile_dir: Path,
        timeout_s: float = 60.0,
        poll_interval_s: float = 0.05,
    ) -> None:
        self.profile_dir = Path(profile_dir)
        self.lock_path = self.profile_dir / _PROFILE_LOCK_FILENAME
        self.timeout_s = max(0.0, float(timeout_s))
        self.poll_interval_s = max(0.005, float(poll_interval_s))
        self._fd: Optional[int] = None
        self._locked: bool = False

    @property
    def is_locked(self) -> bool:
        return self._locked and self._fd is not None

    def _ensure_min_size(self, fd: int) -> None:
        try:
            if os.fstat(fd).st_size == 0:
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, b"0")
        except OSError as exc:
            # Another process already holds byte 0 on Windows (WinError 33), so size >= 1.
            if not _is_lock_contention(exc):
                raise

    def _lock_once(self, fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        if os.name == "nt":
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _acquire_with_timeout(self, timeout_s: float) -> "ProfileFileLock":
        if self._locked:
            return self
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        deadline = time.monotonic() + max(0.0, timeout_s)
        try:
            self._ensure_min_size(fd)
            while True:
                try:
                    self._lock_once(fd)
                    self._fd = fd
                    self._locked = True
                    return self
                except OSError as exc:
                    if not _is_lock_contention(exc):
                        raise
                    remaining = deadline - time.monotonic()
                    if timeout_s <= 0.0 or remaining <= 0.0:
                        raise ProfileLockBusyError(
                            self.profile_dir, self.lock_path, timeout_s
                        ) from exc
                    time.sleep(min(self.poll_interval_s, remaining))
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    def acquire(self) -> "ProfileFileLock":
        """Acquire the profile lock, polling up to ``self.timeout_s``."""
        return self._acquire_with_timeout(self.timeout_s)

    def try_acquire(self) -> "ProfileFileLock":
        """Attempt immediate non-blocking lock acquisition; raise ``ProfileLockBusyError`` if busy."""
        return self._acquire_with_timeout(0.0)

    def release(self) -> None:
        """Unlock byte 0 and close the underlying OS file descriptor."""
        fd = self._fd
        was_locked = self._locked
        self._fd = None
        self._locked = False
        if fd is None:
            return
        try:
            if was_locked:
                os.lseek(fd, 0, os.SEEK_SET)
                if os.name == "nt":
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError as exc:
            _LOG.debug("Failed to unlock %s: %s", self.lock_path, exc)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> "ProfileFileLock":
        return self.acquire()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def _atomic_write_json(target: Path, payload: Dict[str, Any], *, retries: int = 8) -> None:
    """Write JSON atomically via temp file + fsync + bounded retry ``os.replace``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        last_err: Optional[PermissionError] = None
        for attempt in range(retries):
            try:
                os.replace(tmp_path, target)
                return
            except PermissionError as exc:
                last_err = exc
                delay = min(0.08, 0.005 * (2**attempt)) + random.uniform(0.0, 0.005)
                time.sleep(delay)
        if last_err is not None:
            raise last_err
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _rmtree_resilient(path: Path) -> None:
    """Remove a directory tree, clearing Windows read-only bits with Python 3.11/3.12+ compat."""
    if not path.exists() and not path.is_symlink():
        return

    def _handle_exc(func: Callable[[str], Any], target: str, exc: BaseException) -> None:
        if not isinstance(exc, PermissionError) or os.path.islink(target):
            raise exc
        try:
            mode = (
                (stat.S_IREAD | stat.S_IWRITE | stat.S_IEXEC)
                if os.path.isdir(target)
                else stat.S_IWRITE
            )
            os.chmod(target, mode)
        except OSError:
            raise exc from None
        func(target)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_handle_exc)
    else:

        def _handle_err(
            func: Callable[[str], Any],
            target: str,
            exc_info: Tuple[Any, BaseException, Any],
        ) -> None:
            _handle_exc(func, target, exc_info[1])

        shutil.rmtree(path, onerror=_handle_err)


def _transition(record: GenerationRecord, target: GenerationState) -> None:
    if not can_transition_generation(record.state, target):
        raise ValueError(
            f"Invalid generation transition for {record.generation_id}: "
            f"{record.state} -> {target.value}"
        )
    record.state = target.value


def _write_generation_receipt(record: GenerationRecord) -> None:
    gen_dir = Path(record.path)
    if gen_dir.is_dir():
        _atomic_write_json(gen_dir / _GENERATION_RECEIPT_FILENAME, record.to_dict())


def _write_registry(profile_dir: Path, registry: ProfileGenerationRegistry) -> None:
    _atomic_write_json(profile_dir / _REGISTRY_FILENAME, registry.to_dict())


def _read_registry(profile_dir: Path) -> Optional[ProfileGenerationRegistry]:
    reg_path = profile_dir / _REGISTRY_FILENAME
    if not reg_path.is_file():
        return None
    data = json.loads(reg_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid registry payload in {reg_path}: expected JSON object.")
    reg = ProfileGenerationRegistry.from_dict(data)
    if not reg.profile_name:
        reg.profile_name = profile_dir.name
    return reg


def _find_pip_exe(venv_dir: Path) -> Optional[Path]:
    is_win = os.name == "nt"
    candidates = (
        [venv_dir / "Scripts" / "pip.exe", venv_dir / "pip.exe"]
        if is_win
        else [venv_dir / "bin" / "pip", venv_dir / "bin" / "pip3"]
    )
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _parse_pyvenv_cfg(venv_dir: Path) -> Dict[str, str]:
    cfg_path = venv_dir / "pyvenv.cfg"
    info: Dict[str, str] = {}
    if not cfg_path.is_file():
        return info
    try:
        for line in cfg_path.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, val = line.split("=", 1)
                info[key.strip().lower()] = val.strip()
    except OSError:
        pass
    return info


def _extract_locked_package_names(lock_file: Path) -> List[str]:
    if not lock_file.is_file():
        return []
    pkgs: List[str] = []
    try:
        for raw_line in lock_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or line.startswith("--"):
                continue
            cleaned = line.rstrip("\\").strip()
            if cleaned:
                pkgs.append(cleaned)
    except OSError:
        pass
    return pkgs


def _run_smoke_imports(
    python_exe: Path,
    smoke_imports: Sequence[str],
    *,
    timeout_s: float = 60.0,
) -> None:
    modules: List[str] = []
    seen = set()
    for mod in smoke_imports:
        clean = mod.strip()
        if clean and clean not in seen:
            modules.append(clean)
            seen.add(clean)
    if not modules:
        return
    cmd = [
        str(python_exe),
        "-c",
        "import importlib, sys; [importlib.import_module(m) for m in sys.argv[1:]]",
        *modules,
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
        creationflags=windowless_creationflags(),
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise PackageBackendError(
            f"Smoke import check failed for {modules} ({proc.returncode}): {detail}",
            command=cmd,
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )


def _index_source_label(index: Optional[IndexSpec]) -> str:
    if index is None:
        return "upstream_index"
    return index.source or (
        "local_wheelhouse" if index.find_links is not None else "upstream_index"
    )


def _quarantine_legacy_entries(profile_dir: Path) -> Tuple[Path, Optional[str]]:
    """Move legacy flat-venv entries under ``profile_dir/legacy-0000`` for safe lazy GC."""
    legacy_dir = profile_dir / _LEGACY_TOMBSTONE_DIRNAME
    legacy_items = [child for child in profile_dir.iterdir() if child.name in _LEGACY_VENV_ENTRIES]
    if not legacy_items:
        return legacy_dir, None
    try:
        legacy_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return legacy_dir, str(exc)
    first_error: Optional[str] = None
    for item in legacy_items:
        dest = legacy_dir / item.name
        if dest.exists():
            continue
        try:
            os.replace(item, dest)
        except OSError as exc:
            if first_error is None:
                first_error = str(exc)
            _LOG.warning(
                "Deferred moving legacy entry %s to %s: %s",
                item,
                dest,
                exc,
            )
    return legacy_dir, first_error


class GenerationalMvenvEngine:
    """Manages immutable per-profile MVenv generations, atomic promotion, rollback, and lazy GC."""

    def __init__(
        self,
        root_path: Path,
        backend: PackageBackend,
        *,
        retain_retired_count: int = 1,
        lock_timeout_s: float = 60.0,
    ) -> None:
        self.root_path = Path(root_path).resolve()
        self.backend = backend
        self.retain_retired_count = max(0, int(retain_retired_count))
        self.lock_timeout_s = max(0.0, float(lock_timeout_s))

    def _profile_dir(self, profile_name: str) -> Path:
        if not _is_valid_profile_name(profile_name):
            raise ValueError(f"Invalid profile name: {profile_name!r}")
        candidate = (self.root_path / profile_name).resolve()
        if os.path.commonpath([str(self.root_path), str(candidate)]) != str(self.root_path):
            raise ValueError(f"Profile name escapes MVenv root: {profile_name!r}")
        return candidate

    def _next_generation_id(
        self,
        profile_dir: Path,
        registry: ProfileGenerationRegistry,
        lock_sha256: str,
    ) -> str:
        max_seq = 0
        for gid in registry.generations:
            match = _GEN_SEQ_RE.match(gid)
            if match:
                max_seq = max(max_seq, int(match.group(1)))
        if profile_dir.is_dir():
            for child in profile_dir.iterdir():
                if child.is_dir():
                    match = _GEN_SEQ_RE.match(child.name)
                    if match:
                        max_seq = max(max_seq, int(match.group(1)))
        return f"gen-{max_seq + 1:04d}-{lock_sha256[:12]}"

    def _update_mvenv_compat_metadata(
        self,
        profile_dir: Path,
        registry: ProfileGenerationRegistry,
        active: GenerationRecord,
    ) -> None:
        meta_path = profile_dir / _MVENV_META_FILENAME
        existing: Dict[str, Any] = {}
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing = loaded
            except (OSError, json.JSONDecodeError):
                existing = {}

        active_dir = Path(active.path)
        py_exe = venv_python_path(active_dir)
        pip_exe = _find_pip_exe(active_dir)
        cfg = _parse_pyvenv_cfg(active_dir)
        now_iso = _now_iso_utc()
        locked_pkgs = _extract_locked_package_names(active_dir / _LOCKFILE_NAME)

        payload: Dict[str, Any] = dict(existing)
        payload["name"] = registry.profile_name
        payload["pythonPath"] = str(py_exe)
        payload["pipPath"] = str(pip_exe) if pip_exe is not None else ""
        payload["pythonVersion"] = (
            existing.get("pythonVersion") or cfg.get("version") or cfg.get("version_info") or ""
        )
        payload["baseInterpreter"] = existing.get("baseInterpreter") or cfg.get("home") or ""
        payload["createdAt"] = existing.get("createdAt") or now_iso
        payload["updatedAt"] = now_iso
        payload["packages"] = locked_pkgs if locked_pkgs else list(existing.get("packages") or [])
        payload["isSovereign"] = bool(
            existing["isSovereign"] if "isSovereign" in existing else True
        )
        payload["sizeBytes"] = int(existing.get("sizeBytes") or 0)
        payload["bundleHash"] = existing.get("bundleHash")
        payload["version"] = str(existing.get("version") or "1.0.0")
        payload["metadata"] = dict(existing.get("metadata") or {})
        payload["activeGenerationId"] = active.generation_id
        payload["lockSha256"] = active.lock_sha256

        _atomic_write_json(meta_path, payload)

    def _promote_locked(
        self,
        profile_dir: Path,
        registry: ProfileGenerationRegistry,
        candidate: GenerationRecord,
        *,
        on_relink: Optional[OnRelinkCallback] = None,
        is_rollback: bool = False,
    ) -> GenerationRecord:
        prior_active = (
            registry.generations.get(registry.active_generation_id)
            if registry.active_generation_id
            else None
        )
        if prior_active is candidate:
            return candidate
        if not can_transition_generation(candidate.state, GenerationState.ACTIVE):
            raise ValueError(
                f"Cannot promote generation {candidate.generation_id} from state "
                f"'{candidate.state}' to 'active'."
            )

        # Execute transactional on_relink hook BEFORE flipping registry.active_generation_id.
        if on_relink is not None:
            try:
                on_relink(candidate)
            except Exception:
                if prior_active is not None:
                    try:
                        on_relink(prior_active)
                    except Exception as comp_exc:
                        _LOG.error(
                            "Compensating on_relink back to %s failed for profile %s: %s",
                            prior_active.generation_id,
                            registry.profile_name,
                            comp_exc,
                        )
                if not is_rollback and can_transition_generation(
                    candidate.state, GenerationState.FAILED
                ):
                    _transition(candidate, GenerationState.FAILED)
                    _write_generation_receipt(candidate)
                    _write_registry(profile_dir, registry)
                raise

        now_ms = _now_epoch_ms()
        if prior_active is not None and prior_active.state == GenerationState.ACTIVE.value:
            _transition(prior_active, GenerationState.RETIRED)
            prior_active.retired_at_ms = now_ms
            _write_generation_receipt(prior_active)

        _transition(candidate, GenerationState.ACTIVE)
        candidate.promoted_at_ms = now_ms
        registry.active_generation_id = candidate.generation_id

        _write_generation_receipt(candidate)
        _write_registry(profile_dir, registry)
        self._update_mvenv_compat_metadata(profile_dir, registry, candidate)
        return candidate

    def _gc_locked(
        self,
        profile_dir: Path,
        registry: ProfileGenerationRegistry,
        *,
        retain_retired_count: Optional[int] = None,
    ) -> GcResult:
        keep_count = (
            max(0, int(registry.retain_retired_count))
            if retain_retired_count is None
            else max(0, int(retain_retired_count))
        )
        changed = False
        deleted: List[str] = []
        deferred: List[str] = []
        errors: Dict[str, str] = {}

        retired = [
            rec
            for rec in registry.generations.values()
            if rec.state == GenerationState.RETIRED.value
            and rec.generation_id != registry.active_generation_id
        ]
        retired.sort(
            key=lambda r: (r.retired_at_ms or 0, r.created_at_ms, r.generation_id),
            reverse=True,
        )

        for rec in retired[keep_count:]:
            _transition(rec, GenerationState.TOMBSTONED)
            try:
                _write_generation_receipt(rec)
            except OSError as exc:
                _LOG.debug("Could not update tombstone receipt for %s: %s", rec.generation_id, exc)
            changed = True

        for rec in list(registry.generations.values()):
            if (
                rec.state == GenerationState.FAILED.value
                and rec.generation_id != registry.active_generation_id
            ):
                _transition(rec, GenerationState.TOMBSTONED)
                try:
                    _write_generation_receipt(rec)
                except OSError as exc:
                    _LOG.debug(
                        "Could not update tombstone receipt for %s: %s", rec.generation_id, exc
                    )
                changed = True

        if changed:
            _write_registry(profile_dir, registry)

        tombstoned_ids = [
            gid
            for gid, rec in registry.generations.items()
            if rec.state == GenerationState.TOMBSTONED.value
            and gid != registry.active_generation_id
        ]
        for gid in tombstoned_ids:
            rec = registry.generations[gid]
            try:
                _rmtree_resilient(Path(rec.path))
            except (PermissionError, OSError) as exc:
                rec.gc_deferred = True
                rec.last_gc_error = str(exc)
                deferred.append(gid)
                errors[gid] = str(exc)
                changed = True
                _LOG.debug("Deferred GC for generation %s: %s", gid, exc)
            else:
                del registry.generations[gid]
                deleted.append(gid)
                changed = True

        if changed:
            _write_registry(profile_dir, registry)

        return GcResult(
            profile_name=registry.profile_name,
            deleted=deleted,
            deferred=deferred,
            skipped_busy=False,
            errors=errors,
        )

    def _resolve_lock_input(
        self,
        requirements: Sequence[str],
        *,
        constraints: Sequence[str],
        index: Optional[IndexSpec],
        precompiled_lock_file: Optional[Path],
        base_python: Optional[Path],
        require_hashes: bool,
    ) -> Tuple[str, str, bool, str, List[str]]:
        if precompiled_lock_file is not None:
            lock_path = Path(precompiled_lock_file)
            lock_content = lock_path.read_text(encoding="utf-8").replace("\r\n", "\n")
            lock_content = lock_content.replace("\r", "\n")
            has_hashes = bool(_HASH_LINE_RE.search(lock_content))
            if require_hashes and lock_content.strip() and not has_hashes:
                raise PackageBackendError(
                    f"Precompiled lockfile {lock_path} lacks --hash=sha256 entries "
                    "required under require_hashes=True."
                )
            hash_enforced = bool(require_hashes and (has_hashes or not lock_content.strip()))
            if self.backend.kind == "uv":
                lock_mode = "uv-hashed" if hash_enforced else "uv-pinned"
            else:
                lock_mode = "pip-hashed" if hash_enforced else "pip-unpinned"
            return (
                lock_content,
                canonical_lock_sha256(lock_content),
                hash_enforced,
                lock_mode,
                [],
            )

        compiled = self.backend.compile_lock(
            requirements,
            index=index,
            constraints=constraints,
            target_python=base_python,
            include_hashes=require_hashes,
        )
        lock_content = compiled.lock_content.replace("\r\n", "\n").replace("\r", "\n")
        lock_sha256 = canonical_lock_sha256(lock_content)
        return (
            lock_content,
            lock_sha256,
            bool(compiled.hash_enforced),
            str(compiled.lock_mode),
            list(compiled.warnings),
        )

    def list_generations(self, profile_name: str) -> Optional[ProfileGenerationRegistry]:
        """Load and return the generational registry for ``profile_name``, or ``None``."""
        profile_dir = self._profile_dir(profile_name)
        return _read_registry(profile_dir)

    def summarize_profile(
        self,
        profile_name: str,
        *,
        relink_drift: int = 0,
    ) -> ProfileDiagnosticsSummary:
        """Return a Contract 4.3 ``profiles[*]`` summary for ``profile_name``."""
        registry = self.list_generations(profile_name)
        if registry is None:
            return ProfileDiagnosticsSummary(
                profile_name=profile_name,
                relink_drift=int(relink_drift),
            )
        retired_count = 0
        tombstoned_count = 0
        gc_deferred_count = 0
        for rec in registry.generations.values():
            if rec.state == GenerationState.RETIRED.value:
                retired_count += 1
            elif rec.state == GenerationState.TOMBSTONED.value:
                tombstoned_count += 1
            if rec.gc_deferred:
                gc_deferred_count += 1
        active = (
            registry.generations.get(registry.active_generation_id)
            if registry.active_generation_id
            else None
        )
        return ProfileDiagnosticsSummary(
            profile_name=registry.profile_name,
            active_generation_id=registry.active_generation_id,
            retired_count=retired_count,
            tombstoned_count=tombstoned_count,
            gc_deferred_count=gc_deferred_count,
            relink_drift=int(relink_drift),
            hash_enforced=active.hash_enforced if active is not None else True,
            lock_mode=active.lock_mode if active is not None else "uv-hashed",
        )

    def list_profile_summaries(self) -> List[ProfileDiagnosticsSummary]:
        """Return diagnostics summaries for every profile directory containing ``registry.json``."""
        if not self.root_path.is_dir():
            return []
        summaries: List[ProfileDiagnosticsSummary] = []
        for child in sorted(self.root_path.iterdir()):
            if (
                child.is_dir()
                and not child.name.startswith(".")
                and (child / _REGISTRY_FILENAME).is_file()
            ):
                summaries.append(self.summarize_profile(child.name))
        return summaries

    def build_generation(
        self,
        profile_name: str,
        *,
        requirements: Sequence[str],
        apps: Sequence[str] = (),
        constraints: Sequence[str] = (),
        editable_projects: Sequence[Path] = (),
        smoke_imports: Sequence[str] = (),
        index: Optional[IndexSpec] = None,
        precompiled_lock_file: Optional[Path] = None,
        base_python: Optional[Path] = None,
        require_hashes: bool = True,
        only_binary_all: bool = False,
        on_relink: Optional[OnRelinkCallback] = None,
        retain_retired_count: Optional[int] = None,
        run_gc: bool = True,
    ) -> GenerationBuildResult:
        """Compile, stage, verify, smoke-test, and transactionally promote a new generation."""
        profile_dir = self._profile_dir(profile_name)

        # 1-2. Resolve/compile lockfile BEFORE acquiring the profile lock or mutating live state.
        lock_content, lock_sha256, hash_enforced, lock_mode, warnings = self._resolve_lock_input(
            requirements,
            constraints=constraints,
            index=index,
            precompiled_lock_file=precompiled_lock_file,
            base_python=base_python,
            require_hashes=require_hashes,
        )
        effective_require_hashes = bool(require_hashes and hash_enforced)
        app_list = sorted({str(a).strip() for a in apps if str(a).strip()})
        index_source = _index_source_label(index)

        # 3. Acquire per-profile OS file lock.
        with ProfileFileLock(profile_dir, timeout_s=self.lock_timeout_s):
            # 4. Load registry or detect legacy pre-generational .mvenv.json profile.
            existing_reg = _read_registry(profile_dir)
            was_legacy = False
            if existing_reg is None:
                was_legacy = (profile_dir / _MVENV_META_FILENAME).is_file()
                registry = ProfileGenerationRegistry(
                    profile_name=profile_name,
                    schema_version=1,
                    active_generation_id=None,
                    retain_retired_count=(
                        self.retain_retired_count
                        if retain_retired_count is None
                        else max(0, int(retain_retired_count))
                    ),
                    generations={},
                )
            else:
                registry = existing_reg
                was_legacy = (
                    registry.active_generation_id is None
                    and (profile_dir / _MVENV_META_FILENAME).is_file()
                    and any(child.name in _LEGACY_VENV_ENTRIES for child in profile_dir.iterdir())
                )
                if retain_retired_count is not None:
                    registry.retain_retired_count = max(0, int(retain_retired_count))

            # 5. Short-circuit when active generation already matches lock_sha256 and passes smoke.
            if not was_legacy and registry.active_generation_id:
                active = registry.generations.get(registry.active_generation_id)
                if (
                    active is not None
                    and active.state == GenerationState.ACTIVE.value
                    and active.lock_sha256 == lock_sha256
                ):
                    active_dir = Path(active.path)
                    active_py = venv_python_path(active_dir)
                    if active_dir.is_dir() and active_py.is_file():
                        smoke_ok = True
                        if smoke_imports:
                            try:
                                _run_smoke_imports(active_py, smoke_imports)
                            except (PackageBackendError, OSError, subprocess.SubprocessError):
                                smoke_ok = False
                        if smoke_ok:
                            return GenerationBuildResult(
                                profile_name=profile_name,
                                generation=active,
                                python_path=str(active_py),
                                action="up_to_date",
                                lock_sha256=lock_sha256,
                                hash_enforced=active.hash_enforced,
                                lock_mode=active.lock_mode,
                                warnings=warnings,
                                gc_result=None,
                            )

            # 6. Allocate next sequence ID.
            gen_id = self._next_generation_id(profile_dir, registry, lock_sha256)
            gen_dir = profile_dir / gen_id
            gen_dir.mkdir(parents=True, exist_ok=True)
            lock_file = gen_dir / _LOCKFILE_NAME
            lock_file.write_text(lock_content, encoding="utf-8", newline="\n")

            # 7. Register generation in STAGING and write initial .generation.json receipt.
            record = GenerationRecord(
                generation_id=gen_id,
                path=str(gen_dir),
                state=GenerationState.STAGING.value,
                lock_sha256=lock_sha256,
                apps=app_list,
                backend=self.backend.kind,
                index_source=index_source,
                created_at_ms=_now_epoch_ms(),
                promoted_at_ms=None,
                retired_at_ms=None,
                gc_deferred=False,
                last_gc_error=None,
                hash_enforced=hash_enforced,
                lock_mode=lock_mode,
            )
            registry.generations[gen_id] = record
            _write_generation_receipt(record)
            _write_registry(profile_dir, registry)

            # 8-10. Create fresh venv, sync packages, and run isolated smoke test.
            # uv manages generations externally and rejects `uv venv --seed` when offline
            # with a cold cache, so skip pip seeding for uv-backed immutable generations.
            try:
                py_exe = Path(
                    self.backend.create_venv(
                        gen_dir,
                        base_python=base_python,
                        seed=(self.backend.kind != "uv"),
                    )
                )
                if editable_projects:
                    phase1, phase2 = sync_two_phase(
                        self.backend,
                        gen_dir,
                        lock_file,
                        editable_projects=editable_projects,
                        index=index,
                        require_hashes=effective_require_hashes,
                        only_binary_all=only_binary_all,
                    )
                    warnings.extend(phase1.warnings)
                    if phase2 is not None:
                        warnings.extend(phase2.warnings)
                else:
                    phase1 = self.backend.sync_lock(
                        gen_dir,
                        lock_file,
                        index=index,
                        require_hashes=effective_require_hashes,
                        only_binary_all=only_binary_all,
                    )
                    warnings.extend(phase1.warnings)
                _run_smoke_imports(py_exe, smoke_imports)
            except BaseException:
                # 11. Mark FAILED while leaving any active generation untouched.
                if can_transition_generation(record.state, GenerationState.FAILED):
                    _transition(record, GenerationState.FAILED)
                    try:
                        _write_generation_receipt(record)
                    except OSError:
                        pass
                    _write_registry(profile_dir, registry)
                raise

            # 12. Transition STAGING -> VERIFIED and persist.
            _transition(record, GenerationState.VERIFIED)
            _write_generation_receipt(record)
            _write_registry(profile_dir, registry)

            # 13. Transactionally execute on_relink and promote candidate to ACTIVE.
            self._promote_locked(
                profile_dir,
                registry,
                record,
                on_relink=on_relink,
                is_rollback=False,
            )

            # On legacy adoption, quarantine old flat-venv entries into legacy-0000 and
            # register a TOMBSTONED entry ONLY after promotion has succeeded.
            if was_legacy:
                legacy_dir, move_err = _quarantine_legacy_entries(profile_dir)
                legacy_rec = GenerationRecord(
                    generation_id=_LEGACY_TOMBSTONE_ID,
                    path=str(legacy_dir),
                    state=GenerationState.TOMBSTONED.value,
                    lock_sha256="0" * 64,
                    apps=[],
                    backend=self.backend.kind,
                    index_source=index_source,
                    created_at_ms=_now_epoch_ms(),
                    gc_deferred=move_err is not None,
                    last_gc_error=move_err,
                    hash_enforced=False,
                    lock_mode="legacy",
                )
                registry.generations[_LEGACY_TOMBSTONE_ID] = legacy_rec
                _write_registry(profile_dir, registry)

            # 14. Run lazy GC if enabled.
            gc_result: Optional[GcResult] = None
            if run_gc:
                gc_result = self._gc_locked(
                    profile_dir,
                    registry,
                    retain_retired_count=retain_retired_count,
                )

            return GenerationBuildResult(
                profile_name=profile_name,
                generation=record,
                python_path=str(venv_python_path(gen_dir)),
                action="adopted" if was_legacy else "created",
                lock_sha256=lock_sha256,
                hash_enforced=record.hash_enforced,
                lock_mode=record.lock_mode,
                warnings=warnings,
                gc_result=gc_result,
            )

    def promote_generation(
        self,
        profile_name: str,
        generation_id: str,
        *,
        on_relink: Optional[OnRelinkCallback] = None,
    ) -> GenerationRecord:
        """Promote an existing ``verified`` or ``retired`` generation transactionally."""
        profile_dir = self._profile_dir(profile_name)
        with ProfileFileLock(profile_dir, timeout_s=self.lock_timeout_s):
            registry = _read_registry(profile_dir)
            if registry is None:
                raise FileNotFoundError(f"No registry.json found for profile '{profile_name}'.")
            candidate = registry.generations.get(generation_id)
            if candidate is None:
                raise ValueError(
                    f"Generation '{generation_id}' not found in profile '{profile_name}'."
                )
            cand_dir = Path(candidate.path)
            if not cand_dir.is_dir() or not venv_python_path(cand_dir).is_file():
                raise FileNotFoundError(
                    f"Generation '{generation_id}' interpreter missing at {cand_dir}."
                )
            return self._promote_locked(
                profile_dir,
                registry,
                candidate,
                on_relink=on_relink,
                is_rollback=(candidate.state == GenerationState.RETIRED.value),
            )

    def rollback_generation(
        self,
        profile_name: str,
        target_generation_id: Optional[str] = None,
        *,
        smoke_imports: Sequence[str] = (),
        on_relink: Optional[OnRelinkCallback] = None,
    ) -> GenerationBuildResult:
        """Roll back the active generation to ``target_generation_id`` or latest retired gen."""
        profile_dir = self._profile_dir(profile_name)
        with ProfileFileLock(profile_dir, timeout_s=self.lock_timeout_s):
            registry = _read_registry(profile_dir)
            if registry is None:
                raise FileNotFoundError(f"No registry.json found for profile '{profile_name}'.")

            if target_generation_id is not None:
                target = registry.generations.get(target_generation_id)
                if target is None:
                    raise ValueError(
                        f"Generation '{target_generation_id}' not found in profile "
                        f"'{profile_name}'."
                    )
                if target.state != GenerationState.RETIRED.value:
                    raise ValueError(
                        f"Rollback target '{target_generation_id}' must be in state 'retired', "
                        f"got '{target.state}'."
                    )
            else:
                candidates = [
                    rec
                    for rec in registry.generations.values()
                    if rec.state == GenerationState.RETIRED.value
                    and Path(rec.path).is_dir()
                    and venv_python_path(Path(rec.path)).is_file()
                ]
                candidates.sort(
                    key=lambda r: (r.retired_at_ms or 0, r.created_at_ms, r.generation_id),
                    reverse=True,
                )
                if not candidates:
                    raise ValueError(
                        f"No retired generation available for rollback in profile '{profile_name}'."
                    )
                target = candidates[0]

            target_dir = Path(target.path)
            target_py = venv_python_path(target_dir)
            if not target_dir.is_dir() or not target_py.is_file():
                raise FileNotFoundError(
                    f"Rollback target '{target.generation_id}' interpreter missing at {target_dir}."
                )
            _run_smoke_imports(target_py, smoke_imports)

            self._promote_locked(
                profile_dir,
                registry,
                target,
                on_relink=on_relink,
                is_rollback=True,
            )
            return GenerationBuildResult(
                profile_name=profile_name,
                generation=target,
                python_path=str(target_py),
                action="rolled_back",
                lock_sha256=target.lock_sha256,
                hash_enforced=target.hash_enforced,
                lock_mode=target.lock_mode,
            )

    def gc_generations(
        self,
        profile_name: str,
        *,
        retain_retired_count: Optional[int] = None,
        blocking: bool = False,
    ) -> GcResult:
        """Tombstone and delete stale generations; skip silently if locked and non-blocking."""
        profile_dir = self._profile_dir(profile_name)
        if not profile_dir.is_dir() or not (profile_dir / _REGISTRY_FILENAME).is_file():
            return GcResult(profile_name=profile_name)
        timeout = self.lock_timeout_s if blocking else 0.0
        try:
            with ProfileFileLock(profile_dir, timeout_s=timeout):
                registry = _read_registry(profile_dir)
                if registry is None:
                    return GcResult(profile_name=profile_name)
                result = self._gc_locked(
                    profile_dir,
                    registry,
                    retain_retired_count=retain_retired_count,
                )
        except ProfileLockBusyError:
            return GcResult(profile_name=profile_name, skipped_busy=True)

        prune_cache = getattr(self.backend, "prune_cache", None)
        if not result.skipped_busy and callable(prune_cache):
            try:
                prune_cache()
            except Exception as exc:
                _LOG.warning("Best-effort backend cache prune failed: %s", exc)
        return result

    def gc_all_profiles(self, *, blocking: bool = False) -> List[GcResult]:
        """Sweep every profile directory under ``root_path`` containing ``registry.json``."""
        if not self.root_path.is_dir():
            return []
        results: List[GcResult] = []
        for child in sorted(self.root_path.iterdir()):
            if (
                child.is_dir()
                and not child.name.startswith(".")
                and (child / _REGISTRY_FILENAME).is_file()
            ):
                results.append(self.gc_generations(child.name, blocking=blocking))
        return results
