"""Which results hold back the import files."""
from __future__ import annotations

import pytest

from app.config import get_settings
from app.extraction.canonical import (
    ContractExtraction, ExtractionNote, HotelExtraction, HotelMetadata,
    MealPlanEntry, Rate, RoomType, Season,
)
from app.services.bundle import review_required


def _x(name="Sea View Hotel", **rate):
    rate = rate or {"dbl": 100.0}
    return ContractExtraction(
        source_filename="c.pdf", is_multi_hotel=False, detected_rate_type="Per Room Per Night",
        hotels=[HotelExtraction(
            metadata=HotelMetadata(name=name, currency="USD"),
            rooms=[RoomType(name="Deluxe")],
            seasons=[Season(label="All", start_date="2026-01-01", end_date="2026-12-31")],
            meal_plans=[MealPlanEntry(code="BB", canonical="Bed and Breakfast")],
            rates=[Rate(room_name="Deluxe", season_label="All", meal_code="BB", **rate)],
            child_policy=[])],
        supplements=[], notes=[])


@pytest.fixture
def strict(monkeypatch):
    monkeypatch.setenv("STRICT_SOURCE_VALIDATION", "true")
    get_settings.cache_clear()
    yield
    monkeypatch.delenv("STRICT_SOURCE_VALIDATION")
    get_settings.cache_clear()


def test_review_notes_do_not_hold_back_import_files():
    x = _x()
    x.notes.append(ExtractionNote(category="Source ambiguity", note="UNVERIFIED SOURCE: check this"))
    assert not review_required(x)


def test_whole_villa_price_is_exported():
    assert not review_required(_x(unit_rate=3950.0))


def test_unnamed_property_holds_back():
    assert review_required(_x(name="Unverified property identity"))


def test_structural_error_holds_back():
    assert review_required(_x(dbl=-5.0))


def test_strict_mode_holds_back_on_any_finding(strict):
    x = _x()
    x.notes.append(ExtractionNote(category="Source ambiguity", note="check this"))
    assert review_required(x)
