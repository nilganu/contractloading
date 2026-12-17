"""Optional Azure Document Intelligence v4 Layout reader (no SDK needed).

The Azure result is a candidate document interpretation, not ground truth.
Original page numbers, cell spans, IDs and polygons are retained. All
verification happens locally and no Azure calls occur in the default mode.
"""
from __future__ import annotations

import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .reader import SourceView, numbers_in_text
from .source_cells import SourceCell

API_VERSION = '2024-11-30'


def analyze_layout(path: Path, endpoint: str, key: str, timeout: int = 180) -> dict:
    base = endpoint.rstrip('/')
    origin = urlsplit(base)
    if origin.scheme != 'https' or not origin.hostname or origin.username or origin.password or origin.path or origin.query or origin.fragment:
        raise ValueError('AZURE_DOCUMENT_ENDPOINT must be an HTTPS resource endpoint')
    if not key:
        raise ValueError('AZURE_DOCUMENT_KEY is not configured')
    deadline = time.monotonic() + max(1, timeout)
    with httpx.Client(timeout=min(30, max(1, timeout)), follow_redirects=False) as client:
        response = client.post(
            f'{base}/documentintelligence/documentModels/prebuilt-layout:analyze',
            params={'api-version': API_VERSION, 'outputContentFormat': 'markdown', 'stringIndexType': 'unicodeCodePoint'},
            headers={'Ocp-Apim-Subscription-Key': key, 'Content-Type': 'application/octet-stream'},
            content=path.read_bytes(),
        )
        response.raise_for_status()
        operation = response.headers.get('Operation-Location', '')
        location = urlsplit(operation)
        # Never forward a service credential to a different origin.
        if response.status_code != 202 or (location.scheme, location.netloc) != (origin.scheme, origin.netloc):
            raise RuntimeError('Azure returned an invalid analysis operation URL')
        while time.monotonic() < deadline:
            poll = client.get(operation, headers={'Ocp-Apim-Subscription-Key': key})
            if poll.status_code in (429, 503):
                time.sleep(min(2, max(0, deadline - time.monotonic())))
                continue
            poll.raise_for_status()
            result = poll.json()
            status = result.get('status', '').lower()
            if status == 'succeeded':
                return result['analyzeResult']
            if status in {'failed', 'canceled', 'cancelled'}:
                raise RuntimeError(f'Azure document analysis {status}')
            time.sleep(min(1, max(0, deadline - time.monotonic())))
    raise TimeoutError('Azure document analysis timed out')


def layout_to_view(result: dict, filename: str) -> SourceView:
    page_texts = {}
    content = result.get('content', '')
    for page in result.get('pages', []):
        page_no = int(page['pageNumber'])
        page_texts[page_no] = '\n'.join(
            content[x['offset']:x['offset'] + x['length']] for x in page.get('spans', [])
        ) or '\n'.join(x.get('content', '') for x in page.get('lines', []))
    cells = {}
    for table_no, table in enumerate(result.get('tables', []), 1):
        group = f'T{table_no}'
        fallback_regions = table.get('boundingRegions', [])
        for raw in table.get('cells', []):
            regions = raw.get('boundingRegions', []) or fallback_regions
            page = int(regions[0]['pageNumber']) if regions else None
            if page is None:
                continue  # unlocatable cells cannot serve as evidence
            row, col = int(raw['rowIndex']), int(raw['columnIndex'])
            ident = f'P{page}:{group}:R{row+1}:C{col+1}'
            cell = SourceCell(
                id=ident, group=group, row=row, column=col, page=page,
                row_span=int(raw.get('rowSpan', 1)), column_span=int(raw.get('columnSpan', 1)),
                content=raw.get('content', ''), kind=raw.get('kind'),
                polygon=tuple(regions[0].get('polygon', [])),
            )
            cells[ident] = cell
    for page in sorted({c.page for c in cells.values()}):
        parts = [page_texts.get(page, ''), '\nAddressed table cells (row/column spans):']
        for c in cells.values():
            if c.page == page:
                parts.append(f'{c.id} [rowSpan={c.row_span}, columnSpan={c.column_span}, kind={c.kind or "content"}] = {c.content}')
        page_texts[page] = '\n'.join(parts)
    unread = [p for p, t in page_texts.items() if not t.strip()]
    warnings = ['Azure layout/OCR is machine-read; verify ambiguous source values against the original.']
    if not cells:
        warnings.append('Azure detected no addressed table cells; rate verification requires review.')
    text = f'# {filename} (Azure Document Intelligence Layout)\n' + '\n'.join(
        f'\n<!-- page {p} -->\n{t}' for p, t in sorted(page_texts.items())
    )
    if not page_texts:
        text += content
    return SourceView(engine='azure-layout', text=text, numbers=numbers_in_text(content),
                      warnings=warnings, page_texts=page_texts, unread_pages=unread, cells=cells)


def read_with_azure(path: Path) -> SourceView:
    from ..config import get_settings
    settings = get_settings()
    return layout_to_view(analyze_layout(path, settings.azure_document_endpoint,
                                         settings.azure_document_key,
                                         settings.azure_document_timeout), path.name)
