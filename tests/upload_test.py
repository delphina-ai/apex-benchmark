import os
from pathlib import Path

import pytest
from conftest import SPEC, build
from fake_hub import FakeHub

from apex_benchmark.fetch import PROVENANCE, fetch_huggingface, fetch_local
from apex_benchmark.hub import HubError
from apex_benchmark.release import load_release
from apex_benchmark.upload import tag_names_version, upload_release


def test_a_dry_run_lists_every_file_and_sends_nothing(release_dir: Path) -> None:
    hub = FakeHub()

    plan = upload_release(release_dir, "org/apex", "v0.0.1", hub=hub)

    assert plan.commit is None
    assert hub.commits == [] and hub.tagged == {}
    paths = [path for path, _ in plan.files]
    assert {"release.json", "README.md", "cases/cases.jsonl", "dialects/duckdb/corpus.zip"} <= set(paths)
    assert not any("/corpus/" in path for path in paths)
    assert plan.total_bytes > 0


def test_a_dry_run_to_a_new_dataset_says_it_would_be_created_and_creates_nothing(release_dir: Path) -> None:
    hub = FakeHub(exists=False)

    plan = upload_release(release_dir, "me/apex", "v0.0.1", hub=hub)

    assert plan.new_dataset and plan.commit is None
    assert hub.created == [] and hub.commits == []


def test_the_hub_holds_one_zip_per_corpus_and_a_fetch_unpacks_it(release_dir: Path, tmp_path: Path) -> None:
    hub = FakeHub()

    plan = upload_release(release_dir, "org/apex", "v0.0.1", send=True, hub=hub)
    fetched = fetch_huggingface("org/apex", "v0.0.1", tmp_path / "fetched", hub=hub)

    assert plan.commit is not None
    stored = {
        p.relative_to(hub.store / plan.commit).as_posix() for p in (hub.store / plan.commit).rglob("*") if p.is_file()
    }
    assert {"dialects/snowflake/corpus.zip", "dialects/databricks/corpus.zip", "dialects/duckdb/corpus.zip"} <= stored
    assert not any("/corpus/" in path for path in stored)
    assert (fetched.root / "dialects/duckdb/corpus/finance/close.xlsx").read_bytes() == (
        release_dir / "dialects/duckdb/corpus/finance/close.xlsx"
    ).read_bytes()
    assert not list(fetched.root.rglob("corpus.zip"))


def test_a_copy_downloaded_by_hand_is_unpacked_by_a_local_fetch(release_dir: Path, tmp_path: Path) -> None:
    hub = FakeHub()
    plan = upload_release(release_dir, "org/apex", "v0.0.1", send=True, hub=hub)
    assert plan.commit is not None

    fetched = fetch_local(hub.store / plan.commit, tmp_path / "local")

    assert fetched.manifest == load_release(release_dir).manifest


def test_a_send_to_a_new_dataset_creates_it_then_uploads_and_tags(release_dir: Path, tmp_path: Path) -> None:
    hub = FakeHub(exists=False)

    plan = upload_release(release_dir, "me/apex", "v0.0.1", send=True, hub=hub)
    fetched = fetch_huggingface("me/apex", "v0.0.1", tmp_path / "fetched", hub=hub)

    assert hub.created == ["me/apex"] and plan.new_dataset
    assert hub.tagged == {"v0.0.1": plan.commit}
    assert fetched.manifest.version == "0.0.1"


def test_a_sent_release_is_tagged_and_fetches_back_identical(release_dir: Path, tmp_path: Path) -> None:
    hub = FakeHub()

    plan = upload_release(release_dir, "org/apex", "v0.0.1", send=True, hub=hub)
    fetched = fetch_huggingface("org/apex", "v0.0.1", tmp_path / "fetched", hub=hub)

    assert hub.tagged == {"v0.0.1": plan.commit}
    assert fetched.manifest == fetch_local(release_dir, tmp_path / "local").manifest


def test_the_provenance_file_is_never_uploaded(release_dir: Path, tmp_path: Path) -> None:
    hub = FakeHub()
    fetched = fetch_local(release_dir, tmp_path / "dev")

    plan = upload_release(fetched.root, "org/apex", "v0.0.1", send=True, hub=hub)

    assert plan.commit is not None
    assert PROVENANCE not in [path for path, _ in plan.files]
    assert not (hub.store / plan.commit / PROVENANCE).exists()


def test_an_existing_tag_is_refused(release_dir: Path) -> None:
    hub = FakeHub()
    upload_release(release_dir, "org/apex", "v0.0.1", send=True, hub=hub)

    with pytest.raises(HubError, match="already has tag 'v0.0.1'"):
        upload_release(release_dir, "org/apex", "v0.0.1", send=True, hub=hub)
    assert len(hub.commits) == 1


