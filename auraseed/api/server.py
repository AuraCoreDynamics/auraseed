"""
AuraSeed HTTP/REST API Server.
Zero external runtime dependencies (Python standard library only).
Complies with the independent, version-controlled OpenAPI specification.
"""

import json
import logging
import os
import shutil
import tarfile
import urllib.parse
import uuid
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from typing import Any, Callable, Dict, List, Optional

from auraseed import __version__
from auraseed.api.mcp import AuraSeedMcpServer
from auraseed.grid.detector import detect_grid
from auraseed.mvenv.generations import ProfileLockBusyError
from auraseed.mvenv.manager import MvenvManager
from auraseed.mvenv.models import MvenvCreateRequest
from auraseed.provision.backend import PackageBackendError

_LOG = logging.getLogger(__name__)
MAX_REQUEST_BODY_BYTES = 256 * 1024 * 1024


def _allowed_loopback_origin(origin: Optional[str], host_header: Optional[str]) -> Optional[str]:
    if not origin:
        return None
    parsed = urllib.parse.urlparse(origin)
    hostname = (parsed.hostname or "").lower()
    if hostname in ("127.0.0.1", "localhost", "::1") and parsed.scheme in ("http", "https"):
        return origin
    if host_header and parsed.netloc == host_header:
        return origin
    return None


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    mvenv_manager: MvenvManager
    mcp_server: AuraSeedMcpServer
    repoint_callback: Optional[Callable[[List[str], str], List[str]]] = None


