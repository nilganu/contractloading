"""Checks that catch what the extraction silently left out.

The price check in ``grounding.py`` asks "is every extracted price in the
contract?". These ask the opposite questions:

* ``coverage_notes`` – is every price-like number in the contract used
  somewhere in the result? A rate the model skipped shows up here.
* ``rule_notes`` – does the result make business sense? A room with no
  price in some season, a gap between seasons, a 6-bedroom villa cheaper
  than the 5-bedroom one, or one price wildly out of line with the rest
  of that room's prices usually means a misread.
* ``fill_shared_taxes`` – in a document covering several hotels, a tax or
  service charge found for most of them but not for one is copied to it
  (with a note), since the per-hotel readings sometimes drop it.

Nothing here changes a price. Everything it finds becomes a review note.
"""
from __future__ import annotations

import logging
import re
import statistics
from datetime import date, timedelta
from typing import Dict, Iterable, List, Optional, Set, Tuple

from .canonical import ContractExtraction, ExtractionNote, Supplement
from .reader import SourceView, numbers_in_text

logger = logging.getLogger(__name__)

_MAX_LISTED = 15

# Number tokens that look like money or a percentage: a currency next to
# it, a thousands separator, two decimals, or a % sign. Plain small
# integers (nights, ages, bedrooms, day numbers) are left out on purpose.
_CUR = r"(?:[$€£¥]|USD|EUR|GBP|AED|SGD|THB|VND|EGP|INR)"
# A currency written after the amount is a code or €, never "$" (which
# belongs to the amount after it: "25 $ 3,950.00").
_CUR_AFTER = r"(?:€|USD|EUR|GBP|AED|SGD|THB|VND|EGP|INR)\b"
# The digits of one amount. PDF text sometimes splits an amount with a
# space ("8 ,500.00", "1 2,100.00"); such a space is kept only next to a
# separator or right before a thousands group, never between two amounts.
_NUM = (
    r"\d(?:\d|[.,'](?=\s?\d)|\s(?=[.,]\d)|(?<=[.,])\s(?=\d)"
    r"|(?<![\d.,]\d)\s(?=\d{1,2}[.,]\d{3}(?!\d)))*"
)
_PRICE_RE = re.compile(
    rf"{_CUR}\s*{_NUM}"                            # $ 3,950.00   EUR 45   $ 8 ,500.00
    rf"|{_NUM}\s*{_CUR_AFTER}"                      # 45 EUR
    rf"|(?<![\d.,])\d{{1,3}}(?: ?[,.'] ?\d{{3}})+(?:[.,]\d{{1,2}})?(?![\d])"  # 3,950  12.100,50
    r"|(?<![\d.,\-–])\d+[.,]\d{2}(?![\d]|[.,]\d)"     # 280.00   17,50 (not 25.26.27,
    r"(?!\s*(?:\)|hrs?\b|h\b|am\b|pm\b))"              # 4-11.99 ages, 1.10) lists, 18.00hrs)
    r"|\d+(?:[.,]\d+)?\s*%"                       # 10%  12.5 %
)
_YEAR = re.compile(r"^(19|20)\d{2}$")


def source_prices(text: str) -> Set[float]:
    """Price-like values written in ``text`` (both decimal conventions)."""
    out: Set[float] = set()
    for m in _PRICE_RE.finditer(text or ""):
        token = re.sub(_CUR, "", m.group(0)).replace("%", "").strip()
        digits = token.replace(" ", "").replace("'", "")
        if _YEAR.match(digits):
            continue
        value = _price_value(digits)
        values = {value} if value is not None else set()
        for v in values:
            if v >= 1:
                out.add(round(v, 2))
    return out


_GROUPED = re.compile(r"\d{1,3}(?:[.,]\d{3})+([.,]\d{1,2})?")
_DECIMAL = re.compile(r"\d+(?:[.,]\d{1,2})?")


