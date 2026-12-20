"""Pluggable zero-dependency ``uv`` / ``pip`` package backend and unified host cache.

Strictly stdlib-only so ``auraseed`` keeps ``dependencies = []``.
Env-var precedence follows the frozen contract: ``AURASPROUT_*`` always overrides ``AURASEED_*``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Protocol, Sequence, Tuple, runtime_checkable

from auraseed._win32 import windowless_creationflags

_LOG = logging.getLogger(__name__)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_HASH_LINE_RE = re.compile(r"--hash=sha256:[0-9a-fA-F]{64}")
_WHEEL_FILENAME_PKG_RE = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9._]*[A-Za-z0-9])?)-")
_DEFAULT_UV_PROBE_TIMEOUT_S = 5.0
_DEFAULT_UV_PRUNE_TIMEOUT_S = 30.0
_LAST_UV_PROBE_WARNING: Optional[str] = None


class PackageBackendError(RuntimeError):
    """Raised when a ``uv`` or ``pip`` backend command fails or violates integrity policy."""

    def __init__(
        self,
        message: str,
        *,
        command: Optional[Sequence[str]] = None,
        returncode: Optional[int] = None,
        stdout: str = "",
        stderr: str = "",
    ) -> None:
        super().__init__(message)
        self.command = list(command) if command is not None else []
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


@dataclass(frozen=True)
class BackendVersionInfo:
    """Resolved backend binary identity and version."""

    kind: str
    path: Optional[str]
    version: Optional[str]


@dataclass(frozen=True)
class IndexSpec:
    """Package index / wheelhouse specification passed to ``PackageBackend`` operations."""

    source: str = "upstream_index"
    index_url: Optional[str] = None
    find_links: Optional[Path] = None
    offline: bool = False
    trusted_hosts: Tuple[str, ...] = ()
    cert: Optional[str] = None
    only_binary_all: bool = False


@dataclass(frozen=True)
class LockCompileResult:
    """Result of compiling dependency requirements into a deterministic lockfile."""

    lock_content: str
    lock_sha256: str
    hash_enforced: bool
    lock_mode: str
    packages: Tuple[str, ...] = ()
    warnings: Tuple[str, ...] = ()


@dataclass(frozen=True)
class SyncResult:
    """Result of syncing a lockfile or installing editable packages."""

    success: bool
    backend_kind: str
    hash_enforced: bool
    lock_mode: str
    command: Tuple[str, ...]
    returncode: int
    stdout: str = ""
    stderr: str = ""
    refreshed_packages: Tuple[str, ...] = ()
    warnings: Tuple[str, ...] = field(default_factory=tuple)


def normalize_pkg_name(name: str) -> str:
    """Normalize a Python distribution name per PEP 503."""
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def canonical_lock_sha256(content: str) -> str:
    """Compute the full 64-hex SHA-256 of canonical LF-normalized UTF-8 lockfile text."""
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def compute_file_sha256(path: Path) -> str:
    """Compute the full 64-hex SHA-256 digest of a file on disk."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _parse_bool_env(raw: Optional[str]) -> Optional[bool]:
    if raw is None:
        return None
    val = raw.strip().lower()
    if val in {"1", "true", "yes", "on"}:
        return True
    if val in {"0", "false", "no", "off"}:
        return False
    return None


def resolve_offline_mode(explicit: Optional[bool] = None) -> bool:
    """Resolve offline policy using frozen precedence: explicit > AURASPROUT_OFFLINE > AURASEED_OFFLINE."""
    if explicit is not None:
        return bool(explicit)
    for var_name in ("AURASPROUT_OFFLINE", "AURASEED_OFFLINE"):
        parsed = _parse_bool_env(os.environ.get(var_name))
        if parsed is not None:
            return parsed
    return False


def default_auracore_data_dir() -> Path:
    """Return the shared host AuraCore data directory (Windows LOCALAPPDATA / Linux XDG_DATA_HOME)."""
    if platform.system().lower() == "windows":
        local_appdata = os.environ.get("LOCALAPPDATA")
        if local_appdata and local_appdata.strip():
            return Path(local_appdata.strip()) / "AuraCore"
        return Path.home() / "AppData" / "Local" / "AuraCore"
    xdg_data = os.environ.get("XDG_DATA_HOME")
    if xdg_data and xdg_data.strip():
        return Path(xdg_data.strip()) / "auracore"
    return Path.home() / ".local" / "share" / "auracore"


def default_uv_cache_dir() -> Path:
    """Return unified host ``UV_CACHE_DIR``, honoring explicit user override."""
    override = os.environ.get("UV_CACHE_DIR")
    if override and override.strip():
        return Path(override.strip())
    return default_auracore_data_dir() / "uv-cache"


