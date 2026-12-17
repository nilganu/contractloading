"""Deterministic check that extracted amounts exist in the source.

LLMs can misread, transpose or invent numbers. After extraction, every
price the model returned (room rates, extra beds, child amounts,
supplement costs) is looked up in the set of numbers the reader found in
the source. Anything not found becomes a "Source ambiguity" note for
the reviewer; nothing is changed or dropped automatically, because some
values are legitimately derived (e.g. a per-room price computed from a
per-person one).
"""
from __future__ import annotations

import logging
from typing import Iterable, List, Optional, Set, Tuple
from decimal import Decimal, InvalidOperation
from datetime import date, datetime
import re
from .source_cells import contexts, matches_label, unique_label, norm

from .canonical import ContractExtraction, ExtractionNote
from .reader import SourceView

logger = logging.getLogger(__name__)

_MAX_LISTED = 15  # values listed per note; the rest are counted


def _found(value: float, numbers: Set[float]) -> bool:
    if value is None:
        return True
    v = round(float(value), 4)
    if v == 0:
        return True  # "free" is usually written as text, not 0
    for cand in (v, round(v / 100, 4), round(v * 100, 4)):  # 50 <-> 0.5 (50%)
        if cand in numbers:
            return True
    # tolerate rounding of displayed values (e.g. 33.33 vs 33.333)
    return any(abs(n - v) <= 0.011 for n in numbers if abs(n - v) < 1)


def _amounts(extraction: ContractExtraction) -> Iterable[Tuple[str, str, float]]:
    """(hotel, where, value) for every amount the model extracted."""
    for h in extraction.hotels:
        hotel = h.metadata.name
        for r in h.rates:
            where = f"{r.room_name} / {r.season_label} / {r.meal_code}"
            for fld in ("sgl", "dbl", "tpl", "qdp", "unit_rate", "extra_bed_adult", "extra_bed_child"):
                v = getattr(r, fld, None)
                if v is not None:
                    yield hotel, f"{where} {fld}", v
        for b in h.child_policy:
            if b.value is not None:
                yield hotel, f"child {b.label or f'{b.age_from}-{b.age_to}'}", b.value
    for s in extraction.supplements or []:
        for fld in ("supplier_cost", "customer_price"):
            v = getattr(s, fld, None)
            if v is not None:
                yield s.hotel_name, f"supplement '{s.name}' {fld}", v


def ungrounded_amounts(
    extraction: ContractExtraction, view: Optional[SourceView]
) -> List[Tuple[str, str, float]]:
    if view is None or not view.numbers:
        return []
    return [
        (hotel, where, v)
        for hotel, where, v in _amounts(extraction)
        if not _found(v, view.numbers)
    ]


def add_grounding_notes(
    extraction: ContractExtraction, view: Optional[SourceView]
) -> int:
    """Append one review note per hotel listing amounts not found in the
    source, plus the reader's own warnings. Returns the number of
    ungrounded amounts."""
    if view is None:
        return 0
    from .checks import fill_combined_single
    fill_combined_single(extraction, view)
    if view.unread_pages:
        # Part of the source is a picture the reader couldn't turn into
        # text: every price on it would be flagged "not found" wrongly.
        misses = ungrounded_amounts(extraction, view)
        extraction.notes.append(ExtractionNote(
            category="Other",
            hotel_name=extraction.hotels[0].metadata.name if extraction.hotels else None,
            note=(
                "Some prices could not be fully checked against the source: page(s) "
                f"{', '.join(map(str, view.unread_pages))} are a scan or picture "
                "and were read by the model from the image. Check them against "
                "the contract."
            ),
        ))
    else:
        misses = ungrounded_amounts(extraction, view)
        # The other direction: contract prices the result never used.
        from .checks import coverage_notes
        coverage_notes(extraction, view)
    by_hotel: dict = {}
    for hotel, where, v in misses:
        by_hotel.setdefault(hotel, []).append(f"{where} = {v:g}")
    for hotel, items in by_hotel.items():
        listed = "; ".join(items[:_MAX_LISTED])
        more = f" (+{len(items) - _MAX_LISTED} more)" if len(items) > _MAX_LISTED else ""
        extraction.notes.append(
            ExtractionNote(
                category="Source ambiguity",
                hotel_name=hotel,
                note=(
                    f"{len(items)} extracted amount(s) not found in the source "
                    f"document — check before import: {listed}{more}"
                ),
            )
        )
    hotel_name = extraction.hotels[0].metadata.name if extraction.hotels else None
    for w in view.warnings:
        if w.startswith("Hidden sheet"):
            continue  # expected; logged by the reader
        extraction.notes.append(
            ExtractionNote(category="Other", hotel_name=hotel_name, note=f"Reader: {w}")
        )
    if misses:
        logger.info("grounding: %d amount(s) not found in source", len(misses))
    return len(misses)