def _price_value(digits: str) -> Optional[float]:
    """One reading of a written amount, or None if it isn't one (a date
    such as 25.26.27). Separators before groups of three digits are
    thousands (2,350 = 2350); one or two digits after the last separator
    are decimals (17,50 = 17.5)."""
    m = _GROUPED.fullmatch(digits)
    if m:
        frac = m.group(1) or ""
        whole = re.sub(r"[.,]", "", digits[: len(digits) - len(frac)])
        return float(f"{whole}.{frac[1:]}" if frac else whole)
    if _DECIMAL.fullmatch(digits):
        return float(digits.replace(",", "."))
    return None


def _used_amounts(extraction: ContractExtraction) -> Set[float]:
    used: Set[float] = set()
    for h in extraction.hotels:
        for r in h.rates:
            for f in ("sgl", "dbl", "tpl", "qdp", "extra_bed_adult", "extra_bed_child"):
                v = getattr(r, f, None)
                if v is not None:
                    used.add(round(float(v), 2))
        for b in h.child_policy:
            if b.value is not None:
                used.add(round(float(b.value), 2))
    for s in extraction.supplements or []:
        for v in (s.supplier_cost, s.customer_price):
            if v is not None:
                used.add(round(float(v), 2))
    return used


def _accounted(value: float, used: Set[float], mentioned: str) -> bool:
    if value in used:
        return True
    # 50 written as 0.5 / 50%; a total that is a multiple of a nightly rate
    # is still "used" if the nightly rate is.
    if round(value * 100, 2) in used or round(value / 100, 4) in used:
        return True
    if any(abs(u - value) <= 0.011 for u in used if abs(u - value) < 1):
        return True
    # A number the model explained in its own notes (e.g. "deposit of 30%")
    # has been seen and dealt with.
    return value in mentioned


def coverage_notes(extraction: ContractExtraction, view: Optional[SourceView]) -> int:
    """Add one note listing price-like numbers in the source that the
    result does not use. Returns how many were listed."""
    if view is None or not view.text or not extraction.hotels:
        return 0
    prices = source_prices(view.text)
    if not prices:
        return 0
    used = _used_amounts(extraction)
    mentioned = numbers_in_text(" ".join(n.note for n in extraction.notes))
    missed = sorted(v for v in prices if not _accounted(v, used, mentioned))
    if not missed:
        return 0
    shown = ", ".join(f"{v:,.2f}".rstrip("0").rstrip(".") for v in missed[:_MAX_LISTED])
    more = f" (+{len(missed) - _MAX_LISTED} more)" if len(missed) > _MAX_LISTED else ""
    hotel = extraction.hotels[0].metadata.name if len(extraction.hotels) == 1 else None
    extraction.notes.append(ExtractionNote(
        category="Source ambiguity",
        hotel_name=hotel,
        note=(
            f"{len(missed)} price-like value(s) in the contract are not used anywhere in "
            f"the result: {shown}{more}. Check whether a rate, supplement or "
            f"child price was missed."
        ),
    ))
    logger.info("coverage: %d source value(s) not used", len(missed))
    return len(missed)


# --------------------------------------------------------------------------
# Business rules
# --------------------------------------------------------------------------

def _d(value: Optional[str]) -> Optional[date]:
    try:
        return date.fromisoformat((value or "")[:10])
    except ValueError:
        return None


def _bedrooms(room_name: str) -> Optional[int]:
    m = re.search(r"(\d+)\s*-?\s*(?:bed(?:room)?s?|br)\b", room_name or "", re.I)
    return int(m.group(1)) if m else None


def _price(rate) -> Optional[float]:
    for f in ("dbl", "sgl", "tpl", "qdp"):
        v = getattr(rate, f, None)
        if v is not None:
            return float(v)
    return None


def _note(extraction: ContractExtraction, hotel: str, text: str) -> None:
    extraction.notes.append(ExtractionNote(category="Source ambiguity", hotel_name=hotel, note=text))


def _listed(items: List[str]) -> str:
    more = f" (+{len(items) - _MAX_LISTED} more)" if len(items) > _MAX_LISTED else ""
    return "; ".join(items[:_MAX_LISTED]) + more


