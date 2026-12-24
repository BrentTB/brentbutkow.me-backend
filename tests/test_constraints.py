"""constraints.txt must lock every package an install can pull in.

pip ignores a missing constraint silently, so a dependency added without regenerating the file would
float: that is how tokenizers 1.0 broke the daily rebuild with no code change.
"""

import re
import tomllib
from importlib.metadata import PackageNotFoundError, requires
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

_ROOT = Path(__file__).resolve().parents[1]


def _locked() -> set[str]:
    lines = (_ROOT / "constraints.txt").read_text().splitlines()
    pins = (re.match(r"([A-Za-z0-9._-]+)==\S+", line) for line in lines)
    return {canonicalize_name(pin[1]) for pin in pins if pin}


def _installed_requirements(roots: list[str]) -> set[str]:
    """Every package `roots` need in this environment, following dependencies of dependencies."""
    pending = [Requirement(root) for root in roots]
    visited: set[tuple[str, frozenset[str]]] = set()
    while pending:
        req = pending.pop()
        key = (canonicalize_name(req.name), frozenset(req.extras))
        if key in visited:
            continue
        visited.add(key)
        try:
            children = requires(req.name) or []
        except PackageNotFoundError:  # build backend: not installed, still counted
            continue
        for child in map(Requirement, children):
            marker = child.marker
            if marker is None or any(marker.evaluate({"extra": e}) for e in ("", *req.extras)):
                pending.append(child)
    return {name for name, _ in visited}


def test_every_dependency_is_locked():
    pyproject = tomllib.loads((_ROOT / "pyproject.toml").read_text())
    project = pyproject["project"]
    roots = ["pip", *pyproject["build-system"]["requires"], *project["dependencies"]]
    for extra in project["optional-dependencies"].values():
        roots += extra

    needed = _installed_requirements(roots)

    assert "starlette" in needed  # reached only through fastapi, so the walk is transitive
    missing = sorted(needed - _locked())
    assert not missing, f"not in constraints.txt, regenerate it (see README.md): {missing}"
