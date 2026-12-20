import json
from pathlib import Path

import pytest
from conftest import CASES, DATA_LEAD, DATABASE, build

from apex_benchmark.release import CASES as CASES_FILE
from apex_benchmark.release import DATA_LEAD as DATA_LEAD_FILE
from apex_benchmark.release import MANIFEST, Expected, LogicalType, ReleaseError, load_release, sha256


def _edit_manifest(release_dir: Path, change: dict[str, object]) -> None:
    manifest = json.loads((release_dir / MANIFEST).read_text())
    manifest.update(change)
    (release_dir / MANIFEST).write_text(json.dumps(manifest))


def _rewrite(release_dir: Path, relative: str, content: str) -> None:
    """Change a file and its recorded hash together, as a careless hand edit of a release would."""
    (release_dir / relative).write_text(content)
    manifest = json.loads((release_dir / MANIFEST).read_text())
    manifest["files"][relative] = sha256(release_dir / relative)
    (release_dir / MANIFEST).write_text(json.dumps(manifest))


def test_reads_tables_corpus_and_cases(release_dir: Path) -> None:
    release = load_release(release_dir)

    assert release.database == DATABASE
    assert release.dialects == ("snowflake", "databricks", "duckdb")
    assert [(t.label, t.dialect) for t in release.all_tables] == [
        ("crm.accounts", None),
        ("product_usage.events", None),
        ("telemetry.query_history", "snowflake"),
        ("telemetry.query_history", "databricks"),
        ("telemetry.query_history", "duckdb"),
    ]
    databricks = release.for_dialect("databricks")
    assert databricks.schemas == ("crm", "product_usage", "telemetry")
    assert [t.files[0].parts[-4] for t in databricks.tables if t.dialect] == ["databricks"]
    by_label = {t.label: t for t in databricks.tables}
    assert by_label["crm.accounts"].rows == 4
    assert by_label["product_usage.events"].rows == 4
    assert [(c.name, c.type) for c in by_label["crm.accounts"].columns] == [
        ("account_id", LogicalType.INTEGER),
        ("name", LogicalType.STRING),
        ("arr", LogicalType.DOUBLE),
        ("is_internal", LogicalType.BOOLEAN),
        ("created_on", LogicalType.DATE),
        ("updated_at", LogicalType.TIMESTAMP),
    ]
    assert by_label["product_usage.events"].columns[1].type == LogicalType.TIMESTAMP_TZ
    assert release.corpus == ("corpus/finance/close.xlsx", "corpus/wiki/metrics.md")
    assert "(duckdb)" in (release.corpus_folder("duckdb") / "wiki/metrics.md").read_text()
    assert release.cases == CASES
    assert release.data_lead == DATA_LEAD


def test_a_warehouse_holds_one_dialect(release_dir: Path) -> None:
    release = load_release(release_dir)

    with pytest.raises(ReleaseError, match="choose it with for_dialect"):
        _ = release.tables


def test_a_dialect_the_release_does_not_have_is_refused(tmp_path: Path) -> None:
    release = load_release(build(tmp_path, dialects=("snowflake",)))

    with pytest.raises(ReleaseError, match="no duckdb dialect"):
        release.for_dialect("duckdb")


def test_every_dialect_holds_the_same_corpus_files(release_dir: Path) -> None:
    (release_dir / "dialects/duckdb/corpus/wiki/metrics.md").unlink()
    manifest = json.loads((release_dir / MANIFEST).read_text())
    del manifest["files"]["dialects/duckdb/corpus/wiki/metrics.md"]
    (release_dir / MANIFEST).write_text(json.dumps(manifest))

    with pytest.raises(ReleaseError, match="duckdb and snowflake corpora hold different files: corpus/wiki/metrics.md"):
        load_release(release_dir)


def test_a_file_outside_the_layout_is_refused(release_dir: Path) -> None:
    (release_dir / "corpus").mkdir()
    _rewrite(release_dir, "corpus/stray.md", "a corpus outside every dialect\n")

    with pytest.raises(ReleaseError, match="outside the release's layout: corpus/stray.md"):
        load_release(release_dir)


def test_a_changed_file_is_refused(release_dir: Path) -> None:
    with (release_dir / "dialects/snowflake/corpus/wiki/metrics.md").open("a") as file:
        file.write("ARR excludes internal accounts.\n")

    with pytest.raises(ReleaseError, match="sha256"):
        load_release(release_dir)


def test_an_extra_file_is_refused(release_dir: Path) -> None:
    (release_dir / "dialects/snowflake/corpus" / "answers.md").write_text("all of them\n")

    with pytest.raises(ReleaseError, match="not in release.json: dialects/snowflake/corpus/answers.md"):
        load_release(release_dir)


