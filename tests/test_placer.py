import io
import shutil
import subprocess
import zipfile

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


# ---- only complete ebooks get placed; other formats keep their real extension ------
def _zero_tail(data: bytes, n: int) -> bytes:
    """What lost writes on a network share left behind: full size, but the end is zeros."""
    return data[:-n] + b"\x00" * n


def fake_pdf(pages: int) -> bytes:
    body = b"".join(b"%d 0 obj << /Type /Page >> endobj\n" % i for i in range(pages))
    return b"%PDF-1.5\n" + body + b"<< /Type /Pages /Count %d >>\n%%%%EOF\n" % pages


def fake_mobi(version: int = 6) -> bytes:
    head = bytearray(78) + bytearray(8)  # PalmDB header + one record entry
    head[60:68] = b"BOOKMOBI"
    record0 = bytes(16) + b"MOBI" + bytes(16) + version.to_bytes(4, "big")
    return bytes(head) + record0 + b"text " * 2000


def commit_bytes(tmp_path, data: bytes, name: str = "Book - Author.epub"):
    final, temp = placer.prepare_target(str(tmp_path), name)
    temp.write_bytes(data)
    return placer.commit(temp, final)


BAD_FILES = {
    "rar junk": (b"Rar!\x1a\x07\x00" + b"x" * 500, "couldn't unpack a RAR archive"),
    "html": (b"<!DOCTYPE html><html><body>Too many requests</body></html>", "web page"),
    "unknown": (b"hello, this is plain text", "isn't an ebook format"),
    "cut short": (EPUB[: len(EPUB) // 2], "not a valid zip"),
    "zero tail": (_zero_tail(minimal_epub("x" * 2000), 400), "Bad download"),
    "cover pdf": (fake_pdf(1), "1-page PDF"),
    "pdf cut short": (fake_pdf(300)[:-200], "PDF is incomplete"),
    "mobi zero tail": (_zero_tail(fake_mobi(), 2000), "MOBI file is incomplete"),
}


@pytest.mark.parametrize("name", sorted(BAD_FILES))
def test_commit_rejects_broken_or_useless_files(tmp_path, name):
    data, words = BAD_FILES[name]
    if name == "rar junk" and not shutil.which("bsdtar"):
        pytest.skip("needs bsdtar")
    with pytest.raises(placer.PlacementError) as e:
        commit_bytes(tmp_path, data)
    msg = str(e.value)
    assert msg.startswith(placer.BAD_DOWNLOAD) and words in msg
    assert list(tmp_path.iterdir()) == []  # nothing left behind


@pytest.mark.parametrize("data, ext", [(fake_pdf(300), "pdf"), (fake_mobi(6), "mobi"), (fake_mobi(8), "azw3")])
def test_other_ebook_formats_are_kept_with_their_real_extension(tmp_path, data, ext):
    placed = commit_bytes(tmp_path, data)
    assert placed.name == f"Book - Author.{ext}" and placed.read_bytes() == data
    assert [p.name for p in tmp_path.iterdir()] == [placed.name]


def test_pdf_with_compressed_page_objects_is_kept(tmp_path):
    data = b"%PDF-1.7\n" + b"\x78\x9c" + bytes(range(256)) * 40 + b"\n%%EOF\n"  # no visible /Type /Page
    assert commit_bytes(tmp_path, data).suffix == ".pdf"


def test_other_format_never_overwrites(tmp_path):
    (tmp_path / "Book - Author.pdf").write_bytes(b"old")
    with pytest.raises(placer.PlacementError, match="Refusing to overwrite"):
        commit_bytes(tmp_path, fake_pdf(300))
    assert (tmp_path / "Book - Author.pdf").read_bytes() == b"old"


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n, d in files.items():
            z.writestr(n, d)
    return buf.getvalue()


needs_bsdtar = pytest.mark.skipif(not shutil.which("bsdtar"), reason="needs bsdtar")


@needs_bsdtar
def test_zip_archive_gives_the_matching_book(tmp_path):
    wanted, other = minimal_epub("wanted"), minimal_epub("other")
    data = _zip({"Pack/Other Story.epub": other, "Pack/The Book [Series 1].epub": wanted,
                 "Pack/The Book.pdf": fake_pdf(300), "__MACOSX/Pack/._The Book.epub": b"junk",
                 "Pack/cover.jpg": b"jpg"})
    placed = commit_bytes(tmp_path, data, "The Book - Author.epub")
    assert placed.name == "The Book - Author.epub" and placed.read_bytes() == wanted


@needs_bsdtar
def test_archive_falls_back_to_other_formats_and_skips_broken_ones(tmp_path):
    data = _zip({"book.epub": EPUB[:200], "book.mobi": fake_mobi()})
    placed = commit_bytes(tmp_path, data)
    assert placed.suffix == ".mobi"


@needs_bsdtar
def test_7z_archive_is_unpacked(tmp_path):
    src = tmp_path.parent / (tmp_path.name + "-src")
    src.mkdir()
    (src / "Book.epub").write_bytes(EPUB)
    archive = tmp_path.parent / (tmp_path.name + ".7z")
    subprocess.run(["bsdtar", "--format", "7zip", "-cf", str(archive), "-C", str(src), "Book.epub"], check=True)
    placed = commit_bytes(tmp_path, archive.read_bytes())
    assert placed.suffix == ".epub" and placed.read_bytes() == EPUB


@needs_bsdtar
def test_archive_without_an_ebook_is_rejected(tmp_path):
    with pytest.raises(placer.PlacementError, match="no ebook inside"):
        commit_bytes(tmp_path, _zip({"readme.txt": b"hello"}))
    assert list(tmp_path.iterdir()) == []


def test_corrupted_entry_data_is_caught(tmp_path):
    data = bytearray(minimal_epub("y" * 3000))
    i = data.find(b"text.xhtml") + 40  # inside that entry's compressed data
    data[i:i + 20] = b"\x00" * 20
    with pytest.raises(placer.PlacementError, match="damaged"):
        commit_bytes(tmp_path, bytes(data))
