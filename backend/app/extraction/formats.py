"""Light document readers that need no ML models.

Docling (``reader.read_with_docling``) gives the best result for PDFs,
scans and Office files but needs ~2 GB RAM. These readers cover every
common contract format with small, pure-Python libraries, so they also run
on a 512 MB server and are the fallback whenever Docling is missing or
fails. Each returns plain/Markdown-ish text (tables as ``a | b | c`` rows)
or raises; ``reader.read_source`` picks the reader and builds the view.
"""
from __future__ import annotations

import csv
import email
import email.policy
import html
import io
import re
import struct
import tempfile
import zipfile
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _row(cells) -> str:
    return " | ".join(re.sub(r"\s+", " ", str(c or "")).strip() for c in cells)


def _clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# --------------------------------------------------------------------------
# PDF (text layer + tables via pdfplumber)
# --------------------------------------------------------------------------


def read_pdf_text(path: Path) -> Tuple[str, Dict[int, str]]:
    """Text layer and tables per page. Scanned pages come back (nearly)
    empty; the caller warns and the model still gets the PDF itself."""
    import pdfplumber

    pages: Dict[int, str] = {}
    with pdfplumber.open(str(path)) as pdf:
        for i, page in enumerate(pdf.pages, start=1):
            parts = [page.extract_text() or ""]
            for table in page.extract_tables() or []:
                # A page border detected as a one-column "table" just
                # repeats the page text: keep real grids only.
                if max((len(r) for r in table if r), default=0) < 2:
                    continue
                rows = [_row(r) for r in table if r and any(c for c in r)]
                if rows:
                    parts.append("Table:\n" + "\n".join(rows))
            pages[i] = _clean("\n\n".join(parts))
    text = "\n".join(f"\n<!-- page {p} -->\n{t}" for p, t in pages.items())
    return text, pages


# --------------------------------------------------------------------------
# Word
# --------------------------------------------------------------------------


def read_docx(path: Path) -> str:
    """Paragraphs and tables in document order (python-docx)."""
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    d = docx.Document(str(path))
    out: List[str] = []
    for child in d.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            t = Paragraph(child, d).text.strip()
            if t:
                out.append(t)
        elif tag == "tbl":
            rows = []
            for r in Table(child, d).rows:
                cells, last = [], None
                for c in r.cells:  # merged cells repeat; keep one copy
                    if c._tc is not last:
                        cells.append(c.text)
                    last = c._tc
                rows.append(_row(cells))
            out.append("Table:\n" + "\n".join(rows))
    for section in d.sections:  # headers/footers often carry the hotel name
        for part in (section.header, section.footer):
            t = "\n".join(p.text for p in part.paragraphs if p.text.strip())
            if t:
                out.append(t)
    return _clean("\n\n".join(out))


def read_doc(path: Path) -> str:
    """Legacy Word 97-2003 (.doc): text from the WordDocument stream's
    piece table (olefile). Table cells end with \\x07; a row ends with two.
    """
    import olefile

    with olefile.OleFileIO(str(path)) as ole:
        word = ole.openstream("WordDocument").read()
        flags = struct.unpack_from("<H", word, 0x0A)[0]
        table_name = "1Table" if flags & 0x0200 else "0Table"
        table = ole.openstream(table_name).read()
    fc_clx, lcb_clx = struct.unpack_from("<II", word, 0x01A2)
    clx = table[fc_clx:fc_clx + lcb_clx]
    i = 0
    while i < len(clx) and clx[i] == 0x01:  # skip Prc (property modifiers)
        i += 3 + struct.unpack_from("<H", clx, i + 1)[0]
    if i >= len(clx) or clx[i] != 0x02:
        raise ValueError("no piece table in .doc")
    lcb = struct.unpack_from("<I", clx, i + 1)[0]
    plc = clx[i + 5:i + 5 + lcb]
    n = (lcb - 4) // 12
    cps = struct.unpack_from(f"<{n + 1}I", plc, 0)
    chars: List[str] = []
    for k in range(n):
        fc = struct.unpack_from("<I", plc, 4 * (n + 1) + 8 * k + 2)[0]
        count = cps[k + 1] - cps[k]
        if fc & 0x40000000:  # compressed: 8-bit cp1252 at fc/2
            start = (fc & ~0x40000000) // 2
            chars.append(word[start:start + count].decode("cp1252", "replace"))
        else:
            chars.append(word[fc:fc + 2 * count].decode("utf-16-le", "replace"))
    raw = "".join(chars)
    # Field codes: keep the shown result, drop the instruction.
    raw = re.sub(r"\x13[^\x13\x14\x15]*\x14([^\x15]*)\x15", r"\1", raw)
    raw = re.sub(r"\x13[^\x15]*\x15", "", raw)
    raw = raw.replace("\x07\x07", "\n").replace("\x07", " | ")
    raw = raw.replace("\x0b", "\n").replace("\x0c", "\n").replace("\x1e", "-")
    raw = re.sub(r"[\x00-\x08\x0e-\x1f]", "", raw)
    return _clean(raw)