def test_a_missing_file_is_refused(release_dir: Path) -> None:
    (release_dir / "tables/product_usage/events-1.parquet").unlink()

    with pytest.raises(ReleaseError, match="missing"):
        load_release(release_dir)


def test_a_linked_folder_is_refused(release_dir: Path, tmp_path: Path) -> None:
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "answers.md").write_text("all of them\n")
    (release_dir / "dialects/snowflake/corpus" / "more").symlink_to(tmp_path / "outside")

    with pytest.raises(ReleaseError, match="links: dialects/snowflake/corpus/more"):
        load_release(release_dir)


def test_a_dangling_link_is_refused(release_dir: Path) -> None:
    (release_dir / "dialects/snowflake/corpus" / "gone.md").symlink_to(release_dir / "nowhere.md")

    with pytest.raises(ReleaseError, match="links: dialects/snowflake/corpus/gone.md"):
        load_release(release_dir)


def test_every_table_file_must_have_a_sha256(release_dir: Path, tmp_path: Path) -> None:
    manifest = json.loads((release_dir / MANIFEST).read_text())
    manifest["tables"][0]["files"] = ["tables/../../outside.parquet"]
    (release_dir / MANIFEST).write_text(json.dumps(manifest))

    with pytest.raises(ReleaseError, match=r"table files with no sha256 in release.json: tables/\.\./\.\./outside"):
        load_release(release_dir)


def test_a_declared_type_must_match_the_parquet(release_dir: Path) -> None:
    manifest = json.loads((release_dir / MANIFEST).read_text())
    manifest["tables"][0]["columns"][0]["type"] = "string"
    (release_dir / MANIFEST).write_text(json.dumps(manifest))

    with pytest.raises(ReleaseError, match="the manifest declares account_id string"):
        load_release(release_dir)


def test_an_unknown_manifest_format_is_refused(release_dir: Path) -> None:
    _edit_manifest(release_dir, {"format": 2})

    with pytest.raises(ReleaseError, match="not a valid manifest"):
        load_release(release_dir)


def test_a_case_that_does_not_parse_is_refused(release_dir: Path) -> None:
    _rewrite(release_dir, CASES_FILE, '{"id": "x", "tier": "medium"}\n')

    with pytest.raises(ReleaseError, match="line 1 is not a valid case"):
        load_release(release_dir)


def test_evidence_must_be_in_the_corpus(tmp_path: Path) -> None:
    case = CASES[0].model_copy(update={"evidence": ("corpus/wiki/nowhere.md",)})

    with pytest.raises(ReleaseError, match="evidence not in the corpus: corpus/wiki/nowhere.md"):
        build(tmp_path, cases=(case,))


def test_a_value_with_more_decimals_than_it_states_is_refused() -> None:
    with pytest.raises(ValueError, match="more than 2 decimal places"):
        Expected.model_validate({"value": 1299.754, "decimals": 2})


def test_a_whole_number_is_kept_as_an_int() -> None:
    assert Expected.model_validate({"value": 35.0, "decimals": 0}).model_dump_json().count('"value":35,') == 1


def test_decimals_is_required() -> None:
    with pytest.raises(ValueError):
        Expected.model_validate({"value": 35})


def test_case_ids_are_unique(tmp_path: Path) -> None:
    with pytest.raises(ReleaseError, match="duplicate case id"):
        build(tmp_path, cases=(CASES[0], CASES[0]))


def test_a_case_must_say_where_its_deciding_fact_lives() -> None:
    fields = CASES[0].model_dump()
    with pytest.raises(ValueError, match="source"):
        type(CASES[0]).model_validate({k: v for k, v in fields.items() if k != "source"})
    with pytest.raises(ValueError, match="source"):
        type(CASES[0]).model_validate(fields | {"source": "data_lead"})


def test_a_release_without_a_data_lead_sheet_is_refused(release_dir: Path) -> None:
    (release_dir / DATA_LEAD_FILE).unlink()
    manifest = json.loads((release_dir / MANIFEST).read_text())
    del manifest["files"][DATA_LEAD_FILE]
    (release_dir / MANIFEST).write_text(json.dumps(manifest))

    with pytest.raises(ReleaseError, match="the release has no data-lead/sheet.jsonl"):
        load_release(release_dir)


def test_a_data_lead_entry_that_does_not_parse_is_refused(release_dir: Path) -> None:
    _rewrite(release_dir, DATA_LEAD_FILE, '{"id": "x", "kind": "hunch", "topic": "t", "answer": "a"}\n')

    with pytest.raises(ReleaseError, match="line 1 is not a valid entry"):
        load_release(release_dir)


def test_data_lead_ids_are_unique(release_dir: Path) -> None:
    line = DATA_LEAD[0].model_dump_json() + "\n"
    _rewrite(release_dir, DATA_LEAD_FILE, line + line)

    with pytest.raises(ReleaseError, match="duplicate id"):
        load_release(release_dir)
