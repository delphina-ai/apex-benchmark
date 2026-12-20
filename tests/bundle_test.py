import zipfile
from pathlib import Path

import pytest

from apex_benchmark.bundle import CORPUS_ZIP, unpack_corpora
from apex_benchmark.release import ReleaseError


def zipped(root: Path, members: dict[str, bytes], link: str | None = None) -> Path:
    archive = root / "dialects" / "duckdb" / CORPUS_ZIP
    archive.parent.mkdir(parents=True)
    with zipfile.ZipFile(archive, "w") as bundle:
        for name, data in members.items():
            bundle.writestr(name, data)
        if link:
            info = zipfile.ZipInfo(link)
            info.external_attr = 0o120777 << 16
            bundle.writestr(info, "/etc/passwd")
    return archive


def test_a_corpus_zip_is_unpacked_into_its_corpus_folder_and_removed(tmp_path: Path) -> None:
    archive = zipped(tmp_path, {"wiki/metrics.md": b"ARR"})

    assert unpack_corpora(tmp_path) == ["duckdb"]
    assert (tmp_path / "dialects/duckdb/corpus/wiki/metrics.md").read_bytes() == b"ARR"
    assert not archive.exists()


@pytest.mark.parametrize("name", ["../escape.md", "/etc/escape.md", "wiki/../../escape.md"])
def test_a_member_leaving_the_corpus_is_refused_before_anything_is_written(tmp_path: Path, name: str) -> None:
    zipped(tmp_path, {"wiki/ok.md": b"ok", name: b"x"})

    with pytest.raises(ReleaseError, match="points outside the corpus"):
        unpack_corpora(tmp_path)
    assert not (tmp_path / "dialects/duckdb/corpus").exists()


def test_a_link_in_the_zip_is_refused(tmp_path: Path) -> None:
    zipped(tmp_path, {"wiki/ok.md": b"ok"}, link="wiki/passwd")

    with pytest.raises(ReleaseError, match="is a link"):
        unpack_corpora(tmp_path)
