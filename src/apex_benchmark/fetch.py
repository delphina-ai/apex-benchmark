"""Bring a release onto local disk, from a Hugging Face dataset or from a folder already on disk.

Both sources end in the same thing: a local release folder that `load_release` accepts, checked
before the folder is put in place. Nothing downstream knows where the files came from.

On the hub each dialect's corpus is one zip (see `bundle`); both fetches unpack it before the check.

A Hugging Face release is always fetched at a fixed revision: a tag or a commit hash, resolved to
its commit before anything downloads. A branch such as `main` is refused, because it can move, and
a benchmark result has to name the exact files it was run on. The resolved commit is recorded in
the folder's `FETCHED.json`.
"""

import json
import shutil
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from apex_benchmark.bundle import unpack_corpora
from apex_benchmark.hub import Hub, HuggingFaceHub
from apex_benchmark.release import MANIFEST, Release, ReleaseError, load_release

PROVENANCE = "FETCHED.json"


class FetchError(Exception):
    """The release could not be fetched as asked."""


@dataclass(frozen=True)
class Provenance:
    source: str
    """`huggingface` or `local`."""
    location: str
    """The dataset id, or the folder copied from."""
    revision: str | None
    """The revision asked for, as given."""
    commit: str | None
    """The commit that revision resolved to; the only revision a result should cite."""
    fetched_at: str


def fetch_huggingface(
    dataset: str, revision: str, destination: Path, *, hub: Hub | None = None, replace: bool = False
) -> Release:
    hub = hub or HuggingFaceHub()
    commit = hub.resolve(dataset, revision)

    def fill(partial: Path) -> None:
        hub.download(dataset, commit, partial)
        _as_release(partial)

    return _fetch(destination, fill, Provenance("huggingface", dataset, revision, commit, _now()), replace)


def fetch_local(source: Path, destination: Path, *, replace: bool = False) -> Release:
    """Copy a release folder already on disk: the dev path, before anything is uploaded."""
    source = source.resolve()
    if not (source / MANIFEST).is_file():
        raise FetchError(f"no {MANIFEST} in {source}")
    if destination.resolve().is_relative_to(source):
        raise FetchError(f"{destination} is inside the release it would copy")

    def fill(partial: Path) -> None:
        shutil.copytree(source, partial)
        (partial / PROVENANCE).unlink(missing_ok=True)
        # A copy downloaded from the hub by hand (`hf download`) is laid out as the hub holds it.
        _as_release(partial)

    return _fetch(destination, fill, Provenance("local", str(source), None, None, _now()), replace)


def _as_release(partial: Path) -> None:
    """A folder as the hub holds a release, turned into the release itself: the hub's bookkeeping (the client's
    download cache, and the `.gitattributes` every Hugging Face dataset carries for its large-file storage)
    removed, and each dialect's corpus zip unpacked. A release folder already on disk is left as it is."""
    shutil.rmtree(partial / ".cache", ignore_errors=True)
    (partial / ".gitattributes").unlink(missing_ok=True)
    unpack_corpora(partial)


def _fetch(destination: Path, fill: Callable[[Path], None], provenance: Provenance, replace: bool) -> Release:
    """Fill a partial folder beside `destination`, check it, and only then move it into place."""
    if destination.exists() and not replace:
        raise FileExistsError(f"{destination} exists; pass --replace to fetch again")
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".partial")
    shutil.rmtree(partial, ignore_errors=True)
    try:
        fill(partial)
        try:
            load_release(partial)
        except ReleaseError as error:
            raise FetchError(f"the fetched files are not a valid release: {error}") from error
        (partial / PROVENANCE).write_text(json.dumps(asdict(provenance), indent=2) + "\n")
        if destination.exists():
            shutil.rmtree(destination)
        partial.rename(destination)
    finally:
        shutil.rmtree(partial, ignore_errors=True)
    return load_release(destination)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
