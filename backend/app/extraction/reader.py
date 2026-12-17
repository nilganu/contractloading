"""Source reader: turns an uploaded contract into an addressed text view
that is sent to the LLM alongside (or instead of) the raw file.

Why: sending only the raw file means OpenAI's own, opaque conversion
decides what the model sees. Owning this step lets us

- give every Excel value its cell address (``F14=120``), with formula
  results, merged ranges, struck-through cells and comments, and hidden
  rows / columns / sheets left out;
- run a layout model (Docling: layout analysis + TableFormer table
  structure + OCR for scanned regions) over PDFs, Word files, images and
  emails, so tables arrive as real tables with page numbers;
- collect every number that appears in the source, so extracted prices
  can be checked deterministically (see ``grounding.py``).

Engines:
- ``excel-grid`` — our own openpyxl serializer (.xlsx; .xls is converted
  to .xlsx by the orchestrator before it gets here).
- ``docling``    — PDF, images, DOCX, PPTX, HTML, EML. Optional
  dependency (``requirements-docling.txt``); when it isn't installed the
  reader returns ``None`` and the pipeline sends the raw file as before.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from .source_cells import SourceCell
from typing import List, Optional, Set

logger = logging.getLogger(__name__)

# Above this the text view is too big to be useful next to the file; we
# fall back to the raw file only.
MAX_TEXT_CHARS = 400_000

EXCEL_EXTS = {".xlsx", ".xlsm"}
# .eml is not here: Docling reads only the e-mail body, while the light
# reader also reads the attached contract.
DOCLING_EXTS = {
    ".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp",
    ".docx", ".pptx", ".html", ".htm",
}
# Formats where the model also gets the original file: PDF/images carry
# visual layout the text can't; Word/PowerPoint are cheap and OpenAI reads
# them. Excel is replaced by the grid (OpenAI's own spreadsheet conversion
# loses addresses and merges). Everything else (text, CSV, HTML, RTF,
# OpenDocument, e-mail) goes as text only, so a format OpenAI won't accept
# as a file still works.
SEND_FILE_EXTS = {
    ".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif",
    ".doc", ".docx", ".ppt", ".pptx",
}
# Light readers (formats.py): no ML models, run anywhere (also on a 512 MB
# server). Used when Docling is missing or fails, and for formats Docling
# doesn't handle.
LIGHT_EXTS = {
    ".pdf", ".docx", ".doc", ".rtf", ".odt", ".ods", ".odp", ".pptx",
    ".txt", ".md", ".json", ".xml", ".yaml", ".yml", ".csv", ".tsv",
    ".html", ".htm", ".eml",
}


@dataclass
class SourceView:
    engine: str
    text: str
    numbers: Set[float] = field(default_factory=set)
    warnings: List[str] = field(default_factory=list)
    send_file: bool = True
    # page number -> text, for paged documents (PDF). Lets the orchestrator
    # hand each hotel its own pages without parsing the PDF again.
    page_texts: dict = field(default_factory=dict)
    # Pages whose content is (partly) a picture the reader could not turn
    # into text (scan or pasted image, no OCR). Their prices are not in
    # ``numbers``, so the price check must not run on them.
    unread_pages: List[int] = field(default_factory=list)
    cells: dict[str, SourceCell] = field(default_factory=dict)
    fallback_pages: dict[int, str] = field(default_factory=dict)

    def slice_pages(self, pages: List[int]) -> "SourceView":
        """View limited to ``pages`` (1-based), renumbered like the
        sub-PDF the splitter writes (its page 1 = first listed page)."""
        if not self.page_texts:
            return self
        header = self.text.split("\n<!-- page ", 1)[0]
        parts = [header]
        for i, p in enumerate(pages, start=1):
            if p in self.page_texts:
                parts.append(
                    f"\n<!-- page {i} (original page {p}) -->\n{self.page_texts[p]}"
                )
        text = "\n".join(parts)
        return SourceView(
            engine=self.engine,
            text=text,
            numbers=numbers_in_text(text),
            warnings=list(self.warnings),
            send_file=self.send_file,
            unread_pages=[i for i, p in enumerate(pages, start=1) if p in self.unread_pages],
            cells={k: c for k, c in self.cells.items() if c.page in pages},
            fallback_pages={p: mode for p, mode in self.fallback_pages.items() if p in pages},
        )

    def llm_text(self) -> str:
        intro = (
            "SOURCE TEXT — produced by our document reader from the attached "
            "contract. "
        )
        if self.engine == "excel-grid":
            intro += (
                "It is the complete spreadsheet content with cell addresses; "
                "treat these values as authoritative. "
            )
        elif self.engine == "text":
            intro += (
                "Text taken directly from the file (tables as 'a | b | c' "
                "rows; merged cells appear once). "
                + ("Where it is unclear, prefer the attached file. " if self.send_file
                   else "No file is attached: this text is the whole contract. ")
            )
        else:
            intro += (
                "Text and tables were reconstructed by a layout model "
                "(page markers <!-- page N -->). Where the text came from the "
                "PDF text layer it is exact; where it was OCR'd or a table "
                "looks misaligned, check the attached page images and prefer "
                "what the page shows. "
            )
        if self.cells:
            intro += (" Cite each literal price using source_cells: field and cell_id. "
                      "For Excel the ID is the exact sheet title + ! + cell address (e.g. Hotel A!B3). "
                      "For addressed PDF tables use the displayed cell ID. "
                      "Never cite a different room, season, occupancy or meal plan; use null if unavailable. ")
        if self.warnings:
            intro += "Reader warnings: " + " ".join(self.warnings) + " "
        return intro + "\n\n" + self.text


# --------------------------------------------------------------------------
# Numbers (shared with grounding)
# --------------------------------------------------------------------------

# Not preceded by a digit or dot, so "USD120" / "EUR50" / "$US34" count.
_NUM_RE = re.compile(r"(?<![\d.])-?\d[\d.,' ]*\d|(?<![\d.])\d")


def numbers_in_text(text: str) -> Set[float]:
    """Every number in ``text``, under both decimal conventions.

    '1.234,50' and '1,234.50' both yield 1234.5; ambiguous '1,250' yields
    both 1250 and 1.25. Over-collecting is fine: the set is only used to
    ask "does this extracted value appear anywhere in the source?".
    """
    out: Set[float] = set()
    for m in _NUM_RE.finditer(text):
        raw = m.group(0).replace(" ", "").replace("'", "")
        for cand in _interpretations(raw):
            out.add(round(cand, 4))
    return out


def _interpretations(raw: str) -> List[float]:
    cands: List[str] = []
    if "," in raw and "." in raw:
        if raw.rfind(",") > raw.rfind("."):
            cands.append(raw.replace(".", "").replace(",", "."))
        else:
            cands.append(raw.replace(",", ""))
    elif "," in raw:
        cands += [raw.replace(",", "."), raw.replace(",", "")]
    elif raw.count(".") > 1:
        cands.append(raw.replace(".", ""))
    else:
        cands += [raw]
        if re.fullmatch(r"\d{1,3}\.\d{3}", raw):
            cands.append(raw.replace(".", ""))  # 1.250 = 1250 (EU)
    vals = []
    for c in cands:
        try:
            vals.append(float(c))
        except ValueError:
            pass
    return vals


# --------------------------------------------------------------------------
# Excel grid
# --------------------------------------------------------------------------


def _fmt_value(value, number_format: str) -> str:
    if isinstance(value, dt.datetime):
        if value.time() == dt.time(0, 0):
            return value.date().isoformat()
        return value.isoformat(sep=" ", timespec="minutes")
    if isinstance(value, (dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        if "%" in (number_format or ""):
            return f"{value * 100:g}%"
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        if isinstance(value, float):
            return f"{round(value, 6):g}"
        return str(value)
    text = str(value).strip()
    return json.dumps(text, ensure_ascii=False)


def _hidden_columns(ws) -> Set[str]:
    """Letters of hidden columns. A dimension can cover a range of columns
    (``<col min=5 max=7 hidden=1>`` is stored once, under 'E')."""
    from openpyxl.utils import column_index_from_string, get_column_letter

    out: Set[str] = set()
    for key, d in ws.column_dimensions.items():
        if not d.hidden:
            continue
        lo = d.min or column_index_from_string(key)
        hi = max(d.max or lo, lo)
        out.update(get_column_letter(i) for i in range(lo, hi + 1))
    return out


def _cached_formula_values(path: Path, wb) -> dict:
    """{(sheet, row, col): cached value} for formula cells only. The
    data_only copy is opened read-only and streamed once, so a workbook is
    never held in memory twice."""
    import openpyxl

    wanted = {
        ws.title: {(c.row, c.column) for row in ws.iter_rows() for c in row if c.data_type == "f"}
        for ws in wb.worksheets if ws.sheet_state == "visible"
    }
    wanted = {k: v for k, v in wanted.items() if v}
    if not wanted:
        return {}
    out = {}
    vwb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    try:
        for title, coords in wanted.items():
            for r_idx, row in enumerate(vwb[title].iter_rows(values_only=True), start=1):
                for c_idx, v in enumerate(row, start=1):
                    if (r_idx, c_idx) in coords:
                        out[(title, r_idx, c_idx)] = v
    finally:
        vwb.close()
    return out


def read_excel(path: Path) -> SourceView:
    import openpyxl
    from openpyxl.utils import get_column_letter

    wb = openpyxl.load_workbook(path)
    cached_values = _cached_formula_values(path, wb)
    parts: List[str] = [
        f"# Workbook {path.name}",
        "Cells are listed per row as ADDRESS=value. Empty cells, hidden "
        "rows, hidden columns and hidden sheets are left out. "
        "~~value~~ means the cell is struck through (cancelled). "
        "Formula cells show their calculated result.",
    ]
    warnings: List[str] = []
    numbers: Set[float] = set()
    source_cells: dict[str, SourceCell] = {}

    for ws in wb.worksheets:
        if ws.sheet_state != "visible":
            warnings.append(f"Hidden sheet '{ws.title}' not read.")
            continue
        hidden_cols = _hidden_columns(ws)
        hidden_rows = {k for k, d in ws.row_dimensions.items() if d.hidden}
        parts.append(f"\n## Sheet: {ws.title} ({ws.dimensions})")
        merges = [str(r) for r in ws.merged_cells.ranges]
        if merges:
            parts.append("Merged ranges: " + ", ".join(merges))
        merge_anchors = {(r.min_row, r.min_col): r for r in ws.merged_cells.ranges}
        notes: List[str] = []
        skipped_rows = 0
        for row in ws.iter_rows():
            if not row:
                continue
            r = row[0].row
            if r in hidden_rows:
                if any(c.value is not None for c in row):
                    skipped_rows += 1
                continue
            cells: List[str] = []
            for cell in row:
                if cell.value is None:
                    continue
                col = get_column_letter(cell.column)
                if col in hidden_cols:
                    continue
                value = cell.value
                missing_formula = False
                if cell.data_type == "f":
                    cached = cached_values.get((ws.title, r, cell.column))
                    missing_formula = cached is None
                    if missing_formula:
                        warnings.append(f"Sheet {ws.title}: formula {cell.coordinate} has no cached result; review required.")
                    value = cached if cached is not None else value
                if value is None or (isinstance(value, str) and not value.strip()):
                    continue
                shown = _fmt_value(value, cell.number_format)
                cancelled = bool(cell.font is not None and cell.font.strike)
                native_number = None
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    from decimal import Decimal
                    native_number = str(Decimal(str(value)) * (100 if "%" in (cell.number_format or "") else 1))
                anchor = merge_anchors.get((r, cell.column))
                cell_id = f"{ws.title}!{cell.coordinate}"
                source_cells[cell_id] = SourceCell(
                    id=cell_id, group=ws.title, row=r, column=cell.column,
                    content=str(value) if isinstance(value, str) else shown,
                    row_span=anchor.max_row - r + 1 if anchor else 1,
                    column_span=anchor.max_col - cell.column + 1 if anchor else 1,
                    cancelled=cancelled or missing_formula, native_number=native_number,
                )
                if cancelled:
                    shown = f"~~{shown}~~"
                cells.append(f"{col}{r}={shown}")
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    numbers.add(round(float(value), 4))
                    if "%" in (cell.number_format or ""):
                        numbers.add(round(float(value) * 100, 4))
                elif isinstance(value, str):
                    numbers |= numbers_in_text(value)
                if cell.comment is not None and cell.comment.text:
                    notes.append(
                        f"{col}{r} comment: "
                        + json.dumps(cell.comment.text.strip(), ensure_ascii=False)
                    )
            if cells:
                parts.append(f"R{r}: " + " | ".join(cells))
        if notes:
            parts.append("Comments:\n" + "\n".join(notes))
        if hidden_cols:
            warnings.append(f"Sheet '{ws.title}': {len(hidden_cols)} hidden column(s) not read.")
        if skipped_rows:
            warnings.append(
                f"Sheet '{ws.title}': {skipped_rows} hidden row(s) not read."
            )

    return SourceView(
        engine="excel-grid",
        cells=source_cells,
        text="\n".join(parts),
        numbers=numbers,
        warnings=warnings,
        send_file=False,
    )


# --------------------------------------------------------------------------
# Docling (PDF, images, DOCX, PPTX, HTML, EML)
# --------------------------------------------------------------------------

_converters: dict = {}
_converter_lock = threading.Lock()

# OCR costs ~35 s/page on CPU, so it only runs when a PDF needs it: a page
# with (almost) no text layer, or with a large embedded picture (a rate
# table pasted in as an image).
_OCR_MIN_CHARS = 100
_OCR_IMAGE_COVER = 0.15
# A page whose text holds at least this many numbers has a real text table.
_OCR_MIN_NUMBERS = 30


def docling_available() -> bool:
    from ..config import get_settings

    if not get_settings().use_docling:
        return False
    try:
        import docling  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True


def pdf_visual_pages(path: Path) -> List[int]:
    """Pages (1-based) that lack a usable text layer or are largely a
    picture (a scan, or a rate table pasted in as an image)."""
    import pdfplumber

    out: List[int] = []
    with pdfplumber.open(str(path)) as pdf:
        for i, page in enumerate(pdf.pages, start=1):
            if len(page.chars) < _OCR_MIN_CHARS:
                out.append(i)
                continue
            area = float(page.width * page.height) or 1.0
            covered = 0.0
            for im in page.images:
                w = min(im["x1"], page.width) - max(im["x0"], 0)
                h = min(im["bottom"], page.height) - max(im["top"], 0)
                covered += max(0.0, w) * max(0.0, h)
            # A big picture only hides the prices when the text itself has
            # few numbers; a logo or amenities graphic beside a real text
            # table does not.
            if (covered / area >= _OCR_IMAGE_COVER
                    and len(numbers_in_text(page.extract_text() or "")) < _OCR_MIN_NUMBERS):
                out.append(i)
    return out


def pdf_needs_ocr(path: Path) -> bool:
    """True if any page lacks a usable text layer or is largely a picture."""
    try:
        return bool(pdf_visual_pages(path))
    except Exception:  # noqa: BLE001 - unreadable text layer: OCR it
        return True


def _get_converter(ocr: bool = True):
    """One converter per OCR setting per process: model loading takes
    seconds."""
    _converter = _converters.get(ocr)
    if _converter is None:
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import (
            PdfPipelineOptions,
            TableFormerMode,
        )
        from docling.document_converter import (
            DocumentConverter,
            ImageFormatOption,
            PdfFormatOption,
        )

        pdf_opts = PdfPipelineOptions()
        pdf_opts.do_ocr = ocr
        pdf_opts.do_table_structure = True
        pdf_opts.table_structure_options.mode = TableFormerMode.ACCURATE
        pdf_opts.table_structure_options.do_cell_matching = True
        _converter = DocumentConverter(
            format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=pdf_opts),
                InputFormat.IMAGE: ImageFormatOption(pipeline_options=pdf_opts),
            }
        )
        _converters[ocr] = _converter
    return _converter


def _native_pdf_cells(path: Path) -> dict[str, SourceCell]:
    """Best-effort addressed geometry for PDFs with real table lines/text.

    Scanned/image cells are NOT synthesized. Missing or ambiguous geometry
    remains unverified; Azure layout is the opt-in OCR path.
    """
    import pdfplumber
    found = {}
    with pdfplumber.open(str(path)) as pdf:
        for number, page in enumerate(pdf.pages, 1):
            for table_no, table in enumerate(page.find_tables(), 1):
                x = sorted({round(v, 3) for box in table.cells for v in (box[0], box[2])})
                y = sorted({round(v, 3) for box in table.cells for v in (box[1], box[3])})
                values = table.extract()
                group = f"P{number}:N{table_no}"
                for ri, row in enumerate(table.rows):
                    for ci, box in enumerate(row.cells):
                        if box is None or ri >= len(values) or ci >= len(values[ri]):
                            continue
                        value = values[ri][ci]
                        if not value or not value.strip():
                            continue
                        x0, y0, x1, y1 = (round(v, 3) for v in box)
                        r, c = y.index(y0), x.index(x0)
                        ident = f"{group}:R{r+1}:C{c+1}"
                        found[ident] = SourceCell(id=ident, group=group, row=r, column=c,
                                                  content=value.strip(), page=number,
                                                  row_span=y.index(y1)-r, column_span=x.index(x1)-c,
                                                  polygon=(x0,y0,x1,y0,x1,y1,x0,y1))
    return found


def _attach_native_pdf_cells(path: Path, view: SourceView) -> SourceView:
    try:
        cells = _native_pdf_cells(path)
    except Exception as exc:
        logger.warning("Native PDF table coordinates unavailable (%s)", type(exc).__name__)
        return view
    if not cells:
        return view
    view.cells.update(cells)
    parts = [view.text.split("\n<!-- page ", 1)[0]]
    for page in sorted(view.page_texts):
        addressed = [f"{c.id} [rowSpan={c.row_span}, columnSpan={c.column_span}] = {c.content}"
                     for c in cells.values() if c.page == page]
        if addressed:
            view.page_texts[page] += "\nAddressed native PDF cells:\n" + "\n".join(addressed)
        parts.append(f"\n<!-- page {page} -->\n{view.page_texts[page]}")
    if view.page_texts:
        view.text = "\n".join(parts)
    return view


def read_with_docling(path: Path) -> SourceView:
    # Docling's models are not documented as thread-safe and the
    # orchestrator runs hotels in parallel: serialise conversions.
    ext = path.suffix.lower()
    # Images always need OCR; Office/HTML/EML have real text (OCR unused).
    ocr = pdf_needs_ocr(path) if ext == ".pdf" else ext not in {
        ".docx", ".pptx", ".html", ".htm", ".eml",
    }
    with _converter_lock:
        result = _get_converter(ocr).convert(str(path))
    doc = result.document
    warnings: List[str] = []
    if ext == ".pdf" and ocr:
        warnings.append(
            "Scanned or image-based content: values were read by OCR; "
            "check them against the page image."
        )
    page_nos = sorted(doc.pages.keys()) if getattr(doc, "pages", None) else []
    parts = [
        f"# Document {path.name} (parsed by layout model; tables are "
        "reconstructed from the page; scanned regions were OCR'd)"
    ]
    page_texts = {}
    if page_nos:
        for p in page_nos:
            md = doc.export_to_markdown(
                page_no=p, escape_html=False, escape_underscores=False
            )
            page_texts[p] = md
            parts.append(f"\n<!-- page {p} -->\n{md}")
            if len(md.strip()) < 40:
                warnings.append(
                    f"Page {p}: almost no text found; the model must rely "
                    "on the page image."
                )
    else:
        parts.append(
            doc.export_to_markdown(escape_html=False, escape_underscores=False)
        )
    text = "\n".join(parts)
    n_tables = len(getattr(doc, "tables", []) or [])
    if path.suffix.lower() == ".pdf" and n_tables == 0:
        warnings.append("No tables detected in the PDF.")
    return SourceView(
        engine="docling",
        text=text,
        numbers=numbers_in_text(text),
        warnings=warnings,
        send_file=path.suffix.lower() in SEND_FILE_EXTS,
        page_texts=page_texts,
    )


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def read_light(path: Path) -> SourceView:
    """Model-free reader for every common format (see formats.py)."""
    from . import formats

    ext = path.suffix.lower()
    page_texts: dict = {}
    warnings: List[str] = []
    unread: List[int] = []
    if ext == ".pdf":
        body, page_texts = formats.read_pdf_text(path)
        unread = pdf_visual_pages(path)
        if unread:
            warnings.append(
                f"Page(s) {', '.join(map(str, unread))} are a scan or contain "
                "a large picture (often the rate table) that is not in this "
                "text; read those values from the attached PDF pages."
            )
    elif ext == ".docx":
        body = formats.read_docx(path)
    elif ext == ".doc":
        body = formats.read_doc(path)
    elif ext == ".rtf":
        body = formats.read_rtf(path)
    elif ext in (".odt", ".ods", ".odp"):
        body = formats.read_odf(path)
    elif ext == ".pptx":
        body = formats.read_pptx(path)
    elif ext in (".csv", ".tsv"):
        body = formats.read_csv(path)
    elif ext in (".html", ".htm"):
        body = formats.read_html(path)
    elif ext == ".eml":
        def attachment(p: Path) -> Optional[str]:
            view = _read_any(p)
            return view.text if view else None
        body = formats.read_eml(path, attachment)
    else:
        body = formats.read_text(path)
    if not body.strip():
        raise ValueError("no text found")
    header = f"# Document {path.name} (text extracted directly from the file)"
    text = header + "\n" + body
    return SourceView(
        engine="text",
        text=text,
        numbers=numbers_in_text(text),
        warnings=warnings,
        send_file=ext in SEND_FILE_EXTS,
        page_texts=page_texts,
        unread_pages=unread,
    )


AZURE_EXTS = {".pdf", ".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"}
# A page with at least this many prices but no table the local reader can
# see is a table drawn without lines: send it to Azure for the structure.
_LINELESS_MIN_PRICES = 8


def azure_configured() -> bool:
    from ..config import get_settings
    s = get_settings()
    return bool(s.azure_document_endpoint and s.azure_document_key)


def azure_reasons(path: Path) -> List[str]:
    """Why ``path`` needs Azure layout reading, or [] when the local
    reader is enough. Images always need it; a PDF needs it for scanned or
    picture pages, or for a price table drawn without lines."""
    ext = path.suffix.lower()
    if ext not in AZURE_EXTS:
        return []
    if ext != ".pdf":
        return ["image file"]
    reasons: List[str] = []
    try:
        pictures = pdf_visual_pages(path)
    except Exception:  # noqa: BLE001 - unreadable text layer
        return ["no readable text layer"]
    if pictures:
        reasons.append(f"scanned or picture page(s) {pictures}")
    try:
        from . import formats
        from .checks import source_prices
        _, page_texts = formats.read_pdf_text(path)
        table_pages = {c.page for c in _native_pdf_cells(path).values()}
        lineless = [
            n for n, text in sorted(page_texts.items())
            if n not in pictures and n not in table_pages
            and len(source_prices(text)) >= _LINELESS_MIN_PRICES
        ]
    except Exception as exc:  # noqa: BLE001
        logger.warning("table detection failed for %s (%s)", path.name, type(exc).__name__)
        lineless = []
    if lineless:
        reasons.append(f"price table without lines on page(s) {lineless}")
    return reasons


def _read_any(path: Path) -> Optional[SourceView]:
    """Best available reader for ``path``: Excel grid, else Docling when
    installed, else the light reader. ``None`` when nothing can read it
    (the raw file is then sent, if OpenAI accepts the format)."""
    ext = path.suffix.lower()
    if ext in EXCEL_EXTS:
        return read_excel(path)
    from ..config import get_settings
    settings = get_settings()
    use_azure = False
    if ext in AZURE_EXTS:
        if settings.reader_mode == "azure":
            use_azure = True
        elif settings.reader_mode == "auto" and azure_configured():
            reasons = azure_reasons(path)
            if reasons:
                logger.info("reader: %s goes to Azure: %s", path.name, "; ".join(reasons))
                use_azure = True
    if use_azure:
        from .azure_reader import read_with_azure
        try:
            return read_with_azure(path)
        except Exception as exc:
            # No silent downgrade. The review/export gate sees the warning.
            logger.warning("Azure layout failed (%s); using local reader", type(exc).__name__)
            try:
                if ext == ".pdf":
                    from .page_fallback import recover_entire_pdf
                    fallback = recover_entire_pdf(path)
                    fallback = _attach_native_pdf_cells(path, fallback)
                else:
                    fallback = read_light(path) if ext in LIGHT_EXTS else None
            except Exception:
                fallback = None
            if fallback is not None:
                fallback.warnings.append("Azure layout failed; local fallback requires review.")
            return fallback
    if ext in DOCLING_EXTS and docling_available():
        try:
            view = read_with_docling(path)
            return _attach_native_pdf_cells(path, view) if ext == ".pdf" else view
        except Exception as e:  # noqa: BLE001
            if ext not in LIGHT_EXTS:
                raise
            logger.warning("docling failed for %s (%s); using light reader", path.name, e)
    if ext in LIGHT_EXTS:
        view = read_light(path)
        return _attach_native_pdf_cells(path, view) if ext == ".pdf" else view
    return None


def read_source(path: Path) -> Optional[SourceView]:
    """Addressed text view of ``path``, or ``None`` when we have no reader
    for it (caller then sends the raw file only). Never raises: a reader
    failure must not lose the extraction."""
    from ..config import get_settings

    if get_settings().reader_mode == "raw":
        return None
    try:
        view = _read_any(path)
    except Exception as e:  # noqa: BLE001
        logger.warning("reader failed for %s (%s); sending raw file", path.name, e)
        return None
    if view is None:
        logger.info("reader: no reader for %s; raw file", path.name)
        return None
    if len(view.text) > MAX_TEXT_CHARS:
        logger.warning(
            "reader: %s text view is %d chars (> %d); sending raw file",
            path.name, len(view.text), MAX_TEXT_CHARS,
        )
        return None
    logger.info(
        "reader: %s via %s, %d chars, %d numbers, %d warning(s)",
        path.name, view.engine, len(view.text), len(view.numbers), len(view.warnings),
    )
    return view