def rule_notes(extraction: ContractExtraction) -> int:
    """Business-rule checks. Returns the number of notes added."""
    added = 0
    for h in extraction.hotels:
        name = h.metadata.name
        priced = {(r.room_name, r.season_label, r.meal_code): r for r in h.rates if _price(r) is not None}

        # 1. Every room, season and meal plan has a price.
        gaps = [
            f"{room.name} / {s.label} / {m.code}"
            for room in h.rooms for s in h.seasons for m in h.meal_plans
            if (room.name, s.label, m.code) not in priced
        ]
        if gaps and priced:
            _note(extraction, name,
                  f"{len(gaps)} room / season / meal plan combination(s) have no price: "
                  f"{_listed(gaps)}. Correct if the contract says not available; "
                  f"otherwise a price was missed.")
            added += 1

        # 2. No gap between seasons. Seasons are assumed to cover one
        # continuous period; a hole of a day or more is reported.
        spans = sorted(
            (a, b, s.label) for s in h.seasons
            if (a := _d(s.start_date)) and (b := _d(s.end_date)) and a <= b
        )
        holes = []
        reach: Optional[date] = None
        for a, b, label in spans:
            if reach is not None and a > reach + timedelta(days=1):
                holes.append(f"{(reach + timedelta(days=1)).isoformat()} to "
                             f"{(a - timedelta(days=1)).isoformat()} (before '{label}')")
            reach = b if reach is None else max(reach, b)
        if holes:
            _note(extraction, name,
                  f"No season covers these dates: {_listed(holes)}. Check the season dates.")
            added += 1

        # 3. More bedrooms never costs less in the same season.
        by_key: Dict[Tuple[str, str], List[Tuple[int, float, str]]] = {}
        for (room, season, meal), r in priced.items():
            n = _bedrooms(room)
            if n is not None:
                by_key.setdefault((season, meal), []).append((n, _price(r), room))
        inversions = []
        for (season, meal), rows in by_key.items():
            rows.sort()
            for (n1, p1, r1), (n2, p2, r2) in zip(rows, rows[1:]):
                if n2 > n1 and p2 < p1:
                    inversions.append(f"{season}: {r2} {p2:g} < {r1} {p1:g}")
        if inversions:
            _note(extraction, name,
                  f"A larger unit is cheaper than a smaller one: {_listed(inversions)}. "
                  f"Rows may have been read against the wrong room.")
            added += 1

        # 4. A price far outside the rest of the same room's prices.
        outliers = []
        by_room: Dict[str, List[Tuple[float, str]]] = {}
        for (room, season, meal), r in priced.items():
            by_room.setdefault(room, []).append((_price(r), f"{season} / {meal}"))
        for room, vals in by_room.items():
            if len(vals) < 3:
                continue
            med = statistics.median(v for v, _ in vals)
            if med <= 0:
                continue
            for v, where in vals:
                if v > med * 5 or v < med / 5:
                    outliers.append(f"{room} / {where} = {v:g} (usual {med:g})")
        if outliers:
            _note(extraction, name,
                  f"Price far from the room's other prices: {_listed(outliers)}. "
                  f"Possibly a misread digit or a total instead of a nightly price.")
            added += 1
    if added:
        logger.info("business rules: %d note(s)", added)
    return added


# --------------------------------------------------------------------------
# Shared taxes in multi-hotel documents
# --------------------------------------------------------------------------

_SHARED_KINDS = {"tax", "city_fee"}
_SHARED_WORDS = ("tax", "service charge", "vat", "levy", "city fee", "tourism fee", "resort fee")


def _is_shared_charge(s: Supplement) -> bool:
    text = f"{s.name} {s.description or ''}".lower()
    return s.kind in _SHARED_KINDS or any(w in text for w in _SHARED_WORDS)


def _charge_key(s: Supplement) -> Tuple:
    words = "service" if "service" in s.name.lower() else "tax"
    return (words, s.supplier_cost, s.cost_format, s.charge_type)


