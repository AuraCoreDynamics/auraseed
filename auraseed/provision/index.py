import subprocess
import platform
from pathlib import Path
from typing import List, Optional
from auraseed._win32 import windowless_creationflags
from auraseed.provision.backend import IndexSpec
from auraseed.provision.base import BaseProvisioner


class PrivateIndexProvisioner(BaseProvisioner):
    """
    Enterprise mirror --index-url installer.
    """

    def __init__(
        self, index_url: str, trusted_host: Optional[str] = None, cert: Optional[str] = None
    ):
        self.index_url = index_url
        self.trusted_host = trusted_host
        self.cert = cert

    def to_index_spec(self, only_binary_all: bool = False) -> IndexSpec:
        """Return an ``IndexSpec`` describing this private package index."""
        trusted_hosts = (self.trusted_host,) if self.trusted_host else ()
        return IndexSpec(
            source="upstream_index",
            index_url=self.index_url,
            find_links=None,
            offline=False,
            trusted_hosts=trusted_hosts,
            cert=self.cert,
            only_binary_all=only_binary_all,
        )

    def install_packages(self, venv_path: Path, packages: List[str]) -> None:
        is_windows = platform.system().lower() == "windows"
        pip_exe = venv_path / "Scripts" / "pip.exe" if is_windows else venv_path / "bin" / "pip"

        cmd = [str(pip_exe), "install", f"--index-url={self.index_url}"]
        if self.trusted_host:
            cmd.extend(["--trusted-host", self.trusted_host])
        if self.cert:
            cmd.extend(["--cert", self.cert])
        cmd.extend(packages)
        subprocess.run(
            cmd,
            check=True,
            capture_output=True,
            text=True,
            creationflags=windowless_creationflags(),
        )
