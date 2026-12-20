from pathlib import Path

import duckdb
import pytest
from conftest import DATABASE, build

from apex_benchmark import duckdb_warehouse
from apex_benchmark.cli import main
from apex_benchmark.release import load_release


def test_a_fresh_load_verifies(release_dir: Path, tmp_path: Path) -> None:
    release = load_release(release_dir)

    path = duckdb_warehouse.load(release, tmp_path / "out")

    assert path.name == f"{DATABASE}.duckdb"
    assert duckdb_warehouse.verify(release, path) == []


def test_fully_qualified_names_resolve_without_setup(release_dir: Path, tmp_path: Path) -> None:
    path = duckdb_warehouse.load(load_release(release_dir), tmp_path)

    with duckdb.connect(path, read_only=True) as connection:
        row = connection.execute(f"SELECT COUNT(*) FROM {DATABASE}.product_usage.events").fetchone()

    assert row == (4,)


def test_an_existing_file_is_kept_unless_replaced(release_dir: Path, tmp_path: Path) -> None:
    release = load_release(release_dir)
    duckdb_warehouse.load(release, tmp_path)

    with pytest.raises(FileExistsError):
        duckdb_warehouse.load(release, tmp_path)
    assert duckdb_warehouse.verify(release, duckdb_warehouse.load(release, tmp_path, replace=True)) == []


@pytest.mark.parametrize(
    "extra",
    [
        "CREATE SCHEMA answers; CREATE TABLE answers.cases (id INT)",
        "CREATE TABLE main.cheat (id INT)",
        "CREATE VIEW crm.peek AS SELECT 1 AS x",
    ],
)
def test_anything_beside_the_release_is_caught(release_dir: Path, tmp_path: Path, extra: str) -> None:
    release = load_release(release_dir)
    path = duckdb_warehouse.load(release, tmp_path)
    with duckdb.connect(path) as connection:
        connection.execute(extra)

    problems = duckdb_warehouse.verify(release, path)

    assert len(problems) == 1 and problems[0].endswith(": not in the release")


def test_a_changed_value_is_caught(release_dir: Path, tmp_path: Path) -> None:
    release = load_release(release_dir)
    path = duckdb_warehouse.load(release, tmp_path)
    with duckdb.connect(path) as connection:
        connection.execute("UPDATE crm.accounts SET name = 'Acme Corp' WHERE account_id = 1")

    assert duckdb_warehouse.verify(release, path) == [
        "crm.accounts: name.total_length: release 17, loaded 22",
    ]


def test_a_widened_type_is_caught(release_dir: Path, tmp_path: Path) -> None:
    release = load_release(release_dir)
    path = duckdb_warehouse.load(release, tmp_path)
    with duckdb.connect(path) as connection:
        connection.execute("ALTER TABLE crm.accounts ALTER account_id TYPE DECIMAL(38, 0)")

    [problem] = duckdb_warehouse.verify(release, path)
    assert problem.startswith("crm.accounts: columns") and "DECIMAL(38,0)" in problem


def test_missing_and_extra_tables_are_caught(release_dir: Path, tmp_path: Path) -> None:
    release = load_release(release_dir)
    path = duckdb_warehouse.load(release, tmp_path)
    with duckdb.connect(path) as connection:
        connection.execute("DROP TABLE product_usage.events")
        connection.execute("CREATE TABLE crm.scratch (x INTEGER)")

    assert duckdb_warehouse.verify(release, path) == [
        "crm.scratch: not in the release",
        "product_usage.events: missing",
    ]


def test_a_file_named_after_another_database_is_refused(release_dir: Path, tmp_path: Path) -> None:
    release = load_release(release_dir)
    path = duckdb_warehouse.load(release, tmp_path)
    renamed = path.rename(tmp_path / "other.duckdb")

    [problem] = duckdb_warehouse.verify(release, renamed)
    assert "would open as catalog 'other'" in problem


def test_the_command_line_loads_and_verifies(release_dir: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"

    assert main(["duckdb", "load", "--release", str(release_dir), "--out", str(out)]) == 0
    assert main(["duckdb", "verify", "--release", str(release_dir), "--file", str(out / f"{DATABASE}.duckdb")]) == 0
    assert main(["release", "check", "--release", str(tmp_path / "nowhere")]) == 1


def test_a_sum_beyond_bigint_verifies(tmp_path: Path) -> None:
    """Ids near the BIGINT limit: their sum overflows a 64-bit integer, so the check widens it first."""
    big = "SELECT * FROM (VALUES (9000000000000000000::BIGINT), (9000000000000000001::BIGINT)) AS t(session_id)"
    release = load_release(build(tmp_path, {("telemetry", "sessions"): [big]}, cases=()))

    assert duckdb_warehouse.verify(release, duckdb_warehouse.load(release, tmp_path / "out")) == []