def check_same_volume(path_a: Path, path_b: Path) -> bool:
    """Check whether ``path_a`` and ``path_b`` reside on the same filesystem volume (``st_dev`` parity)."""

    def _existing_ancestor(target: Path) -> Optional[Path]:
        cur = target.expanduser()
        try:
            cur = cur.resolve(strict=False)
        except OSError:
            pass
        for candidate in (cur, *cur.parents):
            if candidate.exists():
                return candidate
        return None

    anc_a = _existing_ancestor(Path(path_a))
    anc_b = _existing_ancestor(Path(path_b))
    if anc_a is None or anc_b is None:
        return False
    try:
        return os.stat(anc_a).st_dev == os.stat(anc_b).st_dev
    except OSError:
        return False


def venv_python_path(venv_path: Path) -> Path:
    """Return the platform-specific Python interpreter path inside ``venv_path``."""
    root = Path(venv_path)
    if platform.system().lower() == "windows":
        return root / "Scripts" / "python.exe"
    return root / "bin" / "python"


def discover_uv_binary() -> Optional[Path]:
    """Discover ``uv`` using the frozen deterministic order.

    1. ``AURASPROUT_UV_PATH`` (app-specific override beats library default)
    2. ``AURASEED_UV_PATH``
    3. Shared host tool path (``%LOCALAPPDATA%\\AuraCore\\tools\\uv.exe`` / ``$XDG_DATA_HOME/auracore/tools/uv``)
    4. Current venv binary (``<sys.prefix>\\Scripts\\uv.exe`` / ``bin/uv``)
    5. System ``PATH`` (``shutil.which("uv")``)
    """
    is_win = platform.system().lower() == "windows"
    exe_name = "uv.exe" if is_win else "uv"

    for env_var in ("AURASPROUT_UV_PATH", "AURASEED_UV_PATH"):
        raw = os.environ.get(env_var)
        if raw and raw.strip():
            cand = Path(raw.strip())
            if cand.is_file():
                return cand.resolve()
            _LOG.debug("Ignoring missing uv override %s=%s", env_var, raw)

    shared_tool = default_auracore_data_dir() / "tools" / exe_name
    if shared_tool.is_file():
        return shared_tool.resolve()

    venv_bin = Path(sys.prefix) / ("Scripts" if is_win else "bin") / exe_name
    if venv_bin.is_file():
        return venv_bin.resolve()

    which_hit = shutil.which("uv")
    if which_hit:
        cand = Path(which_hit)
        if cand.is_file():
            return cand.resolve()

    return None


def _atomic_write_json(target: Path, payload: Dict[str, object], retries: int = 8) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        last_err: Optional[OSError] = None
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


def _extract_package_from_wheel_filename(filename: str) -> Optional[str]:
    if not filename.endswith(".whl"):
        return None
    match = _WHEEL_FILENAME_PKG_RE.match(filename)
    if not match:
        return None
    return normalize_pkg_name(match.group(1))


class WheelhouseDigestTracker:
    """Tracks SHA-256 digests of flat ``--find-links`` wheels to defeat ``uv`` filename caching."""

    def __init__(self, state_path: Optional[Path] = None) -> None:
        self.state_path = (
            Path(state_path)
            if state_path is not None
            else default_uv_cache_dir() / "auracore-wheelhouse-digests.json"
        )

    def _load(self) -> Dict[str, Dict[str, object]]:
        if not self.state_path.is_file():
            return {}
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if isinstance(raw, dict):
            entries = raw.get("wheels")
            if isinstance(entries, dict):
                return entries
        return {}

    def scan_changed(self, wheelhouse_dir: Path) -> Tuple[List[str], Dict[str, Dict[str, object]]]:
        """Return ``(packages_to_refresh, current_snapshot)`` for ``wheelhouse_dir``."""
        root = Path(wheelhouse_dir)
        previous = self._load()
        current: Dict[str, Dict[str, object]] = {}
        changed_pkgs: set[str] = set()

        if not root.is_dir():
            return [], current

        for wheel in sorted(root.glob("*.whl")):
            if not wheel.is_file():
                continue
            key = str(wheel.resolve())
            pkg_name = _extract_package_from_wheel_filename(wheel.name)
            if not pkg_name:
                continue
            try:
                sha256_hex = compute_file_sha256(wheel)
                size_bytes = wheel.stat().st_size
            except OSError:
                continue
            current[key] = {
                "filename": wheel.name,
                "package": pkg_name,
                "sha256": sha256_hex,
                "size_bytes": int(size_bytes),
            }
            prev_entry = previous.get(key)
            if prev_entry is not None and prev_entry.get("sha256") != sha256_hex:
                changed_pkgs.add(pkg_name)

        return sorted(changed_pkgs), current

    def commit(self, wheelhouse_dir: Path, snapshot: Dict[str, Dict[str, object]]) -> None:
        """Persist updated wheel digests for ``wheelhouse_dir`` without clobbering other dirs."""
        existing = self._load()
        root_prefix = str(Path(wheelhouse_dir).resolve())
        merged = {
            k: v
            for k, v in existing.items()
            if not (k.startswith(root_prefix + os.sep) or k == root_prefix)
        }
        merged.update(snapshot)
        _atomic_write_json(self.state_path, {"schema_version": 1, "wheels": merged})