_RTF_SKIP = {
    "fonttbl", "colortbl", "stylesheet", "info", "pict", "listtable",
    "listoverridetable", "rsidtbl", "generator", "themedata",
    "colorschememapping", "datastore", "latentstyles", "xmlnstbl",
    "header", "footer", "headerl", "headerr", "footerl", "footerr",
    "object", "fldinst", "filetbl", "revtbl", "pgdsctbl", "mmathPr",
}
_RTF_TOKEN = re.compile(
    r"\\([a-zA-Z]+)(-?\d+)? ?|\\'([0-9a-fA-F]{2})|\\([^a-zA-Z])|([{}])|[\r\n]+|([^\\{}\r\n]+)"
)


def read_rtf(path: Path) -> str:
    """RTF to text with a group-aware tokenizer: font/style/metadata
    destinations are skipped, paragraph/cell/row marks become line and cell
    breaks, hex and unicode escapes are decoded. Source line breaks carry no
    meaning in RTF and are dropped."""
    data = path.read_bytes().decode("latin-1")
    out: List[str] = []
    stack: List[Tuple[bool, int]] = []
    skip, uc, pending_skip = False, 1, 0
    codepage = "cp1252"
    for m in _RTF_TOKEN.finditer(data):
        word, arg, hexc, sym, brace, text = m.groups()
        if brace == "{":
            stack.append((skip, uc))
            continue
        if brace == "}":
            skip, uc = stack.pop() if stack else (False, 1)
            continue
        if word is not None:
            if word in _RTF_SKIP:
                skip = True
            elif word == "uc" and arg:
                uc = int(arg)
            elif word == "ansicpg" and arg:
                try:
                    codepage = "cp" + str(int(arg))
                    "".encode(codepage)
                except LookupError:
                    codepage = "cp1252"
            elif skip:
                pass
            elif word == "u" and arg:
                out.append(chr(int(arg) % 65536))
                pending_skip = uc
            elif word in ("par", "line", "row", "sect", "page"):
                out.append("\n")
            elif word in ("cell", "tab"):
                out.append(" | ")
            continue
        if sym is not None:
            if sym == "*":
                skip = True  # unknown destination, e.g. {\*\foo ...}
            elif not skip and sym in "{}\\":
                out.append(sym)
            elif not skip and sym == "~":
                out.append(" ")
            continue
        if skip:
            continue
        if hexc is not None:
            if pending_skip:
                pending_skip -= 1
                continue
            out.append(bytes([int(hexc, 16)]).decode(codepage, "replace"))
            continue
        if text:
            if pending_skip:
                n = min(pending_skip, len(text))
                text, pending_skip = text[n:], pending_skip - n
            out.append(text)
    return _clean("".join(out))


# --------------------------------------------------------------------------
# OpenDocument / PowerPoint (zipped XML)
# --------------------------------------------------------------------------


