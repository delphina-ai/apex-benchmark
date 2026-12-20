"""Load a release into Databricks as native Delta tables, and verify the load.

The catalog is the reader's: they create it under the release's database name and grant the loader
`USE CATALOG` and `CREATE SCHEMA` (see AGENTS.md). The loader never creates or drops a catalog. Inside
it, the loader

1. stages the Parquet files in a volume of its own schema, `_apex_staging`;
2. replaces each of the release's schemas whole, so nothing from an earlier load lingers;
3. creates every table with the declared types, never inferred: `BIGINT` stays `BIGINT`, a
   timestamp without a time zone is `TIMESTAMP_NTZ`, one with a time zone is `TIMESTAMP`;
4. fills each table from its staged files, casting every column to its declared type;
5. drops the staging schema, also when a step fails, so the system under test never sees it.

Any other schema in the catalog is left alone. `load_plan` is pure: the dry run prints it, and
`load` executes it.
"""

import datetime as dt
import os
import time
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Protocol

from databricks.sdk import WorkspaceClient
from databricks.sdk.errors.base import DatabricksError
from databricks.sdk.service.sql import ExecuteStatementRequestOnWaitTimeout, StatementResponse, StatementState

from apex_benchmark import check
from apex_benchmark.check import WarehouseError
from apex_benchmark.profile import Value, normalize, profile_query
from apex_benchmark.release import Dialect, LogicalType, Release, Table

DIALECT: Dialect = "databricks"

DATABRICKS_TYPES = {
    LogicalType.STRING: "STRING",
    LogicalType.INTEGER: "BIGINT",
    LogicalType.DOUBLE: "DOUBLE",
    LogicalType.BOOLEAN: "BOOLEAN",
    LogicalType.DATE: "DATE",
    LogicalType.TIMESTAMP: "TIMESTAMP_NTZ",
    LogicalType.TIMESTAMP_TZ: "TIMESTAMP",
}
STAGING_SCHEMA = "_apex_staging"
STAGING_VOLUME = "files"