class AuraSeedApiHandler(BaseHTTPRequestHandler):
    """
    Zero-dependency HTTP/REST API request handler for AuraSeed discovery and mvenv operations.
    """

    server_version = f"AuraSeed-API/{__version__}"

    @property
    def manager(self) -> MvenvManager:
        srv = self.server
        if not isinstance(srv, ThreadedHTTPServer):
            raise RuntimeError("Invalid server instance for AuraSeedApiHandler")
        return srv.mvenv_manager

    @property
    def repoint_callback(self) -> Optional[Callable[[List[str], str], List[str]]]:
        return getattr(self.server, "repoint_callback", None)

    def _send_cors_headers(self) -> None:
        origin = _allowed_loopback_origin(self.headers.get("Origin"), self.headers.get("Host"))
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers", "Content-Type, Authorization, X-Mvenv-Name"
        )

    def _send_json(self, status_code: int, data: Any) -> None:
        payload = json.dumps(data, indent=2).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(payload)

    def _send_error(self, status_code: int, message: str) -> None:
        self._send_json(status_code, {"error": message, "status": "error", "code": status_code})

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._send_cors_headers()
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/")
        query = urllib.parse.parse_qs(parsed.query)

        # Health probe
        if path == "/health" or path == "":
            grid_info = detect_grid()
            self._send_json(
                200,
                {
                    "status": "ok",
                    "service": "auraseed",
                    "version": __version__,
                    "is_grid_connected": grid_info.is_on_grid if grid_info else False,
                    "node_id": grid_info.node_id if grid_info else None,
                    "mvenv_root": str(self.manager.root_path),
                    "mvenv_count": len(self.manager.list_venvs()),
                },
            )
            return

        # Independent OpenAPI specification artifacts
        if path in ("/openapi.json", "/api/v1/openapi.json"):
            spec_file = Path(__file__).resolve().parent.parent / "openapi.json"
            if spec_file.exists():
                payload = spec_file.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self._send_cors_headers()
                self.end_headers()
                self.wfile.write(payload)
                return
            self._send_error(404, "openapi.json artifact not found.")
            return

        if path in ("/openapi.yaml", "/api/v1/openapi.yaml"):
            spec_file = Path(__file__).resolve().parent.parent / "openapi.yaml"
            if spec_file.exists():
                payload = spec_file.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/yaml; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self._send_cors_headers()
                self.end_headers()
                self.wfile.write(payload)
                return
            self._send_error(404, "openapi.yaml artifact not found.")
            return

        # Discovery of host runtimes
        if path == "/api/v1/discovery":
            adapter = query.get("adapter", ["all"])[0]
            probe = query.get("probe", ["false"])[0].lower() in ("1", "true", "yes")
            use_cache_vals = query.get("cache") or query.get("use_cache") or ["true"]
            use_cache = use_cache_vals[0].lower() not in ("0", "false", "no")
            try:
                envs = self.manager.discover_interpreters(
                    adapter=adapter,
                    probe_capabilities=probe,
                    use_cache=use_cache,
                )
            except Exception as exc:
                _LOG.warning("Discovery failed for adapter %s: %s", adapter, exc)
                if (adapter or "all").strip().lower() == "all":
                    envs = [self.manager._discover_best_interpreter()]
                else:
                    envs = []
            discovered: List[Dict[str, Any]] = []
            for e in envs:
                item: Dict[str, Any] = {
                    "id": e.id,
                    "name": e.name,
                    "executable": str(e.executable),
                    "version": e.version,
                    "source_type": e.source_type,
                    "site_packages": [str(p) for p in e.site_packages],
                    "metadata": dict(e.metadata or {}),
                }
                if e.capabilities is not None:
                    item["capabilities"] = e.capabilities.to_dict()
                discovered.append(item)
            self._send_json(200, {"interpreters": discovered})
            return

        # List all mvenvs
        if path == "/api/v1/mvenv":
            records = [r.to_dict() for r in self.manager.list_venvs()]
            self._send_json(200, {"mvenvs": records, "total": len(records)})
            return

        # Runtime diagnostics: GET /api/v1/mvenvs/diagnostics (matched before /api/v1/mvenvs/{name}/...)
        if path == "/api/v1/mvenvs/diagnostics":
            offline_param: Optional[bool] = None
            raw_offline = query.get("offline")
            if raw_offline:
                val = raw_offline[0].strip().lower()
                if val in ("1", "true", "yes"):
                    offline_param = True
                elif val in ("0", "false", "no"):
                    offline_param = False
            try:
                snap = self.manager.get_runtime_diagnostics(offline=offline_param)
                self._send_json(200, snap.to_dict())
            except Exception as ex:
                self._send_error(500, f"Failed to collect runtime diagnostics: {ex}")
            return

        # Profile generation ledger: GET /api/v1/mvenvs/{name}/generations
        if path.startswith("/api/v1/mvenvs/"):
            raw_parts = path[len("/api/v1/mvenvs/") :].split("/")
            parts = [urllib.parse.unquote(p) for p in raw_parts]
            if len(parts) == 2 and parts[0] and parts[1] == "generations":
                name = parts[0]
                try:
                    reg = self.manager.list_generations(name)
                except ValueError as ex:
                    self._send_error(400, f"Invalid profile name: {ex}")
                    return
                if reg is None:
                    self._send_error(404, f"Generation registry not found for profile '{name}'.")
                    return
                self._send_json(200, reg.to_dict())
                return
            self._send_error(404, f"Endpoint not found: {path}")
            return

        # Single mvenv inspection: /api/v1/mvenv/{name}
        if path.startswith("/api/v1/mvenv/"):
            raw_parts = path[len("/api/v1/mvenv/") :].split("/")
            parts = [urllib.parse.unquote(p) for p in raw_parts]
            name = parts[0]

            if len(parts) == 1:
                rec = self.manager.get_venv(name)
                if not rec:
                    self._send_error(404, f"Managed environment '{name}' not found.")
                    return
                self._send_json(200, rec.to_dict())
                return

            # Verification: /api/v1/mvenv/{name}/verify
            if len(parts) == 2 and parts[1] == "verify":
                if not self.manager.get_venv(name):
                    self._send_error(404, f"Managed environment '{name}' not found.")
                    return
                res = self.manager.verify_venv(name)
                self._send_json(200 if res.get("valid") else 400, res)
                return

            # Provenance: /api/v1/mvenv/{name}/provenance
            if len(parts) == 2 and parts[1] == "provenance":
                if not self.manager.get_venv(name):
                    self._send_error(404, f"Managed environment '{name}' not found.")
                    return
                try:
                    prov = self.manager.get_mvenv_provenance(name)
                    self._send_json(200, prov.to_dict() if hasattr(prov, "to_dict") else prov)
                except Exception as ex:
                    self._send_error(500, f"Failed to inspect provenance: {ex}")
                return

            # Download bundle: /api/v1/mvenv/{name}/bundle
            if len(parts) == 2 and parts[1] == "bundle":
                rec = self.manager.get_venv(name)
                if not rec:
                    self._send_error(404, f"Managed environment '{name}' not found.")
                    return
                try:
                    bundle_file = self.manager.export_bundle(name)
                    file_size = os.path.getsize(bundle_file)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/gzip")
                    self.send_header(
                        "Content-Disposition", f'attachment; filename="{bundle_file.name}"'
                    )
                    self.send_header("Content-Length", str(file_size))
                    self._send_cors_headers()
                    self.end_headers()
                    with open(bundle_file, "rb") as f:
                        shutil.copyfileobj(f, self.wfile)
                    return
                except Exception as ex:
                    self._send_error(500, f"Failed to export bundle: {ex}")
                    return

        self._send_error(404, f"Endpoint not found: {path}")

    def _read_request_body(self) -> Optional[bytes]:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            content_length = int(raw_len)
        except ValueError:
            self._send_error(400, f"Invalid Content-Length header: {raw_len!r}")
            return None
        if content_length < 0:
            self._send_error(400, "Negative Content-Length is not permitted.")
            return None
        if content_length > MAX_REQUEST_BODY_BYTES:
            self._send_error(413, f"Request body exceeds limit ({MAX_REQUEST_BODY_BYTES} bytes).")
            return None
        return self.rfile.read(content_length) if content_length > 0 else b""

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/")

        body_bytes = self._read_request_body()
        if body_bytes is None:
            return

        # Streamable HTTP MCP endpoint: POST /mcp
        if path in ("/mcp", "/api/v1/mcp"):
            try:
                msg = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
            except (UnicodeDecodeError, json.JSONDecodeError) as e:
                self._send_json(
                    400,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {e}"},
                    },
                )
                return

            mcp_srv = getattr(self.server, "mcp_server", None) or AuraSeedMcpServer(self.manager)
            if isinstance(msg, list):
                responses = []
                for item in msg:
                    r = mcp_srv.handle_message(item)
                    if r is not None:
                        responses.append(r)
                if not responses:
                    self.send_response(202)
                    self._send_cors_headers()
                    self.end_headers()
                    return
                self._send_json(200, responses)
                return

            resp = mcp_srv.handle_message(msg)
            if resp is None:
                self.send_response(202)
                self._send_cors_headers()
                self.end_headers()
                return
            self._send_json(200, resp)
            return

        # Create new mvenv: POST /api/v1/mvenv
        if path == "/api/v1/mvenv":
            try:
                data = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_error(400, "Invalid JSON body.")
                return
            if not isinstance(data, dict):
                self._send_error(400, "Request body must be a JSON object.")
                return

            name = data.get("name")
            if not name:
                self._send_error(400, "Missing required field 'name'.")
                return

            raw_pkgs = data.get("packages")
            if raw_pkgs is not None:
                if not isinstance(raw_pkgs, list) or any(
                    not isinstance(p, str) or p.strip().startswith("-") for p in raw_pkgs
                ):
                    self._send_error(
                        400,
                        "Invalid 'packages': must be a list of package specifiers without leading '-' flags.",
                    )
                    return

            req = MvenvCreateRequest(
                name=name,
                base_python=data.get("base_python") or data.get("basePython"),
                packages=raw_pkgs,
                requirements_file=data.get("requirements_file") or data.get("requirementsFile"),
                sovereign=data.get("sovereign", True),
                force=data.get("force", False),
                target_dir=data.get("target_dir") or data.get("targetDir"),
                tags=data.get("tags"),
                python_spec=data.get("python_spec") or data.get("pythonSpec"),
                adapter=data.get("adapter", "all"),
            )

            try:
                rec = self.manager.create_venv(req)
                self._send_json(201, rec.to_dict())
            except FileExistsError as ex:
                self._send_error(409, f"Managed environment already exists: {ex}")
            except (ValueError, FileNotFoundError) as ex:
                self._send_error(400, f"Invalid mvenv create request: {ex}")
            except Exception as ex:
                self._send_error(500, f"Failed to create mvenv: {ex}")
            return

        # Merge mvenvs: POST /api/v1/mvenv/merge
        if path == "/api/v1/mvenv/merge":
            try:
                data = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_error(400, "Invalid JSON body.")
                return

            sources = data.get("sources", [])
            target = data.get("target")
            if not sources or not target:
                self._send_error(400, "Missing required fields 'sources' or 'target'.")
                return

            delete_sources = bool(
                data.get("delete_sources")
                if "delete_sources" in data
                else data.get("deleteSources", False)
            )
            repoint_apps = bool(
                data.get("repoint_apps")
                if "repoint_apps" in data
                else data.get("repointApps", True)
            )

            try:
                res = self.manager.merge_venvs(
                    source_names=sources,
                    target_name=target,
                    delete_sources=delete_sources,
                    repoint_apps=repoint_apps,
                    repoint_callback=self.repoint_callback,
                )
                self._send_json(200, res)
            except KeyError as ex:
                self._send_error(404, f"Source mvenv not found: {ex}")
            except ValueError as ex:
                self._send_error(400, f"Invalid merge request: {ex}")
            except Exception as ex:
                self._send_error(500, f"Failed to merge mvenvs: {ex}")
            return

        # Upload / import bundle: POST /api/v1/mvenv/bundle
        if path == "/api/v1/mvenv/bundle":
            target_name = self.headers.get("X-Mvenv-Name")
            temp_bundle = (
                self.manager.root_path / f".tmp_upload_{os.getpid()}_{uuid.uuid4().hex[:8]}.tar.gz"
            )
            try:
                with open(temp_bundle, "wb") as f:
                    f.write(body_bytes)
                rec = self.manager.import_bundle(temp_bundle, target_name=target_name, force=True)
                self._send_json(201, rec.to_dict())
            except FileExistsError as ex:
                self._send_error(409, f"Target mvenv already exists: {ex}")
            except (ValueError, tarfile.TarError, EOFError) as ex:
                self._send_error(400, f"Invalid bundle upload: {ex}")
            except Exception as ex:
                self._send_error(500, f"Failed to import bundle: {ex}")
            finally:
                if temp_bundle.exists():
                    try:
                        os.remove(temp_bundle)
                    except OSError as cleanup_ex:
                        _LOG.warning(
                            "Failed to remove temporary bundle %s: %s", temp_bundle, cleanup_ex
                        )
            return

        # GC all or named profile: POST /api/v1/mvenvs/gc (matched before /api/v1/mvenvs/{name}/...)
        if path == "/api/v1/mvenvs/gc":
            try:
                data = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_error(400, "Invalid JSON body.")
                return
            if not isinstance(data, dict):
                self._send_error(400, "Request body must be a JSON object.")
                return

            profile_name = data.get("profile_name")
            if profile_name is None:
                profile_name = data.get("name")
            if profile_name is not None and not isinstance(profile_name, str):
                self._send_error(400, "Invalid 'profile_name': must be a string or null.")
                return

            retain_retired = data.get("retain_retired_count")
            if retain_retired is not None and (
                isinstance(retain_retired, bool)
                or not isinstance(retain_retired, int)
                or retain_retired < 0
            ):
                self._send_error(
                    400, "Invalid 'retain_retired_count': must be a non-negative integer."
                )
                return

            blocking = bool(data.get("blocking", False))
            try:
                results = self.manager.gc_generations(
                    profile_name,
                    retain_retired_count=retain_retired,
                    blocking=blocking,
                )
                self._send_json(200, {"results": [asdict(r) for r in results]})
            except ValueError as ex:
                self._send_error(400, f"Invalid GC request: {ex}")
            except Exception as ex:
                self._send_error(500, f"Failed to run GC: {ex}")
            return

        # Generational profile operations: POST /api/v1/mvenvs/{name}/{rollback|gc}
        if path.startswith("/api/v1/mvenvs/"):
            raw_parts = path[len("/api/v1/mvenvs/") :].split("/")
            parts = [urllib.parse.unquote(p) for p in raw_parts]
            if len(parts) != 2 or not parts[0] or parts[1] not in ("rollback", "gc"):
                self._send_error(404, f"Endpoint not found: {path}")
                return
            name, action = parts[0], parts[1]

            try:
                data = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_error(400, "Invalid JSON body.")
                return
            if not isinstance(data, dict):
                self._send_error(400, "Request body must be a JSON object.")
                return

            if action == "gc":
                retain_retired = data.get("retain_retired_count")
                if retain_retired is not None and (
                    isinstance(retain_retired, bool)
                    or not isinstance(retain_retired, int)
                    or retain_retired < 0
                ):
                    self._send_error(
                        400, "Invalid 'retain_retired_count': must be a non-negative integer."
                    )
                    return
                blocking = bool(data.get("blocking", False))
                try:
                    results = self.manager.gc_generations(
                        name,
                        retain_retired_count=retain_retired,
                        blocking=blocking,
                    )
                    self._send_json(200, {"results": [asdict(r) for r in results]})
                except ValueError as ex:
                    self._send_error(400, f"Invalid GC request: {ex}")
                except Exception as ex:
                    self._send_error(500, f"Failed to run GC: {ex}")
                return

            target_gen = data.get("target_generation_id")
            if target_gen is not None and not isinstance(target_gen, str):
                self._send_error(400, "Invalid 'target_generation_id': must be a string or null.")
                return
            smoke_imports = data.get("smoke_imports") or []
            if not isinstance(smoke_imports, list) or any(
                not isinstance(m, str) for m in smoke_imports
            ):
                self._send_error(400, "Invalid 'smoke_imports': must be a list of module names.")
                return
            try:
                res = self.manager.rollback_generation(
                    name,
                    target_generation_id=target_gen,
                    smoke_imports=smoke_imports,
                )
                self._send_json(
                    200,
                    {
                        "profile_name": res.profile_name,
                        "generation": res.generation.to_dict(),
                        "python_path": res.python_path,
                        "action": res.action,
                        "lock_sha256": res.lock_sha256,
                        "hash_enforced": bool(res.hash_enforced),
                        "lock_mode": res.lock_mode,
                        "warnings": list(res.warnings),
                        "gc_result": asdict(res.gc_result) if res.gc_result is not None else None,
                    },
                )
            except FileNotFoundError as ex:
                self._send_error(404, str(ex))
            except ProfileLockBusyError as ex:
                self._send_error(409, str(ex))
            except (ValueError, PackageBackendError) as ex:
                self._send_error(400, f"Invalid rollback request: {ex}")
            except Exception as ex:
                self._send_error(500, f"Failed to rollback profile '{name}': {ex}")
            return

        # Install packages: POST /api/v1/mvenv/{name}/install
        if path.startswith("/api/v1/mvenv/") and path.endswith("/install"):
            raw_parts = path[len("/api/v1/mvenv/") :].split("/")
            parts = [urllib.parse.unquote(p) for p in raw_parts]
            if len(parts) != 2 or parts[1] != "install":
                self._send_error(404, f"Endpoint not found: {path}")
                return
            name = parts[0]

            try:
                data = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_error(400, "Invalid JSON body.")
                return
            if not isinstance(data, dict):
                self._send_error(400, "Request body must be a JSON object.")
                return

            packages = data.get("packages", [])
            requirements = data.get("requirements")
            upgrade = bool(data.get("upgrade", False))
            if not isinstance(packages, list) or any(
                not isinstance(p, str) or p.strip().startswith("-") for p in packages
            ):
                self._send_error(
                    400,
                    "Invalid 'packages': must be a list of package requirement strings without CLI flags.",
                )
                return
            if requirements is not None:
                if not isinstance(requirements, str) or not Path(requirements).is_file():
                    self._send_error(
                        400, f"Requirements file not found or invalid: {requirements!r}"
                    )
                    return

            try:
                if requirements:
                    rec = self.manager.install_requirements(name, requirements)
                else:
                    rec = self.manager.install_packages(name, packages, upgrade=upgrade)
                self._send_json(200, rec.to_dict())
            except KeyError as ex:
                self._send_error(404, str(ex))
            except (ValueError, FileNotFoundError) as ex:
                self._send_error(400, f"Invalid install request: {ex}")
            except Exception as ex:
                self._send_error(500, f"Failed to install packages: {ex}")
            return

        self._send_error(404, f"Endpoint not found: {path}")

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/")

        # Delete mvenv: DELETE /api/v1/mvenv/{name}
        if path.startswith("/api/v1/mvenv/"):
            raw_parts = path[len("/api/v1/mvenv/") :].split("/")
            parts = [urllib.parse.unquote(p) for p in raw_parts]
            if len(parts) != 1 or not parts[0]:
                self._send_error(404, f"Endpoint not found: {path}")
                return
            name = parts[0]
            deleted = self.manager.delete_venv(name)
            if deleted:
                self._send_json(200, {"success": True, "message": f"Mvenv '{name}' deleted."})
            else:
                self._send_error(404, f"Mvenv '{name}' not found.")
            return

        self._send_error(404, f"Endpoint not found: {path}")

    def log_message(self, format: str, *args: Any) -> None:
        if os.environ.get("AURASEED_DEBUG") == "1":
            super().log_message(format, *args)


