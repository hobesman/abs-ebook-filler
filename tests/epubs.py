"""Tiny EPUB files for tests (placer.commit only accepts real EPUBs)."""

import io
import zipfile


def minimal_epub(text: str = "Hello") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml",
                   '<?xml version="1.0"?><container version="1.0" '
                   'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
                   '<rootfile full-path="content.opf" media-type="application/oebps-package+xml"/>'
                   "</rootfiles></container>", compress_type=zipfile.ZIP_DEFLATED)
        z.writestr("content.opf", '<package xmlns="http://www.idpf.org/2007/opf" version="3.0"/>',
                   compress_type=zipfile.ZIP_DEFLATED)
        z.writestr("text.xhtml", f"<html><body><p>{text}</p></body></html>" * 50,
                   compress_type=zipfile.ZIP_DEFLATED)
    return buf.getvalue()


EPUB = minimal_epub()
