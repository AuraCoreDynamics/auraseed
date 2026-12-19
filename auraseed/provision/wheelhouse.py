import subprocess
import platform
from pathlib import Path
from typing import List
from auraseed._win32 import windowless_creationflags
from auraseed.provision.backend import IndexSpec
from auraseed.provision.base import BaseProvisioner


class WheelhouseProvisioner(BaseProvisioner):
    """
    Offline --no-index provisioner for air-gapped systems.
    """

    def __init__(self, wheelhouse_path: Path):
        self.wheelhouse_path = wheelhouse_path

    def to_index_spec(self, only_binary_all: bool = False) -> IndexSpec:
        """Return an ``IndexSpec`` describing this local wheelhouse."""
        return IndexSpec(
            source="local_wheelhouse",
            index_url=None,
            find_links=Path(self.wheelhouse_path),
            offline=True,
            only_binary_all=only_binary_all,
        )

    def install_packages(self, venv_path: Path, packages: List[str]) -> None:
        is_windows = platform.system().lower() == "windows"
        pip_exe = venv_path / "Scripts" / "pip.exe" if is_windows else venv_path / "bin" / "pip"

        cmd = [
            str(pip_exe),
            "install",
            "--no-index",
            f"--find-links={self.wheelhouse_path}",
        ] + packages
        subprocess.run(
            cmd,
            check=True,
            capture_output=True,
            text=True,
            creationflags=windowless_creationflags(),
        )
