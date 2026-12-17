"""Bounded local recovery of missing PDF pages. Never invent table cells from OCR.

Native text and local Tesseract provide candidate text. Any recovered page
remains a review finding (text is not proof of complete layout/semantics).
"""
from __future__ import annotations

import logging
from io import BytesIO
import re
import shutil
import subprocess
from pathlib import Path

from .reader import SourceView, numbers_in_text

log = logging.getLogger(__name__)

def _usable(text: str) -> bool:
    return len(re.sub(r"[^\w]", "", text)) >= 12

def _ocr(page, executable: str, language: str, timeout: int) -> str:
    # Bound rendered image dimensions on unusually large pages.
    resolution = min(200, max(1, int(3000 * 72 / max(page.width, page.height, 1))))
    image = page.to_image(resolution=resolution).original
    buf = BytesIO()
    image.save(buf, format="PNG")
    result = subprocess.run(
        [executable, "stdin", "stdout", "-l", language, "--psm", "6"],
        input=buf.getvalue(), capture_output=True, timeout=timeout, check=True,
    )
    return result.stdout.decode("utf-8", errors="replace")

def recover_pdf_pages(path: Path, view: SourceView, pages: list[int]) -> SourceView:
    from ..config import get_settings
    settings = get_settings()
    if not settings.local_page_fallback or not pages:
        return view
    try:
        import pdfplumber
        doc = pdfplumber.open(str(path))
    except Exception as exc:
        log.warning("Local PDF recovery unavailable (%s)", type(exc).__name__)
        return view
    executable = shutil.which("tesseract")
    recovered = set()
    with doc:
        for number in sorted(set(pages))[:settings.local_fallback_max_pages]:
            if not 1 <= number <= len(doc.pages):
                continue
            try:
                page = doc.pages[number - 1]
                native = page.extract_text() or ""
                # A scan with a tiny text layer/footer needs OCR too.
                text, mode = native, "native PDF text"
                if executable and (not _usable(native) or page.images):
                    try:
                        ocr = _ocr(page, executable, settings.local_ocr_language, settings.local_ocr_timeout)
                        if _usable(ocr):
                            text = native + "\n" + ocr if _usable(native) else ocr
                            mode = "native text + Tesseract OCR" if _usable(native) else "Tesseract OCR"
                    except (OSError, subprocess.SubprocessError):
                        log.warning("Local OCR did not recover page %s", number)
                if not _usable(text):
                    continue
                # Replace only missing/unread text, never overwrite Azure table geometry.
                prefix = view.page_texts.get(number, "").strip()
                view.page_texts[number] = (prefix + "\n" if prefix else "") + f"[Local fallback: {mode}; verify against the image]\n" + text
                view.numbers.update(numbers_in_text(text))
                view.fallback_pages[number] = mode
                recovered.add(number)
            except Exception as exc:
                log.warning("Local page %s fallback failed (%s)", number, type(exc).__name__)
    view.unread_pages = sorted(set(view.unread_pages) - recovered)
    if recovered:
        view.engine = "azure-layout+local-fallback" if view.engine.startswith("azure") else "local-pdf-fallback"
        view.warnings.append(f"Local fallback recovered candidate text on original page(s) {sorted(recovered)}; page layout and all clauses require manual source review.")
    return view

def recover_entire_pdf(path: Path) -> SourceView:
    from pypdf import PdfReader
    pages = list(range(1, len(PdfReader(str(path)).pages) + 1))
    view = SourceView(engine="local-pdf-fallback", text=f"# {path.name}", unread_pages=pages)
    recover_pdf_pages(path, view, pages)
    view.text += "\n" + "\n".join(f"<!-- page {p} -->\n{t}" for p,t in sorted(view.page_texts.items()))
    view.warnings.append("Azure layout failed; local fallback requires review.")
    return view
