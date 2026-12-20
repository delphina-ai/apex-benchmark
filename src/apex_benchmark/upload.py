"""Publish a release folder to a Hugging Face dataset as one commit and one tag.

A dry run is the default: it checks the release, checks the tag names the release's version and no
tag names that version yet, and lists what would be sent, without sending anything. Only
`send=True` uploads. A dataset that does not exist yet is created first, always private: making it
public is a deliberate click on the hub, once the release has been looked at there. The one commit makes the dataset hold exactly the release (files from an
earlier upload that the release no longer has are deleted), and the tag names that commit. A
version that already has a tag is refused: a published version never changes, a fix ships as a
new version.
"""

import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from apex_benchmark.bundle import hub_files, sizes
from apex_benchmark.hub import Hub, HubError, HuggingFaceHub
from apex_benchmark.release import load_release


@dataclass(frozen=True)
class UploadPlan:
    dataset: str
    tag: str
    files: tuple[tuple[str, int], ...]
    """Every file that would be sent, as the dataset holds it (each corpus as one zip), with its size in bytes."""
    commit: str | None
    """The commit created; None for a dry run."""
    new_dataset: bool = False
    """The dataset did not exist: a send creates it, private."""

    @property
    def total_bytes(self) -> int:
        return sum(size for _, size in self.files)


_VERSION = re.compile(r"v?(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.]+))?", re.ASCII)


def tag_names_version(tag: str, version: str) -> bool:
    """Whether `tag` names `version`: `v1.0` and `v1.0.0` both name 1.0.0; neither names 1.0.0-rc.1."""

    def parts(text: str) -> tuple[tuple[int, ...], str] | None:
        if not (match := _VERSION.fullmatch(text)):
            return None
        numbers = [int(piece) for piece in match[1].split(".")]
        while len(numbers) > 1 and numbers[-1] == 0:
            numbers.pop()
        return tuple(numbers), match[2] or ""

    found = parts(tag)
    return found is not None and found == parts(version)


def upload_release(folder: Path, dataset: str, tag: str, *, send: bool = False, hub: Hub | None = None) -> UploadPlan:
    release = load_release(folder)
    if not tag_names_version(tag, release.manifest.version):
        raise HubError(
            f"tag {tag!r} does not name the release's version {release.manifest.version!r} (release.json); "
            f"tag it v{release.manifest.version}, or rebuild the release under the version you mean"
        )
    hub = hub or HuggingFaceHub()
    new_dataset = not hub.exists(dataset)
    tags = set[str]() if new_dataset else hub.tags(dataset)
    # `v1.0` and `v1.0.0` name one version: either one existing means the version is published.
    if existing := sorted(t for t in tags if tag_names_version(t, release.manifest.version)):
        raise HubError(
            f"{dataset} already has tag {existing[0]!r} for version {release.manifest.version}; "
            "a published version never changes, use a new one"
        )
    with tempfile.TemporaryDirectory(prefix="apex-upload-") as workdir:
        sent = hub_files(release, Path(workdir))
        files = sizes(sent)
        if not send:
            return UploadPlan(dataset=dataset, tag=tag, files=files, commit=None, new_dataset=new_dataset)
        if new_dataset:
            hub.create(dataset)
        commit = hub.upload(dataset, sent, f"{release.label}")
    hub.tag(dataset, tag, commit)
    return UploadPlan(dataset=dataset, tag=tag, files=files, commit=commit, new_dataset=new_dataset)