def quote(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def literal(text: str) -> str:
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def catalog_name(release: Release) -> str:
    """Unity Catalog stores names in lower case; `APEX_ANALYTICS_DB.crm.accounts` still resolves."""
    return release.database.lower()


def table_name(release: Release, table: Table) -> str:
    return f"{quote(catalog_name(release))}.{quote(table.schema)}.{quote(table.name)}"


def staged_folder(release: Release, table: Table) -> str:
    return f"/Volumes/{catalog_name(release)}/{STAGING_SCHEMA}/{STAGING_VOLUME}/{table.schema}/{table.name}/"


@dataclass(frozen=True)
class Sql:
    statement: str


@dataclass(frozen=True)
class Upload:
    local: Path
    remote: str


Step = Sql | Upload


def load_plan(release: Release, only: Sequence[str] = ()) -> tuple[list[Step], list[Step]]:
    """The load's steps, and the clean-up steps that run after them whatever happened.

    `only` names tables as `schema.table`: just those are replaced, each on its own with `CREATE OR
    REPLACE` so it keeps its grants, and every other table and schema stays as it is. Without it, every
    release schema is dropped and rebuilt.
    """
    release = release.for_dialect(DIALECT)
    catalog = quote(catalog_name(release))
    staging = f"{catalog}.{quote(STAGING_SCHEMA)}"
    tables = selected_tables(release, only)
    steps: list[Step] = [
        Sql(f"DROP SCHEMA IF EXISTS {staging} CASCADE"),
        Sql(f"CREATE SCHEMA {staging}"),
        Sql(f"CREATE VOLUME {staging}.{quote(STAGING_VOLUME)}"),
    ]
    for table in tables:
        folder = staged_folder(release, table)
        steps += [Upload(local=file, remote=folder + file.name) for file in table.files]
    if only:
        for schema in sorted({table.schema for table in tables}):
            steps.append(Sql(f"CREATE SCHEMA IF NOT EXISTS {catalog}.{quote(schema)}"))
    else:
        for schema in release.schemas:
            steps += [
                Sql(f"DROP SCHEMA IF EXISTS {catalog}.{quote(schema)} CASCADE"),
                Sql(f"CREATE SCHEMA {catalog}.{quote(schema)}"),
            ]
    create = "CREATE OR REPLACE TABLE" if only else "CREATE TABLE"
    for table in tables:
        columns = ", ".join(f"{quote(c.name)} {DATABRICKS_TYPES[c.type]}" for c in table.columns)
        names = ", ".join(quote(c.name) for c in table.columns)
        casts = ", ".join(f"CAST({quote(c.name)} AS {DATABRICKS_TYPES[c.type]})" for c in table.columns)
        steps += [
            Sql(f"{create} {table_name(release, table)} ({columns})"),
            Sql(
                f"INSERT INTO {table_name(release, table)} ({names}) "
                f"SELECT {casts} FROM read_files({literal(staged_folder(release, table))}, format => 'parquet')"
            ),
        ]
    return steps, [Sql(f"DROP SCHEMA IF EXISTS {staging} CASCADE")]


def selected_tables(release: Release, only: Sequence[str]) -> list[Table]:
    """The release's tables named in `only` (`schema.table`, any case), or all of them."""
    if not only:
        return list(release.tables)
    by_name = {f"{t.schema}.{t.name}".lower(): t for t in release.tables}
    if unknown := [name for name in only if name.lower() not in by_name]:
        raise WarehouseError(f"not tables of the release: {', '.join(unknown)}")
    return [by_name[name] for name in dict.fromkeys(name.lower() for name in only)]


class Databricks(Protocol):
    def sql(self, statement: str) -> list[tuple[Value, ...]]:
        """The statement's rows, every value already in Python form (see `parse_value`)."""
        ...

    def upload(self, local: Path, remote: str) -> None: ...


def load(release: Release, workspace: Databricks, only: Sequence[str] = ()) -> list[str]:
    """Run the plan (every table, or the ones `only` names). Returns the catalog's other schemas, left alone."""
    release = release.for_dialect(DIALECT)
    catalog = catalog_name(release)
    if not workspace.sql(f"SHOW CATALOGS LIKE {literal(catalog)}"):
        raise WarehouseError(
            f"catalog {catalog} does not exist, or the loader cannot see it; create it and grant the loader "
            "USE CATALOG and CREATE SCHEMA on it (see AGENTS.md)"
        )
    others = sorted(
        str(row[0])
        for row in workspace.sql(f"SHOW SCHEMAS IN {quote(catalog)}")
        if str(row[0]).lower() not in {s.lower() for s in release.schemas} | {STAGING_SCHEMA, "information_schema"}
    )
    steps, cleanup = load_plan(release, only)
    try:
        for step in steps:
            _run(workspace, step)
    finally:
        for step in cleanup:
            _run(workspace, step)
    return others


def _run(workspace: Databricks, step: Step) -> None:
    match step:
        case Sql(statement):
            workspace.sql(statement)
        case Upload(local, remote):
            workspace.upload(local, remote)


def verify(release: Release, workspace: Databricks) -> list[str]:
    release = release.for_dialect(DIALECT)
    problems = check.verify(release, _Inspector(release, workspace), DATABRICKS_TYPES)
    catalog = quote(catalog_name(release))
    leftover = workspace.sql(
        f"SELECT schema_name FROM {catalog}.information_schema.schemata WHERE schema_name = {literal(STAGING_SCHEMA)}"
    )
    return problems + ([f"staging schema {STAGING_SCHEMA} still exists"] if leftover else [])


class _Inspector:
    def __init__(self, release: Release, workspace: Databricks) -> None:
        self.release = release
        self.workspace = workspace
        self.catalog = quote(catalog_name(release))

    def tables(self, schemas: tuple[str, ...]) -> set[tuple[str, str]]:
        listed = ", ".join(literal(schema.lower()) for schema in schemas)
        rows = self.workspace.sql(
            f"SELECT table_schema, table_name FROM {self.catalog}.information_schema.tables "
            f"WHERE lower(table_schema) IN ({listed})"
        )
        return {(str(schema).lower(), str(name).lower()) for schema, name in rows}

    def column_types(self, table: Table) -> dict[str, str]:
        rows = self.workspace.sql(
            # `full_data_type` is the SQL name (`bigint`, `decimal(38,0)`); `data_type` says `LONG` for a BIGINT.
            f"SELECT column_name, full_data_type FROM {self.catalog}.information_schema.columns "
            f"WHERE table_schema = {literal(table.schema.lower())} AND table_name = {literal(table.name.lower())} "
            "ORDER BY ordinal_position"
        )
        return {str(name): str(kind).upper() for name, kind in rows}

    def profile(self, table: Table) -> dict[str, Value]:
        labels, sql = profile_query(table_name(self.release, table), table.columns, quote)
        [row] = self.workspace.sql(sql)
        return dict(zip(labels, row, strict=True))


def parse_value(text: str | None, type_text: str) -> Value:
    """A value as the statement API returns it (always text), in the form `profile.normalize` gives."""
    if text is None:
        return None
    kind = type_text.upper()
    if kind in {"BIGINT", "INT", "SMALLINT", "TINYINT", "LONG", "SHORT", "BYTE"}:
        return int(text)
    if kind in {"DOUBLE", "FLOAT"}:
        return float(text)
    if kind.startswith("DECIMAL"):
        return normalize(Decimal(text))
    if kind == "BOOLEAN":
        return normalize(text.lower() == "true")
    if kind == "DATE":
        return normalize(dt.date.fromisoformat(text))
    if kind == "TIMESTAMP_NTZ":
        return normalize(dt.datetime.fromisoformat(text))
    if kind == "TIMESTAMP":
        # The statement API renders an instant in UTC; read one without an offset as UTC.
        instant = dt.datetime.fromisoformat(text)
        return normalize(instant if instant.tzinfo else instant.replace(tzinfo=dt.UTC))
    return text


class DatabricksWorkspace:
    """The real workspace, through the Databricks SDK.

    Sign-in comes from the SDK's own configuration: `DATABRICKS_HOST` with `DATABRICKS_TOKEN` or
    `DATABRICKS_CLIENT_ID`/`DATABRICKS_CLIENT_SECRET`, or `DATABRICKS_CONFIG_PROFILE`. Statements run
    on `DATABRICKS_WAREHOUSE_ID`.
    """

    def __init__(self, warehouse_id: str | None = None) -> None:
        warehouse_id = warehouse_id or os.environ.get("DATABRICKS_WAREHOUSE_ID")
        if not warehouse_id:
            raise WarehouseError("set DATABRICKS_WAREHOUSE_ID to the SQL warehouse the loader should use")
        self.warehouse_id = warehouse_id
        self.client = WorkspaceClient()

    def sql(self, statement: str) -> list[tuple[Value, ...]]:
        api = self.client.statement_execution
        try:
            response = api.execute_statement(
                statement=statement,
                warehouse_id=self.warehouse_id,
                wait_timeout="30s",
                on_wait_timeout=ExecuteStatementRequestOnWaitTimeout.CONTINUE,
            )
            while response.status and response.status.state in {StatementState.PENDING, StatementState.RUNNING}:
                time.sleep(2)
                assert response.statement_id is not None
                response = api.get_statement(response.statement_id)
        except DatabricksError as error:
            raise WarehouseError(f"{error}\nstatement: {statement[:300]}") from error
        state = response.status.state if response.status else None
        if state != StatementState.SUCCEEDED:
            message = response.status.error.message if response.status and response.status.error else state
            raise WarehouseError(f"{message}\nstatement: {statement[:300]}")
        return self._rows(response)

    def _rows(self, response: StatementResponse) -> list[tuple[Value, ...]]:
        columns = response.manifest.schema.columns if response.manifest and response.manifest.schema else None
        types: Sequence[str] = [c.type_text or "" for c in columns or []]
        rows: list[list[str | None]] = []
        chunk = response.result
        while chunk is not None:
            # The SDK types cells as str, but a SQL NULL arrives as None.
            rows += [list[str | None](row) for row in chunk.data_array or []]
            if chunk.next_chunk_index is None:
                break
            assert response.statement_id is not None
            chunk = self.client.statement_execution.get_statement_result_chunk_n(
                response.statement_id, chunk.next_chunk_index
            )
        return [tuple(parse_value(value, kind) for value, kind in zip(row, types, strict=True)) for row in rows]

    def upload(self, local: Path, remote: str) -> None:
        try:
            with local.open("rb") as contents:
                self.client.files.upload(remote, contents, overwrite=True)
        except DatabricksError as error:
            raise WarehouseError(f"upload of {local.name} to {remote} failed: {error}") from error
