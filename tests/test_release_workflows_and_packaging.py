"""Guard tests matching GitHub release, PyPI publish, and Conda build workflows."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _read_recipe_meta() -> str:
    return (_REPO_ROOT / "recipe" / "meta.yaml").read_text(encoding="utf-8")


def test_all_release_manifests_share_version_and_python_floor() -> None:
    pyproject = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    expected_version = pyproject["project"]["version"]
    expected_python = pyproject["project"]["requires-python"]
    assert expected_python == ">=3.11"
    assert pyproject["project"]["dependencies"] == []

    manifest = json.loads((_REPO_ROOT / "app.manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == expected_version

    openapi = json.loads((_REPO_ROOT / "auraseed" / "openapi.json").read_text(encoding="utf-8"))
    assert openapi["info"]["version"] == expected_version

    init_text = (_REPO_ROOT / "auraseed" / "__init__.py").read_text(encoding="utf-8")
    init_match = re.search(r'^__version__\s*=\s*"([^"]+)"', init_text, re.MULTILINE)
    assert init_match is not None
    assert init_match.group(1) == expected_version

    recipe = _read_recipe_meta()
    recipe_ver_match = re.search(r'{%\s*set\s+version\s*=\s*"([^"]+)"\s*%}', recipe)
    assert recipe_ver_match is not None
    assert recipe_ver_match.group(1) == expected_version
    assert "python >=3.10" not in recipe
    assert recipe.count("python >=3.11") >= 2


def test_publish_workflow_skips_editable_self_on_pip_audit() -> None:
    publish_yml = (_REPO_ROOT / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")
    audit_lines = [line.strip() for line in publish_yml.splitlines() if "pip-audit" in line]
    assert audit_lines, "publish.yml must run pip-audit"
    for line in audit_lines:
        assert "--skip-editable" in line, (
            f"publish.yml pip-audit must pass --skip-editable to avoid failing on "
            f"unpublished local version: {line}"
        )
        assert "--strict" not in line, (
            f"publish.yml pip-audit must not combine --strict with --skip-editable "
            f"(pip-audit exits 1 on skipped editable distributions under --strict): {line}"
        )


def test_conda_workflow_installs_conda_build_in_base_and_calls_conda_build() -> None:
    conda_yml = (_REPO_ROOT / ".github" / "workflows" / "conda.yml").read_text(encoding="utf-8")
    assert "conda install -n base -y conda-build" in conda_yml
    assert "conda run -n base conda-build recipe" in conda_yml


def test_wheel_build_includes_openapi_json_and_zero_runtime_deps(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--wheel-dir",
            str(dist_dir),
            str(_REPO_ROOT),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"wheel build failed:\n{proc.stdout}\n{proc.stderr}"
    wheels = list(dist_dir.glob("auraseed-*.whl"))
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0]) as zf:
        names = set(zf.namelist())
        assert "auraseed/openapi.json" in names
        assert "auraseed/provision/backend.py" in names
        assert "auraseed/provision/resolver.py" in names
        assert "auraseed/mvenv/generations.py" in names
        meta_candidates = [n for n in names if n.endswith(".dist-info/METADATA")]
        assert len(meta_candidates) == 1
        meta_text = zf.read(meta_candidates[0]).decode("utf-8")
        req_lines = [
            line.strip() for line in meta_text.splitlines() if line.startswith("Requires-Dist:")
        ]
        unconditional = [line for line in req_lines if "; extra ==" not in line]
        assert unconditional == [], f"Unexpected runtime dependencies in wheel: {unconditional}"
