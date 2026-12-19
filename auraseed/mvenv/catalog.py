import json
import logging
import os
import platform
import random
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional
from datetime import datetime, timezone

from auraseed.mvenv.models import MvenvRecord

_LOG = logging.getLogger(__name__)


class MvenvCatalog:
    """
    Catalog store for managed virtual environments.
    Maintains a central index while honoring per-environment `.mvenv.json` metadata.
    """

    def __init__(self, root_dir: Path):
        self.root_dir = root_dir.resolve()
        self.catalog_file = self.root_dir / ".catalog.json"
        self.root_dir.mkdir(parents=True, exist_ok=True)

    def _now_iso(self) -> str:
        return datetime.now(timezone.utc).isoformat()

    def _read_catalog_index(self) -> Dict[str, dict]:
        if not self.catalog_file.exists():
            return {}
        try:
            data = json.loads(self.catalog_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError) as exc:
            _LOG.warning("Failed to read catalog index %s: %s", self.catalog_file, exc)
        return {}

    def _read_active_generation_info(
        self, env_dir: Path
    ) -> Optional[tuple[str, Optional[str], Optional[Path]]]:
        reg_file = env_dir / "registry.json"
        if not reg_file.is_file():
            return None
        try:
            data = json.loads(reg_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            _LOG.warning("Ignoring corrupt registry.json in %s: %s", env_dir, exc)
            return None
        if not isinstance(data, dict):
            return None
        active_id = data.get("active_generation_id")
        if not active_id:
            return None
        gens = data.get("generations")
        entry = gens.get(active_id) if isinstance(gens, dict) else None
        if not isinstance(entry, dict):
            return None
        lock_sha256 = str(entry["lock_sha256"]) if entry.get("lock_sha256") else None
        raw_path = entry.get("path")
        active_dir = Path(raw_path) if raw_path else None
        if active_dir is not None and not active_dir.is_dir():
            active_dir = None
        return str(active_id), lock_sha256, active_dir

    def _apply_active_generation(self, record: MvenvRecord, env_dir: Path) -> MvenvRecord:
        active_info = self._read_active_generation_info(env_dir)
        if active_info is None:
            return record
        active_id, lock_sha256, active_dir = active_info
        record.active_generation_id = active_id
        if lock_sha256 is not None:
            record.lock_sha256 = lock_sha256
        if active_dir is not None:
            py_exe = self._find_python_exe(active_dir)
            pip_exe = self._find_pip_exe(active_dir)
            if py_exe is not None:
                record.python_path = str(py_exe)
            if pip_exe is not None:
                record.pip_path = str(pip_exe)
        record.path = str(env_dir)
        return record

    def _load_record_from_dir(self, name: str, env_dir: Path) -> Optional[MvenvRecord]:
        if not env_dir.is_dir():
            return None

        meta_file = env_dir / ".mvenv.json"
        if meta_file.exists():
            try:
                data = json.loads(meta_file.read_text(encoding="utf-8"))
                record = MvenvRecord.from_dict(data)
                if not record.name:
                    record.name = name
                record.path = str(env_dir)
                if not record.python_path:
                    py_exe = self._find_python_exe(env_dir)
                    record.python_path = str(py_exe) if py_exe else ""
                if not record.pip_path:
                    pip_exe = self._find_pip_exe(env_dir)
                    record.pip_path = str(pip_exe) if pip_exe else ""
                return self._apply_active_generation(record, env_dir)
            except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                _LOG.warning("Ignoring corrupt .mvenv.json in %s: %s", env_dir, exc)

        # Resolve from registry.json if present without .mvenv.json
        active_info = self._read_active_generation_info(env_dir)
        if active_info is not None:
            active_id, lock_sha256, active_dir = active_info
            if active_dir is not None:
                py_exe = self._find_python_exe(active_dir)
                if py_exe and py_exe.exists():
                    pip_exe = self._find_pip_exe(active_dir)
                    created_at = self._now_iso()
                    return MvenvRecord(
                        name=name,
                        path=str(env_dir),
                        python_path=str(py_exe),
                        pip_path=str(pip_exe) if pip_exe else "",
                        python_version="unknown",
                        base_interpreter="",
                        created_at=created_at,
                        updated_at=created_at,
                        packages=[],
                        size_bytes=self._calculate_dir_size(active_dir),
                        is_sovereign=False,
                        active_generation_id=active_id,
                        lock_sha256=lock_sha256,
                    )

        # Fallback to inspecting directory directly
        py_exe = self._find_python_exe(env_dir)
        if py_exe and py_exe.exists():
            pip_exe = self._find_pip_exe(env_dir)
            created_at = self._now_iso()
            return MvenvRecord(
                name=name,
                path=str(env_dir),
                python_path=str(py_exe),
                pip_path=str(pip_exe) if pip_exe else "",
                python_version="unknown",
                base_interpreter="",
                created_at=created_at,
                updated_at=created_at,
                packages=[],
                size_bytes=self._calculate_dir_size(env_dir),
                is_sovereign=False,
            )

        return None

    @staticmethod
    def _is_valid_name(name: str) -> bool:
        return bool(
            name
            and name not in {".", ".."}
            and "/" not in name
            and "\\" not in name
            and "\x00" not in name
        )

    @staticmethod
    def _norm_path_key(path: Path) -> str:
        resolved = str(path.resolve())
        return resolved.lower() if platform.system().lower() == "windows" else resolved

    def _write_catalog_atomic(self, payload: Dict[str, dict], retries: int = 8) -> None:
        tmp_file = self.catalog_file.with_name(
            f".catalog.json.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        )
        try:
            with tmp_file.open("w", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(payload, indent=2))
                fh.flush()
                os.fsync(fh.fileno())
            last_err: Optional[PermissionError] = None
            for attempt in range(retries):
                try:
                    os.replace(tmp_file, self.catalog_file)
                    return
                except PermissionError as exc:
                    last_err = exc
                    delay = min(0.08, 0.005 * (2**attempt)) + random.uniform(0.0, 0.005)
                    time.sleep(delay)
            if last_err is not None:
                raise last_err
        finally:
            if tmp_file.exists():
                try:
                    tmp_file.unlink()
                except OSError:
                    pass

    def get_record(self, name: str) -> Optional[MvenvRecord]:
        """
        Retrieves a record for the named mvenv, reading .mvenv.json if present.
        Checks both default children under root_dir and custom target_dir entries in .catalog.json.
        """
        if not self._is_valid_name(name):
            return None

        candidate_dir = (self.root_dir / name).resolve()
        if os.path.commonpath([str(self.root_dir), str(candidate_dir)]) != str(self.root_dir):
            return None

        rec = self._load_record_from_dir(name, candidate_dir)
        if rec is not None:
            return rec

        index = self._read_catalog_index()
        entry = index.get(name)
        if isinstance(entry, dict) and entry.get("path"):
            return self._load_record_from_dir(name, Path(entry["path"]))

        return None

    def list_records(self) -> List[MvenvRecord]:
        """
        Scans root_dir and returns all discovered and cataloged mvenv records.
        """
        records: List[MvenvRecord] = []
        seen_names = set()
        seen_paths = set()

        if self.root_dir.exists():
            for child in sorted(self.root_dir.iterdir()):
                if child.is_dir() and not child.name.startswith("."):
                    rec = self._load_record_from_dir(child.name, child)
                    if rec is not None:
                        records.append(rec)
                        seen_names.add(rec.name)
                        seen_paths.add(self._norm_path_key(Path(rec.path)))

        for name, entry in self._read_catalog_index().items():
            if name in seen_names or not isinstance(entry, dict):
                continue
            entry_path = entry.get("path")
            if not entry_path:
                continue
            resolved_str = self._norm_path_key(Path(entry_path))
            if resolved_str in seen_paths:
                continue
            rec = self._load_record_from_dir(name, Path(entry_path))
            if rec is not None:
                records.append(rec)
                seen_names.add(rec.name)
                seen_paths.add(resolved_str)

        return records

    def save_record(self, record: MvenvRecord) -> None:
        """
        Saves metadata to both the environment's .mvenv.json and central .catalog.json.
        """
        env_dir = Path(record.path)
        if env_dir.exists():
            # AuraGrid-compatible .mvenv.json format
            auragrid_meta = {
                "name": record.name,
                "pythonVersion": record.python_version,
                "createdAt": record.created_at,
                "updatedAt": record.updated_at,
                "packages": record.packages,
                "isSovereign": record.is_sovereign,
                "baseInterpreter": record.base_interpreter,
                "sizeBytes": record.size_bytes,
                "bundleHash": record.bundle_hash,
                "version": record.version,
                "metadata": record.metadata,
            }
            if record.active_generation_id is not None:
                auragrid_meta["activeGenerationId"] = record.active_generation_id
            if record.lock_sha256 is not None:
                auragrid_meta["lockSha256"] = record.lock_sha256
            meta_file = env_dir / ".mvenv.json"
            meta_file.write_text(json.dumps(auragrid_meta, indent=2), encoding="utf-8")

        # Update central index atomically
        all_records = {r.name: r.to_dict() for r in self.list_records()}
        all_records[record.name] = record.to_dict()
        try:
            self._write_catalog_atomic(all_records)
        except OSError as exc:
            _LOG.warning("Failed to update central mvenv catalog %s: %s", self.catalog_file, exc)

    def remove_record(self, name: str) -> bool:
        """
        Deregisters the record from the central catalog.
        """
        if self.catalog_file.exists():
            try:
                data = json.loads(self.catalog_file.read_text(encoding="utf-8"))
                if name in data:
                    del data[name]
                    self._write_catalog_atomic(data)
                    return True
            except (OSError, json.JSONDecodeError) as exc:
                _LOG.warning(
                    "Failed to remove '%s' from catalog %s: %s", name, self.catalog_file, exc
                )
        return False

    @staticmethod
    def _find_python_exe(venv_dir: Path) -> Optional[Path]:
        is_win = platform.system().lower() == "windows"
        if is_win:
            candidates = [
                venv_dir / "Scripts" / "python.exe",
                venv_dir / "python.exe",
                venv_dir / "base" / "python.exe",
            ]
        else:
            candidates = [
                venv_dir / "bin" / "python",
                venv_dir / "bin" / "python3",
                venv_dir / "python",
                venv_dir / "base" / "python",
            ]

        for c in candidates:
            if c.exists():
                return c
        return None

    @staticmethod
    def _find_pip_exe(venv_dir: Path) -> Optional[Path]:
        is_win = platform.system().lower() == "windows"
        if is_win:
            candidates = [
                venv_dir / "Scripts" / "pip.exe",
                venv_dir / "pip.exe",
                venv_dir / "base" / "pip.exe",
            ]
        else:
            candidates = [venv_dir / "bin" / "pip", venv_dir / "bin" / "pip3"]

        for c in candidates:
            if c.exists():
                return c
        return None

    @staticmethod
    def _calculate_dir_size(dir_path: Path) -> int:
        total = 0
        try:
            for root, _, files in os.walk(dir_path):
                for f in files:
                    fp = os.path.join(root, f)
                    try:
                        total += os.path.getsize(fp)
                    except OSError:
                        pass
        except Exception:
            pass
        return total