def _lockfile_has_hashes(content: str) -> bool:
    return bool(_HASH_LINE_RE.search(content))


def _file_url_to_path(url: str) -> Optional[Path]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "file":
        return None
    raw_path = urllib.request.url2pathname(parsed.path)
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        raw_path = f"//{parsed.netloc}{raw_path}"
    candidate = Path(raw_path)
    return candidate if candidate.is_file() else None


def _extract_sha256_from_report_item(item: Dict[str, object]) -> Optional[str]:
    download_info = item.get("download_info")
    if not isinstance(download_info, dict):
        return None
    archive_info = download_info.get("archive_info")
    if isinstance(archive_info, dict):
        hashes = archive_info.get("hashes")
        if isinstance(hashes, dict):
            sha = hashes.get("sha256")
            if isinstance(sha, str) and _SHA256_HEX_RE.match(sha.strip().lower()):
                return sha.strip().lower()
        legacy_hash = archive_info.get("hash")
        if isinstance(legacy_hash, str) and legacy_hash.lower().startswith("sha256="):
            sha = legacy_hash.split("=", 1)[1].strip().lower()
            if _SHA256_HEX_RE.match(sha):
                return sha
    url = download_info.get("url")
    if isinstance(url, str) and url.startswith("file:"):
        local_file = _file_url_to_path(url)
        if local_file is not None:
            try:
                return compute_file_sha256(local_file)
            except OSError:
                return None
    return None


def _run_subprocess(
    cmd: Sequence[str],
    *,
    env: Optional[Dict[str, str]] = None,
    timeout: Optional[float] = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        check=False,
        creationflags=windowless_creationflags(),
    )


@runtime_checkable
class PackageBackend(Protocol):
    """Unified package manager interface implemented by ``UvBackend`` and ``PipBackend``."""

    kind: str
    executable_path: Optional[Path]

    def create_venv(
        self, venv_path: Path, base_python: Optional[Path] = None, *, seed: bool = True
    ) -> Path: ...

    def compile_lock(
        self,
        requirements: Sequence[str],
        *,
        index: Optional[IndexSpec] = None,
        constraints: Sequence[str] = (),
        target_python: Optional[Path] = None,
        include_hashes: bool = True,
        refresh_packages: Sequence[str] = (),
    ) -> LockCompileResult: ...

    def sync_lock(
        self,
        venv_path: Path,
        lock_file: Path,
        *,
        index: Optional[IndexSpec] = None,
        require_hashes: bool = True,
        only_binary_all: bool = False,
        refresh_packages: Sequence[str] = (),
    ) -> SyncResult: ...

    def install_editable_no_deps(
        self,
        venv_path: Path,
        project_paths: Sequence[Path],
        *,
        no_build_isolation: bool = True,
    ) -> SyncResult: ...

    def version_info(self) -> BackendVersionInfo: ...