try:
    from auragrid import auragrid_service, auragrid_method
except ImportError:

    def auragrid_service(name: str = "", description: str = ""):
        def deco(cls):
            cls._service_name = name
            cls._service_description = description
            return cls

        return deco

    def auragrid_method(name: str = ""):
        def deco(fn):
            fn._method_name = name
            return fn

        return deco


@auragrid_service(
    name="AuraSeed",
    description="Managed virtual environment (mvenv) creation, isolation, and pruning",
)
class AuraSeedMasService:
    """AuraGrid MAS for managing virtual environments natively without standalone HTTP server."""

    def __init__(self, manager: Optional[MvenvManager] = None) -> None:
        self.manager = manager or MvenvManager()

    @auragrid_method(name="ListMenvs")
    def list_mvenvs(self) -> dict:
        venvs = self.manager.list_venvs()
        return {"mvenvs": [r.to_dict() for r in venvs], "count": len(venvs)}

    @auragrid_method(name="GetHealth")
    def get_health(self) -> dict:
        return {
            "status": "Healthy",
            "service": "AuraSeed",
            "root_path": str(self.manager.root_path),
        }

    @auragrid_method(name="PruneStale")
    def prune_stale(self, hours: float = 24.0) -> dict:
        pruned = self.manager.prune_stale(hours) if hasattr(self.manager, "prune_stale") else []
        return {"pruned": pruned, "count": len(pruned)}


