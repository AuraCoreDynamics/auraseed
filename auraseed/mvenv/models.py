from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


@dataclass
class MvenvRecord:
    """
    Catalog record representing a managed virtual environment (mvenv).
    """

    name: str
    path: str
    python_path: str
    pip_path: str
    python_version: str
    base_interpreter: str
    created_at: str
    updated_at: str
    packages: List[str] = field(default_factory=list)
    size_bytes: int = 0
    is_sovereign: bool = True
    bundle_hash: Optional[str] = None
    version: str = "1.0.0"
    metadata: Dict[str, Any] = field(default_factory=dict)
    active_generation_id: Optional[str] = None
    lock_sha256: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MvenvRecord":
        return cls(
            name=data.get("name", ""),
            path=data.get("path", ""),
            python_path=data.get("python_path") or data.get("pythonPath", ""),
            pip_path=data.get("pip_path") or data.get("pipPath", ""),
            python_version=data.get("python_version") or data.get("pythonVersion", ""),
            base_interpreter=data.get("base_interpreter") or data.get("baseInterpreter", ""),
            created_at=data.get("created_at") or data.get("createdAt", ""),
            updated_at=data.get("updated_at") or data.get("updatedAt", ""),
            packages=list(data.get("packages") or []),
            size_bytes=int(data.get("size_bytes") or data.get("sizeBytes") or 0),
            is_sovereign=bool(
                data.get("is_sovereign")
                if "is_sovereign" in data
                else data.get("isSovereign", True)
            ),
            bundle_hash=data.get("bundle_hash") or data.get("bundleHash"),
            version=str(
                data.get("version") or (data.get("metadata") or {}).get("profileVersion") or "1.0.0"
            ),
            metadata=dict(data.get("metadata") or {}),
            active_generation_id=data.get("active_generation_id") or data.get("activeGenerationId"),
            lock_sha256=data.get("lock_sha256") or data.get("lockSha256"),
        )


@dataclass
class MvenvCreateRequest:
    """
    Options for creating a new managed virtual environment.
    """

    name: str
    base_python: Optional[str] = None
    packages: Optional[List[str]] = None
    requirements_file: Optional[str] = None
    sovereign: bool = True
    force: bool = False
    target_dir: Optional[str] = None
    tags: Optional[Dict[str, Any]] = None
    python_spec: Optional[str] = None
    adapter: str = "all"
    version: str = "1.0.0"