def test_a_version_already_tagged_under_another_spelling_is_refused(release_dir: Path) -> None:
    hub = FakeHub()
    upload_release(release_dir, "org/apex", "v0.0.1", send=True, hub=hub)

    with pytest.raises(HubError, match="already has tag 'v0.0.1' for version 0.0.1"):
        upload_release(release_dir, "org/apex", "v0.0.1.0", send=True, hub=hub)
    assert len(hub.commits) == 1 and list(hub.tagged) == ["v0.0.1"]


def test_the_real_hub_uploads_in_one_commit_and_keeps_gitattributes(release_dir: Path) -> None:
    from types import SimpleNamespace
    from typing import Any

    from huggingface_hub import CommitOperationAdd, CommitOperationDelete

    from apex_benchmark.hub import HuggingFaceHub

    calls: list[tuple[str, Any]] = []

    class Api:
        def dataset_info(self, dataset: str) -> Any:
            return SimpleNamespace(sha="parent-sha")

        def list_repo_files(self, dataset: str, *, repo_type: str, revision: str) -> list[str]:
            assert revision == "parent-sha"
            return [".gitattributes", "README.md", "corpus/stale.md"]

        def create_commit(self, dataset: str, operations: list[Any], **options: Any) -> Any:
            calls.append(("commit", (operations, options)))
            return SimpleNamespace(oid="new-sha")

    hub = HuggingFaceHub()
    hub.api = Api()  # pyright: ignore[reportAttributeAccessIssue]

    commit = hub.upload(
        "org/apex", {"README.md": release_dir / "README.md", "release.json": release_dir / "release.json"}, "apex 0.0.1"
    )

    assert commit == "new-sha" and len(calls) == 1
    operations, options = calls[0][1]
    assert options["parent_commit"] == "parent-sha"
    assert [o.path_in_repo for o in operations if isinstance(o, CommitOperationDelete)] == ["corpus/stale.md"]
    assert [o.path_in_repo for o in operations if isinstance(o, CommitOperationAdd)] == ["README.md", "release.json"]


def test_the_real_hub_creates_a_dataset_private() -> None:
    from typing import Any

    from apex_benchmark.hub import HuggingFaceHub

    created: list[tuple[str, dict[str, Any]]] = []

    class Api:
        def create_repo(self, dataset: str, **options: Any) -> None:
            created.append((dataset, options))

    hub = HuggingFaceHub()
    hub.api = Api()  # pyright: ignore[reportAttributeAccessIssue]
    hub.create("me/apex")

    assert created == [("me/apex", {"repo_type": "dataset", "private": True})]


@pytest.mark.parametrize(("tag", "version"), [("v1.0", "1.0.0"), ("v1.0.0", "1.0.0"), ("1.2", "1.2.0"), ("v1", "1.0")])
def test_a_tag_names_its_version(tag: str, version: str) -> None:
    assert tag_names_version(tag, version)


@pytest.mark.parametrize(
    ("tag", "version"),
    [
        ("v1.0", "1.0.0-rc.1"),
        ("v1.0-rc.1", "1.0.0"),
        ("v1.1", "1.0.0"),
        ("test-1", "1.0.0"),
        ("v1.0.0-", "1.0.0"),
        ("v\uff11.0", "1.0.0"),
        ("v\u00b2", "2"),
    ],
)
def test_a_tag_that_names_another_version_is_not_its_tag(tag: str, version: str) -> None:
    assert not tag_names_version(tag, version)


def test_a_tag_for_another_version_is_refused_before_anything_is_sent(release_dir: Path) -> None:
    hub = FakeHub()

    with pytest.raises(HubError, match="does not name the release's version '0.0.1'"):
        upload_release(release_dir, "org/apex", "v1.0", send=True, hub=hub)
    assert hub.commits == [] and hub.tagged == {}


DATASET = os.environ.get("APEX_BENCHMARK_HF_TEST_DATASET")


@pytest.mark.skipif(not DATASET, reason="set APEX_BENCHMARK_HF_TEST_DATASET to a private sandbox dataset")
def test_the_real_hub_round_trip(tmp_path: Path) -> None:
    """Uploads the made-up test release (never Apex data) to a sandbox dataset, then fetches it back.

    Each run creates a new version and tag, since tags never move: `v0.0.<timestamp>`.
    """
    import dataclasses
    import time

    assert DATASET is not None
    version = f"0.0.{int(time.time())}"
    release_dir = build(tmp_path / "built", spec=dataclasses.replace(SPEC, version=version))
    tag = f"v{version}"

    plan = upload_release(release_dir, DATASET, tag, send=True)
    fetched = fetch_huggingface(DATASET, tag, tmp_path / "fetched")

    assert plan.commit is not None
    assert fetched.manifest == fetch_local(release_dir, tmp_path / "local").manifest