def fill_shared_taxes(extraction: ContractExtraction) -> int:
    """Copy a tax / service charge that every other hotel in the document
    has to the hotel that lacks it. Returns supplements added."""
    hotels = [h.metadata.name for h in extraction.hotels]
    if len(hotels) < 3:
        return 0
    have: Dict[Tuple, Dict[str, Supplement]] = {}
    for s in extraction.supplements or []:
        if _is_shared_charge(s) and s.hotel_name in hotels:
            have.setdefault(_charge_key(s), {})[s.hotel_name] = s
    added = 0
    for key, by_hotel in have.items():
        missing = [h for h in hotels if h not in by_hotel]
        # Shared only when nearly every hotel has it: all but one, or at
        # least 80% of them.
        if not missing or len(by_hotel) < max(len(hotels) - 1, int(len(hotels) * 0.8 + 0.999)):
            continue
        template = next(iter(by_hotel.values()))
        for hotel in missing:
            extraction.supplements.append(template.model_copy(update={"hotel_name": hotel, "code": None}))
            _note(extraction, hotel,
                  f"'{template.name}' ({_cost(template)}) was found for the other hotels in this "
                  f"document but not for this one, so it was copied here. Remove it if it "
                  f"does not apply.")
            added += 1
    if added:
        logger.info("copied %d shared tax / service charge(s)", added)
    return added


def _cost(s: Supplement) -> str:
    v = s.supplier_cost
    if v is None:
        return "no amount"
    return f"{v:g}%" if s.cost_format == "percentage" else f"{v:g}"


def drop_unpriced_hotels(extraction: ContractExtraction) -> int:
    """A property named in the document but with no prices at all (a villa
    listed in a heading or footer, say) is left out of the import with a
    note, so it doesn't hold back the properties that are priced. Returns
    the number left out. A document with no priced property is unchanged."""
    def priced(h) -> bool:
        return any(_price(r) is not None or r.unit_rate is not None for r in h.rates)
    keep = [h for h in extraction.hotels if priced(h)]
    if not keep or len(keep) == len(extraction.hotels):
        return 0
    dropped = [h for h in extraction.hotels if not priced(h)]
    for h in dropped:
        extraction.notes.append(ExtractionNote(
            category="Source ambiguity", hotel_name=h.metadata.name,
            note=f"'{h.metadata.name}' is named in the contract but no prices were found for it, "
                 f"so it is not in the import files. Add it by hand if the contract prices it.",
        ))
    names = {h.metadata.name for h in dropped}
    extraction.hotels = keep
    extraction.supplements = [s for s in extraction.supplements or [] if s.hotel_name not in names]
    extraction.is_multi_hotel = len(keep) > 1
    logger.info("left out %d unpriced hotel(s)", len(dropped))
    return len(dropped)


# --------------------------------------------------------------------------
# "Single/Double $280": one price for one or two guests
# --------------------------------------------------------------------------

_COMBINED = re.compile(
    r"\b(?:single|sgl|sgle)\s*(?:/|\bor\b|&|\band\b|\+)\s*(?:double|dbl|twin|twn)\b"
    r"|\b(?:double|dbl|twin|twn)\s*(?:/|\bor\b|&|\band\b|\+)\s*(?:single|sgl|sgle)\b",
    re.I,
)
# A line that names one occupancy on its own ("Double $300") means that
# price is not shared with single.
_SOLO = re.compile(r"\b(?:double|dbl|twin|twn|triple|tpl|quad|quadruple|qdp)\b", re.I)


def _combined_prices(view: SourceView) -> Tuple[Set[float], Set[float]]:
    """Prices written next to a combined single/double label, and prices
    written next to a single-occupancy label of another kind."""
    combined: Set[float] = set()
    solo: Set[float] = set()
    for line in (view.text or "").splitlines():
        prices = source_prices(line)
        if not prices:
            continue
        if _COMBINED.search(line):
            combined |= prices
        elif _SOLO.search(line):
            solo |= prices
    # Table cells whose row or column heading is a combined label.
    if view.cells:
        from .source_cells import contexts
        cells = list(view.cells.values())
        for cell in cells:
            if cell.cancelled:
                continue
            values = source_prices(cell.content) or (
                {float(cell.content.replace(",", ""))}
                if re.fullmatch(r"\d{1,3}(?:,\d{3})+|\d+", cell.content.strip()) else set()
            )
            if not values:
                continue
            left, above = contexts(cell, cells)
            if any(_COMBINED.search(label) for label in left + above):
                combined |= {round(v, 2) for v in values}
    return combined, solo