# Strict evidence verification is deliberately separate from the legacy
# document-wide numeric lookup. A number elsewhere is never proof of a rate.
_OCCUPANCY = {
    'sgl': ('sgl', 'single', 'adult 1', '1 adult', '1 pax'),
    'dbl': ('dbl', 'double', 'twin', 'adult 2', '2 adults', '2 pax'),
    'tpl': ('tpl', 'triple', 'adult 3', '3 adults', '3 pax'),
    'qdp': ('qdp', 'quad', 'quadruple', 'adult 4', '4 adults', '4 pax'),
}


def _literal_cell(obj, field, value, view, percentage=False):
    refs = [r.cell_id for r in (obj.source_cells or []) if r.field == field]
    if len(set(refs)) != 1:
        return None, 'missing or conflicting cell reference'
    ident = refs[0]
    cell = view.cells.get(ident) if view else None
    if cell is None:
        return None, f'unknown source cell {ident!r}'
    amount = cell.amount(percentage)
    try:
        expected = Decimal(str(value))
    except InvalidOperation:
        return None, 'invalid extracted number'
    if amount is None or not expected.is_finite() or amount != expected:
        return None, f'{ident} contains {cell.content!r}, not the exact active literal {value:g}'
    return cell, None


def _rate_context(hotel, rate, field, cell, view):
    left, above = contexts(cell, view.cells.values())
    rooms = [r.name for r in hotel.rooms] or [r.room_name for r in hotel.rates]
    seasons = [s.label for s in hotel.seasons] or [r.season_label for r in hotel.rates]
    if not ((unique_label(rate.room_name, rooms, left) and unique_label(rate.season_label, seasons, above)) or
            (unique_label(rate.room_name, rooms, above) and unique_label(rate.season_label, seasons, left))):
        return 'the cell row/column headers do not uniquely establish this room and season'
    labels = left + above
    if field in _OCCUPANCY:
        # Remove the room label itself: e.g. "Deluxe Double Room" is
        # not by itself proof of double occupancy. An explicit conflicting
        # occupancy header cannot be rescued by words in a room name.
        room_words = norm(rate.room_name)
        occupancy_labels = [f" {norm(x)} ".replace(f" {room_words} ", " ").strip() for x in labels]
        seen = {key for key, aliases in _OCCUPANCY.items()
                if any(matches_label(alias, occupancy_labels) for alias in aliases)}
        if field not in seen:
            return 'the cell headers do not establish this occupancy'
        if len(seen) > 1 and not any(
            all(any(matches_label(alias, [label]) for alias in _OCCUPANCY[k]) for k in seen)
            for label in occupancy_labels
        ):
            return 'the cell has conflicting occupancy headers'
    else:
        aliases = ('extra adult', 'extra bed adult', 'adult extra bed') if field == 'extra_bed_adult' else ('extra child', 'extra bed child', 'child extra bed')
        if not any(matches_label(alias, labels) for alias in aliases):
            return 'the extra-bed charge and traveler type are not established by the headers'
    if len(hotel.meal_plans) > 1:
        plans = [p.code for p in hotel.meal_plans] + [p.canonical for p in hotel.meal_plans]
        plan = next((p for p in hotel.meal_plans if p.code == rate.meal_code), None)
        if not (unique_label(rate.meal_code, plans, labels) or (plan and unique_label(plan.canonical, plans, labels))):
            return 'the cell headers do not uniquely establish the meal plan'
    return None


