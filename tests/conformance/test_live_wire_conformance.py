"""Mock-free live-wire conformance suite for AuraSeed v1.3.0 (Rule 11/20).

Exercises real HTTP/1.1 ThreadingHTTPServer, real CLI subprocess (--json), real
PipBackend offline wheelhouse builds, real generational registry/GC, and exact
Contract 4.1/4.2/4.3 + OpenAPI 1.3.0 key parity with zero mocks.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from auraseed import __version__
from auraseed.api.server import create_api_server
from auraseed.mvenv.manager import MvenvManager
from auraseed.provision.backend import PipBackend


def _build_wheel(out_dir: Path, pkg_name: str, version: str, code: str) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    dist = pkg_name.replace("-", "_")
    whl = out_dir / f"{dist}-{version}-py3-none-any.whl"
    info = f"{dist}-{version}.dist-info"
    files = {
        f"{dist}/__init__.py": code.encode("utf-8"),
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {pkg_name}\nVersion: {version}\n".encode(
            "utf-8"
        ),
        f"{info}/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: conformance\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ).encode("utf-8"),
    }
    records = []
    with zipfile.ZipFile(whl, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, data in files.items():
            zf.writestr(rel, data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            records.append(f"{rel},sha256={digest},{len(data)}")
        records.append(f"{info}/RECORD,,")
        zf.writestr(f"{info}/RECORD", ("\n".join(records) + "\n").encode("utf-8"))
    return whl


def _http_json(url: str, *, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_live_wire_conformance_cli_http_openapi_and_version(tmp_path: Path) -> None:
    assert __version__ == "1.3.0"
    repo_root = Path(__file__).resolve().parent.parent.parent
    openapi = json.loads((repo_root / "auraseed" / "openapi.json").read_text(encoding="utf-8"))
    assert openapi["info"]["version"] == "1.3.0"

    mvenv_root = tmp_path / "mvenvs"
    wheelhouse = tmp_path / "wheelhouse"
    _build_wheel(wheelhouse, "live-conf-pkg", "1.0.0", "CONF = 'ok'\n")

    env = os.environ.copy()
    env["AURASEED_MVENV_ROOT"] = str(mvenv_root)
    env["PYTHONPATH"] = str(repo_root)

    # 1. Live CLI build-gen + diagnostics --json
    build_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "auraseed",
            "mvenv",
            "build-gen",
            "conf-prof",
            "--req",
            "live-conf-pkg==1.0.0",
            "--app",
            "conf-app",
            "--smoke-import",
            "live_conf_pkg",
            "--wheelhouse",
            str(wheelhouse),
            "--offline",
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    build_payload = json.loads(build_proc.stdout)
    assert build_payload["action"] == "created"
    assert build_payload["hash_enforced"] is True
    assert len(build_payload["lock_sha256"]) == 64

    diag_proc = subprocess.run(
        [sys.executable, "-m", "auraseed", "mvenv", "diagnostics", "--offline", "--json"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    cli_diag = json.loads(diag_proc.stdout)
    assert cli_diag["backend_kind"] in {"uv", "pip"}
    assert "cache_same_volume" in cli_diag
    assert cli_diag["profiles"][0]["profile_name"] == "conf-prof"

    # 2. Live HTTP/1.1 API server matching OpenAPI schema keys
    mgr = MvenvManager(root_path=mvenv_root, backend=PipBackend(python_exe=Path(sys.executable)))
    server = create_api_server(host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        st_diag, http_diag = _http_json(f"{base_url}/api/v1/mvenvs/diagnostics?offline=true")
        assert st_diag == 200
        expected_diag_keys = set(
            openapi["components"]["schemas"]["RuntimeDiagnosticsSnapshot"]["properties"].keys()
        )
        assert expected_diag_keys.issubset(http_diag.keys())
        assert set(cli_diag.keys()) == set(http_diag.keys())

        st_gens, gens_payload = _http_json(f"{base_url}/api/v1/mvenvs/conf-prof/generations")
        assert st_gens == 200
        assert gens_payload["schema_version"] == 1
        assert gens_payload["active_generation_id"] == build_payload["generation"]["generation_id"]

        # Regression test for /api/v1/mvenv/{name}/provenance (dict return must not call .to_dict())
        st_prov, prov_payload = _http_json(f"{base_url}/api/v1/mvenv/conf-prof/provenance")
        assert st_prov == 200, prov_payload
        expected_prov_keys = {
            "mvenv_name",
            "mvenv_path",
            "python_path",
            "python_version",
            "sovereign",
            "package_count",
            "packages",
            "provenance_digest",
            "generated_at",
        }
        assert expected_prov_keys.issubset(prov_payload.keys())
        assert prov_payload["mvenv_name"] == "conf-prof"
        assert prov_payload["provenance_digest"].startswith("sha256:")
        assert isinstance(prov_payload["packages"], list)
        assert prov_payload["package_count"] >= 1
        assert "live-conf-pkg" in [p["name"].lower() for p in prov_payload["packages"]]
        assert prov_payload["package_count"] == len(prov_payload["packages"])

        st_gc, gc_payload = _http_json(
            f"{base_url}/api/v1/mvenvs/gc", method="POST", body={"blocking": False}
        )
        assert st_gc == 200
        assert "results" in gc_payload
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)
