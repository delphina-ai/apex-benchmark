import re
from pathlib import Path

import duckdb
import pytest
from conftest import stand_in

from apex_benchmark import snowflake_warehouse as sf
from apex_benchmark.check import WarehouseError
from apex_benchmark.cli import main
from apex_benchmark.profile import Value, normalize
from apex_benchmark.release import Release, load_release


class RecordingSnowflake:
    """Records every statement; answers the two pre-flight questions."""

    def __init__(self, *, database_exists: bool = True, schemas: tuple[str, ...] = ()) -> None:
        self.database_exists = database_exists
        self.schemas = schemas
        self.calls: list[str] = []

    def sql(self, statement: str) -> list[tuple[Value, ...]]:
        self.calls.append(statement)
        if statement.startswith("SHOW DATABASES"):
            return [("2026-11-08", "APEX_TEST")] if self.database_exists else []
        if statement.startswith("SHOW SCHEMAS"):
            return [("2026-11-08", schema) for schema in self.schemas]
        return []


# DuckDB's type names as Snowflake reports them, with numeric precision and scale where Snowflake has one.
_SNOWFLAKE_NAMES = {
    "VARCHAR": ("TEXT", None, None),
    "BIGINT": ("NUMBER", 38, 0),
    "DOUBLE": ("FLOAT", None, None),
    "TIMESTAMP": ("TIMESTAMP_NTZ", None, None),
    "TIMESTAMP WITH TIME ZONE": ("TIMESTAMP_TZ", None, None),
}


class DuckDBSnowflake:
    """A stand-in for a loaded database: the inspection SQL runs in DuckDB, translated."""

    def __init__(self, path: Path) -> None:
        self.connection = duckdb.connect(path)

    def sql(self, statement: str) -> list[tuple[Value, ...]]:
        statement = re.sub(r'"APEX_TEST"\.INFORMATION_SCHEMA\.(TABLES|COLUMNS)', r"information_schema.\1", statement)
        if "information_schema.COLUMNS" in statement:
            statement = statement.replace("numeric_precision, numeric_scale", "NULL, NULL")
            statement = re.sub(r"= '([A-Z_]+)'", lambda m: f"= '{m[1].lower()}'", statement)
            rows = self.connection.execute(statement).fetchall()
            return [
                (str(name).upper(), *_SNOWFLAKE_NAMES.get(str(kind), (str(kind), None, None)))
                for name, kind, _, _ in rows
            ]
        if "information_schema.TABLES" in statement:
            statement = re.sub(r"'([A-Z_]+)'", lambda m: f"'{m[1].lower()}'", statement)
        rows = self.connection.execute(statement).fetchall()
        return [tuple(normalize(value) for value in row) for row in rows]


@pytest.fixture
def release(release_dir: Path) -> Release:
    return load_release(release_dir)


def test_the_plan_declares_every_type_in_upper_case_names(release: Release) -> None:
    plan = sf.load_plan(release)

    assert plan[:2] == [
        'CREATE OR REPLACE SCHEMA "APEX_TEST"."CRM"',
        'CREATE OR REPLACE SCHEMA "APEX_TEST"."PRODUCT_USAGE"',
    ]
    assert (
        'CREATE TABLE "APEX_TEST"."CRM"."ACCOUNTS" ("ACCOUNT_ID" NUMBER(38,0), "NAME" TEXT, "ARR" FLOAT, '
        '"IS_INTERNAL" BOOLEAN, "CREATED_ON" DATE, "UPDATED_AT" TIMESTAMP_NTZ)'
    ) in plan
    assert (
        'CREATE TABLE "APEX_TEST"."PRODUCT_USAGE"."EVENTS" ("EVENT_ID" NUMBER(38,0), "OCCURRED_AT" TIMESTAMP_TZ)'
        in plan
    )


def test_each_table_is_staged_on_its_own_stage_and_copied_by_name(release: Release) -> None:
    plan = sf.load_plan(release)
    puts = [s for s in plan if s.startswith("PUT")]

    assert len(puts) == 4
    assert all(
        s.endswith('@"APEX_TEST"."PRODUCT_USAGE".%"EVENTS" OVERWRITE=TRUE AUTO_COMPRESS=FALSE') for s in puts[1:3]
    )
    assert "/dialects/snowflake/tables/telemetry/query_history.parquet" in puts[3]
    copy = next(s for s in plan if s.startswith('COPY INTO "APEX_TEST"."CRM"."ACCOUNTS"'))
    assert "USE_LOGICAL_TYPE=TRUE" in copy and "MATCH_BY_COLUMN_NAME=CASE_INSENSITIVE" in copy and "PURGE=TRUE" in copy


