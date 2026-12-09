from dataclasses import dataclass, field, asdict
from typing import Dict, Any, List, Optional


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
                data.get("version")
                or (data.get("metadata") or {}).get("profileVersion")
                or "1.0.0"
            ),
            metadata=dict(data.get("metadata") or {}),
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
