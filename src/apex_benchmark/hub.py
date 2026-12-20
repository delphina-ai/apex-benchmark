"""The Hugging Face calls fetching and uploading need, behind one small interface tests can fake.

Every call reads its token from the environment (`HF_TOKEN`) or the hub's own login, never from
an argument, so no token ever appears on a command line. Every hub failure surfaces as a `HubError`
that says what to do, not as the client library's own exception.
"""

from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol

# `snapshot_download` has one untyped parameter (user_agent: dict); the call below passes typed arguments only.
from huggingface_hub import (
    CommitOperationAdd,
    CommitOperationDelete,
    HfApi,
    snapshot_download,  # pyright: ignore[reportUnknownVariableType]
)
from huggingface_hub.errors import HfHubHTTPError, RepositoryNotFoundError, RevisionNotFoundError

# Every Hugging Face dataset carries one for its large-file storage; an upload never deletes it.
GITATTRIBUTES = ".gitattributes"


class HubError(Exception):
    """The hub refused or could not answer."""


class Hub(Protocol):
    def resolve(self, dataset: str, revision: str) -> str:
        """The commit `revision` names. Raises `HubError` for a branch or an unknown revision."""
        ...

    def download(self, dataset: str, commit: str, target: Path) -> None: ...

    def exists(self, dataset: str) -> bool:
        """Whether the dataset exists and the token can see it."""
        ...

    def create(self, dataset: str) -> None:
        """Create the dataset, private: making it public is a deliberate step on the hub's own page."""
        ...

    def tags(self, dataset: str) -> set[str]: ...

    def upload(self, dataset: str, files: Mapping[str, Path], message: str) -> str:
        """Make the dataset's main branch hold exactly `files` (path in the dataset -> file on disk), in one
        commit; that commit's hash."""
        ...

    def tag(self, dataset: str, tag: str, commit: str) -> None: ...


@contextmanager
def _explained(dataset: str) -> Generator[None]:
    try:
        yield
    except RepositoryNotFoundError as error:
        raise HubError(
            f"cannot reach dataset {dataset}: it does not exist, or it is private and HF_TOKEN gives no access to it"
        ) from error
    except RevisionNotFoundError as error:
        raise HubError(f"{dataset} has no such revision") from error
    except HfHubHTTPError as error:
        raise HubError(f"the hub refused a request for {dataset}: {error}") from error


class HuggingFaceHub:
    def __init__(self) -> None:
        self.api = HfApi()

    def resolve(self, dataset: str, revision: str) -> str:
        with _explained(dataset):
            refs = self.api.list_repo_refs(dataset, repo_type="dataset")
            if revision in {branch.name for branch in refs.branches}:
                raise HubError(f"{revision!r} is a branch of {dataset}, which can move; pass a tag or a commit hash")
            commit = self.api.dataset_info(dataset, revision=revision).sha
        if commit is None:
            raise HubError(f"{dataset} has no revision {revision!r}")
        return commit

    def download(self, dataset: str, commit: str, target: Path) -> None:
        with _explained(dataset):
            snapshot_download(repo_id=dataset, repo_type="dataset", revision=commit, local_dir=target)

    def exists(self, dataset: str) -> bool:
        with _explained(dataset):
            return self.api.repo_exists(dataset, repo_type="dataset")

    def create(self, dataset: str) -> None:
        with _explained(dataset):
            self.api.create_repo(dataset, repo_type="dataset", private=True)

    def tags(self, dataset: str) -> set[str]:
        with _explained(dataset):
            return {tag.name for tag in self.api.list_repo_refs(dataset, repo_type="dataset").tags}

    def upload(self, dataset: str, files: Mapping[str, Path], message: str) -> str:
        # One `create_commit`, never `upload_folder`: with `hf_xet` installed, `upload_folder` splits a
        # large folder into several commits, and `main` would hold a mix of two releases in between.
        with _explained(dataset):
            parent = self.api.dataset_info(dataset).sha
            remote = self.api.list_repo_files(dataset, repo_type="dataset", revision=parent)
            operations: list[CommitOperationAdd | CommitOperationDelete] = [
                CommitOperationDelete(path, is_folder=False)
                for path in sorted(set(remote) - set(files) - {GITATTRIBUTES})
            ]
            operations += [CommitOperationAdd(path, str(local)) for path, local in files.items()]
            # `parent_commit` makes the hub refuse the commit if `main` moved since it was listed.
            info = self.api.create_commit(
                dataset, operations, commit_message=message, repo_type="dataset", parent_commit=parent
            )
        return info.oid

    def tag(self, dataset: str, tag: str, commit: str) -> None:
        with _explained(dataset):
            self.api.create_tag(dataset, repo_type="dataset", tag=tag, revision=commit)