class UvBackend:
    """Fast, lockfile-native package backend powered by an externally provisioned ``uv`` binary."""

    kind = "uv"

    def __init__(
        self,
        uv_path: Path,
        *,
        cache_dir: Optional[Path] = None,
        digest_tracker: Optional[WheelhouseDigestTracker] = None,
    ) -> None:
        self.executable_path = Path(uv_path)
        self.cache_dir = Path(cache_dir) if cache_dir is not None else default_uv_cache_dir()
        self.digest_tracker = digest_tracker or WheelhouseDigestTracker(
            state_path=self.cache_dir / "auracore-wheelhouse-digests.json"
        )

    def _build_env(
        self, index: Optional[IndexSpec] = None, *, has_refresh: bool = False
    ) -> Dict[str, str]:
        env = os.environ.copy()
        env["UV_CACHE_DIR"] = str(self.cache_dir)
        env["UV_PYTHON_DOWNLOADS"] = "never"
        if sys.platform.startswith("linux"):
            env.setdefault("UV_TLS_CA_STORE", "system")
        # Always use UV_DEFAULT_INDEX, never deprecated UV_INDEX_URL.
        env.pop("UV_INDEX_URL", None)
        if index is not None and index.index_url and not index.offline:
            env["UV_DEFAULT_INDEX"] = index.index_url
        elif index is not None and (index.find_links is not None or index.offline):
            env.pop("UV_DEFAULT_INDEX", None)
        # uv 0.14+ rejects UV_OFFLINE=1 combined with --refresh-package.
        # Local --find-links uses --no-index so network access stays disabled.
        if has_refresh and index is not None and index.find_links is not None:
            env.pop("UV_OFFLINE", None)
        return env

    def _index_args(
        self,
        index: Optional[IndexSpec],
        *,
        include_default_index: bool = True,
        has_refresh: bool = False,
    ) -> List[str]:
        args: List[str] = []
        if index is None:
            return args
        # uv 0.14+ rejects --offline combined with --refresh-package.
        # --no-index --find-links <dir> already disables all index/network lookups.
        if index.offline and not (has_refresh and index.find_links is not None):
            args.append("--offline")
        if index.find_links is not None:
            args.extend(["--no-index", "--find-links", str(index.find_links)])
        elif include_default_index and index.index_url and not index.offline:
            args.extend(["--default-index", index.index_url])
        if not index.offline and index.find_links is None:
            for host in index.trusted_hosts:
                args.extend(["--allow-insecure-host", host])
        if index.cert:
            args.extend(["--cert", index.cert])
        return args

    def prune_cache(self, *, timeout_s: float = _DEFAULT_UV_PRUNE_TIMEOUT_S) -> bool:
        """Run best-effort ``uv cache prune``; never raises on failure."""
        cmd = [str(self.executable_path), "cache", "prune"]
        try:
            proc = _run_subprocess(cmd, env=self._build_env(), timeout=timeout_s)
        except (PermissionError, OSError, subprocess.SubprocessError) as exc:
            _LOG.warning("uv cache prune failed to execute (%s): %s", self.executable_path, exc)
            return False
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            _LOG.warning("uv cache prune exited %s: %s", proc.returncode, detail)
            return False
        return True

    def version_info(self) -> BackendVersionInfo:
        proc = _run_subprocess([str(self.executable_path), "--version"], env=self._build_env())
        ver = (proc.stdout or proc.stderr).strip() if proc.returncode == 0 else None
        if ver and ver.lower().startswith("uv "):
            ver = ver.split(None, 1)[1].strip()
        return BackendVersionInfo(kind=self.kind, path=str(self.executable_path), version=ver)

    def create_venv(
        self, venv_path: Path, base_python: Optional[Path] = None, *, seed: bool = True
    ) -> Path:
        target = Path(venv_path)
        cmd: List[str] = [str(self.executable_path), "venv"]
        if base_python is not None:
            cmd.extend(["--python", str(base_python)])
        if seed:
            cmd.append("--seed")
        if target.exists():
            # Preserve pre-written generation files (profile.lock, .generation.json);
            # --clear would wipe them and uv refuses existing dirs without --allow-existing.
            cmd.append("--allow-existing")
        cmd.append(str(target))
        proc = _run_subprocess(cmd, env=self._build_env())
        if proc.returncode != 0:
            raise PackageBackendError(
                f"uv venv failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}",
                command=cmd,
                returncode=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
            )
        return venv_python_path(target)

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
        reqs = [r.strip() for r in requirements if r and r.strip()]
        cons = [c.strip() for c in constraints if c and c.strip()]
        if not reqs:
            empty = ""
            return LockCompileResult(
                lock_content=empty,
                lock_sha256=canonical_lock_sha256(empty),
                hash_enforced=bool(include_hashes),
                lock_mode="uv-hashed" if include_hashes else "uv-pinned",
                packages=(),
            )

        refreshed = list(refresh_packages)
        wh_snapshot: Optional[Dict[str, Dict[str, object]]] = None
        if index is not None and index.find_links is not None:
            detected, wh_snapshot = self.digest_tracker.scan_changed(index.find_links)
            for pkg in detected:
                if pkg not in refreshed:
                    refreshed.append(pkg)

        with tempfile.TemporaryDirectory(prefix="auraseed-uv-compile-") as tmp_dir:
            tmp_root = Path(tmp_dir)
            req_file = tmp_root / "requirements.in"
            req_file.write_text("\n".join(sorted(reqs)) + "\n", encoding="utf-8")
            out_file = tmp_root / "profile.lock"

            cmd: List[str] = [
                str(self.executable_path),
                "pip",
                "compile",
                str(req_file),
                "--output-file",
                str(out_file),
                "--no-header",
                "--no-annotate",
            ]
            if include_hashes:
                cmd.append("--generate-hashes")
            if target_python is not None:
                cmd.extend(["--python", str(target_python)])
            if cons:
                con_file = tmp_root / "constraints.txt"
                con_file.write_text("\n".join(sorted(cons)) + "\n", encoding="utf-8")
                cmd.extend(["--constraint", str(con_file)])
            unique_refreshed = sorted(set(refreshed))
            cmd.extend(self._index_args(index, has_refresh=bool(unique_refreshed)))
            for pkg in unique_refreshed:
                cmd.extend(["--refresh-package", pkg])

            proc = _run_subprocess(
                cmd, env=self._build_env(index, has_refresh=bool(unique_refreshed))
            )
            if proc.returncode != 0:
                raise PackageBackendError(
                    f"uv pip compile failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}",
                    command=cmd,
                    returncode=proc.returncode,
                    stdout=proc.stdout,
                    stderr=proc.stderr,
                )

            lock_content = out_file.read_text(encoding="utf-8").replace("\r\n", "\n")

        if index is not None and index.find_links is not None and wh_snapshot is not None:
            self.digest_tracker.commit(index.find_links, wh_snapshot)

        pkgs = _extract_locked_packages(lock_content)
        return LockCompileResult(
            lock_content=lock_content,
            lock_sha256=canonical_lock_sha256(lock_content),
            hash_enforced=bool(include_hashes),
            lock_mode="uv-hashed" if include_hashes else "uv-pinned",
            packages=tuple(pkgs),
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
        compile_bytecode: bool = True,
    ) -> SyncResult:
        py_exe = venv_python_path(venv_path)
        lock_path = Path(lock_file)
        lock_text = lock_path.read_text(encoding="utf-8")
        if require_hashes and lock_text.strip() and not _lockfile_has_hashes(lock_text):
            raise PackageBackendError(
                f"Lockfile {lock_path} lacks --hash=sha256 entries required under require_hashes=True."
            )

        refreshed = list(refresh_packages)
        wh_snapshot: Optional[Dict[str, Dict[str, object]]] = None
        if index is not None and index.find_links is not None:
            detected, wh_snapshot = self.digest_tracker.scan_changed(index.find_links)
            for pkg in detected:
                if pkg not in refreshed:
                    refreshed.append(pkg)

        cmd: List[str] = [
            str(self.executable_path),
            "pip",
            "sync",
            "--python",
            str(py_exe),
        ]
        if compile_bytecode:
            cmd.append("--compile-bytecode")
        if require_hashes and lock_text.strip():
            cmd.append("--require-hashes")
        if only_binary_all or (index is not None and index.only_binary_all):
            cmd.extend(["--only-binary", ":all:"])
        unique_refreshed = sorted(set(refreshed))
        cmd.extend(self._index_args(index, has_refresh=bool(unique_refreshed)))
        for pkg in unique_refreshed:
            cmd.extend(["--refresh-package", pkg])
        cmd.append(str(lock_path))

        proc = _run_subprocess(cmd, env=self._build_env(index, has_refresh=bool(unique_refreshed)))
        if proc.returncode != 0:
            raise PackageBackendError(
                f"uv pip sync failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}",
                command=cmd,
                returncode=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
            )
        if index is not None and index.find_links is not None and wh_snapshot is not None:
            self.digest_tracker.commit(index.find_links, wh_snapshot)

        return SyncResult(
            success=True,
            backend_kind=self.kind,
            hash_enforced=bool(require_hashes),
            lock_mode="uv-hashed" if require_hashes else "uv-pinned",
            command=tuple(cmd),
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            refreshed_packages=tuple(unique_refreshed),
        )

    def install_editable_no_deps(
        self,
        venv_path: Path,
        project_paths: Sequence[Path],
        *,
        no_build_isolation: bool = True,
    ) -> SyncResult:
        py_exe = venv_python_path(venv_path)
        targets = [str(Path(p).resolve()) for p in project_paths]
        if not targets:
            return SyncResult(
                success=True,
                backend_kind=self.kind,
                hash_enforced=False,
                lock_mode="editable-no-deps",
                command=(),
                returncode=0,
            )
        cmd: List[str] = [
            str(self.executable_path),
            "pip",
            "install",
            "--python",
            str(py_exe),
            "--no-deps",
        ]
        if no_build_isolation:
            cmd.append("--no-build-isolation")
        for target in targets:
            cmd.extend(["-e", target])

        proc = _run_subprocess(cmd, env=self._build_env())
        if proc.returncode != 0:
            raise PackageBackendError(
                f"uv editable install failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}",
                command=cmd,
                returncode=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
            )
        return SyncResult(
            success=True,
            backend_kind=self.kind,
            hash_enforced=False,
            lock_mode="editable-no-deps",
            command=tuple(cmd),
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )


