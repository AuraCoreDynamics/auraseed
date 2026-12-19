"""Tests for 3-tier IndexResolver, gateway beacon discovery, runtime diagnostics, and provisioners."""

from __future__ import annotations

import json
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Dict, Iterator, Optional, Tuple
from unittest.mock import patch

import pytest

from auraseed.grid.detector import GridContext, detect_grid
from auraseed.mvenv.models import ProfileDiagnosticsSummary
from auraseed.provision.backend import BackendVersionInfo, IndexSpec
from auraseed.provision.index import PrivateIndexProvisioner
from auraseed.provision.resolver import (
    DEFAULT_UPSTREAM_INDEX,
    GatewayBeacon,
    IndexResolver,
    gateway_beacon_path,
    read_gateway_beacon,
    runtime_diagnostics,
)
from auraseed.provision.wheelhouse import WheelhouseProvisioner


RouteHandler = Callable[[str], Tuple[int, str, bytes]]


@contextmanager
def _http_server(
    handler: RouteHandler,
) -> Iterator[Tuple[str, list[str]]]:
    """Spin up a real HTTP/1.1 ThreadingHTTPServer on 127.0.0.1:0 with explicit Content-Length."""
    requests: list[str] = []
    lock = threading.Lock()

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802
            with lock:
                requests.append(self.path)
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
        yield f"http://127.0.0.1:{port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _write_beacon(path: Path, payload: Dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _clear_resolver_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "AURAGRID_WHEELHOUSE_URL",
        "AURASPROUT_WHEELHOUSE_DIR",
        "AURASEED_WHEELHOUSE_DIR",
        "AURASPROUT_INDEX_URL",
        "AURASEED_INDEX_URL",
        "AURASPROUT_OFFLINE",
        "AURASEED_OFFLINE",
    ):
        monkeypatch.delenv(var, raising=False)


class _StubBackend:
    def __init__(self, kind: str, path: Optional[str], version: Optional[str]) -> None:
        self.kind = kind
        self.executable_path = Path(path) if path is not None else None
        self._info = BackendVersionInfo(kind=kind, path=path, version=version)

    def version_info(self) -> BackendVersionInfo:
        return self._info


def test_read_gateway_beacon_validation(tmp_path: Path) -> None:
    valid = _write_beacon(
        tmp_path / "valid.json",
        {
            "schema_version": 1,
            "simple_index_url": "http://127.0.0.1:9000/simple",
            "health_url": "http://127.0.0.1:9000/health",
            "cell_id": "cell-alpha",
            "pid": 1234,
        },
    )
    beacon = read_gateway_beacon(valid)
    assert beacon == GatewayBeacon(
        schema_version=1,
        simple_index_url="http://127.0.0.1:9000/simple",
        health_url="http://127.0.0.1:9000/health",
        cell_id="cell-alpha",
        pid=1234,
    )

    bad_cases = [
        {"schema_version": 2, "simple_index_url": "http://127.0.0.1:9000/simple"},
        {"schema_version": True, "simple_index_url": "http://127.0.0.1:9000/simple"},
        {"schema_version": "1", "simple_index_url": "http://127.0.0.1:9000/simple"},
        {"schema_version": 1, "simple_index_url": "   "},
        {"schema_version": 1},
    ]
    for idx, payload in enumerate(bad_cases):
        p = _write_beacon(tmp_path / f"bad-{idx}.json", payload)
        assert read_gateway_beacon(p) is None

    broken = tmp_path / "broken.json"
    broken.write_text("{not-json", encoding="utf-8")
    assert read_gateway_beacon(broken) is None
    assert read_gateway_beacon(tmp_path / "missing.json") is None


def test_valid_gateway_health_matching_cell_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_resolver_env(monkeypatch)

    def _handle(path: str) -> Tuple[int, str, bytes]:
        if path == "/health":
            return (
                200,
                "application/json",
                json.dumps({"status": "ok", "cell_id": "cell-01"}).encode("utf-8"),
            )
        return 404, "text/plain", b"not found"

    with _http_server(_handle) as (base_url, requests):
        beacon = _write_beacon(
            tmp_path / "gateway.json",
            {
                "schema_version": 1,
                "simple_index_url": f"{base_url}/simple",
                "health_url": f"{base_url}/health",
                "cell_id": "cell-01",
                "pid": 42,
            },
        )
        resolver = IndexResolver(beacon_path=beacon, offline=True)
        resolved = resolver.resolve()
        assert resolved.source == "grid_gateway"
        assert resolved.index_url == f"{base_url}/simple"
        assert resolved.find_links is None
        assert resolved.offline is False
        assert resolved.cell_id == "cell-01"
        assert resolved.warnings == ()
        assert requests == ["/health"]

        spec = resolved.to_index_spec(only_binary_all=True)
        assert spec == IndexSpec(
            source="grid_gateway",
            index_url=f"{base_url}/simple",
            find_links=None,
            offline=False,
            only_binary_all=True,
        )


