"""Every dependency a pyproject declares is written by its lower-case name.

Dependabot looks a pin up by the package's normalised name, which is lower
case, and its uv updater rewrites the pin with a case-sensitive match. A pin
written `"PyYAML==6.0.3"` is never matched, so Dependabot's weekly job reports
"Content did not change!" for it and the package is never updated. pip and uv
read names case-insensitively, so lower case changes nothing else.

Every package's pyproject is scanned, so a new adapter is covered without an
edit here.
"""

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PYPROJECTS = [
    ROOT / "pyproject.toml",
    ROOT / "contract" / "pyproject.toml",
    *sorted((ROOT / "adapters").glob("*/pyproject.toml")),
]

_NAME = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _declared(pyproject: Path) -> list[str]:
    """Every requirement string of [project] and [dependency-groups]."""
    data = tomllib.loads(pyproject.read_text())
    project = data.get("project", {})
    requirements = list(project.get("dependencies", []))
    for extra in project.get("optional-dependencies", {}).values():
        requirements.extend(extra)
    for group in data.get("dependency-groups", {}).values():
        # A group can also hold {include-group = "..."} tables.
        requirements.extend(entry for entry in group if isinstance(entry, str))
    return requirements


def test_every_package_pyproject_is_scanned():
    assert len(PYPROJECTS) >= 5, PYPROJECTS
    assert all(path.is_file() for path in PYPROJECTS)


def test_every_dependency_is_written_by_its_lower_case_name():
    offenders = []
    for pyproject in PYPROJECTS:
        for requirement in _declared(pyproject):
            match = _NAME.match(requirement)
            assert match, f"{pyproject.relative_to(ROOT)}: cannot read a name from {requirement!r}"
            name = match.group(1)
            if name != name.lower():
                offenders.append(f"{pyproject.relative_to(ROOT)}: {requirement!r} -> {name.lower()!r}")
    assert not offenders, "write these pins in lower case:\n" + "\n".join(offenders)
