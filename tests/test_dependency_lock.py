"""requirements.lock: every build installs the same, checked libraries.

The lock is made from requirements.txt by scripts/lock_dependencies.sh. These tests catch a lock
that has fallen behind requirements.txt, a library without a checksum, the CUDA build of torch
slipping in, and an image or CI job that installs without the lock.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "requirements.lock"
INSTALL_FROM_LOCK = "pip install --require-hashes --no-deps -r requirements.lock"


def _requirements() -> list[Requirement]:
    lines = (ROOT / "requirements.txt").read_text().splitlines()
    return [Requirement(line) for line in lines if line.strip() and not line.startswith("#")]


def _locked() -> dict[str, tuple[str, list[str]]]:
    """Name -> (version, checksums) for every library in the lock."""
    entries: dict[str, tuple[str, list[str]]] = {}
    current = None
    for line in LOCK.read_text().splitlines():
        match = re.match(r"^([A-Za-z0-9._-]+)==([^ ;\\]+)", line)
        if match:
            current = canonicalize_name(match.group(1))
            entries[current] = (match.group(2), [])
            continue
        hashed = re.search(r"--hash=sha256:([0-9a-f]{64})", line)
        if hashed and current:
            entries[current][1].append(hashed.group(1))
    return entries


def test_every_required_library_is_locked_at_an_allowed_version():
    locked = _locked()
    for requirement in _requirements():
        name = canonicalize_name(requirement.name)
        assert name in locked, f"{requirement.name} is in requirements.txt but not in requirements.lock"
        version = locked[name][0]
        assert requirement.specifier.contains(Version(version), prereleases=True), (
            f"requirements.lock has {requirement.name}=={version}, which requirements.txt "
            f"({requirement}) doesn't allow. Run scripts/lock_dependencies.sh."
        )


def test_every_locked_library_has_a_checksum():
    locked = _locked()
    assert len(locked) > 50
    missing = [name for name, (_, hashes) in locked.items() if not hashes]
    assert not missing, f"no checksum for: {missing}"


def test_torch_is_the_cpu_build_without_cuda_libraries():
    locked = _locked()
    assert locked["torch"][0].endswith("+cpu")
    assert "--extra-index-url https://download.pytorch.org/whl/cpu" in LOCK.read_text()
    cuda = [name for name in locked if name.startswith("nvidia-") or name == "triton"]
    assert not cuda, f"CUDA libraries in the lock: {cuda}"


def test_images_install_only_from_the_lock():
    for dockerfile in ("docker/backend.Dockerfile", "docker/mcp.Dockerfile"):
        text = (ROOT / dockerfile).read_text()
        assert INSTALL_FROM_LOCK in text, dockerfile
        assert "COPY requirements.txt requirements.lock" in text, dockerfile
        installs = [line for line in text.splitlines() if "pip install" in line]
        assert installs == [f"RUN {INSTALL_FROM_LOCK}"], f"{dockerfile} installs outside the lock: {installs}"


def test_ci_installs_from_the_lock():
    for workflow in (".github/workflows/ci.yml", ".github/workflows/integration.yml"):
        text = (ROOT / workflow).read_text()
        assert INSTALL_FROM_LOCK in text, workflow
        assert "pip install -r requirements.txt" not in text, workflow
        assert "cache-dependency-path: requirements.lock" in text, workflow


def test_package_metadata_lists_every_runtime_library():
    """pip install of the package must bring every library the backend imports."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    declared = {canonicalize_name(Requirement(dep).name) for dep in project["dependencies"]}
    test_only = {"pytest"}
    needed = {canonicalize_name(req.name) for req in _requirements()} - test_only
    assert needed <= declared, f"in requirements.txt but not pyproject.toml: {sorted(needed - declared)}"
