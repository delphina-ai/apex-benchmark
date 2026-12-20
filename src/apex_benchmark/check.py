"""The one check every warehouse runs after a load: it holds exactly the release.

A warehouse only has to answer three questions: which tables are in the release's schemas, what
type each column has in its own type names, and what a profile query returns. The comparison is
the same for all of them, so DuckDB, Databricks and Snowflake are held to identical evidence.
"""

from collections.abc import Mapping
from typing import Protocol

from apex_benchmark.profile import Value, differences, reference_profile
from apex_benchmark.release import LogicalType, Release, Table


class WarehouseError(Exception):
    """The warehouse refused a statement, or is not set up as AGENTS.md asks."""


class Inspectable(Protocol):
    def tables(self, schemas: tuple[str, ...]) -> set[tuple[str, str]]:
        """Every table in those schemas, as lower-case `(schema, table)`."""
        ...

    def column_types(self, table: Table) -> dict[str, str]:
        """The table's columns, with the warehouse's own name for each type, upper case. Names are
        compared case-insensitively: Snowflake reports them upper case, the release has them as written."""
        ...

    def profile(self, table: Table) -> dict[str, Value]:
        """The table's profile (see `apex_benchmark.profile`), with values normalized."""
        ...


def verify(release: Release, warehouse: Inspectable, type_names: Mapping[LogicalType, str]) -> list[str]:
    """Every way the warehouse differs from the release; empty when it holds exactly the release."""
    found = warehouse.tables(release.schemas)
    expected = {(t.schema.lower(), t.name.lower()) for t in release.tables}
    problems = [f"{s}.{n}: not in the release" for s, n in sorted(found - expected)]
    problems += [f"{s}.{n}: missing" for s, n in sorted(expected - found)]
    for table in release.tables:
        if (table.schema.lower(), table.name.lower()) not in found:
            continue
        types = {name.lower(): kind for name, kind in warehouse.column_types(table).items()}
        wanted = {c.name.lower(): type_names[c.type] for c in table.columns}
        if types != wanted:
            problems.append(f"{table.label}: columns {types}, the release has {wanted}")
            continue
        problems += [f"{table.label}: {p}" for p in differences(reference_profile(table), warehouse.profile(table))]
    return problems
