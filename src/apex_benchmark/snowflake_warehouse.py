"""Load a release into Snowflake, and verify the load.

The database is the reader's: they create it under the release's database name and grant the
loader's role `USAGE` and `CREATE SCHEMA` on it, and `USAGE` on a warehouse (see AGENTS.md). The
loader never creates or drops a database. Inside it, the loader

1. replaces each of the release's schemas whole, so nothing from an earlier load lingers (with
   `--table`, only the named tables are replaced, keeping their grants, and no schema is dropped);
2. creates every table with the declared types, never inferred (an integer is `NUMBER(38,0)`, a
   timestamp without a time zone `TIMESTAMP_NTZ`, one with a time zone `TIMESTAMP_TZ`);
3. puts each table's Parquet on that table's own stage and copies it in by column name, purging
   the stage as it goes.

Names are upper case and quoted, Snowflake's own form for an unquoted name, so gold SQL written
as `APEX_ANALYTICS_DB.crm.accounts` resolves as written. Any other schema is left alone.
`load_plan` is pure: the dry run prints it, and `load` executes it.
"""

import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol

import snowflake.connector
from snowflake.connector.errors import Error as SnowflakeError

from apex_benchmark import check
from apex_benchmark.check import WarehouseError
from apex_benchmark.databricks_warehouse import selected_tables
from apex_benchmark.profile import Value, normalize, profile_query
from apex_benchmark.release import Dialect, LogicalType, Release, Table

DIALECT: Dialect = "snowflake"

SNOWFLAKE_TYPES = {
    LogicalType.STRING: "TEXT",
    LogicalType.INTEGER: "NUMBER(38,0)",
    LogicalType.DOUBLE: "FLOAT",
    LogicalType.BOOLEAN: "BOOLEAN",
    LogicalType.DATE: "DATE",
    LogicalType.TIMESTAMP: "TIMESTAMP_NTZ",
    LogicalType.TIMESTAMP_TZ: "TIMESTAMP_TZ",
}
# Created with every database; never the loader's to replace.
SYSTEM_SCHEMAS = {"INFORMATION_SCHEMA", "PUBLIC"}

_PLAIN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def quote(name: str) -> str:
    """Upper case and quoted, so `"ACCOUNTS"` is the table an unquoted `accounts` names."""
    if not _PLAIN.match(name):
        raise WarehouseError(f"not a plain identifier: {name!r}")
    return f'"{name.upper()}"'


def literal(text: str) -> str:
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def table_name(release: Release, table: Table) -> str:
    return f"{quote(release.database)}.{quote(table.schema)}.{quote(table.name)}"


def load_plan(release: Release, only: Sequence[str] = ()) -> list[str]:
    """Every statement of the load, in order.

    `only` names tables as `schema.table`: just those are replaced, keeping their grants, and every
    other table and schema stays as it is. Without it, every release schema is replaced whole.
    """
    release = release.for_dialect(DIALECT)
    database = quote(release.database)
    tables = selected_tables(release, only)
    if only:
        schemas = sorted({table.schema for table in tables})
        statements = [f"CREATE SCHEMA IF NOT EXISTS {database}.{quote(schema)}" for schema in schemas]
    else:
        statements = [f"CREATE OR REPLACE SCHEMA {database}.{quote(schema)}" for schema in release.schemas]
    for table in tables:
        name = table_name(release, table)
        stage = f"@{database}.{quote(table.schema)}.%{quote(table.name)}"
        columns = ", ".join(f"{quote(c.name)} {SNOWFLAKE_TYPES[c.type]}" for c in table.columns)
        statements.append(
            f"CREATE OR REPLACE TABLE {name} ({columns}) COPY GRANTS" if only else f"CREATE TABLE {name} ({columns})"
        )
        statements += [
            f"PUT {literal('file://' + file.resolve().as_posix())} {stage} OVERWRITE=TRUE AUTO_COMPRESS=FALSE"
            for file in table.files
        ]
        statements.append(
            f"COPY INTO {name} FROM {stage} FILE_FORMAT=(TYPE='PARQUET' USE_LOGICAL_TYPE=TRUE) "
            "MATCH_BY_COLUMN_NAME=CASE_INSENSITIVE PURGE=TRUE"
        )
    return statements


class Snowflake(Protocol):
    def sql(self, statement: str) -> list[tuple[Value, ...]]:
        """The statement's rows, every value already normalized (see `profile.normalize`)."""
        ...


