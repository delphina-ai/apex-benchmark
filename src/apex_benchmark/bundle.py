"""Each dialect's corpus travels through Hugging Face as one zip, so a fetch is tens of requests, not thousands.

A release on disk is unchanged: `dialects/<dialect>/corpus/...` as loose files, each with its sha256 in
`release.json`. Only on the hub does each corpus sit as `dialects/<dialect>/corpus.zip`: `upload` packs it, and
`fetch` unpacks it before checking the folder against `release.json`, so the check is the same as for any release.
"""

import zipfile
from collections.abc import Mapping
from pathlib import Path, PurePosixPath

from apex_benchmark.release import MANIFEST, Release, ReleaseError, dialect_folder

CORPUS_ZIP = "corpus.zip"


def hub_files(release: Release, workdir: Path) -> dict[str, Path]:
    """What the hub holds for `release`, path in the dataset -> file on disk: every release file except the
    corpora, `release.json`, and one zip per dialect's corpus, written under `workdir`."""
    files: dict[str, Path] = {}
    for dialect in release.dialects:
        corpus = dialect_folder(dialect) + "/corpus/"
        archive = workdir / dialect / CORPUS_ZIP
        archive.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            for path in sorted(p for p in release.manifest.files if p.startswith(corpus)):
                bundle.write(release.root / path, arcname=path.removeprefix(corpus))
        files[dialect_folder(dialect) + "/" + CORPUS_ZIP] = archive
    corpora = tuple(dialect_folder(d) + "/corpus/" for d in release.dialects)
    files |= {path: release.root / path for path in release.manifest.files if not path.startswith(corpora)}
    files[MANIFEST] = release.root / MANIFEST
    return dict(sorted(files.items()))


def unpack_corpora(root: Path) -> list[str]:
    """Unpack every `dialects/<dialect>/corpus.zip` under `root` into that dialect's `corpus/` folder and delete
    the zip. A member that is a link, or whose path is absolute or leaves the folder, is refused before anything
    is written. The dialects unpacked."""
    unpacked: list[str] = []
    for archive in sorted((root / "dialects").glob(f"*/{CORPUS_ZIP}")):
        target = archive.parent / "corpus"
        with zipfile.ZipFile(archive) as bundle:
            members = bundle.infolist()
            for member in members:
                name = PurePosixPath(member.filename)
                if name.is_absolute() or ".." in name.parts or "\\" in member.filename:
                    raise ReleaseError(f"{archive.relative_to(root)}: {member.filename!r} points outside the corpus")
                if (member.external_attr >> 16) & 0o170000 == 0o120000:
                    raise ReleaseError(f"{archive.relative_to(root)}: {member.filename!r} is a link")
            bundle.extractall(target)
        archive.unlink()
        unpacked.append(archive.parent.name)
    return unpacked


def sizes(files: Mapping[str, Path]) -> tuple[tuple[str, int], ...]:
    return tuple((path, local.stat().st_size) for path, local in files.items())
