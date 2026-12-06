import pytest

from abs_ebook_filler.core import placer
from abs_ebook_filler.core.config import Settings

from .epubs import EPUB, minimal_epub


def test_path_mapping_longest_prefix():
    s = Settings(path_map="/audiobooks:/library, /audiobooks/kids:/kids", _env_file=None)
    m = s.path_mappings
    assert placer.map_path("/audiobooks/Author/Book", m) == "/library/Author/Book"
    assert placer.map_path("/audiobooks/kids/Book", m) == "/kids/Book"
    assert placer.map_path("/audiobooksX/Book", m) == "/audiobooksX/Book"  # no partial-segment match
    assert placer.map_path("/other/Book", m) == "/other/Book"
    assert placer.map_path("/audiobooks", m) == "/library"


def test_safe_filename():
    assert placer.safe_filename("The Way of Kings", "Brandon Sanderson") == "The Way of Kings - Brandon Sanderson.epub"
    assert placer.safe_filename('What: "If"?', "A/B") == "What If - AB.epub"
    assert placer.safe_filename("", "") == "Unknown.epub"
    assert len(placer.safe_filename("x" * 500)) <= 185


def test_prepare_and_commit(tmp_path):
    (tmp_path / "01.m4b").write_bytes(b"audio")
    final, temp = placer.prepare_target(str(tmp_path), "Book - Author.epub")
    temp.write_bytes(EPUB)
    placed = placer.commit(temp, final)
    assert placed.read_bytes() == EPUB
    assert not temp.exists()
    with pytest.raises(placer.PlacementError):
        placer.prepare_target(str(tmp_path), "Book - Author.epub")  # never overwrite


def test_commit_rejects_empty(tmp_path):
    final, temp = placer.prepare_target(str(tmp_path), "x.epub")
    temp.write_bytes(b"")
    with pytest.raises(placer.PlacementError):
        placer.commit(temp, final)
    assert not final.exists()


def test_missing_folder(tmp_path):
    with pytest.raises(placer.PlacementError):
        placer.prepare_target(str(tmp_path / "nope"), "x.epub")


# ---- only real, complete EPUBs get placed ------------------------------------------
def _zero_tail(data: bytes, n: int) -> bytes:
    """What lost writes on a network share left behind: full size, but the end is zeros."""
    return data[:-n] + b"\x00" * n


BAD_FILES = {
    "pdf": (b"%PDF-1.5\n" + b"x" * 500, "a PDF"),
    "rar": (b"Rar!\x1a\x07\x00" + b"x" * 500, "a RAR archive"),
    "mobi": (b"\x00" * 60 + b"BOOKMOBI" + b"x" * 500, "MOBI"),
    "html": (b"<!DOCTYPE html><html><body>Too many requests</body></html>", "web page"),
    "cut short": (EPUB[: len(EPUB) // 2], "not a valid zip"),
    "zero tail": (_zero_tail(minimal_epub("x" * 2000), 400), "Bad download"),
}


@pytest.mark.parametrize("name", sorted(BAD_FILES))
def test_commit_rejects_broken_or_non_epub(tmp_path, name):
    data, words = BAD_FILES[name]
    final, temp = placer.prepare_target(str(tmp_path), "x.epub")
    temp.write_bytes(data)
    with pytest.raises(placer.PlacementError) as e:
        placer.commit(temp, final)
    msg = str(e.value)
    assert msg.startswith(placer.BAD_DOWNLOAD) and words in msg
    assert not final.exists() and not temp.exists()


def test_commit_rejects_zip_that_is_not_an_epub(tmp_path):
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("readme.txt", "hello")
    final, temp = placer.prepare_target(str(tmp_path), "x.epub")
    temp.write_bytes(buf.getvalue())
    with pytest.raises(placer.PlacementError, match="not an EPUB"):
        placer.commit(temp, final)
    assert not final.exists()


def test_corrupted_entry_data_is_caught(tmp_path):
    data = bytearray(minimal_epub("y" * 3000))
    i = data.find(b"text.xhtml") + 40  # inside that entry's compressed data
    data[i:i + 20] = b"\x00" * 20
    final, temp = placer.prepare_target(str(tmp_path), "x.epub")
    temp.write_bytes(bytes(data))
    with pytest.raises(placer.PlacementError, match="damaged"):
        placer.commit(temp, final)
