"""The package installs on its own, so nothing in it may import what `pyproject.toml` does not declare.

Every import must be the standard library, a declared dependency or the package itself. A module that
only happens to be installed locally would work here and break for everyone else.
"""

import ast
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Distribution name -> the module it installs, where they differ.
MODULE_OF = {"databricks-sdk": "databricks", "snowflake-connector-python": "snowflake"}


def _declared() -> set[str]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    names = [*project["project"]["dependencies"], *(d for g in project["dependency-groups"].values() for d in g)]
    distributions: set[str] = {name.split(">")[0].split("=")[0].split("<")[0].strip() for name in names}
    return {(MODULE_OF.get(d) or d).replace("-", "_") for d in distributions}


def _imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Import):
            found |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module.split(".")[0])
    return found


def test_every_import_is_stdlib_a_dependency_or_the_package() -> None:
    allowed = set(sys.stdlib_module_names) | _declared() | {"apex_benchmark", "conftest", "fake_hub"}
    strays = {
        f"{path.relative_to(ROOT)}: {module}"
        for path in ROOT.glob("[st]*/**/*.py")
        for module in _imports(path) - allowed
    }

    assert strays == set()
