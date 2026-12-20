import datetime as dt
import re
from pathlib import Path

import duckdb
import pytest
from conftest import stand_in

from apex_benchmark import databricks_warehouse as dbx
from apex_benchmark.cli import main
from apex_benchmark.profile import Value, normalize
from apex_benchmark.release import Release, load_release


class RecordingWorkspace:
    """Records every call; answers the two pre-flight questions; can fail one statement on purpose."""

    def __init__(self, *, catalog_exists: bool = True, schemas: tuple[str, ...] = (), fail_on: str | None = None):
        self.catalog_exists = catalog_exists
        self.schemas = schemas
        self.fail_on = fail_on
        self.calls: list[str] = []

    def sql(self, statement: str) -> list[tuple[Value, ...]]:
        self.calls.append(statement)
        if self.fail_on and self.fail_on in statement:
            raise dbx.WarehouseError(f"refused: {statement}")
        if statement.startswith("SHOW CATALOGS"):
            return [("apex_test",)] if self.catalog_exists else []
        if statement.startswith("SHOW SCHEMAS"):
            return [(schema,) for schema in self.schemas]
        return []

    def upload(self, local: Path, remote: str) -> None:
        self.calls.append(f"UPLOAD {local.name} -> {remote}")


# DuckDB's names for the types the loader declares, as Databricks reports them.
_DATABRICKS_NAMES = {
    "VARCHAR": "STRING",
    "TIMESTAMP": "TIMESTAMP_NTZ",
    "TIMESTAMP WITH TIME ZONE": "TIMESTAMP",
}


class DuckDBWorkspace:
    """A stand-in for a loaded Databricks catalog: the inspection SQL runs in DuckDB, translated."""

    def __init__(self, path: Path) -> None:
        self.connection = duckdb.connect(path)

    def sql(self, statement: str) -> list[tuple[Value, ...]]:
        statement = statement.replace("`", '"')
        statement = re.sub(r'"apex_test"\.information_schema\.', "information_schema.", statement)
        statement = statement.replace("full_data_type", "data_type")
        rows = self.connection.execute(statement).fetchall()
        if "information_schema.columns" in statement:
            # Databricks reports `full_data_type` in lower case.
            return [(name, str(_DATABRICKS_NAMES.get(str(kind), kind)).lower()) for name, kind in rows]
        return [tuple(normalize(value) for value in row) for row in rows]

    def upload(self, local: Path, remote: str) -> None:
        raise AssertionError("verification never uploads")


@pytest.fixture
def release(release_dir: Path) -> Release:
    return load_release(release_dir)


def test_the_plan_declares_every_type_and_never_lets_databricks_infer(release: Release) -> None:
    steps, _ = dbx.load_plan(release)
    sql = [step.statement for step in steps if isinstance(step, dbx.Sql)]

    assert (
        "CREATE TABLE `apex_test`.`crm`.`accounts` (`account_id` BIGINT, `name` STRING, `arr` DOUBLE, "
        "`is_internal` BOOLEAN, `created_on` DATE, `updated_at` TIMESTAMP_NTZ)"
    ) in sql
    assert "CREATE TABLE `apex_test`.`product_usage`.`events` (`event_id` BIGINT, `occurred_at` TIMESTAMP)" in sql
    insert = next(s for s in sql if s.startswith("INSERT INTO `apex_test`.`crm`.`accounts`"))
    assert "CAST(`account_id` AS BIGINT)" in insert
    assert "read_files('/Volumes/apex_test/_apex_staging/files/crm/accounts/', format => 'parquet')" in insert


def test_the_plan_stages_first_replaces_only_release_schemas_and_cleans_up(release: Release) -> None:
    steps, cleanup = dbx.load_plan(release)
    sql = [step.statement for step in steps if isinstance(step, dbx.Sql)]
    uploads = [step for step in steps if isinstance(step, dbx.Upload)]

    assert sql[:3] == [
        "DROP SCHEMA IF EXISTS `apex_test`.`_apex_staging` CASCADE",
        "CREATE SCHEMA `apex_test`.`_apex_staging`",
        "CREATE VOLUME `apex_test`.`_apex_staging`.`files`",
    ]
    dropped = [s for s in sql if s.startswith("DROP SCHEMA") and "_apex_staging" not in s]
    assert dropped == [
        "DROP SCHEMA IF EXISTS `apex_test`.`crm` CASCADE",
        "DROP SCHEMA IF EXISTS `apex_test`.`product_usage` CASCADE",
        "DROP SCHEMA IF EXISTS `apex_test`.`telemetry` CASCADE",
    ]
    assert len(uploads) == 4
    assert uploads[-1].local.parts[-4:] == ("databricks", "tables", "telemetry", "query_history.parquet")
    assert uploads[1].remote == "/Volumes/apex_test/_apex_staging/files/product_usage/events/events-0.parquet"
    assert cleanup == [dbx.Sql("DROP SCHEMA IF EXISTS `apex_test`.`_apex_staging` CASCADE")]