def test_valid_gateway_health_without_cell_id_requires_health_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_resolver_env(monkeypatch)

    def _handle_healthy(path: str) -> Tuple[int, str, bytes]:
        if path == "/health":
            return 200, "application/json", json.dumps({"status": "ready"}).encode("utf-8")
        return 404, "text/plain", b"missing"

    with _http_server(_handle_healthy) as (base_url, _reqs):
        beacon = _write_beacon(
            tmp_path / "gateway.json",
            {
                "schema_version": 1,
                "simple_index_url": f"{base_url}/simple",
                "health_url": f"{base_url}/health",
            },
        )
        resolved = IndexResolver(beacon_path=beacon).resolve()
        assert resolved.source == "grid_gateway"


def test_stale_gateway_wrong_cell_id_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_resolver_env(monkeypatch)
    wheelhouse = tmp_path / "wheels"
    wheelhouse.mkdir()

    def _handle(path: str) -> Tuple[int, str, bytes]:
        if path == "/health":
            return (
                200,
                "application/json",
                json.dumps({"status": "ok", "cell_id": "other-cell"}).encode("utf-8"),
            )
        # Even if a reused port serves HTML on /simple, wrong cell_id must reject immediately.
        return 200, "text/html; charset=utf-8", b"<html><body>unrelated</body></html>"

    with _http_server(_handle) as (base_url, requests):
        beacon = _write_beacon(
            tmp_path / "gateway.json",
            {
                "schema_version": 1,
                "simple_index_url": f"{base_url}/simple",
                "health_url": f"{base_url}/health",
                "cell_id": "expected-cell",
            },
        )
        resolver = IndexResolver(local_wheelhouse=wheelhouse, beacon_path=beacon)
        resolved = resolver.resolve()
        assert resolved.source == "local_wheelhouse"
        assert resolved.find_links == wheelhouse.resolve()
        assert resolved.warnings
        assert requests == ["/health"]

        # Without a wheelhouse, it falls through cleanly to Tier 3 upstream_index.
        resolver_upstream = IndexResolver(beacon_path=beacon)
        resolved_upstream = resolver_upstream.resolve()
        assert resolved_upstream.source == "upstream_index"
        assert resolved_upstream.index_url == DEFAULT_UPSTREAM_INDEX


@pytest.mark.parametrize(
    "content_type",
    [
        "application/json",
        "text/plain; charset=utf-8",
        "application/json; note=text/html",
    ],
)
def test_non_pep503_simple_index_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_type: str
) -> None:
    _clear_resolver_env(monkeypatch)

    def _handle(_path: str) -> Tuple[int, str, bytes]:
        return 200, content_type, b'{"hello": "world"}'

    with _http_server(_handle) as (base_url, _requests):
        beacon = _write_beacon(
            tmp_path / "gateway.json",
            {
                "schema_version": 1,
                "simple_index_url": f"{base_url}/simple",
            },
        )
        resolved = IndexResolver(beacon_path=beacon).resolve()
        assert resolved.source == "upstream_index"
        assert resolved.warnings


@pytest.mark.parametrize(
    "content_type",
    [
        "text/html; charset=utf-8",
        "application/vnd.pypi.simple.v1+html",
    ],
)
def test_valid_pep503_simple_index_without_health_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_type: str
) -> None:
    _clear_resolver_env(monkeypatch)

    def _handle(path: str) -> Tuple[int, str, bytes]:
        if path == "/simple":
            return 200, content_type, b"<!DOCTYPE html><html></html>"
        return 404, "text/plain", b"not found"

    with _http_server(_handle) as (base_url, _requests):
        beacon = _write_beacon(
            tmp_path / "gateway.json",
            {
                "schema_version": 1,
                "simple_index_url": f"{base_url}/simple",
            },
        )
        resolved = IndexResolver(beacon_path=beacon).resolve()
        assert resolved.source == "grid_gateway"
        assert resolved.index_url == f"{base_url}/simple"