def load(release: Release, warehouse: Snowflake, only: Sequence[str] = ()) -> list[str]:
    """Run the plan (every table, or the ones `only` names). Returns the database's other schemas, left alone."""
    release = release.for_dialect(DIALECT)
    database = release.database.upper()
    if not warehouse.sql(f"SHOW DATABASES LIKE {literal(database)}"):
        raise WarehouseError(
            f"database {database} does not exist, or the loader's role cannot see it; create it and grant the "
            "role USAGE and CREATE SCHEMA on it (see AGENTS.md)"
        )
    release_schemas = {schema.upper() for schema in release.schemas}
    others = sorted(
        str(row[1])
        for row in warehouse.sql(f"SHOW SCHEMAS IN DATABASE {quote(release.database)}")
        if str(row[1]) not in release_schemas | SYSTEM_SCHEMAS
    )
    for statement in load_plan(release, only):
        warehouse.sql(statement)
    return others


def verify(release: Release, warehouse: Snowflake) -> list[str]:
    release = release.for_dialect(DIALECT)
    return check.verify(release, _Inspector(release, warehouse), SNOWFLAKE_TYPES)


class _Inspector:
    def __init__(self, release: Release, warehouse: Snowflake) -> None:
        self.release = release
        self.warehouse = warehouse
        self.information = f"{quote(release.database)}.INFORMATION_SCHEMA"

    def tables(self, schemas: tuple[str, ...]) -> set[tuple[str, str]]:
        listed = ", ".join(literal(schema.upper()) for schema in schemas)
        rows = self.warehouse.sql(
            f"SELECT table_schema, table_name FROM {self.information}.TABLES WHERE table_schema IN ({listed})"
        )
        return {(str(schema).lower(), str(name).lower()) for schema, name in rows}

    def column_types(self, table: Table) -> dict[str, str]:
        rows = self.warehouse.sql(
            f"SELECT column_name, data_type, numeric_precision, numeric_scale FROM {self.information}.COLUMNS "
            f"WHERE table_schema = {literal(table.schema.upper())} AND table_name = {literal(table.name.upper())} "
            "ORDER BY ordinal_position"
        )
        return {
            str(name): f"{kind}({precision},{scale})" if kind == "NUMBER" else str(kind)
            for name, kind, precision, scale in rows
        }

    def profile(self, table: Table) -> dict[str, Value]:
        labels, sql = profile_query(table_name(self.release, table), table.columns, quote)
        [row] = self.warehouse.sql(sql)
        return dict(zip(labels, row, strict=True))


class SnowflakeWarehouse:
    """The real account, through the Snowflake connector, configured from the environment:
    `SNOWFLAKE_ACCOUNT`, `_USER`, `_ROLE`, `_WAREHOUSE`, and either `SNOWFLAKE_PRIVATE_KEY_PATH`
    (with `SNOWFLAKE_PRIVATE_KEY_PASSPHRASE` if the key is encrypted) or `SNOWFLAKE_PASSWORD`."""

    def __init__(self) -> None:
        missing = [v for v in ("ACCOUNT", "USER", "ROLE", "WAREHOUSE") if not os.environ.get(f"SNOWFLAKE_{v}")]
        if missing:
            raise WarehouseError(f"set {', '.join('SNOWFLAKE_' + v for v in missing)} (see .env.example)")
        settings: dict[str, Any] = {
            "account": os.environ["SNOWFLAKE_ACCOUNT"],
            "user": os.environ["SNOWFLAKE_USER"],
            "role": os.environ["SNOWFLAKE_ROLE"],
            "warehouse": os.environ["SNOWFLAKE_WAREHOUSE"],
            # The loader runs no asynchronous queries, so closing the connection always signs out.
            "enable_server_session_keep_alive_auto_detection": False,
        }
        if key := os.environ.get("SNOWFLAKE_PRIVATE_KEY_PATH"):
            settings |= {"authenticator": "SNOWFLAKE_JWT", "private_key_file": str(Path(key).expanduser())}
            if passphrase := os.environ.get("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE"):
                settings["private_key_file_pwd"] = passphrase
        elif password := os.environ.get("SNOWFLAKE_PASSWORD"):
            settings["password"] = password
        else:
            raise WarehouseError("set SNOWFLAKE_PRIVATE_KEY_PATH or SNOWFLAKE_PASSWORD (see .env.example)")
        try:
            self.connection = snowflake.connector.connect(**settings)
        except SnowflakeError as error:
            raise WarehouseError(f"could not sign in to Snowflake: {error}") from error

    def __enter__(self) -> "SnowflakeWarehouse":
        return self

    def __exit__(self, *_: object) -> None:
        self.connection.close()

    def sql(self, statement: str) -> list[tuple[Value, ...]]:
        try:
            with self.connection.cursor() as cursor:
                rows: list[tuple[Any, ...]] = [tuple(row) for row in cursor.execute(statement).fetchall()]
        except SnowflakeError as error:
            raise WarehouseError(f"{error}\nstatement: {statement[:300]}") from error
        return [tuple(normalize(value) for value in row) for row in rows]
