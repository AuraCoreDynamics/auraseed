"""3-tier package index resolver, gateway beacon probe, and runtime diagnostics.

Strictly stdlib-only so ``auraseed`` keeps ``dependencies = []``.
Env-var precedence follows the frozen contract: ``AURASPROUT_*`` always overrides ``AURASEED_*``.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from auraseed.mvenv.models import ProfileDiagnosticsSummary, RuntimeDiagnosticsSnapshot
from auraseed.provision.backend import (
    IndexSpec,
    PackageBackend,
    check_same_volume,
    default_auracore_data_dir,
    default_uv_cache_dir,
    discover_package_backend_with_warning,
    resolve_offline_mode,
)

_LOG = logging.getLogger(__name__)

DEFAULT_UPSTREAM_INDEX = "https://pypi.org/simple"
DEFAULT_CONNECT_TIMEOUT_S = 0.100
DEFAULT_TOTAL_TIMEOUT_S = 0.250
DEFAULT_NEGATIVE_TTL_S = 30.0

_PEP503_MEDIA_TYPES = frozenset({"text/html", "application/vnd.pypi.simple.v1+html"})
_HEALTH_OK_VALUES = frozenset({"ok", "healthy", "ready"})
_HEALTH_ABSENT_STATUSES = frozenset({404, 405, 501})
_MAX_PROBE_BODY_BYTES = 65536


def gateway_beacon_path() -> Path:
    """Return the shared host AuraGrid gateway beacon path (Contract 4.1)."""
    return default_auracore_data_dir() / "runtime" / "gateway.json"


@dataclass(frozen=True)
class GatewayBeacon:
    """Validated ``runtime/gateway.json`` discovery beacon (Contract 4.1)."""

    schema_version: int
    simple_index_url: str
    health_url: Optional[str] = None
    cell_id: Optional[str] = None
    pid: Optional[int] = None


def read_gateway_beacon(path: Optional[Path] = None) -> Optional[GatewayBeacon]:
    """Safely read and validate a ``gateway.json`` beacon file.

    Requires ``schema_version == 1`` and a non-empty ``simple_index_url``.
    """
    target = Path(path) if path is not None else gateway_beacon_path()
    if not target.is_file():
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        _LOG.debug("Ignoring unreadable gateway beacon %s: %s", target, exc)
        return None

    if not isinstance(raw, dict):
        return None

    schema_version = raw.get("schema_version")
    if isinstance(schema_version, bool) or not isinstance(schema_version, int):
        return None
    if schema_version != 1:
        return None

    raw_index_url = raw.get("simple_index_url")
    if not isinstance(raw_index_url, str) or not raw_index_url.strip():
        return None
    simple_index_url = raw_index_url.strip()

    raw_health_url = raw.get("health_url")
    health_url = (
        raw_health_url.strip()
        if isinstance(raw_health_url, str) and raw_health_url.strip()
        else None
    )

    raw_cell_id = raw.get("cell_id")
    cell_id = raw_cell_id.strip() if isinstance(raw_cell_id, str) and raw_cell_id.strip() else None

    raw_pid = raw.get("pid")
    pid = raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None

    return GatewayBeacon(
        schema_version=schema_version,
        simple_index_url=simple_index_url,
        health_url=health_url,
        cell_id=cell_id,
        pid=pid,
    )


@dataclass(frozen=True)
class ResolvedIndex:
    """Resolved package index tier returned by ``IndexResolver.resolve()``."""

    source: str
    index_url: Optional[str] = None
    find_links: Optional[Path] = None
    offline: bool = False
    cell_id: Optional[str] = None
    warnings: Tuple[str, ...] = ()

    def to_index_spec(self, only_binary_all: bool = False) -> IndexSpec:
        """Convert this resolved index tier into a ``PackageBackend`` ``IndexSpec``."""
        return IndexSpec(
            source=self.source,
            index_url=self.index_url,
            find_links=self.find_links,
            offline=self.offline,
            only_binary_all=only_binary_all,
        )


def _url_origin(url: str) -> Optional[Tuple[str, str, int]]:
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return None
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        return None
    return (scheme, parsed.hostname.lower(), port)


def _is_pep503_content_type(content_type: str) -> bool:
    media_type = content_type.split(";", 1)[0].strip().lower()
    return media_type in _PEP503_MEDIA_TYPES


def _http_get(
    url: str,
    *,
    connect_timeout_s: float,
    deadline: float,
    max_bytes: int = _MAX_PROBE_BODY_BYTES,
) -> Tuple[Optional[int], str, bytes, bool]:
    """Perform a fast-fail HTTP(S) GET bounded by ``connect_timeout_s`` and ``deadline``."""
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return None, "", b"", True

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None, "", b"", True

    host = parsed.hostname
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        return None, "", b"", True

    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    conn_timeout = max(0.01, min(connect_timeout_s, remaining))
    conn_cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(host, port, timeout=conn_timeout)
    try:
        try:
            conn.connect()
        except (OSError, http.client.HTTPException):
            return None, "", b"", True

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, "", b"", True
        if conn.sock is not None:
            conn.sock.settimeout(max(0.01, remaining))

        conn.request("GET", path, headers={"Accept": "*/*", "Connection": "close"})
        resp = conn.getresponse()
        status = int(resp.status)
        content_type = resp.getheader("Content-Type") or ""

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return status, content_type, b"", True
        if conn.sock is not None:
            conn.sock.settimeout(max(0.01, remaining))
        body = resp.read(max_bytes)
        return status, content_type, body, False
    except (OSError, http.client.HTTPException, ValueError):
        return None, "", b"", True
    finally:
        try:
            conn.close()
        except OSError:
            pass


def _validate_health_body(body: bytes, expected_cell_id: Optional[str]) -> bool:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(payload, dict):
        return False

    if expected_cell_id is not None:
        if payload.get("cell_id") != expected_cell_id:
            return False
        if payload.get("healthy") is False:
            return False
        if "status" in payload:
            raw_status = payload.get("status")
            if isinstance(raw_status, str) and raw_status.strip().lower() not in _HEALTH_OK_VALUES:
                return False
        return True

    if payload.get("healthy") is True:
        return True
    raw_status = payload.get("status")
    return isinstance(raw_status, str) and raw_status.strip().lower() in _HEALTH_OK_VALUES


def _probe_gateway_candidate(
    beacon: GatewayBeacon,
    *,
    connect_timeout_s: float,
    total_timeout_s: float,
) -> Tuple[bool, str]:
    """Validate a gateway candidate without trusting a bare TCP connect."""
    deadline = time.monotonic() + max(0.01, total_timeout_s)
    index_origin = _url_origin(beacon.simple_index_url)
    if index_origin is None:
        return False, f"Invalid gateway simple_index_url '{beacon.simple_index_url}'"

    if beacon.health_url:
        health_origin = _url_origin(beacon.health_url)
        if health_origin is not None:
            status, _ctype, body, conn_failed = _http_get(
                beacon.health_url,
                connect_timeout_s=connect_timeout_s,
                deadline=deadline,
            )
            if status == 200:
                if _validate_health_body(body, beacon.cell_id):
                    return True, ""
                return (
                    False,
                    f"Gateway health probe failed identity/status validation at '{beacon.health_url}'",
                )
            if conn_failed:
                if health_origin == index_origin:
                    return (
                        False,
                        f"Gateway health endpoint '{beacon.health_url}' unreachable",
                    )
            elif status is not None and status not in _HEALTH_ABSENT_STATUSES:
                return (
                    False,
                    f"Gateway health endpoint '{beacon.health_url}' returned HTTP {status}",
                )

    if deadline - time.monotonic() <= 0:
        return False, f"Gateway probe timed out before checking '{beacon.simple_index_url}'"

    status, content_type, _body, conn_failed = _http_get(
        beacon.simple_index_url,
        connect_timeout_s=connect_timeout_s,
        deadline=deadline,
        max_bytes=1024,
    )
    if conn_failed or status != 200:
        detail = "unreachable" if conn_failed else f"HTTP {status}"
        return False, f"Gateway simple index '{beacon.simple_index_url}' {detail}"
    if not _is_pep503_content_type(content_type):
        return (
            False,
            f"Gateway simple index '{beacon.simple_index_url}' returned non-PEP503 "
            f"Content-Type '{content_type}'",
        )
    return True, ""


def _resolve_wheelhouse_dir(explicit: Optional[Path]) -> Optional[Path]:
    candidates: List[Path] = []
    if explicit is not None:
        candidates.append(Path(explicit))
    for env_var in ("AURASPROUT_WHEELHOUSE_DIR", "AURASEED_WHEELHOUSE_DIR"):
        raw = os.environ.get(env_var)
        if raw and raw.strip():
            candidates.append(Path(raw.strip()))
    for candidate in candidates:
        if candidate.is_dir():
            return candidate.resolve()
    return None


def _resolve_upstream_url(explicit: Optional[str]) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    for env_var in ("AURASPROUT_INDEX_URL", "AURASEED_INDEX_URL"):
        raw = os.environ.get(env_var)
        if raw and raw.strip():
            return raw.strip()
    return DEFAULT_UPSTREAM_INDEX


class IndexResolver:
    """3-tier package index resolver: ``grid_gateway`` > ``local_wheelhouse`` > ``upstream_index``."""

    def __init__(
        self,
        local_wheelhouse: Optional[Path] = None,
        upstream_index_url: Optional[str] = None,
        beacon_path: Optional[Path] = None,
        offline: Optional[bool] = None,
        connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
        total_timeout_s: float = DEFAULT_TOTAL_TIMEOUT_S,
        negative_ttl_s: float = DEFAULT_NEGATIVE_TTL_S,
    ) -> None:
        self.local_wheelhouse = Path(local_wheelhouse) if local_wheelhouse is not None else None
        self.upstream_index_url = upstream_index_url
        self.beacon_path = Path(beacon_path) if beacon_path is not None else None
        self.offline = offline
        self.connect_timeout_s = float(connect_timeout_s)
        self.total_timeout_s = float(total_timeout_s)
        self.negative_ttl_s = float(negative_ttl_s)
        self._negative_cache: Dict[Tuple[str, str, str, str], float] = {}
        self._cache_lock = threading.Lock()

    def clear_negative_cache(self) -> None:
        """Clear all cached negative gateway probe entries."""
        with self._cache_lock:
            self._negative_cache.clear()

    def _grid_gateway_candidate(self) -> Optional[Tuple[str, GatewayBeacon]]:
        env_url = os.environ.get("AURAGRID_WHEELHOUSE_URL")
        if env_url and env_url.strip():
            return (
                "env",
                GatewayBeacon(schema_version=1, simple_index_url=env_url.strip()),
            )
        beacon = read_gateway_beacon(self.beacon_path)
        if beacon is not None:
            return ("beacon", beacon)
        return None

    def _probe_with_cache(
        self,
        origin: str,
        beacon: GatewayBeacon,
        *,
        force_probe: bool,
    ) -> Tuple[bool, Optional[str]]:
        cache_key = (
            origin,
            beacon.simple_index_url,
            beacon.health_url or "",
            beacon.cell_id or "",
        )
        now = time.monotonic()
        if not force_probe:
            with self._cache_lock:
                expires_at = self._negative_cache.get(cache_key)
                if expires_at is not None:
                    if now < expires_at:
                        return (
                            False,
                            f"Grid gateway '{beacon.simple_index_url}' skipped "
                            "(negative-probe cache active); falling back.",
                        )
                    self._negative_cache.pop(cache_key, None)

        ok, reason = _probe_gateway_candidate(
            beacon,
            connect_timeout_s=self.connect_timeout_s,
            total_timeout_s=self.total_timeout_s,
        )
        with self._cache_lock:
            if ok:
                self._negative_cache.pop(cache_key, None)
            else:
                self._negative_cache[cache_key] = time.monotonic() + self.negative_ttl_s
        if ok:
            return True, None
        return False, f"{reason}; falling back."

    def resolve(
        self,
        *,
        force_probe: bool = False,
        offline: Optional[bool] = None,
    ) -> ResolvedIndex:
        """Resolve the highest-priority usable package index tier."""
        effective_offline = resolve_offline_mode(offline if offline is not None else self.offline)
        warnings: List[str] = []

        # Tier 1: grid_gateway (allowed even when offline=True because it is cell-local).
        candidate = self._grid_gateway_candidate()
        if candidate is not None:
            origin, beacon = candidate
            ok, warn = self._probe_with_cache(origin, beacon, force_probe=force_probe)
            if ok:
                return ResolvedIndex(
                    source="grid_gateway",
                    index_url=beacon.simple_index_url,
                    find_links=None,
                    offline=False,
                    cell_id=beacon.cell_id,
                    warnings=(),
                )
            if warn:
                warnings.append(warn)

        # Tier 2: local_wheelhouse
        wheelhouse_dir = _resolve_wheelhouse_dir(self.local_wheelhouse)
        if wheelhouse_dir is not None:
            return ResolvedIndex(
                source="local_wheelhouse",
                index_url=None,
                find_links=wheelhouse_dir,
                offline=True,
                cell_id=None,
                warnings=tuple(warnings),
            )

        # Tier 3: upstream_index (strictly disabled under offline mode).
        if effective_offline:
            detail = f" ({'; '.join(warnings)})" if warnings else ""
            raise RuntimeError(
                "Offline mode is enabled; upstream_index is disabled and neither a reachable "
                f"grid_gateway nor an existing local_wheelhouse is available{detail}."
            )

        upstream_url = _resolve_upstream_url(self.upstream_index_url)
        return ResolvedIndex(
            source="upstream_index",
            index_url=upstream_url,
            find_links=None,
            offline=False,
            cell_id=None,
            warnings=tuple(warnings),
        )


def runtime_diagnostics(
    mvenv_root: Path,
    *,
    resolver: Optional[IndexResolver] = None,
    backend: Optional[PackageBackend] = None,
    profiles: Optional[Sequence[ProfileDiagnosticsSummary]] = None,
    offline: Optional[bool] = None,
    backend_warning: Optional[str] = None,
) -> RuntimeDiagnosticsSnapshot:
    """Build a Contract 4.3 ``RuntimeDiagnosticsSnapshot`` for ``mvenv_root``."""
    probe_warning: Optional[str] = backend_warning
    if backend is not None:
        active_backend = backend
        if probe_warning is None:
            cand_warning = getattr(active_backend, "probe_warning", None)
            if isinstance(cand_warning, str) and cand_warning.strip():
                probe_warning = cand_warning
    else:
        active_backend, discovered_warning = discover_package_backend_with_warning()
        if probe_warning is None:
            probe_warning = discovered_warning

    ver_info = active_backend.version_info()

    uv_cache_dir = str(default_uv_cache_dir())
    cache_same_volume = check_same_volume(Path(uv_cache_dir), Path(mvenv_root))

    warnings: List[str] = []
    if probe_warning:
        warnings.append(probe_warning)
    if ver_info.kind == "pip":
        warnings.append("Using fallback 'pip' package backend; 'uv' binary is not active.")
    if not cache_same_volume:
        warnings.append(
            f"uv cache directory '{uv_cache_dir}' is on a different volume than mvenv root "
            f"'{mvenv_root}'; hardlink deduplication is disabled."
        )

    active_resolver = resolver if resolver is not None else IndexResolver(offline=offline)
    try:
        resolved = active_resolver.resolve(offline=offline)
        active_index_source = resolved.source
        active_index_url = resolved.index_url
        warnings.extend(resolved.warnings)
    except RuntimeError as exc:
        active_index_source = "local_wheelhouse"
        active_index_url = None
        warnings.append(str(exc))

    profile_list = list(profiles) if profiles is not None else []
    for prof in profile_list:
        if not prof.hash_enforced or prof.lock_mode == "pip-unpinned":
            warnings.append(
                f"Profile '{prof.profile_name}' is not hash-enforced "
                f"(lock_mode='{prof.lock_mode}', "
                f"hash_enforced={str(prof.hash_enforced).lower()})."
            )

    return RuntimeDiagnosticsSnapshot(
        backend_kind=ver_info.kind,
        backend_path=ver_info.path,
        backend_version=ver_info.version,
        uv_cache_dir=uv_cache_dir,
        cache_same_volume=cache_same_volume,
        active_index_source=active_index_source,
        active_index_url=active_index_url,
        warnings=warnings,
        profiles=profile_list,
    )
