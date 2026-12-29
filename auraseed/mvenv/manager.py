import io
import json
import logging
import os
import re
import sys
import shutil
import tarfile
import hashlib
import platform
import subprocess
import uuid
from pathlib import Path
from typing import Callable, Dict, Any, List, Optional, Sequence
from datetime import datetime, timezone

from auraseed._win32 import windowless_creationflags
from auraseed.models import DiscoveredEnvironment
from auraseed.discovery.manager import DiscoveryManager
from auraseed.discovery.os.windows import WindowsDiscoverer
from auraseed.discovery.os.linux import LinuxDiscoverer
from auraseed.discovery.os.macos import MacOSDiscoverer
from auraseed.discovery.adapters.arcpro import ArcProDiscoverer
from auraseed.discovery.adapters.qgis import QgisDiscoverer
from auraseed.discovery.adapters.toolchains import ToolchainDiscoverer
from auraseed.discovery.adapters.embedded import EmbeddedAppDiscoverer
from auraseed.governance.rules import (
    CapabilityScoreStrategy,
    LatestVersionStrategy,
    VersionSpecStrategy,
)
from auraseed.seed.sovereign import SovereignVenvEngine
from auraseed.seed.isolation import HostIsolationEngine
from auraseed.seed.artifacts import generate_launchers
from auraseed.registry.manager import RegistryManager
from auraseed.mvenv.models import (
    GenerationRecord,
    MvenvRecord,
    MvenvCreateRequest,
    MvenvBundleMetadata,
    MvenvProvenance,
    ProfileDiagnosticsSummary,
    ProfileGenerationRegistry,
    RuntimeDiagnosticsSnapshot,
)
from auraseed.mvenv.catalog import MvenvCatalog
from auraseed.mvenv.generations import (
    GcResult,
    GenerationBuildResult,
    GenerationalMvenvEngine,
    OnRelinkCallback,
)
from auraseed.provision.backend import (
    IndexSpec,
    PackageBackend,
    discover_package_backend_with_warning,
)
from auraseed.provision.resolver import IndexResolver, runtime_diagnostics

_LOG = logging.getLogger(__name__)


