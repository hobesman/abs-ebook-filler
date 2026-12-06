"""Path mapping and safe placement of the ebook next to the audiobook."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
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

# Ebook formats kept when a release isn't an EPUB, best first (Audiobookshelf reads all of them)
KEPT_FORMATS = {"epub": "an EPUB", "azw3": "an AZW3", "mobi": "a MOBI", "pdf": "a PDF"}
MIN_PDF_PAGES = 30  # a shorter PDF is usually a cover, map or other extra, not the book
_ARCHIVES = ((b"Rar!", "a RAR archive"), (b"7z\xbc\xaf\x27\x1c", "a 7-Zip archive"),
             (b"\x1f\x8b", "a gzip archive"))
_SKIP_IN_ARCHIVE = re.compile(r"(^|/)(__MACOSX|\.)")


def sniff(path: Path) -> str:
    """What a downloaded file really is: an ebook format from KEPT_FORMATS, "archive", "html"
    or "" (unknown), judged by its bytes rather than its name."""
    with open(path, "rb") as fh:
        head = fh.read(80)
    if head.startswith(b"%PDF"):
        return "pdf"
    if head[60:68] in (b"BOOKMOBI", b"TEXtREAd"):
        return "mobi"
    if any(head.startswith(magic) for magic, _ in _ARCHIVES):
        return "archive"
    if head.lstrip()[:15].lower().startswith((b"<!doctype", b"<html")):
        return "html"
    if head.startswith(b"PK"):
        if not zipfile.is_zipfile(path):
            return "epub"  # let check_epub say it's damaged
        try:
            with zipfile.ZipFile(path) as z:
                return "epub" if "META-INF/container.xml" in z.namelist() else "archive"
        except (zipfile.BadZipFile, OSError):
            return "epub"
    return ""


def _archive_name(path: Path) -> str:
    with open(path, "rb") as fh:
        head = fh.read(8)
    return next((what for magic, what in _ARCHIVES if head.startswith(magic)), "a zip archive")


def _zero_tail(path: Path, n: int = 1024) -> bool:
    size = path.stat().st_size
    with open(path, "rb") as fh:
        fh.seek(max(0, size - n))
        return not fh.read().strip(b"\x00")


def check_pdf(path: Path) -> None:
    """Raise PlacementError unless ``path`` looks like a complete PDF of a whole book."""
    data = path.read_bytes()
    if b"%%EOF" not in data[-2048:]:
        raise PlacementError(f"{BAD_DOWNLOAD} the PDF is incomplete or damaged")
    # Page objects may be hidden in compressed object streams; only judge when they're visible.
    pages = len(re.findall(rb"/Type\s*/Page(?!s)", data))
    if 0 < pages < MIN_PDF_PAGES:
        raise PlacementError(f"{BAD_DOWNLOAD} the release is a {pages}-page PDF "
                             "(likely a cover or extra, not the book)")


def check_mobi(path: Path) -> None:
    if path.stat().st_size < 4096 or _zero_tail(path):
        raise PlacementError(f"{BAD_DOWNLOAD} the MOBI file is incomplete or damaged")


def mobi_ext(path: Path) -> str:
    """KF8-only files (MOBI header version 8 and no older section) are AZW3."""
    with open(path, "rb") as fh:
        data = fh.read(4096)
    i = data.find(b"MOBI", 78)  # MOBI header in record 0; its file version is 20 bytes in
    if i > 0 and len(data) >= i + 24 and int.from_bytes(data[i + 20:i + 24], "big") == 8:
        return "azw3"
    return "mobi"


def check_book(path: Path, kind: str) -> None:
    {"epub": check_epub, "pdf": check_pdf, "mobi": check_mobi, "azw3": check_mobi}[kind](path)


def unpack(archive: Path, dest_dir: Path, want: str = "") -> tuple[Path, str]:
    """Pull the best ebook out of an archive (RAR, 7-Zip, zip, tar) into ``dest_dir``.

    Prefers EPUB over AZW3/MOBI over PDF, and within a format the file whose name is closest to
    ``want`` (the book's title), so a series pack still gives the right book. Returns the
    extracted file and its format.
    """
    from rapidfuzz import fuzz

    what = _archive_name(archive)
    if not shutil.which("bsdtar"):
        raise PlacementError(f"{BAD_DOWNLOAD} the release is {what}, and bsdtar isn't installed to unpack it")
    listing = subprocess.run(["bsdtar", "-tf", str(archive)], capture_output=True, text=True, timeout=120)
    if listing.returncode != 0:
        err = (listing.stderr.strip().splitlines() or ["unreadable"])[-1]
        raise PlacementError(f"{BAD_DOWNLOAD} couldn't unpack {what} ({err[:200]})")
    names = [n for n in listing.stdout.splitlines() if n and not n.endswith("/") and not _SKIP_IN_ARCHIVE.search(n)]
    order = list(KEPT_FORMATS)
    found = [(n, PurePosixPath(n).suffix.lower().lstrip(".")) for n in names]
    found = [(n, ext) for n, ext in found if ext in order]
    if not found:
        raise PlacementError(f"{BAD_DOWNLOAD} the release is {what} with no ebook inside")
    found.sort(key=lambda f: (order.index(f[1]), -fuzz.token_set_ratio(want, PurePosixPath(f[0]).stem)))
    errors = []
    for name, _ext in found[:5]:
        out = dest_dir / "unpacked"
        out.unlink(missing_ok=True)
        with open(out, "wb") as fh:
            # bsdtar reads names as patterns: "Book [Series 1].epub" must have its brackets escaped
            pattern = re.sub(r"([\\\[\]*?])", r"\\\1", name)
            r = subprocess.run(["bsdtar", "-xOf", str(archive), "--", pattern], stdout=fh,
                               stderr=subprocess.PIPE, timeout=600)
        if r.returncode != 0:
            errors.append(f"{name}: couldn't extract (damaged or password-protected)")
            continue
        kind = sniff(out)
        if kind not in KEPT_FORMATS:
            errors.append(f"{name}: not a usable ebook")
            continue
        try:
            check_book(out, kind)
        except PlacementError as e:
            errors.append(f"{name}: {str(e).removeprefix(BAD_DOWNLOAD).strip()}")
            continue
        return out, mobi_ext(out) if kind == "mobi" else kind
    raise PlacementError(f"{BAD_DOWNLOAD} nothing usable in {what} ({'; '.join(errors)[:300]})")


def check_epub(path: Path) -> None:
    """Raise PlacementError unless ``path`` is a complete, readable EPUB.

    Catches zips whose end never got written (cut short, or zero-filled after writes to a network
    share were lost), which leaves the zip's central directory missing, and damaged entries.
    """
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


def _identify(temp: Path, title: str) -> str:
    """Check the download and return its ebook format. An archive is replaced, in ``temp``, by
    the best ebook inside it. Raises PlacementError if there's nothing usable."""
    kind = sniff(temp)
    if kind == "archive":
        with tempfile.TemporaryDirectory(prefix="abs-ebook-filler-") as tmp:
            out, kind = unpack(temp, Path(tmp), title)
            shutil.copyfile(out, temp)
        _flush_to_disk(temp)
        return kind
    if kind == "html":
        raise PlacementError(f"{BAD_DOWNLOAD} got a web page instead of the book")
    if kind == "":
        raise PlacementError(f"{BAD_DOWNLOAD} the file isn't an ebook format this app knows")
    check_book(temp, kind)
    return mobi_ext(temp) if kind == "mobi" else kind


def commit(temp: Path, final: Path) -> Path:
    """Check the finished temp file is a complete ebook, move it into place and fix ownership.

    ``final`` is named for an EPUB; a PDF, MOBI or AZW3 keeps its real extension instead, and an
    archive is unpacked to the ebook inside it. Returns where the book was placed.
    """
    if not temp.exists() or temp.stat().st_size == 0:
        temp.unlink(missing_ok=True)
        raise PlacementError("Downloaded file is empty")
    try:
        _flush_to_disk(temp)
        stem = final.name[: -len(final.suffix)] if final.suffix else final.name
        fmt = _identify(temp, stem.rsplit(" - ", 1)[0])
    except (PlacementError, OSError, subprocess.SubprocessError):
        temp.unlink(missing_ok=True)
        raise
    final = final.with_name(f"{stem}.{fmt}")
    if final.exists():
        temp.unlink(missing_ok=True)
        raise PlacementError(f"Refusing to overwrite existing file: {final}")
    os.replace(temp, final)
    try:
        check_book(final, fmt)  # read it back from where it landed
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
