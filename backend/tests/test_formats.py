"""Light readers: every common contract format is read without Docling."""
from __future__ import annotations

import zipfile
from email.message import EmailMessage
from pathlib import Path

import pytest

from app.config import get_settings
from app.extraction import reader
from app.extraction.orchestrator import _normalize_input
from app.extraction.reader import read_source


@pytest.fixture(autouse=True)
def _no_docling(monkeypatch):
    """Behave like the 512 MB server: no Docling."""
    monkeypatch.setenv("READER_MODE", "parsed")
    get_settings.cache_clear()
    monkeypatch.setattr(reader, "docling_available", lambda: False)
    yield
    get_settings.cache_clear()


def _docx(path: Path) -> Path:
    import docx

    d = docx.Document()
    d.add_paragraph("Sea View Resort rates 2026")
    t = d.add_table(rows=2, cols=3)
    for i, v in enumerate(["Room", "Low", "High"]):
        t.cell(0, i).text = v
    for i, v in enumerate(["Superior", "30", "34"]):
        t.cell(1, i).text = v
    d.save(path)
    return path


def test_docx_reads_tables_in_order(tmp_path) -> None:
    v = read_source(_docx(tmp_path / "c.docx"))
    assert v.engine == "text" and v.send_file is True
    assert "Superior | 30 | 34" in v.text
    assert {30.0, 34.0} <= v.numbers


def test_rtf_skips_font_tables_and_keeps_cells(tmp_path) -> None:
    p = tmp_path / "c.rtf"
    p.write_text(
        r"{\rtf1\ansi\ansicpg1252{\fonttbl{\f0\fswiss Arial;}{\f1 Times;}}"
        r"{\*\generator Word;}\pard Rates\par"
        "\r\n"
        r"\trowd Superior\cell 30\cell 34\cell\row caf\'e9 \u8364?100\par}",
        encoding="latin-1",
    )
    v = read_source(p)
    assert "Arial" not in v.text and "Word" not in v.text
    assert "Superior | 30 | 34" in v.text
    assert "café €100" in v.text
    assert v.send_file is False


def test_odt_text(tmp_path) -> None:
    p = tmp_path / "c.odt"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("content.xml", (
            '<office:document-content xmlns:office="o" xmlns:text="t" xmlns:table="tb">'
            "<text:p>Rates</text:p><table:table-row><table:table-cell><text:p>Superior"
            "</text:p></table:table-cell><table:table-cell><text:p>30</text:p>"
            "</table:table-cell></table:table-row></office:document-content>"
        ))
    v = read_source(p)
    assert "Rates" in v.text and "Superior" in v.text and 30.0 in v.numbers


def test_csv_is_addressed_like_excel(tmp_path) -> None:
    p = tmp_path / "rates.csv"
    p.write_text("Room;Low\nSuperior;30\n", encoding="utf-8")
    v = read_source(p)
    assert "R2: A2=Superior | B2=30" in v.text and v.send_file is False


def test_html_tables(tmp_path) -> None:
    p = tmp_path / "c.html"
    p.write_text("<style>x{}</style><table><tr><td>Superior</td><td>30</td></tr></table>")
    v = read_source(p)
    assert "Superior | 30" in v.text and "x{}" not in v.text


def test_eml_reads_body_and_attachments(tmp_path) -> None:
    m = EmailMessage()
    m["Subject"] = "Contract 2026"
    m.set_content("Please find the contract attached.")
    m.add_attachment(
        _docx(tmp_path / "a.docx").read_bytes(), maintype="application",
        subtype="vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename="contract.docx",
    )
    p = tmp_path / "mail.eml"
    p.write_bytes(bytes(m))
    v = read_source(p)
    assert "Subject: Contract 2026" in v.text and "attached" in v.text
    assert "## Attachment: contract.docx" in v.text and "Superior | 30 | 34" in v.text
    assert v.send_file is False


def test_tiff_and_bmp_become_pdf(tmp_path) -> None:
    from PIL import Image

    for ext in (".tiff", ".bmp"):
        src = tmp_path / f"scan{ext}"
        Image.new("RGB", (200, 100), "white").save(src)
        out = _normalize_input(src, tmp_path)
        assert out.suffix == ".pdf" and out.read_bytes().startswith(b"%PDF")


def test_unreadable_type_falls_back_to_raw(tmp_path) -> None:
    p = tmp_path / "x.bin"
    p.write_bytes(b"\x00\x01")
    assert read_source(p) is None


@pytest.mark.skipif(
    not Path(r"C:\Users\nilay\Downloads\Essential - HADANA BOUTIQUE DAD CONTRACT 2026 - WOLO.doc").exists(),
    reason="sample .doc not on this machine",
)
def test_legacy_doc_sample() -> None:
    v = read_source(Path(r"C:\Users\nilay\Downloads\Essential - HADANA BOUTIQUE DAD CONTRACT 2026 - WOLO.doc"))
    assert "Superior Double/ Twin Room | 20 | 17 | $US 30 | $US 28 | $US 34 | $US 32" in v.text