def create_api_server(
    host: Optional[str] = None,
    port: Optional[int] = None,
    manager: Optional[MvenvManager] = None,
    repoint_callback: Optional[Callable[[List[str], str], List[str]]] = None,
) -> ThreadedHTTPServer:
    bind_host = host or os.environ.get("AURASEED_BIND_HOST", "127.0.0.1")
    bind_port = int(port if port is not None else os.environ.get("AURASEED_PORT", "7099"))
    m = manager or MvenvManager()
    server = ThreadedHTTPServer((bind_host, bind_port), AuraSeedApiHandler)
    server.mvenv_manager = m
    server.mcp_server = AuraSeedMcpServer(m)
    server.repoint_callback = repoint_callback
    return server


def run_api_server(
    host: Optional[str] = None,
    port: Optional[int] = None,
    manager: Optional[MvenvManager] = None,
    repoint_callback: Optional[Callable[[List[str], str], List[str]]] = None,
) -> None:
    server = create_api_server(
        host=host, port=port, manager=manager, repoint_callback=repoint_callback
    )
    bind_host, actual_port = server.server_address[:2]
    print(f"[AuraSeed API] Listening on http://{bind_host}:{actual_port}/")
    print(f"[AuraSeed API] Mvenv root: {server.mvenv_manager.root_path}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[AuraSeed API] Shutting down.")
    finally:
        server.server_close()