class MvenvManager:
    """
    First-class Managed Virtual Environment (mvenv) Engine and Catalog Manager.
    Works standalone or as an integrated service within AuraGrid.
    """

    def __init__(
        self,
        root_path: Optional[Path] = None,
        backend: Optional[PackageBackend] = None,
        index_resolver: Optional[IndexResolver] = None,
        retain_retired_count: int = 1,
    ):
        self.root_path = self._resolve_root_path(root_path)
        self.catalog = MvenvCatalog(self.root_path)
        self._backend: Optional[PackageBackend] = backend
        self._backend_warning: Optional[str] = None
        self._index_resolver: Optional[IndexResolver] = index_resolver
        self.retain_retired_count: int = max(0, int(retain_retired_count))

    def _get_backend(self) -> PackageBackend:
        if self._backend is None:
            self._backend, self._backend_warning = discover_package_backend_with_warning()
        return self._backend

    def _get_index_resolver(self) -> IndexResolver:
        if self._index_resolver is None:
            self._index_resolver = IndexResolver()
        return self._index_resolver

    def _get_generational_engine(self) -> GenerationalMvenvEngine:
        return GenerationalMvenvEngine(
            self.root_path,
            self._get_backend(),
            retain_retired_count=self.retain_retired_count,
        )

    def _sync_catalog_record(self, profile_name: str) -> None:
        profile_dir = (self.root_path / profile_name).resolve()
        rec = self.catalog._load_record_from_dir(profile_name, profile_dir)
        if rec is not None:
            self.catalog.save_record(rec)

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
        base_python: Optional[str | Path] = None,
        require_hashes: bool = True,
        only_binary_all: bool = False,
        on_relink: Optional[OnRelinkCallback] = None,
        retain_retired_count: Optional[int] = None,
        run_gc: bool = True,
        offline: Optional[bool] = None,
    ) -> GenerationBuildResult:
        """Build, verify, smoke-test, and transactionally promote a profile generation."""
        effective_index = index
        if effective_index is None:
            resolved_index = self._get_index_resolver().resolve(offline=offline)
            effective_index = resolved_index.to_index_spec(only_binary_all=only_binary_all)

        resolved_base: Optional[Path] = None
        if base_python is not None:
            base_candidate = Path(base_python)
            if not base_candidate.exists():
                raise FileNotFoundError(f"Base Python executable not found: {base_python}")
            resolved_base = self._resolve_base_python_exe(base_candidate)

        result = self._get_generational_engine().build_generation(
            profile_name,
            requirements=requirements,
            apps=apps,
            constraints=constraints,
            editable_projects=editable_projects,
            smoke_imports=smoke_imports,
            index=effective_index,
            precompiled_lock_file=precompiled_lock_file,
            base_python=resolved_base,
            require_hashes=require_hashes,
            only_binary_all=only_binary_all,
            on_relink=on_relink,
            retain_retired_count=retain_retired_count,
            run_gc=run_gc,
        )
        self._sync_catalog_record(profile_name)
        return result

    def promote_generation(
        self,
        profile_name: str,
        generation_id: str,
        *,
        on_relink: Optional[OnRelinkCallback] = None,
    ) -> GenerationRecord:
        """Promote an existing verified or retired generation and update the catalog."""
        record = self._get_generational_engine().promote_generation(
            profile_name,
            generation_id,
            on_relink=on_relink,
        )
        self._sync_catalog_record(profile_name)
        return record

    def rollback_generation(
        self,
        profile_name: str,
        target_generation_id: Optional[str] = None,
        *,
        smoke_imports: Sequence[str] = (),
        on_relink: Optional[OnRelinkCallback] = None,
    ) -> GenerationBuildResult:
        """Roll back a profile to a retired generation and update the catalog."""
        result = self._get_generational_engine().rollback_generation(
            profile_name,
            target_generation_id=target_generation_id,
            smoke_imports=smoke_imports,
            on_relink=on_relink,
        )
        self._sync_catalog_record(profile_name)
        return result

    def list_generations(self, profile_name: str) -> Optional[ProfileGenerationRegistry]:
        """Return the generational registry ledger for ``profile_name``, or ``None``."""
        return self._get_generational_engine().list_generations(profile_name)

    def gc_generations(
        self,
        profile_name: Optional[str] = None,
        *,
        retain_retired_count: Optional[int] = None,
        blocking: bool = False,
    ) -> List[GcResult]:
        """Garbage-collect stale generations for one profile or all generational profiles."""
        engine = self._get_generational_engine()
        if profile_name is not None:
            return [
                engine.gc_generations(
                    profile_name,
                    retain_retired_count=retain_retired_count,
                    blocking=blocking,
                )
            ]
        if retain_retired_count is None:
            return engine.gc_all_profiles(blocking=blocking)
        if not self.root_path.is_dir():
            return []
        results: List[GcResult] = []
        for child in sorted(self.root_path.iterdir()):
            if (
                child.is_dir()
                and not child.name.startswith(".")
                and (child / "registry.json").is_file()
            ):
                results.append(
                    engine.gc_generations(
                        child.name,
                        retain_retired_count=retain_retired_count,
                        blocking=blocking,
                    )
                )
        return results

    def get_runtime_diagnostics(
        self,
        *,
        offline: Optional[bool] = None,
        relink_drift_by_profile: Optional[Dict[str, int]] = None,
    ) -> RuntimeDiagnosticsSnapshot:
        """Build a Contract 4.3 runtime diagnostics snapshot for this MVenv root."""
        summaries: List[ProfileDiagnosticsSummary] = (
            self._get_generational_engine().list_profile_summaries()
        )
        if relink_drift_by_profile:
            for summary in summaries:
                if summary.profile_name in relink_drift_by_profile:
                    summary.relink_drift = int(relink_drift_by_profile[summary.profile_name])
        return runtime_diagnostics(
            self.root_path,
            resolver=self._get_index_resolver(),
            backend=self._get_backend(),
            profiles=summaries,
            offline=offline,
            backend_warning=self._backend_warning,
        )

    @staticmethod
    def _resolve_root_path(explicit_path: Optional[Path]) -> Path:
        if explicit_path:
            p = Path(explicit_path).resolve()
            p.mkdir(parents=True, exist_ok=True)
            return p

        # 1. Environment variable overrides
        for env_var in ("AURASEED_MVENV_ROOT", "AURAGRID_MVENV_ROOT", "AURA_MVENV_ROOT"):
            val = os.environ.get(env_var)
            if val and val.strip():
                p = Path(val.strip()).resolve()
                p.mkdir(parents=True, exist_ok=True)
                return p

        # 2. Check for active AuraGrid data directory
        grid_dir = os.environ.get("AURAGRID_DATA_DIR")
        if grid_dir and os.path.isdir(grid_dir):
            p = Path(grid_dir) / "mvenvs"
            p.mkdir(parents=True, exist_ok=True)
            return p

        # 3. OS default paths
        is_win = platform.system().lower() == "windows"
        if is_win:
            local_appdata = os.environ.get("LOCALAPPDATA")
            if local_appdata and os.path.exists(Path(local_appdata) / "AuraGrid"):
                p = Path(local_appdata) / "AuraGrid" / "mvenvs"
                p.mkdir(parents=True, exist_ok=True)
                return p
            p = Path.home() / ".auraseed" / "mvenvs"
        else:
            if os.path.exists("/var/lib/auragrid"):
                p = Path("/var/lib/auragrid/mvenvs")
                try:
                    p.mkdir(parents=True, exist_ok=True)
                    return p
                except OSError:
                    pass
            p = Path.home() / ".auraseed" / "mvenvs"

        p.mkdir(parents=True, exist_ok=True)
        return p

    def list_venvs(self) -> List[MvenvRecord]:
        return self.catalog.list_records()

    @staticmethod
    def _sanitize_name(name: str) -> str:
        if not name or name in {".", ".."} or "/" in name or "\\" in name or "\x00" in name:
            return ""
        return "".join([c if c.isalnum() or c in "-_" else "_" for c in name]).strip("_")

    def get_venv(self, name: str) -> Optional[MvenvRecord]:
        rec = self.catalog.get_record(name)
        if rec is not None:
            return rec
        safe_name = self._sanitize_name(name)
        if safe_name and safe_name != name:
            return self.catalog.get_record(safe_name)
        return None

    @staticmethod
    def _resolve_base_python_exe(python_exe: Path) -> Path:
        """Unwrap a virtual environment Python back to its underlying base interpreter."""
        cur = Path(python_exe).resolve()
        for _ in range(3):
            cfg = cur.parent.parent / "pyvenv.cfg"
            if not cfg.is_file():
                break
            try:
                cfg_lines = cfg.read_text(encoding="utf-8", errors="ignore").splitlines()
            except OSError:
                break
            cfg_map: Dict[str, str] = {}
            for line in cfg_lines:
                if "=" in line:
                    k, v = line.split("=", 1)
                    cfg_map[k.strip().lower()] = v.strip()
            candidate: Optional[Path] = None
            raw_exec = cfg_map.get("executable")
            if raw_exec:
                cand = Path(raw_exec)
                if cand.is_file():
                    candidate = cand
            if candidate is None and cfg_map.get("home"):
                home_dir = Path(cfg_map["home"])
                for name in (cur.name, "python.exe", "python3", "python"):
                    cand = home_dir / name
                    if cand.is_file():
                        candidate = cand
                        break
            if candidate is None or candidate.resolve() == cur:
                break
            cur = candidate.resolve()
        return cur

    def _current_python_env(self) -> DiscoveredEnvironment:
        cur_exe = Path(sys.executable).resolve()
        if sys.prefix != sys.base_prefix:
            base_exec = getattr(sys, "_base_executable", None)
            if base_exec and Path(base_exec).is_file():
                cur_exe = Path(base_exec).resolve()
            else:
                cur_exe = self._resolve_base_python_exe(cur_exe)
        else:
            cur_exe = self._resolve_base_python_exe(cur_exe)
        ver_str = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        bin_dirs = [cur_exe.parent]
        if (cur_exe.parent / "DLLs").exists():
            bin_dirs.append(cur_exe.parent / "DLLs")
        if (cur_exe.parent / "Library" / "bin").exists():
            bin_dirs.append(cur_exe.parent / "Library" / "bin")

        site_packages: List[Path] = []
        win_sp = cur_exe.parent / "Lib" / "site-packages"
        if win_sp.exists():
            site_packages.append(win_sp)
        posix_sp = (
            cur_exe.parent.parent
            / "lib"
            / f"python{sys.version_info.major}.{sys.version_info.minor}"
            / "site-packages"
        )
        if posix_sp.exists():
            site_packages.append(posix_sp)

        return DiscoveredEnvironment(
            id="current_python",
            name="Current Python",
            executable=cur_exe,
            version=ver_str,
            source_type="system_fallback",
            site_packages=site_packages,
            metadata={
                "parent_bin_dir": str(cur_exe.parent),
                "bin_dirs": [str(b) for b in bin_dirs],
            },
        )

    def _build_discovery_manager(self, adapter: str = "all") -> DiscoveryManager:
        manager = DiscoveryManager()
        sys_plat = platform.system().lower()
        norm_adapter = (adapter or "all").strip().lower()

        if sys_plat == "windows" and norm_adapter in ("all", "windows_registry", "system", "os"):
            manager.register_strategy(WindowsDiscoverer())
        elif sys_plat == "linux" and norm_adapter in ("all", "linux_system", "system", "os"):
            manager.register_strategy(LinuxDiscoverer())
        elif sys_plat == "darwin" and norm_adapter in ("all", "macos_system", "system", "os"):
            manager.register_strategy(MacOSDiscoverer())

        if norm_adapter in ("all", "toolchains", "toolchain_adapter"):
            manager.register_strategy(ToolchainDiscoverer())
        if norm_adapter in ("all", "embedded_apps", "embedded"):
            manager.register_strategy(EmbeddedAppDiscoverer())

        if sys_plat == "windows" and norm_adapter in ("all", "arcpro", "arcpro_adapter"):
            manager.register_strategy(ArcProDiscoverer())
        if norm_adapter in ("all", "qgis", "qgis_adapter"):
            manager.register_strategy(QgisDiscoverer())
        return manager

    def discover_interpreters(
        self,
        adapter: str = "all",
        probe_capabilities: bool = False,
        use_cache: bool = False,
        required_modules: Optional[List[str]] = None,
        required_packages: Optional[List[str]] = None,
    ) -> List[DiscoveredEnvironment]:
        """
        Discovers available host Python interpreters using AuraSeed's discovery engine.
        Supports adapter filters: all, windows_registry, linux_system, macos_system,
        toolchains, embedded_apps, arcpro, qgis.
        """
        norm_adapter = (adapter or "all").strip().lower()
        manager = self._build_discovery_manager(norm_adapter)

        results = manager.run_discovery(
            probe_capabilities=probe_capabilities,
            use_cache=use_cache,
            required_modules=required_modules,
            required_packages=required_packages,
            cache=self._discovery_cache(),
        )
        env_list = list(results.values())

        for env_item in env_list:
            ver = (env_item.version or "").strip()
            if not ver or not ver[0].isdigit() or ver.endswith(".x"):
                probed = self._query_python_version(Path(env_item.executable))
                if probed:
                    env_item.version = probed

        if norm_adapter == "all":
            cur_fallback = self._current_python_env()
            seen_exes = {str(Path(e.executable).resolve()).lower() for e in env_list}
            if str(cur_fallback.executable.resolve()).lower() not in seen_exes:
                env_list.append(cur_fallback)

        return env_list

    def discover_venvs(self, include_registry: bool = True) -> List[MvenvRecord]:
        """
        Discovers managed virtual environments in the configured catalog root,
        and optionally scans OS AuraSeed registry manifests and default user venv folders.
        """
        records: List[MvenvRecord] = list(self.list_venvs())
        seen_paths = {str(Path(r.path).resolve()).lower() for r in records if r.path}

        if not include_registry:
            return records

        sys_plat = platform.system().lower()
        candidate_reg_dirs = [Path.home() / ".auraseed"]
        if sys_plat == "windows":
            local_appdata = os.environ.get("LOCALAPPDATA")
            if local_appdata:
                candidate_reg_dirs.append(Path(local_appdata) / "auraseed")
        elif sys_plat == "darwin":
            candidate_reg_dirs.append(Path.home() / ".config" / "auraseed")
            candidate_reg_dirs.append(Path.home() / "Library" / "Application Support" / "auraseed")
        else:
            xdg_cfg = os.environ.get("XDG_CONFIG_HOME")
            candidate_reg_dirs.append(
                Path(xdg_cfg) / "auraseed" if xdg_cfg else Path.home() / ".config" / "auraseed"
            )

        for reg_dir in candidate_reg_dirs:
            try:
                manifest = RegistryManager(reg_dir).read_manifest()
                envs = manifest.get("environments", {})
                if not isinstance(envs, dict):
                    continue
                for env_name, val in envs.items():
                    if isinstance(val, str):
                        cand_dir = Path(val)
                    elif isinstance(val, dict):
                        if val.get("bootstrapped"):
                            continue
                        raw_path = val.get("path") or val.get("venv_path") or val.get("install_dir")
                        if not raw_path:
                            continue
                        cand_dir = Path(raw_path)
                    else:
                        continue

                    if not cand_dir.is_dir():
                        continue
                    if not (
                        (cand_dir / ".mvenv.json").exists() or (cand_dir / "pyvenv.cfg").exists()
                    ):
                        continue
                    resolved_str = str(cand_dir.resolve()).lower()
                    if resolved_str in seen_paths:
                        continue
                    rec = self.catalog._load_record_from_dir(env_name, cand_dir.resolve())
                    if rec is not None:
                        records.append(rec)
                        seen_paths.add(resolved_str)
            except Exception:
                continue

        # Scan standard ~/.auraseed/{mvenvs,venvs} folders as well
        for extra_root in (
            Path.home() / ".auraseed" / "mvenvs",
            Path.home() / ".auraseed" / "venvs",
        ):
            try:
                if not extra_root.exists() or extra_root.resolve() == self.root_path.resolve():
                    continue
                for child in sorted(extra_root.iterdir()):
                    if not child.is_dir() or child.name.startswith("."):
                        continue
                    if not ((child / ".mvenv.json").exists() or (child / "pyvenv.cfg").exists()):
                        continue
                    resolved_str = str(child.resolve()).lower()
                    if resolved_str in seen_paths:
                        continue
                    rec = self.catalog._load_record_from_dir(child.name, child.resolve())
                    if rec is not None:
                        records.append(rec)
                        seen_paths.add(resolved_str)
            except Exception:
                continue

        return records

    def _resolve_mvenv(self, name: str) -> MvenvRecord:
        rec = self.get_venv(name)
        if rec:
            return rec

        as_path = Path(name)
        if as_path.exists() and as_path.is_dir():
            loaded = self.catalog._load_record_from_dir(as_path.name, as_path.resolve())
            if loaded:
                return loaded

        for disc in self.discover_venvs(include_registry=True):
            if disc.name == name:
                return disc

        raise KeyError(f"Managed venv '{name}' not found.")

    def get_activation_info(self, name: str) -> Dict[str, Any]:
        """
        Returns activation script paths, binary locations, and shell commands to use an mvenv.
        """
        rec = self._resolve_mvenv(name)
        venv_dir = Path(rec.path)
        py_exe = (
            Path(rec.python_path) if rec.python_path else MvenvCatalog._find_python_exe(venv_dir)
        )
        pip_exe = Path(rec.pip_path) if rec.pip_path else MvenvCatalog._find_pip_exe(venv_dir)
        is_win = platform.system().lower() == "windows"
        scripts_dir = venv_dir / ("Scripts" if is_win else "bin")

        activate_ps1 = scripts_dir / "Activate.ps1"
        activate_bat = scripts_dir / "activate.bat"
        activate_sh = (venv_dir / "bin" / "activate") if not is_win else (scripts_dir / "activate")
        launcher = (
            (venv_dir / "auraseed-run.cmd") if is_win else (venv_dir / "bin" / "auraseed-run.sh")
        )

        if is_win:
            commands = {
                "powershell": f'& "{activate_ps1}"'
                if activate_ps1.exists()
                else f'$env:PATH = "{scripts_dir};$env:PATH"',
                "cmd": f'call "{activate_bat}"'
                if activate_bat.exists()
                else f'set "PATH={scripts_dir};%PATH%"',
                "bash": f'source "{activate_sh.as_posix()}"'
                if activate_sh.exists()
                else f'export PATH="{scripts_dir.as_posix()}:$PATH"',
                "direct_python": f'"{py_exe}"' if py_exe else "",
            }
        else:
            commands = {
                "bash": f'. "{activate_sh}"'
                if activate_sh.exists()
                else f'export PATH="{scripts_dir}:$PATH"',
                "powershell": f'& "{activate_ps1}"'
                if activate_ps1.exists()
                else f'$env:PATH = "{scripts_dir}:$env:PATH"',
                "direct_python": f'"{py_exe}"' if py_exe else "",
            }

        return {
            "name": rec.name,
            "venv_path": str(venv_dir),
            "python_path": str(py_exe) if py_exe else "",
            "pip_path": str(pip_exe) if pip_exe else "",
            "scripts_dir": str(scripts_dir),
            "activate_scripts": {
                "powershell": str(activate_ps1) if activate_ps1.exists() else None,
                "cmd": str(activate_bat) if activate_bat.exists() else None,
                "bash": str(activate_sh) if activate_sh.exists() else None,
            },
            "launcher": str(launcher) if launcher.exists() else None,
            "commands": commands,
        }

    def run_in_venv(
        self,
        name: str,
        command: Optional[List[str]] = None,
        python_args: Optional[List[str]] = None,
        cwd: Optional[str] = None,
        extra_env: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = 300,
    ) -> Dict[str, Any]:
        """
        Executes a command or Python script inside the managed virtual environment
        with VIRTUAL_ENV and PATH isolated to that environment.
        """
        rec = self._resolve_mvenv(name)
        venv_dir = Path(rec.path)
        py_exe = (
            Path(rec.python_path) if rec.python_path else MvenvCatalog._find_python_exe(venv_dir)
        )
        if not py_exe or not py_exe.exists():
            raise FileNotFoundError(
                f"Python executable not found for mvenv '{name}' at '{rec.python_path}'."
            )

        is_win = platform.system().lower() == "windows"
        scripts_dir = venv_dir / ("Scripts" if is_win else "bin")

        if command and python_args:
            raise ValueError("Provide either 'command' or 'python_args', not both.")

        if python_args is not None:
            exec_cmd = [str(py_exe)] + [str(a) for a in python_args]
        elif command:
            cmd_list = [str(c) for c in command]
            prog = cmd_list[0]
            prog_lower = prog.lower()
            if prog_lower in ("python", "python3", "python.exe", "python3.exe"):
                resolved_prog = str(py_exe)
            elif prog_lower in ("pip", "pip3", "pip.exe"):
                if rec.pip_path and Path(rec.pip_path).exists():
                    resolved_prog = str(rec.pip_path)
                else:
                    local_pip = MvenvCatalog._find_pip_exe(venv_dir)
                    if local_pip and local_pip.exists():
                        resolved_prog = str(local_pip)
                    else:
                        uv_name = "uv.exe" if is_win else "uv"
                        local_uv = scripts_dir / uv_name
                        if local_uv.is_file():
                            raise RuntimeError(
                                f"pip is not seeded in mvenv '{rec.name}' (managed via uv). "
                                f"Use 'auraseed mvenv install {rec.name} ...' or "
                                f"'{local_uv} pip --python {py_exe} ...'."
                            )
                        raise RuntimeError(
                            f"pip is not seeded in mvenv '{rec.name}'. "
                            f"Use 'auraseed mvenv install {rec.name} ...' instead of invoking host pip."
                        )
            else:
                resolved_prog = prog
                candidate_names = (
                    [prog, f"{prog}.exe", f"{prog}.cmd", f"{prog}.bat"] if is_win else [prog]
                )
                for cname in candidate_names:
                    cand = scripts_dir / cname
                    if cand.exists() and cand.is_file():
                        resolved_prog = str(cand)
                        break
            exec_cmd = [resolved_prog] + cmd_list[1:]
        else:
            raise ValueError("No command or python arguments provided.")

        env = os.environ.copy()
        env["VIRTUAL_ENV"] = str(venv_dir)
        env.pop("PYTHONHOME", None)
        env.pop("__PYVENV_LAUNCHER__", None)

        path_additions: List[str] = []
        for d in (scripts_dir, venv_dir / "bin", venv_dir / "base"):
            if d.exists():
                path_additions.append(str(d))
        if path_additions:
            existing_path = env.get("PATH", "")
            env["PATH"] = os.pathsep.join(
                path_additions + ([existing_path] if existing_path else [])
            )

        if extra_env:
            for k, v in extra_env.items():
                env[str(k)] = str(v)

        res = subprocess.run(
            exec_cmd,
            cwd=str(Path(cwd).resolve()) if cwd else None,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=windowless_creationflags(),
        )

        return {
            "name": rec.name,
            "command": exec_cmd,
            "returncode": res.returncode,
            "stdout": res.stdout,
            "stderr": res.stderr,
            "python_path": str(py_exe),
            "venv_path": str(venv_dir),
        }

    def _discovery_cache(self):
        from auraseed.discovery.cache import DiscoveryCache

        env_cache = os.environ.get("AURASEED_DISCOVERY_CACHE", "").strip()
        if env_cache:
            return DiscoveryCache(Path(env_cache))
        default_user_mvenvs = (Path.home() / ".auraseed" / "mvenvs").resolve()
        if self.root_path.resolve() != default_user_mvenvs:
            return DiscoveryCache(self.root_path / ".discovery_cache.json")
        return None

    def _discover_best_interpreter(
        self, adapter: str = "all", python_spec: Optional[str] = None
    ) -> DiscoveredEnvironment:
        """
        Discovers the best host interpreter using AuraSeed's capability-aware
        discovery engine, optionally constrained by adapter and semantic version spec.
        """
        norm_adapter = (adapter or "all").strip().lower()
        manager = self._build_discovery_manager(norm_adapter)
        active_cache = self._discovery_cache()

        if python_spec:
            env_list = list(
                manager.run_discovery(
                    probe_capabilities=True, use_cache=True, cache=active_cache
                ).values()
            )
            if not env_list:
                if norm_adapter != "all":
                    raise ValueError(f"No Python interpreters discovered for adapter '{adapter}'.")
                env_list = [self._current_python_env()]
            selected = VersionSpecStrategy(python_spec).select(env_list)
            if not selected:
                available = ", ".join(f"{e.name} ({e.version})" for e in env_list[:8])
                raise ValueError(
                    f"No discovered Python interpreter satisfies spec '{python_spec}' "
                    f"(adapter='{adapter}'; available: {available})."
                )
            return selected

        best = manager.select_best(probe_capabilities=True, use_cache=True, cache=active_cache)
        if best is not None:
            return best

        if norm_adapter != "all":
            env_list = self.discover_interpreters(
                adapter=norm_adapter, probe_capabilities=True, use_cache=True
            )
            if not env_list:
                raise ValueError(f"No Python interpreters discovered for adapter '{adapter}'.")
            return (
                CapabilityScoreStrategy().select(env_list)
                or LatestVersionStrategy().select(env_list)
                or env_list[0]
            )

        return self._current_python_env()

    def create_venv(self, req: MvenvCreateRequest) -> MvenvRecord:
        """
        Creates, seeds, and catalogs a managed virtual environment.
        """
        safe_name = "".join([c if c.isalnum() or c in "-_" else "_" for c in req.name]).strip("_")
        if not safe_name:
            raise ValueError(f"Invalid mvenv name: {req.name}")

        dest_dir = Path(req.target_dir) if req.target_dir else self.root_path / safe_name
        dest_dir = dest_dir.resolve()

        if dest_dir.exists():
            if not req.force:
                existing = self.catalog.get_record(safe_name)
                if existing:
                    return existing
                if not any(dest_dir.iterdir()):
                    shutil.rmtree(dest_dir, ignore_errors=True)
                else:
                    raise FileExistsError(f"Environment directory already exists: {dest_dir}")
            else:
                shutil.rmtree(dest_dir, ignore_errors=True)

        # 1. Resolve base interpreter BEFORE creating dest_dir so failed discovery never leaves an orphan
        if req.base_python:
            base_candidate = Path(req.base_python)
            if not base_candidate.exists():
                raise FileNotFoundError(f"Base Python executable not found: {req.base_python}")
            base_exe = self._resolve_base_python_exe(base_candidate)
            ver_cmd = [
                str(base_exe),
                "-c",
                "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')",
            ]
            try:
                ver_res = subprocess.run(
                    ver_cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    creationflags=windowless_creationflags(),
                )
                ver_str = ver_res.stdout.strip() or "3.x"
            except (OSError, subprocess.SubprocessError) as exc:
                _LOG.warning("Failed to query version from %s: %s", base_exe, exc)
                ver_str = "3.x"

            target_env = DiscoveredEnvironment(
                id=f"custom_{base_exe.stem}",
                name=f"Custom ({base_exe.name})",
                executable=base_exe,
                version=ver_str,
                source_type="custom_path",
                site_packages=[],
            )
        else:
            target_env = self._discover_best_interpreter(
                adapter=getattr(req, "adapter", "all") or "all",
                python_spec=getattr(req, "python_spec", None),
            )
            resolved_exe = self._resolve_base_python_exe(Path(target_env.executable))
            if resolved_exe != Path(target_env.executable).resolve():
                base_dir = resolved_exe.parent
                sp_candidates = []
                win_sp = base_dir / "Lib" / "site-packages"
                if win_sp.exists():
                    sp_candidates.append(win_sp)
                else:
                    posix_lib = (base_dir.parent if base_dir.name == "bin" else base_dir) / "lib"
                    if posix_lib.exists():
                        for py_sub in posix_lib.glob("python3.*"):
                            cand_sp = py_sub / "site-packages"
                            if cand_sp.exists():
                                sp_candidates.append(cand_sp)
                bin_dirs = [str(base_dir)]
                if (base_dir / "DLLs").exists():
                    bin_dirs.append(str(base_dir / "DLLs"))
                if (base_dir / "Library" / "bin").exists():
                    bin_dirs.append(str(base_dir / "Library" / "bin"))
                new_meta = dict(target_env.metadata or {})
                new_meta["parent_bin_dir"] = str(base_dir)
                new_meta["bin_dirs"] = bin_dirs
                target_env = DiscoveredEnvironment(
                    id=str(resolved_exe),
                    name=target_env.name,
                    executable=resolved_exe,
                    version=target_env.version,
                    source_type=target_env.source_type,
                    site_packages=sp_candidates,
                    metadata=new_meta,
                    capabilities=target_env.capabilities,
                )

        # 2. Seed venv scaffold (clean up dest_dir if seeding fails)
        dest_dir.mkdir(parents=True, exist_ok=True)
        try:
            seeder = SovereignVenvEngine()
            seeder.create_venv(target_env, dest_dir)
        except Exception:
            shutil.rmtree(dest_dir, ignore_errors=True)
            raise

        # 3. Sovereign isolation (if requested)
        actual_sovereign = False
        if req.sovereign:
            try:
                isolation = HostIsolationEngine()
                isolation.isolate(target_env, dest_dir)
                actual_sovereign = True
            except Exception as exc:
                _LOG.warning(
                    "Host isolation failed for '%s', continuing with standard scaffold: %s",
                    safe_name,
                    exc,
                )

        # 4. Resolve python and pip in newly created environment
        python_exe = MvenvCatalog._find_python_exe(dest_dir)
        if not python_exe or not python_exe.exists():
            raise RuntimeError(f"Failed to locate python binary inside new mvenv: {dest_dir}")

        # Ensure pip is installed
        pip_exe = MvenvCatalog._find_pip_exe(dest_dir)
        if not pip_exe or not pip_exe.exists():
            try:
                subprocess.run(
                    [str(python_exe), "-m", "ensurepip", "--default-pip"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=60,
                    creationflags=windowless_creationflags(),
                )
                pip_exe = MvenvCatalog._find_pip_exe(dest_dir)
            except (OSError, subprocess.SubprocessError) as exc:
                _LOG.warning("ensurepip failed for '%s': %s", safe_name, exc)

        # 5. Install packages if requested
        installed_packages: List[str] = []
        if req.packages:
            self._run_pip_install(python_exe, pip_exe, req.packages)
            installed_packages.extend(req.packages)

        if req.requirements_file:
            if not os.path.exists(req.requirements_file):
                raise FileNotFoundError(f"Requirements file not found: {req.requirements_file}")
            self._run_pip_requirements(python_exe, pip_exe, req.requirements_file)

        # Gathers installed packages
        actual_packages = self._query_installed_packages(python_exe)
        for p in actual_packages:
            if p not in installed_packages:
                installed_packages.append(p)

        # Generate convenient OS launchers (auraseed-run.cmd / auraseed-run.sh)
        try:
            generate_launchers(dest_dir)
        except OSError as exc:
            _LOG.warning("Failed to generate OS launchers for '%s': %s", safe_name, exc)

        # Determine exact Python version
        py_version = self._query_python_version(python_exe) or target_env.version

        now_iso = datetime.now(timezone.utc).isoformat()
        record = MvenvRecord(
            name=safe_name,
            path=str(dest_dir),
            python_path=str(python_exe),
            pip_path=str(pip_exe) if pip_exe else "",
            python_version=py_version,
            base_interpreter=str(target_env.executable),
            created_at=now_iso,
            updated_at=now_iso,
            packages=installed_packages,
            size_bytes=MvenvCatalog._calculate_dir_size(dest_dir),
            is_sovereign=actual_sovereign,
            version=str(req.version or "1.0.0"),
            metadata=dict(req.tags or {}),
        )

        self.catalog.save_record(record)
        return record

    def install_packages(
        self, name: str, packages: List[str], upgrade: bool = False
    ) -> MvenvRecord:
        """
        Installs additional pip packages into a managed virtual environment.
        """
        rec = self.get_venv(name)
        if not rec:
            raise KeyError(f"Managed venv '{name}' not found.")

        python_exe = Path(rec.python_path)
        pip_exe = Path(rec.pip_path) if rec.pip_path else None
        self._run_pip_install(python_exe, pip_exe, packages, upgrade=upgrade)

        actual_packages = self._query_installed_packages(python_exe)
        merged: List[str] = list(actual_packages)
        seen_norm = {
            re.sub(r"[-_.]+", "-", re.split(r"[<>=!~;\[\s]", p, maxsplit=1)[0].lower())
            for p in merged
            if p
        }
        for p in packages:
            norm = re.sub(r"[-_.]+", "-", re.split(r"[<>=!~;\[\s]", p, maxsplit=1)[0].lower())
            if norm not in seen_norm:
                merged.append(p)
                seen_norm.add(norm)
        rec.packages = merged
        rec.updated_at = datetime.now(timezone.utc).isoformat()
        rec.size_bytes = MvenvCatalog._calculate_dir_size(Path(rec.path))

        self.catalog.save_record(rec)
        return rec

    def update_venv(
        self,
        name: str,
        *,
        packages: Optional[List[str]] = None,
        constraints: Optional[List[str]] = None,
        version: Optional[str] = None,
        metadata_updates: Optional[Dict[str, Any]] = None,
        upgrade: bool = True,
    ) -> MvenvRecord:
        """Update an existing mvenv's packages, constraints, version, and metadata."""
        rec = self.get_venv(name)
        if not rec:
            raise KeyError(f"Managed venv '{name}' not found.")

        python_exe = Path(rec.python_path)
        pip_exe = Path(rec.pip_path) if rec.pip_path else None
        if packages:
            self._run_pip_install(
                python_exe, pip_exe, packages, upgrade=upgrade, constraints=constraints
            )
            actual_packages = self._query_installed_packages(python_exe)
            merged: List[str] = list(actual_packages)
            seen_norm = {
                re.sub(r"[-_.]+", "-", re.split(r"[<>=!~;\[\s]", p, maxsplit=1)[0].lower())
                for p in merged
                if p
            }
            for p in packages:
                norm = re.sub(r"[-_.]+", "-", re.split(r"[<>=!~;\[\s]", p, maxsplit=1)[0].lower())
                if norm not in seen_norm:
                    merged.append(p)
                    seen_norm.add(norm)
            rec.packages = merged

        if version:
            rec.version = str(version).strip()
        if metadata_updates:
            rec.metadata.update(metadata_updates)
        rec.updated_at = datetime.now(timezone.utc).isoformat()
        rec.size_bytes = MvenvCatalog._calculate_dir_size(Path(rec.path))
        self.catalog.save_record(rec)
        return rec

    @staticmethod
    def build_profile_config(
        name: str,
        *,
        version: str = "1.0.0",
        description: str = "",
        python_version: Optional[str] = None,
        preferred_python: Optional[str] = None,
        sovereign: bool = True,
        packages: Optional[List[str]] = None,
        constraints: Optional[List[str]] = None,
        compatible_apps: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Build a canonical shared MVenv profile configuration dictionary."""
        payload: Dict[str, Any] = {
            "name": name,
            "version": version,
            "sovereign": sovereign,
        }
        if description:
            payload["description"] = description
        if python_version:
            payload["pythonVersion"] = python_version
        if preferred_python:
            payload["preferredPython"] = preferred_python
        if constraints:
            payload["constraints"] = list(constraints)
        if packages:
            payload["packages"] = list(packages)
        if compatible_apps:
            payload["compatibleApps"] = list(compatible_apps)
        return payload

    def install_requirements(self, name: str, requirements_path: str) -> MvenvRecord:
        """
        Installs packages from a requirements.txt file.
        """
        rec = self.get_venv(name)
        if not rec:
            raise KeyError(f"Managed venv '{name}' not found.")

        python_exe = Path(rec.python_path)
        pip_exe = Path(rec.pip_path) if rec.pip_path else None
        self._run_pip_requirements(python_exe, pip_exe, requirements_path)

        actual_packages = self._query_installed_packages(python_exe)
        rec.packages = actual_packages
        rec.updated_at = datetime.now(timezone.utc).isoformat()
        rec.size_bytes = MvenvCatalog._calculate_dir_size(Path(rec.path))

        self.catalog.save_record(rec)
        return rec

    def prune_stale(self, hours: float = 24.0) -> List[str]:
        """Remove orphaned catalog records whose directories are missing and stale bundle tarballs."""
        pruned: List[str] = []
        for rec in list(self.list_venvs()):
            env_dir = Path(rec.path)
            if not env_dir.exists() or not env_dir.is_dir():
                if self.catalog.remove_record(rec.name):
                    pruned.append(rec.name)

        bundles_dir = self.root_path / ".bundles"
        if bundles_dir.is_dir() and hours >= 0:
            cutoff_ts = datetime.now(timezone.utc).timestamp() - (float(hours) * 3600.0)
            for item in bundles_dir.glob("*.tar.gz"):
                try:
                    if item.stat().st_mtime < cutoff_ts:
                        item.unlink()
                        pruned.append(item.name)
                except OSError:
                    pass
        return pruned

    def delete_venv(self, name: str) -> bool:
        """
        Deletes a managed virtual environment from disk and unregisters it.
        """
        rec = self.get_venv(name)
        if not rec:
            return False

        env_dir = Path(rec.path)
        if env_dir.exists():
            shutil.rmtree(env_dir, ignore_errors=True)

        self.catalog.remove_record(rec.name)
        return True

    def merge_venvs(
        self,
        source_names: List[str],
        target_name: str,
        delete_sources: bool = False,
        repoint_apps: bool = True,
        repoint_callback: Optional[Callable[[List[str], str], List[str]]] = None,
    ) -> Dict[str, Any]:
        """
        Merges multiple source managed virtual environments into a single target environment.
        Consolidates dependencies and reclaims disk space by repointing apps and pruning sources.
        """
        if not source_names:
            raise ValueError("At least one source mvenv must be specified for merging.")

        source_records: List[MvenvRecord] = []
        for s in source_names:
            rec = self.get_venv(s)
            if not rec:
                raise KeyError(f"Source mvenv '{s}' not found.")
            source_records.append(rec)

        # 1. Resolve or create target mvenv
        target_rec = self.get_venv(target_name)
        if not target_rec:
            # Create target using base interpreter of first source
            base_interp = source_records[0].base_interpreter or None
            req = MvenvCreateRequest(
                name=target_name,
                base_python=base_interp,
                sovereign=any(r.is_sovereign for r in source_records),
                force=False,
            )
            target_rec = self.create_venv(req)

        # 2. Collect and install missing packages
        target_python = Path(target_rec.python_path)
        target_pip = Path(target_rec.pip_path) if target_rec.pip_path else None

        existing_pkgs = {
            re.sub(r"[-_.]+", "-", re.split(r"[<>=!~;\[\s]", p.strip(), maxsplit=1)[0].lower())
            for p in target_rec.packages
            if p.strip()
        }
        all_source_pkgs: List[str] = []
        for r in source_records:
            for p in r.packages:
                if p not in all_source_pkgs:
                    all_source_pkgs.append(p)

        to_install: List[str] = []
        for pkg_spec in all_source_pkgs:
            base_name = re.sub(
                r"[-_.]+",
                "-",
                re.split(r"[<>=!~;\[\s]", pkg_spec.strip(), maxsplit=1)[0].lower(),
            )
            if base_name and base_name not in existing_pkgs:
                to_install.append(pkg_spec)
                existing_pkgs.add(base_name)

        if to_install:
            self._run_pip_install(target_python, target_pip, to_install)
            updated_pkgs = self._query_installed_packages(target_python)
            target_rec.packages = updated_pkgs
            target_rec.updated_at = datetime.now(timezone.utc).isoformat()
            target_rec.size_bytes = MvenvCatalog._calculate_dir_size(Path(target_rec.path))
            self.catalog.save_record(target_rec)

        # 3. Repoint installed applications via caller hook when supplied
        repointed_apps: List[str] = []
        if repoint_apps and repoint_callback is not None:
            repointed_apps = list(repoint_callback(list(source_names), target_rec.name) or [])

        # 4. Calculate disk space to reclaim and prune sources
        reclaimed_bytes = 0
        deleted_sources: List[str] = []
        for r in source_records:
            if r.name != target_rec.name:
                reclaimed_bytes += r.size_bytes
                if delete_sources:
                    self.delete_venv(r.name)
                    deleted_sources.append(r.name)

        return {
            "success": True,
            "target": target_rec.to_dict(),
            "merged_sources": [r.name for r in source_records if r.name != target_rec.name],
            "deleted_sources": deleted_sources,
            "packages_installed": len(to_install),
            "repointed_apps": repointed_apps,
            "reclaimed_bytes": reclaimed_bytes if delete_sources else 0,
        }

    def export_bundle(self, name: str, output_path: Optional[Path] = None) -> Path:
        """
        Exports an mvenv into an autonomous, portable .tar.gz bundle.
        """
        rec = self.get_venv(name)
        if not rec:
            raise KeyError(f"Managed venv '{name}' not found.")

        env_dir = Path(rec.path)
        bundle_id = hashlib.sha256(f"{name}_{rec.created_at}".encode("utf-8")).hexdigest()[:16]

        if not output_path:
            output_dir = self.root_path / ".bundles"
            output_dir.mkdir(parents=True, exist_ok=True)
            output_path = output_dir / f"{name}-{rec.python_version}-{bundle_id}.tar.gz"
        else:
            output_path = Path(output_path).resolve()
            output_path.parent.mkdir(parents=True, exist_ok=True)

        meta = MvenvBundleMetadata(
            name=rec.name,
            bundle_id=bundle_id,
            bundle_hash="",
            created_at=datetime.now(timezone.utc).isoformat(),
            python_version=rec.python_version,
            platform=platform.system().lower(),
            arch=platform.machine().lower(),
            packages=rec.packages,
            is_sovereign=rec.is_sovereign,
            metadata=rec.metadata,
        )

        manifest_bytes = json.dumps(meta.to_dict(), indent=2).encode("utf-8")
        arc_root = rec.name
        tmp_output = output_path.parent / f".tmp_{output_path.name}_{uuid.uuid4().hex[:8]}"

        def _exclude_manifest(tarinfo: tarfile.TarInfo) -> Optional[tarfile.TarInfo]:
            if tarinfo.name == f"{arc_root}/bundle.manifest.json":
                return None
            return tarinfo

        try:
            with tarfile.open(tmp_output, "w:gz") as tar:
                tar.add(env_dir, arcname=arc_root, filter=_exclude_manifest)
                m_info = tarfile.TarInfo(name=f"{arc_root}/bundle.manifest.json")
                m_info.size = len(manifest_bytes)
                m_info.mtime = int(datetime.now(timezone.utc).timestamp())
                tar.addfile(m_info, io.BytesIO(manifest_bytes))
            os.replace(tmp_output, output_path)
        finally:
            if tmp_output.exists():
                tmp_output.unlink(missing_ok=True)

        # Compute SHA-256
        sha256 = hashlib.sha256()
        with open(output_path, "rb") as f:
            while chunk := f.read(65536):
                sha256.update(chunk)
        digest = sha256.hexdigest()

        rec.bundle_hash = digest
        self.catalog.save_record(rec)
        return output_path

    @staticmethod
    def _validate_tar_members(members: List[tarfile.TarInfo], dest_root: Path) -> None:
        resolved_root = dest_root.resolve()
        for member in members:
            raw_name = (member.name or "").strip()
            if not raw_name or "\x00" in raw_name:
                raise ValueError(f"Invalid archive member name: {member.name!r}")
            posix_name = raw_name.replace("\\", "/")
            if posix_name.startswith("/") or (len(posix_name) >= 2 and posix_name[1] == ":"):
                raise ValueError(f"Absolute archive member path prohibited: {member.name!r}")
            parts = [part for part in posix_name.split("/") if part and part != "."]
            if ".." in parts:
                raise ValueError(f"Archive path traversal detected: {member.name!r}")
            if member.isdev() or member.isfifo():
                raise ValueError(f"Unsafe special archive member prohibited: {member.name!r}")
            if member.issym() or member.islnk():
                link_target = (member.linkname or "").strip()
                if not link_target or "\x00" in link_target:
                    raise ValueError(f"Unsafe link target in archive member: {member.name!r}")
                posix_parent = Path(posix_name).parent
                target_path = Path(link_target)
                if not target_path.is_absolute():
                    base_resolve = (
                        resolved_root if member.islnk() else (resolved_root / posix_parent)
                    )
                    resolved_link = (base_resolve / target_path).resolve()
                    is_internal = os.path.commonpath(
                        [str(resolved_root), str(resolved_link)]
                    ) == str(resolved_root)
                else:
                    is_internal = False

                if not is_internal:
                    target_name = Path(link_target).name.lower()
                    member_basename = Path(posix_name).name.lower()
                    allowed_interpreter = (
                        member_basename.startswith("python") or member_basename.startswith("pypy")
                    ) and (target_name.startswith("python") or target_name.startswith("pypy"))
                    if not allowed_interpreter:
                        raise ValueError(
                            f"Unsafe external link target in archive member: {member.name!r} -> {link_target!r}"
                        )
            target_path = (resolved_root / posix_name).resolve()
            if os.path.commonpath([str(resolved_root), str(target_path)]) != str(resolved_root):
                raise ValueError(f"Archive member escapes target root: {member.name!r}")

    def import_bundle(
        self, bundle_path: Path, target_name: Optional[str] = None, force: bool = False
    ) -> MvenvRecord:
        """
        Imports and unpackages an mvenv bundle into the local catalog.
        """
        bundle_path = Path(bundle_path).resolve()
        if not bundle_path.exists():
            raise FileNotFoundError(f"Bundle file not found: {bundle_path}")

        # Compute SHA-256 of bundle
        sha256 = hashlib.sha256()
        with open(bundle_path, "rb") as f:
            while chunk := f.read(65536):
                sha256.update(chunk)
        bundle_hash = sha256.hexdigest()

        temp_extract = self.root_path / f".tmp_extract_{os.getpid()}_{uuid.uuid4().hex[:12]}"
        payload_dir = temp_extract / "payload"
        payload_dir.mkdir(parents=True, exist_ok=True)
        resolved_root = self.root_path.resolve()

        try:
            with tarfile.open(bundle_path, "r:gz") as tar:
                members = tar.getmembers()
                if not members:
                    raise ValueError("Empty tar bundle.")
                self._validate_tar_members(members, payload_dir)

                top_segments = {
                    part
                    for m in members
                    for part in (
                        [s for s in m.name.replace("\\", "/").split("/") if s and s != "."][:1]
                    )
                }
                extracted_root_name = sorted(top_segments)[0] if len(top_segments) == 1 else ""
                name = target_name or extracted_root_name
                if (
                    not name
                    or name in {".", ".."}
                    or "/" in name
                    or "\\" in name
                    or "\x00" in name
                    or ".." in Path(name).parts
                ):
                    raise ValueError(f"Invalid target mvenv name: {name!r}")
                dest_dir = (resolved_root / name).resolve()
                if dest_dir == resolved_root or os.path.commonpath(
                    [str(resolved_root), str(dest_dir)]
                ) != str(resolved_root):
                    raise ValueError(f"Target destination escapes mvenv root: {dest_dir}")

                if dest_dir.exists():
                    if not force:
                        raise FileExistsError(f"Target mvenv directory already exists: {dest_dir}")
                    shutil.rmtree(dest_dir, ignore_errors=True)
                    if dest_dir.exists():
                        raise OSError(
                            f"Could not remove existing mvenv directory (files may be locked): {dest_dir}"
                        )

                if hasattr(tarfile, "fully_trusted_filter"):
                    tar.extraction_filter = tarfile.fully_trusted_filter
                resolved_payload = payload_dir.resolve()
                for member in members:
                    rel_member = member.name.replace("\\", "/").lstrip("./")
                    if rel_member:
                        target_parent = (resolved_payload / rel_member).parent
                        cur = resolved_payload
                        for seg in target_parent.relative_to(resolved_payload).parts:
                            cur = cur / seg
                            if cur.is_symlink():
                                raise ValueError(
                                    f"Refusing to traverse symlink parent during extraction: {member.name!r}"
                                )
                    tar.extract(member, path=payload_dir)

            extracted_item = payload_dir / extracted_root_name if extracted_root_name else None
            if extracted_item is not None and extracted_item.exists() and extracted_item.is_dir():
                shutil.move(str(extracted_item), str(dest_dir))
            else:
                shutil.move(str(payload_dir), str(dest_dir))
        finally:
            if temp_extract.exists():
                shutil.rmtree(temp_extract, ignore_errors=True)

        # Re-resolve paths in unpacked environment
        python_exe = MvenvCatalog._find_python_exe(dest_dir)
        pip_exe = MvenvCatalog._find_pip_exe(dest_dir)

        py_version = self._query_python_version(python_exe) if python_exe else "unknown"
        now_iso = datetime.now(timezone.utc).isoformat()

        rec = MvenvRecord(
            name=name,
            path=str(dest_dir),
            python_path=str(python_exe) if python_exe else "",
            pip_path=str(pip_exe) if pip_exe else "",
            python_version=py_version,
            base_interpreter="",
            created_at=now_iso,
            updated_at=now_iso,
            packages=self._query_installed_packages(python_exe) if python_exe else [],
            size_bytes=MvenvCatalog._calculate_dir_size(dest_dir),
            is_sovereign=True,
            bundle_hash=bundle_hash,
        )

        self.catalog.save_record(rec)
        return rec

    def verify_venv(self, name: str) -> Dict[str, Any]:
        """
        Executes diagnostic verification of a managed environment.
        """
        try:
            rec = self._resolve_mvenv(name)
        except KeyError:
            return {"valid": False, "error": f"Mvenv '{name}' not found"}

        py_exe = Path(rec.python_path)
        if not py_exe.exists():
            return {"valid": False, "error": f"Python executable missing at {py_exe}"}

        try:
            res = subprocess.run(
                [str(py_exe), "-c", "import sys; print(sys.version)"],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=windowless_creationflags(),
            )
            if res.returncode != 0:
                return {"valid": False, "error": f"Python returned error: {res.stderr}"}

            return {
                "valid": True,
                "name": rec.name,
                "python_path": str(py_exe),
                "python_version": res.stdout.strip(),
                "is_sovereign": rec.is_sovereign,
                "size_bytes": rec.size_bytes,
                "package_count": len(rec.packages),
            }
        except Exception as e:
            return {"valid": False, "error": str(e)}

    @staticmethod
    def _find_venv_site_packages(venv_dir: Path) -> List[Path]:
        """
        Locates site-packages directories inside a managed virtual environment
        across Windows and POSIX layouts without invoking any subprocess.
        """
        candidates: List[Path] = [venv_dir / "Lib" / "site-packages"]
        lib_dir = venv_dir / "lib"
        if lib_dir.is_dir():
            try:
                for entry in sorted(lib_dir.iterdir(), key=lambda p: p.name):
                    if entry.is_dir() and entry.name.lower().startswith("python"):
                        candidates.append(entry / "site-packages")
            except OSError:
                pass
            candidates.append(lib_dir / "site-packages")

        resolved_dirs: List[Path] = []
        seen: set[str] = set()
        for cand in candidates:
            if cand.is_dir():
                norm_key = os.path.normcase(os.path.realpath(str(cand)))
                if norm_key not in seen:
                    seen.add(norm_key)
                    resolved_dirs.append(cand)
        return resolved_dirs

    @staticmethod
    def _read_pyvenv_cfg_version(venv_dir: Path) -> Optional[str]:
        cfg_file = venv_dir / "pyvenv.cfg"
        if not cfg_file.is_file():
            return None
        try:
            for raw_line in cfg_file.read_text(encoding="utf-8", errors="replace").splitlines():
                if "=" not in raw_line:
                    continue
                key, val = raw_line.split("=", 1)
                norm_key = key.strip().lower()
                norm_val = val.strip()
                if norm_key == "version" and norm_val:
                    return norm_val
                if norm_key == "version_info" and norm_val:
                    parts = norm_val.split(".")
                    if len(parts) >= 3:
                        return f"{parts[0]}.{parts[1]}.{parts[2]}"
                    return norm_val
        except OSError:
            pass
        return None

    @staticmethod
    def _parse_dist_info_dir(dist_info_dir: Path) -> Optional[Dict[str, Any]]:
        """
        Parses Core Metadata (`METADATA`) and PEP 610 (`direct_url.json`) inside a
        `.dist-info` directory using pure Python stdlib I/O (zero subprocesses).
        """
        pkg_name: Optional[str] = None
        pkg_version: Optional[str] = None

        metadata_file = dist_info_dir / "METADATA"
        if metadata_file.is_file():
            try:
                with open(metadata_file, "r", encoding="utf-8", errors="replace") as fh:
                    for raw_line in fh:
                        line = raw_line.rstrip("\r\n")
                        if line == "":
                            break
                        if line[0] in (" ", "\t"):
                            continue
                        if ":" not in line:
                            continue
                        header, value = line.split(":", 1)
                        h_lower = header.strip().lower()
                        if h_lower == "name" and pkg_name is None:
                            pkg_name = value.strip()
                        elif h_lower == "version" and pkg_version is None:
                            pkg_version = value.strip()
                        if pkg_name is not None and pkg_version is not None:
                            break
            except OSError:
                pass

        if not pkg_name:
            stem = dist_info_dir.name
            if stem.endswith(".dist-info"):
                stem = stem[: -len(".dist-info")]
            if "-" in stem:
                fallback_name, fallback_ver = stem.split("-", 1)
                pkg_name = pkg_name or fallback_name.strip()
                pkg_version = pkg_version or fallback_ver.strip()
            elif stem.strip():
                pkg_name = stem.strip()

        if not pkg_name:
            return None

        editable = False
        direct_url_file = dist_info_dir / "direct_url.json"
        if direct_url_file.is_file():
            try:
                direct_data = json.loads(
                    direct_url_file.read_text(encoding="utf-8", errors="replace")
                )
                if isinstance(direct_data, dict):
                    dir_info = direct_data.get("dir_info")
                    if isinstance(dir_info, dict) and bool(dir_info.get("editable", False)):
                        editable = True
                    elif bool(direct_data.get("editable", False)):
                        editable = True
            except Exception:
                editable = False

        return {
            "name": pkg_name,
            "version": pkg_version or "0.0.0",
            "editable": editable,
        }

    @staticmethod
    def _compute_provenance_digest(
        python_version: str,
        sovereign: bool,
        packages: List[Dict[str, Any]],
    ) -> str:
        canonical_payload = {
            "packages": [
                {
                    "editable": bool(p["editable"]),
                    "name": str(p["name"]),
                    "version": str(p["version"]),
                }
                for p in packages
            ],
            "python_version": str(python_version),
            "sovereign": bool(sovereign),
        }
        canonical_json = json.dumps(
            canonical_payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        return f"sha256:{hashlib.sha256(canonical_json).hexdigest()}"

    def get_mvenv_provenance(self, name: str) -> Dict[str, Any]:
        """
        Inspects an mvenv's site-packages `.dist-info` directories directly in Python
        (zero subprocesses, offline-capable) and computes a deterministic SHA-256
        cryptographic provenance digest over `{python_version, sovereign, packages}`.
        """
        if not name or not str(name).strip():
            raise ValueError("Managed venv name must not be empty.")

        rec = self._resolve_mvenv(str(name).strip())
        venv_dir = Path(rec.path)
        if not venv_dir.exists() or not venv_dir.is_dir():
            raise KeyError(f"Managed venv directory for '{name}' not found at '{venv_dir}'.")

        scan_dir = venv_dir
        if rec.active_generation_id:
            gen_reg = self.list_generations(rec.name)
            active_gen = (
                gen_reg.generations.get(rec.active_generation_id) if gen_reg is not None else None
            )
            if active_gen is not None and Path(active_gen.path).is_dir():
                scan_dir = Path(active_gen.path)
            elif (venv_dir / rec.active_generation_id).is_dir():
                scan_dir = venv_dir / rec.active_generation_id

        py_exe = (
            Path(rec.python_path) if rec.python_path else MvenvCatalog._find_python_exe(scan_dir)
        )
        py_version = (rec.python_version or "").strip()
        if not py_version or py_version.lower() == "unknown":
            py_version = self._read_pyvenv_cfg_version(scan_dir) or "unknown"

        discovered_pkgs: List[Dict[str, Any]] = []
        seen_pkgs: set[tuple[str, str, bool]] = set()

        for sp_dir in self._find_venv_site_packages(scan_dir):
            try:
                with os.scandir(sp_dir) as it:
                    entries = [e for e in it if e.is_dir() and e.name.endswith(".dist-info")]
            except OSError:
                continue

            for entry in entries:
                parsed_pkg = self._parse_dist_info_dir(Path(entry.path))
                if not parsed_pkg:
                    continue
                dedup_key = (
                    parsed_pkg["name"].lower(),
                    parsed_pkg["version"],
                    bool(parsed_pkg["editable"]),
                )
                if dedup_key not in seen_pkgs:
                    seen_pkgs.add(dedup_key)
                    discovered_pkgs.append(parsed_pkg)

        sorted_packages = sorted(
            discovered_pkgs,
            key=lambda p: (p["name"].lower(), p["name"], p["version"], bool(p["editable"])),
        )
        sovereign = bool(rec.is_sovereign)
        digest = self._compute_provenance_digest(
            python_version=py_version,
            sovereign=sovereign,
            packages=sorted_packages,
        )

        prov = MvenvProvenance(
            mvenv_name=rec.name,
            mvenv_path=str(venv_dir),
            python_path=str(py_exe) if py_exe else "",
            python_version=py_version,
            sovereign=sovereign,
            package_count=len(sorted_packages),
            packages=sorted_packages,
            provenance_digest=digest,
            generated_at=datetime.now(timezone.utc).isoformat(),
        )
        return prov.to_dict()

    @staticmethod
    def _run_pip_install(
        python_exe: Path,
        pip_exe: Optional[Path],
        packages: List[str],
        upgrade: bool = False,
        constraints: Optional[List[str]] = None,
    ):
        if not packages:
            return
        cmd = [str(python_exe), "-m", "pip", "install"]
        if upgrade:
            cmd.append("--upgrade")
        constraint_file: Optional[Path] = None
        if constraints:
            import tempfile

            fd, raw_path = tempfile.mkstemp(prefix="auraseed_constraints_", suffix=".txt")
            os.close(fd)
            constraint_file = Path(raw_path)
            constraint_file.write_text("\n".join(constraints) + "\n", encoding="utf-8")
            cmd.extend(["--constraint", str(constraint_file)])
        cmd.extend(packages)
        try:
            subprocess.run(
                cmd,
                check=True,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=180,
                creationflags=windowless_creationflags(),
            )
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"pip install failed for {packages}: {e.stderr or e.stdout}")
        finally:
            if constraint_file is not None:
                constraint_file.unlink(missing_ok=True)

    @staticmethod
    def _run_pip_requirements(python_exe: Path, pip_exe: Optional[Path], req_file: str):
        cmd = [str(python_exe), "-m", "pip", "install", "-r", str(req_file)]
        try:
            subprocess.run(
                cmd,
                check=True,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=300,
                creationflags=windowless_creationflags(),
            )
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"pip install -r failed for {req_file}: {e.stderr or e.stdout}")

    @staticmethod
    def _query_installed_packages(python_exe: Optional[Path]) -> List[str]:
        if not python_exe or not python_exe.exists():
            return []
        try:
            cmd = [str(python_exe), "-m", "pip", "list", "--format=freeze"]
            res = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=15,
                creationflags=windowless_creationflags(),
            )
            if res.returncode == 0:
                lines = res.stdout.strip().splitlines()
                return [
                    line.strip() for line in lines if line.strip() and not line.startswith("-e")
                ]
        except Exception:
            pass
        return []

    @staticmethod
    def _query_python_version(python_exe: Optional[Path]) -> Optional[str]:
        if not python_exe or not python_exe.exists():
            return None
        try:
            cmd = [
                str(python_exe),
                "-c",
                "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')",
            ]
            res = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=windowless_creationflags(),
            )
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip()
        except Exception:
            pass
        return None
