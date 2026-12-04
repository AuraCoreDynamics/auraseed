import json
import dataclasses
import platform
from pathlib import Path
from auraseed.models import SeedManifest


def write_seed_manifest(venv_path: Path, manifest: SeedManifest) -> None:
    """
    Generates seed-manifest.json recording selection lineage, default status, and host alternatives.
    """
    manifest_path = venv_path / "seed-manifest.json"
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(dataclasses.asdict(manifest), f, indent=2)


def generate_launchers(venv_path: Path) -> None:
    """
    Generates static .cmd/.sh launcher wrappers (auraseed-run).
    """
    is_windows = platform.system().lower() == "windows"
    if is_windows:
        bin_dir = venv_path / "bin"
        base_dir = venv_path / "base"
        scripts_dir = venv_path / "Scripts"
        activate_bat = scripts_dir / "activate.bat"

        # Update activate.bat to include bin and base in PATH if not present (preserving @echo off at top)
        if activate_bat.exists():
            try:
                act_content = activate_bat.read_text(encoding="utf-8", errors="ignore")
                path_addition = f'set "PATH={bin_dir};{base_dir};%PATH%"\r\n'
                if str(bin_dir) not in act_content:
                    if act_content.lstrip().lower().startswith("@echo off"):
                        idx = act_content.lower().find("@echo off")
                        line_end = act_content.find("\n", idx)
                        if line_end != -1:
                            updated_act = (
                                act_content[: line_end + 1]
                                + path_addition
                                + act_content[line_end + 1 :]
                            )
                        else:
                            updated_act = act_content + "\r\n" + path_addition
                    else:
                        updated_act = "@echo off\r\n" + path_addition + act_content
                    activate_bat.write_text(updated_act, encoding="utf-8")
            except OSError:
                pass

        launcher_path = scripts_dir / "auraseed-run.cmd"
        content = (
            "@echo off\r\n"
            f'set "PATH={bin_dir};{base_dir};{scripts_dir};%PATH%"\r\n'
            f'if exist "{activate_bat}" call "{activate_bat}"\r\n'
            f'"{scripts_dir / "python.exe"}" %*\r\n'
        )
        with open(launcher_path, "w", encoding="utf-8") as f:
            f.write(content)

        root_launcher = venv_path / "auraseed-run.cmd"
        root_content = f'@echo off\r\ncall "{launcher_path}" %*\r\n'
        with open(root_launcher, "w", encoding="utf-8") as f:
            f.write(root_content)
    else:
        launcher_path = venv_path / "bin" / "auraseed-run.sh"
        activate_sh = venv_path / "bin" / "activate"
        python_bin = venv_path / "bin" / "python"
        content = (
            "#!/bin/sh\n"
            f'if [ -f "{activate_sh}" ]; then\n'
            f'    . "{activate_sh}"\n'
            "fi\n"
            'if [ "$#" -eq 0 ]; then\n'
            f'    exec "{python_bin}"\n'
            "fi\n"
            'exec "$@"\n'
        )
        with open(launcher_path, "w", encoding="utf-8") as f:
            f.write(content)
        launcher_path.chmod(0o755)
