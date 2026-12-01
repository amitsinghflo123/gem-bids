"""Text extraction from Word (.docx) attachments, standard library only."""

import io
import zipfile

from gem_bids.pipeline import _docx_text


def make_docx(body_xml: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml",
                   '<w:document xmlns:w="w"><w:body>' + body_xml + "</w:body></w:document>")
    return buf.getvalue()


def test_docx_paragraphs_become_lines():
    data = make_docx("<w:p><w:r><w:t>1. Scope of Supply</w:t></w:r></w:p>"
                     "<w:p><w:r><w:t>Warranty 5 years &amp; CMC</w:t></w:r></w:p>")
    assert _docx_text(data) == "1. Scope of Supply\nWarranty 5 years & CMC"


def test_not_a_docx():
    assert _docx_text(b"%PDF-1.7 ...") is None
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("readme.txt", "x")
    assert _docx_text(buf.getvalue()) is None  # a ZIP, but not a Word file
