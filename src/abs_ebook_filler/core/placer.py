"""Path mapping and safe placement of the ebook next to the audiobook."""

from __future__ import annotations

import os
import re
import shutil
import zipfile
import zlib
from pathlib import Path, PurePosixPath

AUDIO_EXTS = {".m4b", ".m4a", ".mp3", ".aac", ".ogg", ".opus", ".flac", ".wav", ".wma", ".mp4"}
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class PlacementError(RuntimeError):
    pass


def map_path(container_path: str, mappings: list[tuple[str, str]]) -> str:
    """Translate a path as seen by another container into one this process can see.

    ``mappings`` must be sorted longest-prefix-first (Settings.path_mappings does this).
    Paths with no matching prefix are returned unchanged.
    """
    p = str(PurePosixPath(container_path))
    for src, dst in mappings:
        if p == src or p.startswith(src.rstrip("/") + "/"):
            rest = p[len(src):].lstrip("/")
            return str(PurePosixPath(dst) / rest) if rest else dst
    return p


def safe_filename(title: str, author: str = "", ext: str = "epub") -> str:
    base = title.strip() or "Unknown"
    if author.strip():
        base = f"{base} - {author.strip()}"
    base = _BAD_CHARS.sub("", base)
    base = re.sub(r"\s+", " ", base).strip().rstrip(". ")
    if len(base) > 180:
        base = base[:180].rstrip(". ")
    return f"{base or 'ebook'}.{ext.lstrip('.')}"


def _owner_reference(folder: Path) -> Path:
    for f in sorted(folder.iterdir()):
        if f.is_file() and f.suffix.lower() in AUDIO_EXTS:
            return f
    return folder


def match_ownership(target: Path, folder: Path) -> None:
    if not hasattr(os, "chown"):
        return
    ref = _owner_reference(folder).stat()
    try:
        os.chown(target, ref.st_uid, ref.st_gid)
        os.chmod(target, 0o664 if ref.st_mode & 0o020 else 0o644)
    except PermissionError:
        pass  # not root; leave as-is


def prepare_target(folder: str, filename: str) -> tuple[Path, Path]:
    """Return (final_path, temp_path) after validating the destination."""
    d = Path(folder)
    if not d.is_dir():
        raise PlacementError(f"Audiobook folder not found or not a directory: {d} (check PATH_MAP)")
    final = d / filename
    if final.exists():
        raise PlacementError(f"Refusing to overwrite existing file: {final}")
    return final, d / (filename + ".part")


BAD_DOWNLOAD = "Bad download:"  # message prefix; auto-retry leaves these alone

# What a "wrong format" file usually turns out to be, by its first bytes
_MAGIC = ((b"%PDF", "a PDF"), (b"Rar!", "a RAR archive"), (b"7z\xbc\xaf\x27\x1c", "a 7-Zip archive"),
          (b"\x1f\x8b", "a gzip archive"))


def check_epub(path: Path) -> None:
    """Raise PlacementError unless ``path`` is a complete, readable EPUB.

    Catches what has actually ended up in libraries: PDFs, MOBIs and RAR archives saved as .epub,
    error pages, and zips whose end never got written (cut short, or zero-filled after writes to a
    network share were lost), which leaves the zip's central directory missing.
    """
    with open(path, "rb") as fh:
        head = fh.read(80)
    for magic, what in _MAGIC:
        if head.startswith(magic):
            raise PlacementError(f"{BAD_DOWNLOAD} the release is {what}, not an EPUB")
    if head[60:68] in (b"BOOKMOBI", b"TEXtREAd"):
        raise PlacementError(f"{BAD_DOWNLOAD} the release is a MOBI/AZW file, not an EPUB")
    if head.lstrip()[:15].lower().startswith((b"<!doctype", b"<html")):
        raise PlacementError(f"{BAD_DOWNLOAD} got a web page instead of the book")
    if not zipfile.is_zipfile(path):
        raise PlacementError(f"{BAD_DOWNLOAD} the EPUB is incomplete or damaged (not a valid zip)")
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            bad = z.testzip()  # reads every entry and checks its CRC
            mimetype = z.read("mimetype").strip() if "mimetype" in names else None
    except (zipfile.BadZipFile, OSError, EOFError, zlib.error) as e:
        raise PlacementError(f"{BAD_DOWNLOAD} the EPUB is damaged ({e})") from e
    if bad:
        raise PlacementError(f"{BAD_DOWNLOAD} the EPUB is damaged (bad data in {bad})")
    # Some real-world EPUBs leave out the mimetype entry and still open fine; container.xml is a must.
    if "META-INF/container.xml" not in names or mimetype not in (None, b"application/epub+zip"):
        raise PlacementError(f"{BAD_DOWNLOAD} the file is a zip but not an EPUB")


def _flush_to_disk(path: Path) -> None:
    """Make the OS write the file out now, so a network share that drops writes fails here
    (with an error) instead of leaving a zero-filled tail behind."""
    with open(path, "rb+") as fh:
        os.fsync(fh.fileno())


def commit(temp: Path, final: Path) -> Path:
    """Check the finished temp file is a real EPUB, move it into place and fix ownership."""
    if not temp.exists() or temp.stat().st_size == 0:
        temp.unlink(missing_ok=True)
        raise PlacementError("Downloaded file is empty")
    if final.exists():
        temp.unlink(missing_ok=True)
        raise PlacementError(f"Refusing to overwrite existing file: {final}")
    try:
        _flush_to_disk(temp)
        check_epub(temp)
    except (PlacementError, OSError):
        temp.unlink(missing_ok=True)
        raise
    os.replace(temp, final)
    try:
        check_epub(final)  # read it back from where it landed
    except PlacementError:
        final.unlink(missing_ok=True)
        raise
    match_ownership(final, final.parent)
    return final


def copy_into(src: str, temp: Path) -> None:
    s = Path(src)
    if not s.is_file():
        raise PlacementError(f"Shelfmark file not found at {s}")
    shutil.copyfile(s, temp)