@dataclass
class MvenvBundleMetadata:
    """
    Header metadata bundled inside an exported mvenv .tar.gz archive.
    """

    name: str
    bundle_id: str
    bundle_hash: str
    created_at: str
    python_version: str
    platform: str
    arch: str
    packages: List[str] = field(default_factory=list)
    is_sovereign: bool = True
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MvenvBundleMetadata":
        return cls(
            name=data.get("name", ""),
            bundle_id=data.get("bundle_id") or data.get("bundleId", ""),
            bundle_hash=data.get("bundle_hash") or data.get("bundleHash", ""),
            created_at=data.get("created_at") or data.get("createdAt", ""),
            python_version=data.get("python_version") or data.get("pythonVersion", ""),
            platform=data.get("platform", ""),
            arch=data.get("arch", ""),
            packages=list(data.get("packages") or []),
            is_sovereign=bool(
                data.get("is_sovereign")
                if "is_sovereign" in data
                else data.get("isSovereign", True)
            ),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass
class MvenvProvenance:
    """
    Deterministic cryptographic provenance and lightweight SBOM record for a managed virtual environment.
    """

    mvenv_name: str
    mvenv_path: str
    python_path: str
    python_version: str
    sovereign: bool
    package_count: int
    packages: List[Dict[str, Any]] = field(default_factory=list)
    provenance_digest: str = ""
    generated_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MvenvProvenance":
        pkgs = [
            {
                "name": str(p.get("name", "")),
                "version": str(p.get("version", "")),
                "editable": bool(p.get("editable", False)),
            }
            for p in (data.get("packages") or [])
            if isinstance(p, dict)
        ]
        return cls(
            mvenv_name=str(data.get("mvenv_name") or data.get("mvenvName") or data.get("name", "")),
            mvenv_path=str(data.get("mvenv_path") or data.get("mvenvPath") or data.get("path", "")),
            python_path=str(data.get("python_path") or data.get("pythonPath", "")),
            python_version=str(data.get("python_version") or data.get("pythonVersion", "")),
            sovereign=bool(
                data.get("sovereign") if "sovereign" in data else data.get("is_sovereign", True)
            ),
            package_count=int(
                data["package_count"] if data.get("package_count") is not None else len(pkgs)
            ),
            packages=pkgs,
            provenance_digest=str(
                data.get("provenance_digest") or data.get("provenanceDigest", "")
            ),
            generated_at=str(data.get("generated_at") or data.get("generatedAt", "")),
        )


class GenerationState(str, Enum):
    """Lifecycle states for an immutable MVenv generation (Contract 4.2)."""

    STAGING = "staging"
    VERIFIED = "verified"
    ACTIVE = "active"
    RETIRED = "retired"
    FAILED = "failed"
    TOMBSTONED = "tombstoned"


VALID_GENERATION_TRANSITIONS: Dict[GenerationState, frozenset[GenerationState]] = {
    GenerationState.STAGING: frozenset({GenerationState.VERIFIED, GenerationState.FAILED}),
    GenerationState.VERIFIED: frozenset({GenerationState.ACTIVE, GenerationState.FAILED}),
    GenerationState.ACTIVE: frozenset({GenerationState.RETIRED}),
    GenerationState.RETIRED: frozenset({GenerationState.ACTIVE, GenerationState.TOMBSTONED}),
    GenerationState.FAILED: frozenset({GenerationState.TOMBSTONED}),
    GenerationState.TOMBSTONED: frozenset(),
}


def can_transition_generation(
    current: str | GenerationState, target: str | GenerationState
) -> bool:
    """Return True if a state transition is permitted by the generational state machine."""
    cur_state = GenerationState(current)
    tgt_state = GenerationState(target)
    return tgt_state in VALID_GENERATION_TRANSITIONS[cur_state]


@dataclass
class GenerationRecord:
    """Immutable receipt and ledger entry for a single MVenv generation (Contract 4.2)."""

    generation_id: str
    path: str
    state: str
    lock_sha256: str
    apps: List[str] = field(default_factory=list)
    backend: str = "pip"
    index_source: str = "local_wheelhouse"
    created_at_ms: int = 0
    promoted_at_ms: Optional[int] = None
    retired_at_ms: Optional[int] = None
    gc_deferred: bool = False
    last_gc_error: Optional[str] = None
    hash_enforced: bool = True
    lock_mode: str = "uv-hashed"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "GenerationRecord":
        promoted_raw = data.get("promoted_at_ms")
        retired_raw = data.get("retired_at_ms")
        return cls(
            generation_id=str(data.get("generation_id", "")),
            path=str(data.get("path", "")),
            state=GenerationState(str(data.get("state", GenerationState.STAGING.value))).value,
            lock_sha256=str(data.get("lock_sha256", "")),
            apps=[str(a) for a in (data.get("apps") or [])],
            backend=str(data.get("backend", "pip")),
            index_source=str(data.get("index_source", "local_wheelhouse")),
            created_at_ms=int(data.get("created_at_ms") or 0),
            promoted_at_ms=int(promoted_raw) if promoted_raw is not None else None,
            retired_at_ms=int(retired_raw) if retired_raw is not None else None,
            gc_deferred=bool(data.get("gc_deferred", False)),
            last_gc_error=(
                str(data["last_gc_error"]) if data.get("last_gc_error") is not None else None
            ),
            hash_enforced=bool(data.get("hash_enforced", True)),
            lock_mode=str(data.get("lock_mode", "uv-hashed")),
        )


@dataclass
class ProfileGenerationRegistry:
    """Per-profile generational ledger persisted at ``mvenvs/<profile>/registry.json``."""

    profile_name: str
    schema_version: int = 1
    active_generation_id: Optional[str] = None
    retain_retired_count: int = 1
    generations: Dict[str, GenerationRecord] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": int(self.schema_version),
            "profile_name": self.profile_name,
            "active_generation_id": self.active_generation_id,
            "retain_retired_count": int(self.retain_retired_count),
            "generations": {gid: rec.to_dict() for gid, rec in self.generations.items()},
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ProfileGenerationRegistry":
        raw_gens = data.get("generations") or {}
        generations: Dict[str, GenerationRecord] = {}
        if isinstance(raw_gens, dict):
            for gid, item in raw_gens.items():
                if isinstance(item, dict):
                    rec = GenerationRecord.from_dict(
                        {**item, "generation_id": item.get("generation_id") or gid}
                    )
                    generations[str(gid)] = rec
        active_id = data.get("active_generation_id")
        return cls(
            schema_version=int(data.get("schema_version") or 1),
            profile_name=str(data.get("profile_name", "")),
            active_generation_id=str(active_id) if active_id is not None else None,
            retain_retired_count=int(
                data["retain_retired_count"] if data.get("retain_retired_count") is not None else 1
            ),
            generations=generations,
        )


@dataclass
class ProfileDiagnosticsSummary:
    """Per-profile generational and GC status entry matching Contract 4.3 ``profiles[*]``."""

    profile_name: str
    active_generation_id: Optional[str] = None
    retired_count: int = 0
    tombstoned_count: int = 0
    gc_deferred_count: int = 0
    relink_drift: int = 0
    hash_enforced: bool = True
    lock_mode: str = "uv-hashed"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ProfileDiagnosticsSummary":
        active_id = data.get("active_generation_id")
        return cls(
            profile_name=str(data.get("profile_name", "")),
            active_generation_id=str(active_id) if active_id is not None else None,
            retired_count=int(data.get("retired_count") or 0),
            tombstoned_count=int(data.get("tombstoned_count") or 0),
            gc_deferred_count=int(data.get("gc_deferred_count") or 0),
            relink_drift=int(data.get("relink_drift") or 0),
            hash_enforced=bool(data.get("hash_enforced", True)),
            lock_mode=str(data.get("lock_mode", "uv-hashed")),
        )


@dataclass
class RuntimeDiagnosticsSnapshot:
    """Canonical runtime diagnostics snapshot matching Contract 4.3 wire keys."""

    backend_kind: str
    backend_path: Optional[str]
    backend_version: Optional[str]
    uv_cache_dir: str
    cache_same_volume: bool
    active_index_source: str
    active_index_url: Optional[str]
    warnings: List[str] = field(default_factory=list)
    profiles: List[ProfileDiagnosticsSummary] = field(default_factory=list)

    def to_runtime_dict(self) -> Dict[str, Any]:
        """Return the Contract 4.3 ``runtime`` object keys (without nested ``profiles``)."""
        return {
            "backend_kind": self.backend_kind,
            "backend_path": self.backend_path,
            "backend_version": self.backend_version,
            "uv_cache_dir": self.uv_cache_dir,
            "cache_same_volume": bool(self.cache_same_volume),
            "active_index_source": self.active_index_source,
            "active_index_url": self.active_index_url,
            "warnings": list(self.warnings),
        }

    def to_dict(self) -> Dict[str, Any]:
        payload = self.to_runtime_dict()
        payload["profiles"] = [p.to_dict() for p in self.profiles]
        return payload

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RuntimeDiagnosticsSnapshot":
        profiles = [
            ProfileDiagnosticsSummary.from_dict(item)
            for item in (data.get("profiles") or [])
            if isinstance(item, dict)
        ]
        return cls(
            backend_kind=str(data.get("backend_kind", "pip")),
            backend_path=(
                str(data["backend_path"]) if data.get("backend_path") is not None else None
            ),
            backend_version=(
                str(data["backend_version"]) if data.get("backend_version") is not None else None
            ),
            uv_cache_dir=str(data.get("uv_cache_dir", "")),
            cache_same_volume=bool(data.get("cache_same_volume", False)),
            active_index_source=str(data.get("active_index_source", "upstream_index")),
            active_index_url=(
                str(data["active_index_url"]) if data.get("active_index_url") is not None else None
            ),
            warnings=[str(w) for w in (data.get("warnings") or [])],
            profiles=profiles,
        )