def fill_combined_single(extraction: ContractExtraction, view: Optional[SourceView]) -> int:
    """When the contract prices a room "Single/Double" (or SGL/DBL,
    Single or Twin...), the single price is the double price. The model
    sometimes leaves single empty; fill it, with a note. Returns rates
    changed."""
    if view is None or not view.text:
        return 0
    combined, solo = _combined_prices(view)
    shared = combined - solo
    if not shared:
        return 0
    changed = 0
    for h in extraction.hotels:
        filled = []
        for r in h.rates:
            if r.sgl is None and r.dbl is not None and round(float(r.dbl), 2) in shared:
                r.sgl = r.dbl
                filled.append(f"{r.room_name} / {r.season_label} / {r.meal_code} = {r.dbl:g}")
        if filled:
            changed += len(filled)
            extraction.notes.append(ExtractionNote(
                category="Other", hotel_name=h.metadata.name,
                note=(f"The contract gives one price for single or double occupancy, so the "
                      f"single price was set to the double price for {len(filled)} rate(s): "
                      f"{_listed(filled)}."),
            ))
    if changed:
        logger.info("single price filled from a Single/Double label: %d", changed)
    return changed


# --------------------------------------------------------------------------
# Taxes and service charges: set up on moonstride's Rules screen
# --------------------------------------------------------------------------

_TAX_WORDS = re.compile(
    r"\b(?:tax(?:es)?|vat|gst|service charge|levy|city fee|tourism fee|tourist fee)\b", re.I)


def is_tax_or_service_charge(s: Supplement) -> bool:
    """A tax or service charge, which moonstride sets up on the Rules
    screen rather than as a supplement."""
    if s.kind in ("tax", "city_fee"):
        return True
    return bool(_TAX_WORDS.search(s.name or ""))


def tax_rule_notes(extraction: ContractExtraction) -> int:
    """One review note per hotel listing its taxes and service charges,
    which are left out of the supplement file. Returns notes added."""
    by_hotel: Dict[str, List[str]] = {}
    for s in extraction.supplements or []:
        if is_tax_or_service_charge(s):
            entry = f"{s.name} ({_cost(s)})"
            if entry not in by_hotel.setdefault(s.hotel_name, []):
                by_hotel[s.hotel_name].append(entry)
    for hotel, items in by_hotel.items():
        extraction.notes.append(ExtractionNote(
            category="Other", hotel_name=hotel,
            note=("Taxes and service charges to set up on the Rules screen (not in the "
                  "supplement file): " + "; ".join(items) + "."),
        ))
    return len(by_hotel)


# --------------------------------------------------------------------------
# Supplier: one contracting company for the whole document
# --------------------------------------------------------------------------

def share_supplier(extraction: ContractExtraction) -> int:
    """In a document covering several hotels, the supplier (the company
    issuing the contract) is the same for all of them. When the model
    named it for some hotels only, and they all agree, fill the rest.
    Returns hotels filled."""
    from collections import Counter
    spellings = Counter(h.metadata.supplier.strip() for h in extraction.hotels
                        if h.metadata.supplier and h.metadata.supplier.strip()
                        and not h.metadata.supplier.startswith("[AI]"))
    if len({_supplier_key(n) for n in spellings}) != 1:
        return 0
    # One spelling for all of them ("PAVILION MANAGEMENT LTD." and
    # "Pavilion Management Ltd." would become two suppliers on import).
    supplier = spellings.most_common(1)[0][0]
    filled = 0
    for h in extraction.hotels:
        if (h.metadata.supplier or "").strip() != supplier:
            h.metadata.supplier = supplier
            filled += 1
    return filled


def _supplier_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()