def test_env_wheelhouse_url_uses_pep503_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_resolver_env(monkeypatch)
    beacon = _write_beacon(
        tmp_path / "gateway.json",
        {"schema_version": 1, "simple_index_url": "http://127.0.0.1:1/unused"},
    )

    def _handle_bad(_path: str) -> Tuple[int, str, bytes]:
        return 200, "text/plain", b"not an index"

    with _http_server(_handle_bad) as (base_url, requests):
        monkeypatch.setenv("AURAGRID_WHEELHOUSE_URL", f"{base_url}/simple")
        resolver = IndexResolver(beacon_path=beacon)
        resolved = resolver.resolve()
        assert resolved.source == "upstream_index"
        assert len(requests) == 1

        # Negative cache prevents a second probe unless force_probe=True.
        resolved2 = resolver.resolve()
        assert resolved2.source == "upstream_index"
        assert len(requests) == 1

        resolved3 = resolver.resolve(force_probe=True)
        assert resolved3.source == "upstream_index"
        assert len(requests) == 2

    def _handle_good(_path: str) -> Tuple[int, str, bytes]:
        return 200, "application/vnd.pypi.simple.v1+html", b"<html></html>"

    with _http_server(_handle_good) as (base_url, requests):
        monkeypatch.setenv("AURAGRID_WHEELHOUSE_URL", f"{base_url}/simple")
        resolver = IndexResolver(beacon_path=beacon)
        resolved = resolver.resolve()
        assert resolved.source == "grid_gateway"
        assert resolved.index_url == f"{base_url}/simple"
        assert requests == ["/simple"]


def test_unreachable_gateway_negative_probe_ttl_fast_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_resolver_env(monkeypatch)
    port = _unused_loopback_port()
    beacon = _write_beacon(
        tmp_path / "gateway.json",
        {
            "schema_version": 1,
            "simple_index_url": f"http://127.0.0.1:{port}/simple",
        },
    )
    resolver = IndexResolver(beacon_path=beacon, negative_ttl_s=30.0)

    first = resolver.resolve()
    assert first.source == "upstream_index"
    assert first.warnings

    start = time.perf_counter()
    second = resolver.resolve()
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    assert second.source == "upstream_index"
    assert any("negative-probe cache" in w for w in second.warnings)
    assert elapsed_ms < 5.0

    resolver.clear_negative_cache()
    with patch("auraseed.provision.resolver._probe_gateway_candidate") as mock_probe:
        mock_probe.return_value = (False, "forced re-probe")
        resolver.resolve()
        mock_probe.assert_called_once()


def test_env_precedence_and_offline_enforcement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_resolver_env(monkeypatch)
    missing_beacon = tmp_path / "no-gateway.json"

    # AURASPROUT_OFFLINE=0 overrides AURASEED_OFFLINE=1.
    monkeypatch.setenv("AURASEED_OFFLINE", "1")
    monkeypatch.setenv("AURASPROUT_OFFLINE", "0")
    monkeypatch.setenv("AURASEED_INDEX_URL", "https://seed.example/simple")
    monkeypatch.setenv("AURASPROUT_INDEX_URL", "https://sprout.example/simple")
    resolved = IndexResolver(beacon_path=missing_beacon).resolve()
    assert resolved.source == "upstream_index"
    assert resolved.index_url == "https://sprout.example/simple"
    assert resolved.offline is False

    # AURASPROUT_WHEELHOUSE_DIR overrides AURASEED_WHEELHOUSE_DIR.
    wh_seed = tmp_path / "wh-seed"
    wh_sprout = tmp_path / "wh-sprout"
    wh_seed.mkdir()
    wh_sprout.mkdir()
    monkeypatch.setenv("AURASEED_WHEELHOUSE_DIR", str(wh_seed))
    monkeypatch.setenv("AURASPROUT_WHEELHOUSE_DIR", str(wh_sprout))
    resolved_wh = IndexResolver(beacon_path=missing_beacon, offline=True).resolve()
    assert resolved_wh.source == "local_wheelhouse"
    assert resolved_wh.find_links == wh_sprout.resolve()
    assert resolved_wh.offline is True

    # Offline with no Tier 1 and no Tier 2 fails fast with explicit message.
    monkeypatch.delenv("AURASEED_WHEELHOUSE_DIR", raising=False)
    monkeypatch.delenv("AURASPROUT_WHEELHOUSE_DIR", raising=False)
    with pytest.raises(RuntimeError, match="Offline mode"):
        IndexResolver(beacon_path=missing_beacon, offline=True).resolve()


