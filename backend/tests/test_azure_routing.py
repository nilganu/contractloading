"""Which files the automatic reader mode sends to Azure."""
from __future__ import annotations

from pathlib import Path

import pytest

from app.config import get_settings
from app.extraction import reader


@pytest.fixture
def auto_with_azure(monkeypatch):
    monkeypatch.setenv("READER_MODE", "auto")
    monkeypatch.setenv("AZURE_DOCUMENT_ENDPOINT", "https://example.cognitiveservices.azure.com")
    monkeypatch.setenv("AZURE_DOCUMENT_KEY", "test-key")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _pdf(tmp_path: Path, lines, table=False) -> Path:
    reportlab = pytest.importorskip("reportlab")  # noqa: F841
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    path = tmp_path / "c.pdf"
    c = canvas.Canvas(str(path), pagesize=A4)
    y = 800
    for line in lines:
        c.drawString(40, y, line)
        if table:
            c.line(35, y - 4, 560, y - 4)
        y -= 18
    if table:
        c.line(35, 804, 35, y + 14); c.line(560, 804, 560, y + 14); c.line(35, 812, 560, 812)
    c.save()
    return path


def test_image_always_needs_azure(tmp_path):
    img = tmp_path / "rates.png"
    img.write_bytes(b"\x89PNG\r\n")
    assert reader.azure_reasons(img) == ["image file"]


def test_lineless_price_table_needs_azure(tmp_path):
    rows = [f"Room {i}    Low ${1000 + i * 50:,}.00    High ${2000 + i * 50:,}.00" for i in range(6)]
    reasons = reader.azure_reasons(_pdf(tmp_path, ["Rates 2026"] + rows))
    assert any("without lines" in r for r in reasons)


def test_plain_letter_stays_local(tmp_path):
    lines = ["Dear partner,", "Please find our agreement attached.", "Kind regards"] * 5
    assert reader.azure_reasons(_pdf(tmp_path, lines)) == []


def test_auto_mode_uses_azure_only_when_needed(tmp_path, monkeypatch, auto_with_azure):
    called = []
    import app.extraction.azure_reader as az
    monkeypatch.setattr(az, "read_with_azure", lambda p: called.append(p) or reader.SourceView(engine="azure", text="x"))
    monkeypatch.setattr(reader, "docling_available", lambda: False)
    plain = _pdf(tmp_path, ["Dear partner,", "Please find our agreement attached.", "Kind regards"] * 5)
    assert reader._read_any(plain).engine != "azure" and not called
    img = tmp_path / "rates.png"
    img.write_bytes(b"\x89PNG\r\n")
    assert reader._read_any(img).engine == "azure" and called == [img]


def test_auto_mode_without_azure_never_calls_it(tmp_path, monkeypatch):
    monkeypatch.setenv("READER_MODE", "auto")
    monkeypatch.setenv("AZURE_DOCUMENT_KEY", "")
    get_settings.cache_clear()
    try:
        assert not reader.azure_configured()
    finally:
        get_settings.cache_clear()