class PipBackend:
    """Zero-extra-dependency ``pip`` fallback backend with explicit hash/lock contract."""

    kind = "pip"

    def __init__(
        self,
        python_exe: Optional[Path] = None,
        *,
        probe_warning: Optional[str] = None,
    ) -> None:
        self.executable_path = Path(python_exe) if python_exe is not None else Path(sys.executable)
        self.probe_warning = probe_warning

    def _index_args(self, index: Optional[IndexSpec]) -> List[str]:
        args: List[str] = []
        if index is None:
            return args
        if index.find_links is not None:
            args.extend(["--no-index", "--find-links", str(index.find_links)])
        elif index.offline:
            args.append("--no-index")
        elif index.index_url:
            args.extend(["--index-url", index.index_url])
        for host in index.trusted_hosts:
            args.extend(["--trusted-host", host])
        if index.cert:
            args.extend(["--cert", index.cert])
        return args

    def version_info(self) -> BackendVersionInfo:
        cmd = [str(self.executable_path), "-m", "pip", "--version"]
        proc = _run_subprocess(cmd)
        ver: Optional[str] = None
        if proc.returncode == 0:
            text = (proc.stdout or proc.stderr).strip()
            parts = text.split()
            if len(parts) >= 2 and parts[0].lower() == "pip":
                ver = parts[1]
            else:
                ver = text or None
        return BackendVersionInfo(kind=self.kind, path=str(self.executable_path), version=ver)

    def create_venv(
        self, venv_path: Path, base_python: Optional[Path] = None, *, seed: bool = True
    ) -> Path:
        py = Path(base_python) if base_python is not None else self.executable_path
        target = Path(venv_path)
        cmd = [str(py), "-m", "venv"]
        if not seed:
            cmd.append("--without-pip")
        cmd.append(str(target))
        proc = _run_subprocess(cmd)
        if proc.returncode != 0:
            raise PackageBackendError(
                f"python -m venv failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}",
                command=cmd,
                returncode=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
            )
        return venv_python_path(target)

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
        del refresh_packages  # pip does not retain flat --find-links filename cache like uv
        reqs = [r.strip() for r in requirements if r and r.strip()]
        cons = [c.strip() for c in constraints if c and c.strip()]
        if not reqs:
            empty = ""
            return LockCompileResult(
                lock_content=empty,
                lock_sha256=canonical_lock_sha256(empty),
                hash_enforced=bool(include_hashes),
                lock_mode="pip-hashed" if include_hashes else "pip-unpinned",
                packages=(),
            )

        py_exe = Path(target_python) if target_python is not None else self.executable_path
        with tempfile.TemporaryDirectory(prefix="auraseed-pip-compile-") as tmp_dir:
            tmp_root = Path(tmp_dir)
            req_file = tmp_root / "requirements.in"
            req_file.write_text("\n".join(sorted(reqs)) + "\n", encoding="utf-8")

            cmd: List[str] = [
                str(py_exe),
                "-m",
                "pip",
                "install",
                "--dry-run",
                "--quiet",
                "--ignore-installed",
                "--disable-pip-version-check",
                "--report",
                "-",
                "-r",
                str(req_file),
            ]
            if cons:
                con_file = tmp_root / "constraints.txt"
                con_file.write_text("\n".join(sorted(cons)) + "\n", encoding="utf-8")
                cmd.extend(["-c", str(con_file)])
            if index is not None and index.only_binary_all:
                cmd.extend(["--only-binary", ":all:"])
            cmd.extend(self._index_args(index))

            proc = _run_subprocess(cmd)
            if proc.returncode != 0:
                stderr_text = (proc.stderr or proc.stdout).strip()
                unsupported = "no such option: --report" in stderr_text.lower() or (
                    "no such option: --dry-run" in stderr_text.lower()
                )
                if not unsupported:
                    raise PackageBackendError(
                        f"pip resolution failed ({proc.returncode}): {stderr_text}",
                        command=cmd,
                        returncode=proc.returncode,
                        stdout=proc.stdout,
                        stderr=proc.stderr,
                    )
                fallback = "\n".join(sorted(reqs)) + "\n"
                return LockCompileResult(
                    lock_content=fallback,
                    lock_sha256=canonical_lock_sha256(fallback),
                    hash_enforced=False,
                    lock_mode="pip-unpinned",
                    packages=tuple(sorted(reqs)),
                    warnings=(
                        "pip version does not support --dry-run --report -; "
                        "recorded lock_mode='pip-unpinned' and hash_enforced=false.",
                    ),
                )

            try:
                report = json.loads(proc.stdout)
            except json.JSONDecodeError as exc:
                fallback = "\n".join(sorted(reqs)) + "\n"
                return LockCompileResult(
                    lock_content=fallback,
                    lock_sha256=canonical_lock_sha256(fallback),
                    hash_enforced=False,
                    lock_mode="pip-unpinned",
                    packages=tuple(sorted(reqs)),
                    warnings=(
                        f"pip --report JSON could not be parsed ({exc}); "
                        "recorded lock_mode='pip-unpinned' and hash_enforced=false.",
                    ),
                )

        items = report.get("install") if isinstance(report, dict) else None
        if not isinstance(items, list) or not items:
            fallback = "\n".join(sorted(reqs)) + "\n"
            return LockCompileResult(
                lock_content=fallback,
                lock_sha256=canonical_lock_sha256(fallback),
                hash_enforced=False,
                lock_mode="pip-unpinned",
                packages=tuple(sorted(reqs)),
                warnings=(
                    "pip --report returned no install entries; "
                    "recorded lock_mode='pip-unpinned' and hash_enforced=false.",
                ),
            )

        entries: List[Tuple[str, str, Optional[str]]] = []
        missing_hashes: List[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            meta = item.get("metadata") or {}
            name = str(meta.get("name") or "").strip()
            version = str(meta.get("version") or "").strip()
            if not name or not version:
                continue
            norm_name = normalize_pkg_name(name)
            sha = _extract_sha256_from_report_item(item)
            if sha is None:
                missing_hashes.append(f"{norm_name}=={version}")
            entries.append((norm_name, version, sha))

        entries.sort(key=lambda t: (t[0], t[1]))
        if include_hashes and entries and not missing_hashes:
            lines = [
                f"{norm_name}=={version} \\\n    --hash=sha256:{sha}"
                for norm_name, version, sha in entries
            ]
            lock_content = "\n".join(lines) + "\n"
            return LockCompileResult(
                lock_content=lock_content,
                lock_sha256=canonical_lock_sha256(lock_content),
                hash_enforced=True,
                lock_mode="pip-dry-run-hashed",
                packages=tuple(f"{n}=={v}" for n, v, _ in entries),
            )

        lines = [f"{norm_name}=={version}" for norm_name, version, _ in entries]
        lock_content = "\n".join(lines) + "\n"
        warnings: List[str] = []
        if include_hashes and missing_hashes:
            warnings.append(
                "Missing artifact SHA-256 hashes from pip report for: "
                + ", ".join(sorted(missing_hashes))
                + "; recorded lock_mode='pip-unpinned' and hash_enforced=false."
            )
        return LockCompileResult(
            lock_content=lock_content,
            lock_sha256=canonical_lock_sha256(lock_content),
            hash_enforced=False,
            lock_mode="pip-unpinned",
            packages=tuple(lines),
            warnings=tuple(warnings),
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
        del refresh_packages
        py_exe = venv_python_path(venv_path)
        lock_path = Path(lock_file)
        lock_text = lock_path.read_text(encoding="utf-8")
        if not lock_text.strip():
            return SyncResult(
                success=True,
                backend_kind=self.kind,
                hash_enforced=bool(require_hashes),
                lock_mode="pip-hashed" if require_hashes else "pip-unpinned",
                command=(),
                returncode=0,
            )

        has_hashes = _lockfile_has_hashes(lock_text)
        if require_hashes and not has_hashes:
            raise PackageBackendError(
                f"Lockfile {lock_path} lacks --hash=sha256 entries; refusing --require-hashes install."
            )

        use_hashes = bool(require_hashes and has_hashes)
        cmd: List[str] = [
            str(py_exe),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
        ]
        if use_hashes:
            cmd.extend(["--require-hashes", "--no-deps"])
        if only_binary_all or (index is not None and index.only_binary_all):
            cmd.extend(["--only-binary", ":all:"])
        cmd.extend(self._index_args(index))
        cmd.extend(["-r", str(lock_path)])

        proc = _run_subprocess(cmd)
        if proc.returncode != 0:
            raise PackageBackendError(
                f"pip install failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}",
                command=cmd,
                returncode=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
            )

        warnings: Tuple[str, ...] = ()
        lock_mode = "pip-hashed" if use_hashes else "pip-unpinned"
        if not use_hashes:
            warnings = ("Installed without hash verification (lock_mode='pip-unpinned').",)
        return SyncResult(
            success=True,
            backend_kind=self.kind,
            hash_enforced=use_hashes,
            lock_mode=lock_mode,
            command=tuple(cmd),
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            warnings=warnings,
        )

    def install_editable_no_deps(
        self,
        venv_path: Path,
        project_paths: Sequence[Path],
        *,
        no_build_isolation: bool = True,
    ) -> SyncResult:
        py_exe = venv_python_path(venv_path)
        targets = [str(Path(p).resolve()) for p in project_paths]
        if not targets:
            return SyncResult(
                success=True,
                backend_kind=self.kind,
                hash_enforced=False,
                lock_mode="editable-no-deps",
                command=(),
                returncode=0,
            )
        cmd: List[str] = [
            str(py_exe),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-deps",
        ]
        if no_build_isolation:
            cmd.append("--no-build-isolation")
        for target in targets:
            cmd.extend(["-e", target])

        proc = _run_subprocess(cmd)
        if proc.returncode != 0:
            raise PackageBackendError(
                f"pip editable install failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}",
                command=cmd,
                returncode=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
            )
        return SyncResult(
            success=True,
            backend_kind=self.kind,
            hash_enforced=False,
            lock_mode="editable-no-deps",
            command=tuple(cmd),
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )


def sync_two_phase(
    backend: PackageBackend,
    venv_path: Path,
    lock_file: Path,
    *,
    editable_projects: Sequence[Path] = (),
    index: Optional[IndexSpec] = None,
    require_hashes: bool = True,
    only_binary_all: bool = False,
) -> Tuple[SyncResult, Optional[SyncResult]]:
    """Execute the two-phase hash-checking split: hashed lockfile first, editable local installs second."""
    phase1 = backend.sync_lock(
        venv_path,
        lock_file,
        index=index,
        require_hashes=require_hashes,
        only_binary_all=only_binary_all,
    )
    if not editable_projects:
        return phase1, None
    phase2 = backend.install_editable_no_deps(venv_path, editable_projects, no_build_isolation=True)
    return phase1, phase2


def _extract_locked_packages(lock_content: str) -> List[str]:
    pkgs: List[str] = []
    for raw_line in lock_content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("--"):
            continue
        cleaned = line.rstrip("\\").strip()
        if cleaned:
            pkgs.append(cleaned)
    return pkgs


def last_uv_probe_warning() -> Optional[str]:
    """Return the warning from the most recent failed ``uv`` execution probe, if any."""
    return _LAST_UV_PROBE_WARNING


def probe_uv_binary(
    uv_bin: Path, *, timeout_s: float = _DEFAULT_UV_PROBE_TIMEOUT_S
) -> Tuple[Optional[Path], Optional[str], Optional[str]]:
    """Actively execute ``<uv_bin> --version`` to verify the binary is runnable.

    Returns ``(path, version, warning)``. On execution failure (including Windows
    AppLocker/WDAC ``WinError 1260`` / ``PermissionError`` or non-zero exit code),
    returns ``(None, None, warning)``.
    """
    target = Path(uv_bin)
    try:
        proc = _run_subprocess([str(target), "--version"], timeout=timeout_s)
    except (PermissionError, OSError, subprocess.SubprocessError) as exc:
        warning = (
            f"Discovered uv binary '{target}' failed execution probe ({exc}); "
            "falling back to PipBackend."
        )
        return None, None, warning

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        suffix = f": {detail}" if detail else ""
        warning = (
            f"Discovered uv binary '{target}' exited with code {proc.returncode} during "
            f"execution probe{suffix}; falling back to PipBackend."
        )
        return None, None, warning

    ver = (proc.stdout or proc.stderr).strip()
    if ver and ver.lower().startswith("uv "):
        ver = ver.split(None, 1)[1].strip()
    return target, (ver or None), None


def discover_package_backend_with_warning(
    *,
    prefer_backend: Optional[str] = None,
    cache_dir: Optional[Path] = None,
    python_exe: Optional[Path] = None,
    probe_timeout_s: float = _DEFAULT_UV_PROBE_TIMEOUT_S,
) -> Tuple[PackageBackend, Optional[str]]:
    """Resolve the active ``PackageBackend`` plus any ``uv`` execution-probe warning."""
    global _LAST_UV_PROBE_WARNING

    pref = (prefer_backend or "").strip().lower()
    if pref == "pip":
        _LAST_UV_PROBE_WARNING = None
        return PipBackend(python_exe=python_exe), None

    uv_bin = discover_uv_binary()
    if uv_bin is not None:
        probed_path, _version, warning = probe_uv_binary(uv_bin, timeout_s=probe_timeout_s)
        if probed_path is not None:
            _LAST_UV_PROBE_WARNING = None
            return UvBackend(probed_path, cache_dir=cache_dir), None
        _LAST_UV_PROBE_WARNING = warning
        if pref == "uv":
            raise PackageBackendError(
                warning or f"Requested backend 'uv' failed execution probe at '{uv_bin}'."
            )
        _LOG.warning("%s", warning)
        return PipBackend(python_exe=python_exe, probe_warning=warning), warning

    _LAST_UV_PROBE_WARNING = None
    if pref == "uv":
        raise PackageBackendError("Requested backend 'uv', but no uv binary was discovered.")

    _LOG.warning(
        "uv binary not found via AURASPROUT_UV_PATH, AURASEED_UV_PATH, shared AuraCore tools, "
        "venv Scripts/bin, or PATH; falling back to PipBackend."
    )
    return PipBackend(python_exe=python_exe), None


def discover_package_backend(
    *,
    prefer_backend: Optional[str] = None,
    cache_dir: Optional[Path] = None,
    python_exe: Optional[Path] = None,
    probe_timeout_s: float = _DEFAULT_UV_PROBE_TIMEOUT_S,
) -> PackageBackend:
    """Resolve the active ``PackageBackend`` (probed ``UvBackend``, else logged ``PipBackend``)."""
    backend, _warning = discover_package_backend_with_warning(
        prefer_backend=prefer_backend,
        cache_dir=cache_dir,
        python_exe=python_exe,
        probe_timeout_s=probe_timeout_s,
    )
    return backend
