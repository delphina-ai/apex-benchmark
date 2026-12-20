import json
import os
from pathlib import Path

import pytest
from fake_hub import FakeHub

from apex_benchmark.cli import main
from apex_benchmark.fetch import PROVENANCE, FetchError, fetch_huggingface, fetch_local
from apex_benchmark.hub import HubError, HuggingFaceHub
from apex_benchmark.release import DIALECTS


def test_a_tag_is_fetched_at_its_commit(release_dir: Path, tmp_path: Path) -> None:
    hub = FakeHub()
    commit = hub.publish(release_dir, "v1.0")

    release = fetch_huggingface("org/apex", "v1.0", tmp_path / "fetched", hub=hub)

    assert hub.downloads == [commit]
    assert len(release.all_tables) == 5 and release.dialects == DIALECTS and len(release.cases) == 2
    provenance = json.loads((tmp_path / "fetched" / PROVENANCE).read_text())
    assert (provenance["source"], provenance["revision"], provenance["commit"]) == ("huggingface", "v1.0", commit)
    assert not (tmp_path / "fetched" / ".cache").exists()


def test_a_branch_is_refused_before_downloading(release_dir: Path, tmp_path: Path) -> None:
    hub = FakeHub()
    hub.publish(release_dir, "v1.0")

    with pytest.raises(HubError, match="branch"):
        fetch_huggingface("org/apex", "main", tmp_path / "fetched", hub=hub)
    assert hub.downloads == []
    assert not (tmp_path / "fetched").exists()


def test_a_corrupt_download_is_not_put_in_place(release_dir: Path, tmp_path: Path) -> None:
    hub = FakeHub()
    commit = hub.publish(release_dir, "v1.0")
    with (hub.store / commit / "dialects/duckdb/corpus/wiki/metrics.md").open("a") as file:
        file.write("tampered\n")

    with pytest.raises(FetchError, match="not a valid release"):
        fetch_huggingface("org/apex", "v1.0", tmp_path / "fetched", hub=hub)
    assert not (tmp_path / "fetched").exists()
    assert not (tmp_path / "fetched.partial").exists()


def test_a_local_folder_is_copied_and_checked(release_dir: Path, tmp_path: Path) -> None:
    release = fetch_local(release_dir, tmp_path / "dev")

    assert release.root == (tmp_path / "dev").resolve()
    assert json.loads((tmp_path / "dev" / PROVENANCE).read_text())["source"] == "local"


def test_an_existing_folder_is_kept_unless_replaced(release_dir: Path, tmp_path: Path) -> None:
    fetch_local(release_dir, tmp_path / "dev")

    with pytest.raises(FileExistsError):
        fetch_local(release_dir, tmp_path / "dev")
    assert fetch_local(release_dir, tmp_path / "dev", replace=True).label == "apex-test 0.0.1"


def test_a_local_folder_without_a_manifest_is_refused(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()

    with pytest.raises(FetchError, match="no release.json"):
        fetch_local(tmp_path / "empty", tmp_path / "dev")


def test_the_command_line_fetches_a_local_folder(release_dir: Path, tmp_path: Path) -> None:
    assert main(["fetch", "local", "--source", str(release_dir), "--to", str(tmp_path / "dev")]) == 0
    assert main(["release", "check", "--release", str(tmp_path / "dev")]) == 0


@pytest.mark.skipif(not os.environ.get("APEX_BENCHMARK_NETWORK_TESTS"), reason="set APEX_BENCHMARK_NETWORK_TESTS=1")
def test_the_real_hub_resolves_and_downloads(tmp_path: Path) -> None:
    """Against a tiny public dataset, which is not a release: the hub calls only."""
    hub = HuggingFaceHub()
    dataset, commit = "hf-internal-testing/textfolder", "4083ad9a869bb3796f1a84950b68aeb025f6658a"

    with pytest.raises(HubError, match="branch"):
        hub.resolve(dataset, "main")
    assert hub.resolve(dataset, commit) == commit
    hub.download(dataset, commit, tmp_path / "textfolder")
    assert (tmp_path / "textfolder" / "class1" / "bonjour.txt").stat().st_size == 8
