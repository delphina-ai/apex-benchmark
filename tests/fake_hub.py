"""An in-memory Hugging Face dataset: one branch, `main`, and a history of uploaded folders and tags."""

import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path

from apex_benchmark.hub import HubError


class FakeHub:
    def __init__(self, *, exists: bool = True) -> None:
        self.dataset_exists = exists
        self.created: list[str] = []
        self.store = Path(tempfile.mkdtemp(prefix="fake-hub-"))
        self.commits: list[str] = []
        self.tagged: dict[str, str] = {}
        self.downloads: list[str] = []

    def resolve(self, dataset: str, revision: str) -> str:
        if revision == "main":
            raise HubError(f"{revision!r} is a branch of {dataset}, which can move; pass a tag or a commit hash")
        if revision in self.tagged:
            return self.tagged[revision]
        if revision in self.commits:
            return revision
        raise HubError(f"{dataset} has no revision {revision!r}")

    def download(self, dataset: str, commit: str, target: Path) -> None:
        self.downloads.append(commit)
        shutil.copytree(self.store / commit, target)
        (target / ".cache").mkdir()

    def exists(self, dataset: str) -> bool:
        return self.dataset_exists

    def create(self, dataset: str) -> None:
        if self.dataset_exists:
            raise HubError(f"{dataset} already exists")
        self.dataset_exists = True
        self.created.append(dataset)

    def tags(self, dataset: str) -> set[str]:
        if not self.dataset_exists:
            raise HubError(f"cannot reach dataset {dataset}")
        return set(self.tagged)

    def upload(self, dataset: str, files: Mapping[str, Path], message: str) -> str:
        if not self.dataset_exists:
            raise HubError(f"cannot reach dataset {dataset}")
        commit = f"{len(self.commits) + 1:040x}"
        for path, local in files.items():
            (self.store / commit / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(local, self.store / commit / path)
        # Every Hugging Face dataset carries one, whatever was uploaded.
        (self.store / commit / ".gitattributes").write_text("*.parquet filter=lfs diff=lfs merge=lfs -text\n")
        self.commits.append(commit)
        return commit

    def tag(self, dataset: str, tag: str, commit: str) -> None:
        self.tagged[tag] = commit

    def publish(self, folder: Path, tag: str) -> str:
        """Put a release on the hub directly, as if uploaded earlier."""
        files = [p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()]
        commit = self.upload("org/apex", {path: folder / path for path in files}, "seed")
        self.tag("org/apex", tag, commit)
        return commit