def rate_evidence_problem(hotel, rate, field, view):
    value = getattr(rate, field)
    if value is None:
        return None
    cell, why = _literal_cell(rate, field, value, view, getattr(rate, field + '_kind', None) == 'discount_percentage')
    return why or _rate_context(hotel, rate, field, cell, view)


def _date_literals(text: str) -> set[str]:
    """Only explicit, unambiguous full dates; don't infer a missing year/order."""
    values = set()
    for token in re.findall(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", text):
        try:
            values.add(date.fromisoformat(token).isoformat())
        except ValueError:
            pass
    for day, month, year in re.findall(r"(?<!\d)(\d{1,2})[./-](\d{1,2})[./-](\d{4})(?!\d)", text):
        x, y, z = int(day), int(month), int(year)
        if x <= 12 and y <= 12 and x != y:
            continue  # 01/02/2026 is ambiguous without a locale
        try:
            values.add(date(z, y if x > 12 else x, x if x > 12 else y).isoformat())
        except ValueError:
            pass
    for token in re.findall(r"(?i)\b\d{1,2}[ -]?[a-z]{3,9}[ -]?\d{2,4}\b", text):
        clean = re.sub(r"[ -]", "", token)
        for pattern in ("%d%b%Y", "%d%b%y", "%d%B%Y", "%d%B%y"):
            try:
                values.add(datetime.strptime(clean, pattern).date().isoformat())
                break
            except ValueError:
                continue
    return values


def _season_issues(hotel, season, view):
    refs = season.source_cells or []
    ranges = [("", season.start_date, season.end_date)]
    ranges += [(f"additional_ranges.{i}.", r.start_date, r.end_date) for i, r in enumerate(season.additional_ranges or [])]
    for prefix, start, end in ranges:
        for field, value in ((prefix + 'start_date', start), (prefix + 'end_date', end)):
            ids = {r.cell_id for r in refs if r.field == field}
            cell = view.cells.get(next(iter(ids))) if len(ids) == 1 else None
            if cell is None or cell.cancelled or value not in _date_literals(cell.content):
                yield f'{season.label} {field}={value}: no unambiguous, exact source date'
                continue
            left, above = contexts(cell, view.cells.values())
            if not unique_label(season.label, [s.label for s in hotel.seasons], [cell.content] + left + above):
                yield f'{season.label} {field}={value}: source cell does not uniquely establish the season'
        try:
            if date.fromisoformat(start) > date.fromisoformat(end):
                yield f'{season.label}: start date after end date'
        except ValueError:
            yield f'{season.label}: invalid ISO date'
    for field in ('min_stay', 'release_period'):
        value = getattr(season, field)
        if value is not None:
            cell, why = _literal_cell(season, field, value, view)
            if why:
                yield f'{season.label} {field}={value}: {why}'
            else:
                left, above = contexts(cell, view.cells.values())
                if not unique_label(season.label, [s.label for s in hotel.seasons], left + above):
                    yield f'{season.label} {field}={value}: season linkage unproven'
                aliases = ('minimum stay','min stay','minimum nights','mlos') if field == 'min_stay' else ('release period','release','cut off','cutoff')
                if not any(matches_label(alias, left + above) for alias in aliases):
                    yield f'{season.label} {field}={value}: restriction type unproven'


def source_evidence_issues(extraction: ContractExtraction, view: Optional[SourceView]) -> List[Tuple[str, str]]:
    """Conservative audit of literal source cells. Unprovable context is not a pass.

    Covers numbers in canonical rates, child bands and supplements. Non-rate
    context is not assumed from a numeric match; complex policy/derived amounts
    intentionally remain review-required until evidence is available.
    """
    issues = []
    def issue(hotel, where, why):
        issues.append((hotel, f'{where}: {why}.'))
    for hotel in extraction.hotels:
        name = hotel.metadata.name
        if not view or not view.cells:
            issue(name, 'Source verification', 'no addressed source cells are available; all prices require review')
            continue
        if view.unread_pages:
            issue(name, 'Source verification', f'unread page(s) {view.unread_pages}; prices on those pages require review')
        for warning in view.warnings:
            if warning.startswith('Hidden sheet') or 'hidden row(s) not read' in warning or 'hidden column(s) not read' in warning or ('formula' in warning.lower() and 'no cached result' in warning.lower()) or 'azure layout failed' in warning.lower() or 'local fallback recovered' in warning.lower():
                issue(name, 'Source verification', warning)
        from .rate_tables import matrix_audit, _room_key
        verified, matrix_problems = matrix_audit(hotel, view)
        for problem in matrix_problems:
            issue(name, "Matrix verification", problem)
        season_map = {s.label:s for s in hotel.seasons}
        for season in hotel.seasons:
            for why in _season_issues(hotel, season, view):
                issue(name, 'Season verification', why)
        for r in hotel.rates:
            if r.unavailable:
                refs = {ref.cell_id for ref in (r.source_cells or []) if ref.field == 'unavailable'}
                c = view.cells.get(next(iter(refs))) if len(refs) == 1 else None
                if not c or c.cancelled or not re.search(r'(?i)\b(?:n/?a|unavailable|not available)\b', c.content):
                    issue(name, r.room_name + ' / ' + r.season_label, 'unavailability is not explicitly supported by a source cell')
            for field in (*_OCCUPANCY, 'unit_rate', 'extra_bed_adult', 'extra_bed_child'):
                value = getattr(r, field)
                if value is None:
                    continue
                where = f'{r.room_name} / {r.season_label} / {r.meal_code} / {field}={value:g}'
                season = season_map.get(r.season_label)
                if season and (_room_key(r.room_name), season.start_date, season.end_date, r.meal_code, field) in verified:
                    continue
                why = (_literal_cell(r, field, value, view)[1] or 'unit price basis and import mapping require review') if field == 'unit_rate' else rate_evidence_problem(hotel, r, field, view)
                if why:
                    issue(name, where, why)
        for band in hotel.child_policy:
            if not 0 <= band.age_from <= band.age_to <= 120:
                issue(name, f"Child rule {band.label}", "invalid age boundaries")
            if band.applies_to_rooms and set(band.applies_to_rooms) - {r.name for r in hotel.rooms}:
                issue(name, f"Child rule {band.label}", "unknown room applicability")
            if band.value_type in {"discount_percentage", "percentage_of_adult"} and band.value is not None and not 0 <= band.value <= 100:
                issue(name, f"Child rule {band.label}", "percentage outside 0–100")
            if band.value is None:
                continue
            cell, why = _literal_cell(band, 'value', band.value, view, band.value_type in {'discount_percentage', 'percentage_of_adult'})
            # A child rule includes ages, traveler position and room scope.
            # A cell amount alone is insufficient to prove all of these.
            issue(name, f'Child rule {band.label or f"{band.age_from}-{band.age_to}"}={band.value:g}', why or 'child age/position/room applicability requires review')
    for supp in extraction.supplements or []:
        if supp.age_min is not None and supp.age_max is not None and not 0 <= supp.age_min <= supp.age_max <= 120:
            issue(supp.hotel_name, supp.name, "invalid supplement age boundaries")
        for field in ('supplier_cost', 'customer_price'):
            value = getattr(supp, field)
            if value is not None:
                _, why = _literal_cell(supp, field, value, view, supp.cost_format == 'percentage')
                issue(supp.hotel_name, f'Supplement {supp.name} / {field}={value:g}', why or 'supplement dates/traveler/room/price basis require review')
    return issues


def add_source_evidence_notes(extraction: ContractExtraction, view: Optional[SourceView]) -> int:
    issues = source_evidence_issues(extraction, view)
    from .policy_inventory import add_policy_inventory
    add_policy_inventory(extraction, view)
    for hotel in extraction.hotels:
        extraction.notes.append(ExtractionNote(category='Other', hotel_name=hotel.metadata.name,
                                                note='Source reader: ' + (view.engine if view else 'raw-only')))
    for hotel, message in issues:
        extraction.notes.append(ExtractionNote(category='Source ambiguity', hotel_name=hotel,
                                                note='UNVERIFIED SOURCE: ' + message))
    return len(issues)
