import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Dict, Optional

from auraseed import __version__
from auraseed.mvenv.manager import MvenvManager
from auraseed.mvenv.models import MvenvRecord

_LOG = logging.getLogger(__name__)


def _validate_mvenv_name(mvenv_name: str) -> str:
    if (
        not mvenv_name
        or mvenv_name in {".", ".."}
        or "/" in mvenv_name
        or "\\" in mvenv_name
        or "\x00" in mvenv_name
    ):
        raise ValueError(f"Invalid mvenv name: {mvenv_name!r}")
    return mvenv_name


class P2PVenvClient:
    """
    P2P Virtual Environment Transfer Client.
    Allows worker nodes without local build tools or compilers to pull pre-compiled,
    sovereign mvenv bundles from peer nodes across the grid.
    """

    def __init__(self, manager: Optional[MvenvManager] = None):
        self.manager = manager or MvenvManager()

    def fetch_bundle_from_peer(
        self, peer_url: str, mvenv_name: str, force: bool = True
    ) -> MvenvRecord:
        """
        Fetches an mvenv bundle from a peer node and registers it in the local catalog.
        """
        safe_name = _validate_mvenv_name(mvenv_name)
        base_url = peer_url.rstrip("/")
        encoded_name = urllib.parse.quote(safe_name, safe="")
        endpoint = f"{base_url}/api/v1/mvenv/{encoded_name}/bundle"

        temp_bundle = (
            self.manager.root_path / f".tmp_peer_fetch_{os.getpid()}_{uuid.uuid4().hex[:8]}.tar.gz"
        )

        req = urllib.request.Request(
            endpoint, headers={"User-Agent": f"AuraSeed-P2P/{__version__}"}
        )
        try:
            with urllib.request.urlopen(req, timeout=300) as response:
                if getattr(response, "status", 200) != 200:
                    err_msg = response.read().decode("utf-8", errors="ignore")
                    raise RuntimeError(f"Peer returned HTTP {response.status}: {err_msg}")

                with open(temp_bundle, "wb") as out_f:
                    while chunk := response.read(65536):
                        out_f.write(chunk)

            rec = self.manager.import_bundle(temp_bundle, target_name=safe_name, force=force)
            return rec
        finally:
            if temp_bundle.exists():
                try:
                    os.remove(temp_bundle)
                except OSError as exc:
                    _LOG.warning("Failed to remove temporary peer bundle %s: %s", temp_bundle, exc)

    def push_bundle_to_peer(self, peer_url: str, mvenv_name: str) -> Dict[str, Any]:
        """
        Exports a local mvenv and pushes it to a peer node's AuraSeed API.
        """
        safe_name = _validate_mvenv_name(mvenv_name)
        rec = self.manager.get_venv(safe_name)
        if not rec:
            raise KeyError(f"Local mvenv '{mvenv_name}' not found.")

        bundle_path = self.manager.export_bundle(safe_name)
        base_url = peer_url.rstrip("/")
        endpoint = f"{base_url}/api/v1/mvenv/bundle"

        bundle_size = bundle_path.stat().st_size
        with open(bundle_path, "rb") as f:
            req = urllib.request.Request(
                endpoint,
                data=f,
                headers={
                    "Content-Type": "application/gzip",
                    "X-Mvenv-Name": safe_name,
                    "Content-Length": str(bundle_size),
                    "User-Agent": f"AuraSeed-P2P/{__version__}",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=300) as response:
                resp_body = response.read().decode("utf-8")
                return json.loads(resp_body)