def test_runtime_diagnostics_contract_keys_and_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_resolver_env(monkeypatch)
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
    missing_beacon = tmp_path / "no-gateway.json"

    backend = _StubBackend(kind="pip", path="/usr/bin/python", version="24.0")
    profiles = [
        ProfileDiagnosticsSummary(
            profile_name="legacy",
            active_generation_id="gen-1",
            hash_enforced=False,
            lock_mode="pip-unpinned",
        )
    ]

    with patch("auraseed.provision.resolver.check_same_volume", return_value=False):
        snap = runtime_diagnostics(
            tmp_path / "mvenvs",
            resolver=IndexResolver(beacon_path=missing_beacon, offline=True),
            backend=backend,
            profiles=profiles,
        )

    payload = snap.to_dict()
    assert set(payload.keys()) == {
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
    assert payload["backend_kind"] == "pip"
    assert payload["cache_same_volume"] is False
    assert payload["active_index_source"] == "local_wheelhouse"
    assert payload["active_index_url"] is None
    joined = "\n".join(payload["warnings"])
    assert "pip" in joined
    assert "different volume" in joined
    assert "pip-unpinned" in joined
    assert "Offline mode" in joined


def test_detect_grid_reads_gateway_beacon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "AURAGRID_NODE_ID",
        "AURA_NODE_ID",
        "AURAGRID_MANAGEMENT_PORT",
        "AURA_MANAGEMENT_PORT",
        "AURAGRID_PROXY_PORT",
        "AURA_PROXY_PORT",
        "AURAGRID_CELL_ID",
        "AURA_CELL_ID",
        "AURAGRID_MVENV_ROOT",
        "AURA_MVENV_ROOT",
    ):
        monkeypatch.delenv(var, raising=False)

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    beacon_file = gateway_beacon_path()
    _write_beacon(
        beacon_file,
        {
            "schema_version": 1,
            "simple_index_url": "http://127.0.0.1:8123/simple",
            "health_url": "http://127.0.0.1:8123/health",
            "cell_id": "beacon-cell",
            "pid": 999,
        },
    )

    ctx = detect_grid()
    assert isinstance(ctx, GridContext)
    assert ctx.is_on_grid is True
    assert ctx.cell_id == "beacon-cell"
    assert ctx.config_source == str(beacon_file)
    assert ctx.gateway_index_url == "http://127.0.0.1:8123/simple"
    assert ctx.gateway_health_url == "http://127.0.0.1:8123/health"


def test_wheelhouse_and_private_index_provisioners_backward_compatible(tmp_path: Path) -> None:
    venv_path = tmp_path / "venv"
    wh_path = tmp_path / "wheelhouse"

    wh = WheelhouseProvisioner(wh_path)
    assert wh.to_index_spec(only_binary_all=True) == IndexSpec(
        source="local_wheelhouse",
        index_url=None,
        find_links=wh_path,
        offline=True,
        only_binary_all=True,
    )
    with patch("auraseed.provision.wheelhouse.subprocess.run") as mock_run:
        mock_run.return_value = subprocess.CompletedProcess([], 0, "", "")
        wh.install_packages(venv_path, ["pkg-a", "pkg-b"])
        cmd = mock_run.call_args.args[0]
        assert "--no-index" in cmd
        assert f"--find-links={wh_path}" in cmd
        assert cmd[-2:] == ["pkg-a", "pkg-b"]

    idx = PrivateIndexProvisioner(
        "https://mirror.example/simple",
        trusted_host="mirror.example",
        cert="/etc/ssl/corp.pem",
    )
    assert idx.to_index_spec() == IndexSpec(
        source="upstream_index",
        index_url="https://mirror.example/simple",
        find_links=None,
        offline=False,
        trusted_hosts=("mirror.example",),
        cert="/etc/ssl/corp.pem",
        only_binary_all=False,
    )
    with patch("auraseed.provision.index.subprocess.run") as mock_run:
        mock_run.return_value = subprocess.CompletedProcess([], 0, "", "")
        idx.install_packages(venv_path, ["pkg-c"])
        cmd = mock_run.call_args.args[0]
        assert "--index-url=https://mirror.example/simple" in cmd
        assert "--trusted-host" in cmd
        assert "mirror.example" in cmd
        assert "--cert" in cmd
        assert "/etc/ssl/corp.pem" in cmd
        assert cmd[-1] == "pkg-c"
