import json
from pathlib import Path

import pytest
from conftest import ACCOUNTS, CASES, build

from apex_benchmark.build import rewrite_card
from apex_benchmark.release import CARD, MANIFEST, SCHEMA_IMAGE, ReleaseError, load_release, manifest_json, sha256


def test_files_of_one_table_must_agree_on_columns(tmp_path: Path) -> None:
    with pytest.raises(ReleaseError, match="disagree on columns"):
        build(tmp_path, {("crm", "accounts"): [ACCOUNTS, "SELECT 9::BIGINT AS account_id"]})


def test_an_unsupported_type_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ReleaseError, match="no loader supports"):
        build(tmp_path, {("crm", "tags"): ["SELECT ['a', 'b'] AS tags"]})


def test_a_failed_build_leaves_nothing_behind(tmp_path: Path) -> None:
    with pytest.raises(ReleaseError):
        build(tmp_path, cases=(CASES[0], CASES[0]))

    assert sorted(p.name for p in tmp_path.iterdir()) == ["src"]


def test_a_stale_card_is_rewritten_with_its_sha256_and_the_release_still_loads(tmp_path: Path) -> None:
    folder = build(tmp_path)
    release = load_release(folder)
    (folder / CARD).write_text("an old card\n")
    stale = {**release.manifest.files, CARD: sha256(folder / CARD)}
    # Earlier prepared releases did not include the illustration.
    (folder / SCHEMA_IMAGE).unlink()
    del stale[SCHEMA_IMAGE]
    (folder / MANIFEST).write_text(manifest_json(release.manifest.model_copy(update={"files": stale})))

    assert rewrite_card(folder)
    assert (folder / CARD).read_text().endswith((Path(__file__).resolve().parents[1] / "README.md").read_text())
    assert load_release(folder).manifest.files == release.manifest.files
    assert not rewrite_card(folder)


def test_a_card_fetched_from_hugging_face_is_never_rewritten(tmp_path: Path) -> None:
    folder = build(tmp_path)
    (folder / "FETCHED.json").write_text(json.dumps({"source": "huggingface"}))

    with pytest.raises(ReleaseError, match="published version never changes"):
        rewrite_card(folder)