def _xml_text(xml: str, block_tags: str) -> str:
    # ODF writes runs of spaces and line breaks as elements.
    xml = re.sub(r"<text:s(?:\s+text:c=\"(\d+)\")?\s*/>", lambda m: " " * int(m.group(1) or 1), xml)
    xml = re.sub(r"<text:line-break\s*/>", "\n", xml)
    xml = re.sub(rf"</({block_tags})>", "\n", xml)
    xml = re.sub(r"<text:tab/>|</table:table-cell>", " | ", xml)
    xml = re.sub(r"<[^>]+>", "", xml)
    return _clean(html.unescape(xml))


def read_odf(path: Path) -> str:
    """ODT/ODS/ODP: text of content.xml, one line per paragraph/row."""
    with zipfile.ZipFile(path) as z:
        xml = z.read("content.xml").decode("utf-8")
    return _xml_text(xml, "text:p|text:h|table:table-row")


def read_pptx(path: Path) -> str:
    """Slide text in slide order, marked like pages."""
    with zipfile.ZipFile(path) as z:
        names = sorted(
            (n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
            key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[-1]).group(1)),
        )
        slides = [_xml_text(z.read(n).decode("utf-8"), "a:p|a:tr") for n in names]
    return "\n".join(f"\n<!-- slide {i} -->\n{t}" for i, t in enumerate(slides, 1))


# --------------------------------------------------------------------------
# Plain text, CSV, HTML
# --------------------------------------------------------------------------


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def read_text(path: Path) -> str:
    return _clean(_decode(path.read_bytes()))


def read_csv(path: Path) -> str:
    """Rows as R{n}: A1=... like the Excel grid, so cells are addressable."""
    from openpyxl.utils import get_column_letter

    text = _decode(path.read_bytes())
    delim = "\t" if path.suffix.lower() == ".tsv" else None
    if delim is None:
        try:
            delim = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|").delimiter
        except csv.Error:
            delim = ","
    out = []
    for r, row in enumerate(csv.reader(io.StringIO(text), delimiter=delim), start=1):
        cells = [f"{get_column_letter(c)}{r}={v.strip()}" for c, v in enumerate(row, 1) if v.strip()]
        if cells:
            out.append(f"R{r}: " + " | ".join(cells))
    return "\n".join(out)


def html_to_text(markup: str) -> str:
    markup = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", "", markup)
    markup = re.sub(r"(?i)</t[dh]>", " | ", markup)
    markup = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h\d|table)>", "\n", markup)
    return _clean(html.unescape(re.sub(r"<[^>]+>", "", markup)))


def read_html(path: Path) -> str:
    return html_to_text(_decode(path.read_bytes()))


# --------------------------------------------------------------------------
# E-mail (.eml): body plus every readable attachment
# --------------------------------------------------------------------------


def read_eml(path: Path, read_attachment: Callable[[Path], Optional[str]]) -> str:
    """Contracts usually arrive as attachments: read the body, then each
    attachment with ``read_attachment`` (the normal per-format reader)."""
    msg = email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
    head = "\n".join(f"{k}: {msg[k]}" for k in ("From", "To", "Date", "Subject") if msg[k])
    parts = [head]
    body = msg.get_body(preferencelist=("plain", "html"))
    if body is not None:
        content = body.get_content()
        parts.append(html_to_text(content) if body.get_content_type() == "text/html" else _clean(content))
    with tempfile.TemporaryDirectory(prefix="eml-") as tmp:
        for att in msg.iter_attachments():
            name = Path(att.get_filename() or "attachment.bin").name
            target = Path(tmp) / name
            target.write_bytes(att.get_payload(decode=True) or b"")
            text = read_attachment(target)
            parts.append(
                f"\n## Attachment: {name}\n{text}" if text
                else f"\n## Attachment: {name} (not readable)"
            )
    return "\n\n".join(p for p in parts if p)