def test_a_table_load_replaces_that_table_alone_keeps_its_grants_and_drops_no_schema(release: Release) -> None:
    steps, cleanup = dbx.load_plan(release, ["product_usage.events"])
    sql = [step.statement for step in steps if isinstance(step, dbx.Sql)]
    uploads = [step for step in steps if isinstance(step, dbx.Upload)]

    assert not [s for s in sql if s.startswith("DROP") and "_apex_staging" not in s]
    assert "CREATE SCHEMA IF NOT EXISTS `apex_test`.`product_usage`" in sql
    assert [
        s.split(" (")[0] for s in sql if s.startswith(("CREATE OR REPLACE TABLE", "CREATE TABLE", "INSERT INTO"))
    ] == [
        "CREATE OR REPLACE TABLE `apex_test`.`product_usage`.`events`",
        "INSERT INTO `apex_test`.`product_usage`.`events`",
    ]
    assert all("/product_usage/events/" in u.remote for u in uploads)
    assert cleanup == [dbx.Sql("DROP SCHEMA IF EXISTS `apex_test`.`_apex_staging` CASCADE")]


def test_a_table_named_twice_in_any_case_is_loaded_once(release: Release) -> None:
    steps, _ = dbx.load_plan(release, ["product_usage.events", "PRODUCT_USAGE.Events"])
    sql = [step.statement for step in steps if isinstance(step, dbx.Sql)]

    assert len([s for s in sql if s.startswith("CREATE OR REPLACE TABLE")]) == 1


def test_a_table_the_release_does_not_have_is_refused(release: Release) -> None:
    with pytest.raises(dbx.WarehouseError, match="crm.nope"):
        dbx.load_plan(release, ["crm.nope"])


def test_a_missing_catalog_stops_before_any_write(release: Release) -> None:
    workspace = RecordingWorkspace(catalog_exists=False)

    with pytest.raises(dbx.WarehouseError, match="catalog apex_test does not exist"):
        dbx.load(release, workspace)
    assert workspace.calls == ["SHOW CATALOGS LIKE 'apex_test'"]


def test_other_schemas_are_reported_and_left_alone(release: Release) -> None:
    workspace = RecordingWorkspace(schemas=("crm", "finance_sandbox", "information_schema", "product_usage"))

    others = dbx.load(release, workspace)

    assert others == ["finance_sandbox"]
    assert not any("finance_sandbox" in call for call in workspace.calls[2:])


def test_staging_is_dropped_even_when_a_step_fails(release: Release) -> None:
    workspace = RecordingWorkspace(fail_on="INSERT INTO `apex_test`.`crm`.`accounts`")

    with pytest.raises(dbx.WarehouseError):
        dbx.load(release, workspace)
    assert workspace.calls[-1] == "DROP SCHEMA IF EXISTS `apex_test`.`_apex_staging` CASCADE"


def test_a_correct_catalog_verifies(release: Release, tmp_path: Path) -> None:
    path = stand_in(release, "databricks", tmp_path)

    assert dbx.verify(release, DuckDBWorkspace(path)) == []


def test_a_bigint_widened_to_decimal_is_caught(release: Release, tmp_path: Path) -> None:
    """Federation from Snowflake turned BIGINT into DECIMAL(38,0); the check must refuse it."""
    path = stand_in(release, "databricks", tmp_path)
    workspace = DuckDBWorkspace(path)
    workspace.connection.execute("ALTER TABLE crm.accounts ALTER account_id TYPE DECIMAL(38, 0)")

    [problem] = dbx.verify(release, workspace)
    assert problem.startswith("crm.accounts: columns") and "DECIMAL(38,0)" in problem


def test_a_leftover_staging_schema_is_caught(release: Release, tmp_path: Path) -> None:
    path = stand_in(release, "databricks", tmp_path)
    workspace = DuckDBWorkspace(path)
    workspace.connection.execute("CREATE SCHEMA _apex_staging")

    assert dbx.verify(release, workspace) == ["staging schema _apex_staging still exists"]


@pytest.mark.parametrize(
    ("text", "type_text", "value"),
    [
        (None, "BIGINT", None),
        ("42", "BIGINT", 42),
        ("1200.5", "DOUBLE", 1200.5),
        ("1.2005E3", "DOUBLE", 1200.5),
        ("17.00", "DECIMAL(38,2)", 17),
        ("true", "BOOLEAN", 1),
        ("2026-10-31", "DATE", "2026-10-31"),
        ("2026-11-01T12:30:00.000", "TIMESTAMP_NTZ", "2026-11-01 12:30:00"),
        ("2026-08-01T00:00:00.000Z", "TIMESTAMP", "2026-08-01 00:00:00+00:00"),
        ("2026-08-01T03:00:00.000+03:00", "TIMESTAMP", "2026-08-01 00:00:00+00:00"),
        ("Acme", "STRING", "Acme"),
    ],
)
def test_statement_api_text_is_read_in_its_declared_type(text: str | None, type_text: str, value: Value) -> None:
    assert dbx.parse_value(text, type_text) == value


def test_parsed_timestamps_match_the_reference_form() -> None:
    reference = normalize(dt.datetime(2026, 8, 1, tzinfo=dt.UTC))

    assert dbx.parse_value("2026-08-01T00:00:00Z", "TIMESTAMP") == reference


def test_the_dry_run_prints_the_plan_and_connects_to_nothing(
    release_dir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DATABRICKS_WAREHOUSE_ID", raising=False)

    assert main(["databricks", "load", "--release", str(release_dir), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "dry run: nothing is sent" in out
    assert "UPLOAD  accounts.parquet -> /Volumes/apex_test/_apex_staging/files/crm/accounts/accounts.parquet" in out


def test_a_missing_warehouse_id_is_explained(release_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABRICKS_WAREHOUSE_ID", raising=False)

    assert main(["databricks", "verify", "--release", str(release_dir)]) == 1
