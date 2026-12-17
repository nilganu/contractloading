"""Addressed source-cell evidence, independent of the language model.

A cell's exact value is not enough: a rate must also be connected to its
room/season headers. When the layout cannot prove that relationship, the
result is deliberately left for review rather than guessing.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re
from typing import Iterable, Optional


@dataclass(frozen=True)
class SourceCell:
    id: str
    group: str
    row: int
    column: int
    content: str
    row_span: int = 1
    column_span: int = 1
    page: Optional[int] = None  # original document page, not a split page
    kind: Optional[str] = None
    cancelled: bool = False
    native_number: Optional[str] = None  # exact Excel displayed numeric value
    polygon: tuple[float, ...] = ()

    def amount(self, percentage: bool = False) -> Optional[Decimal]:
        if self.cancelled:
            return None
        raw = self.content.strip()
        dollar_format = bool(re.match(r'(?i)^(?:USD|US\$|\$US|\$)\s*', raw))
        if raw.endswith('%') != percentage:
            return None
        if self.native_number is not None:
            try:
                return Decimal(self.native_number)
            except InvalidOperation:
                return None
        if raw.casefold() in {'free', 'complimentary', 'foc'} and not percentage:
            return Decimal(0)
        raw = re.sub(r'(?i)^(?:usd|eur|gbp|sgd|cad|aud|us\$|\$us|[$€£])\s*', '', raw)
        raw = re.sub(r'(?i)\s*(?:usd|eur|gbp|sgd|cad|aud|nett?|%)$', '', raw).strip()
        raw = raw.replace('\u00a0', ' ')
        if not re.fullmatch(r'[+-]?\d+(?:[., ]\d+)*', raw):
            return None
        raw = raw.replace(' ', '')
        if ',' in raw and '.' in raw:
            raw = raw.replace('.', '').replace(',', '.') if raw.rfind(',') > raw.rfind('.') else raw.replace(',', '')
        elif ',' in raw or '.' in raw:
            sep = ',' if ',' in raw else '.'
            parts = raw.split(sep)
            if len(parts) > 2:
                if not all(len(p) == 3 for p in parts[1:]):
                    return None
                raw = ''.join(parts)
            elif len(parts[-1]) == 3:
                # Ambiguous locale: 1,250 may mean 1250 or 1.250. Never guess.
                if sep == ',' and dollar_format:
                    raw = ''.join(parts)
                else:
                    return None
            else:
                raw = raw.replace(',', '.')
        try:
            return Decimal(raw)
        except InvalidOperation:
            return None


def _intersects(a: int, size_a: int, b: int, size_b: int) -> bool:
    return max(a, b) < min(a + size_a, b + size_b)


def contexts(cell: SourceCell, cells: Iterable[SourceCell]) -> tuple[list[str], list[str]]:
    """Left-hand row labels and upper column labels, respecting merged spans.

    Keep axes separate so a price can be tied to a specific row and column.
    Native spreadsheet tables don't declare header roles; conflicting labels
    are treated as ambiguous by the caller.
    """
    left, above = [], []
    for other in cells:
        if other.group != cell.group or other.id == cell.id or other.cancelled:
            continue
        if other.kind in {'columnHeader', 'stubHead'} and other.row >= cell.row:
            continue
        if other.column + other.column_span <= cell.column and _intersects(other.row, other.row_span, cell.row, cell.row_span):
            left.append(other.content)
        if other.row + other.row_span <= cell.row and _intersects(other.column, other.column_span, cell.column, cell.column_span):
            above.append(other.content)
    return left, above


def norm(text: str) -> str:
    return ' '.join(re.findall(r'\w+', text.casefold()))


def matches_label(label: str, contexts_: Iterable[str]) -> bool:
    query = norm(label)
    if not query:
        return False
    return any(f' {query} ' in f' {norm(v)} ' for v in contexts_)


def unique_label(label: str, candidates: Iterable[str], context: Iterable[str]) -> bool:
    context = list(context)
    # A full, longer label (Deluxe Family Room) is not a match for its
    # shorter prefix (Deluxe). Prefer exact matches, then maximal phrases.
    candidates = list(dict.fromkeys(candidates))
    matched = {norm(x) for x in candidates if matches_label(x, context)}
    maximal = {x for x in matched if not any(x != y and f' {x} ' in f' {y} ' for y in matched)}
    return maximal == {norm(label)}