def test_a_missing_database_stops_before_any_write(release: Release) -> None:
    warehouse = RecordingSnowflake(database_exists=False)

    with pytest.raises(WarehouseError, match="database APEX_TEST does not exist"):
        sf.load(release, warehouse)
    assert warehouse.calls == ["SHOW DATABASES LIKE 'APEX_TEST'"]


def test_other_schemas_are_reported_and_left_alone(release: Release) -> None:
    warehouse = RecordingSnowflake(schemas=("CRM", "FINANCE_SANDBOX", "INFORMATION_SCHEMA", "PUBLIC"))

    assert sf.load(release, warehouse) == ["FINANCE_SANDBOX"]
    assert not any("FINANCE_SANDBOX" in call for call in warehouse.calls[2:])


def test_an_odd_identifier_is_refused() -> None:
    with pytest.raises(WarehouseError, match="not a plain identifier"):
        sf.quote('accounts"; DROP DATABASE x; --')


def test_a_correct_database_verifies(release: Release, tmp_path: Path) -> None:
    path = stand_in(release, "snowflake", tmp_path)

    assert sf.verify(release, DuckDBSnowflake(path)) == []


def test_a_wrong_number_type_is_caught(release: Release, tmp_path: Path) -> None:
    path = stand_in(release, "snowflake", tmp_path)
    warehouse = DuckDBSnowflake(path)
    warehouse.connection.execute("ALTER TABLE crm.accounts ALTER arr TYPE BIGINT")

    [problem] = sf.verify(release, warehouse)
    assert problem.startswith("crm.accounts: columns") and "'arr': 'NUMBER(38,0)'" in problem


def test_a_changed_value_is_caught(release: Release, tmp_path: Path) -> None:
    path = stand_in(release, "snowflake", tmp_path)
    warehouse = DuckDBSnowflake(path)
    warehouse.connection.execute("DELETE FROM product_usage.events WHERE event_id = 101")

    problems = sf.verify(release, warehouse)
    assert "product_usage.events: rows: release 4, loaded 3" in problems


def test_the_dry_run_prints_the_plan_and_connects_to_nothing(
    release_dir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SNOWFLAKE_ACCOUNT", raising=False)

    assert main(["snowflake", "load", "--release", str(release_dir), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "dry run: nothing is sent. Database APEX_TEST must already exist." in out
    assert 'COPY INTO "APEX_TEST"."CRM"."ACCOUNTS"' in out


def test_missing_settings_are_explained(release_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ACCOUNT", "USER", "ROLE", "WAREHOUSE"):
        monkeypatch.delenv(f"SNOWFLAKE_{name}", raising=False)

    with pytest.raises(WarehouseError, match="set SNOWFLAKE_ACCOUNT, SNOWFLAKE_USER"):
        sf.SnowflakeWarehouse()
    assert main(["snowflake", "verify", "--release", str(release_dir)]) == 1


def test_a_table_load_replaces_that_table_alone_keeps_its_grants_and_drops_no_schema(release: Release) -> None:
    plan = sf.load_plan(release, ["product_usage.events"])

    assert not [s for s in plan if "OR REPLACE SCHEMA" in s]
    assert plan[0] == 'CREATE SCHEMA IF NOT EXISTS "APEX_TEST"."PRODUCT_USAGE"'
    assert [s for s in plan if s.startswith(("CREATE OR REPLACE TABLE", "CREATE TABLE"))] == [
        'CREATE OR REPLACE TABLE "APEX_TEST"."PRODUCT_USAGE"."EVENTS" ("EVENT_ID" NUMBER(38,0), '
        '"OCCURRED_AT" TIMESTAMP_TZ) COPY GRANTS'
    ]
    assert not [s for s in plan if '"CRM"' in s]
    assert [s.split(" FROM")[0] for s in plan if s.startswith("COPY INTO")] == [
        'COPY INTO "APEX_TEST"."PRODUCT_USAGE"."EVENTS"'
    ]


def test_a_table_the_release_does_not_have_is_refused_before_any_write(release: Release) -> None:
    warehouse = RecordingSnowflake()

    with pytest.raises(WarehouseError, match="crm.nope"):
        sf.load(release, warehouse, ["crm.nope"])
    assert not [call for call in warehouse.calls if not call.startswith("SHOW")]
