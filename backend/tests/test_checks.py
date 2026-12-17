"""Coverage (source -> result), business rules and shared taxes."""
from __future__ import annotations

from app.extraction.canonical import (
    ContractExtraction, HotelExtraction, HotelMetadata, MealPlanEntry, Rate,
    RoomType, Season, Supplement,
)
from app.extraction.checks import (
    coverage_notes, fill_shared_taxes, rule_notes, source_prices,
)
from app.extraction.reader import SourceView


def _hotel(name, rooms=("5 Bedroom Villa",), seasons=None, prices=None):
    seasons = seasons or [
        Season(label="Low", start_date="2025-01-01", end_date="2025-04-30"),
        Season(label="High", start_date="2025-05-01", end_date="2025-12-31"),
    ]
    prices = prices or {}
    rates = [
        Rate(room_name=r, season_label=s.label, meal_code="RO", dbl=prices[(r, s.label)])
        for r in rooms for s in seasons if prices.get((r, s.label)) is not None
    ]
    return HotelExtraction(
        metadata=HotelMetadata(name=name), rooms=[RoomType(name=r) for r in rooms],
        meal_plans=[MealPlanEntry(code="RO", canonical="Room only")],
        seasons=seasons, rates=rates, child_policy=[],
    )


def _x(hotels, supplements=()):
    return ContractExtraction(
        source_filename="c.pdf", is_multi_hotel=len(hotels) > 1,
        detected_rate_type="Per Room Per Night", hotels=list(hotels),
        supplements=list(supplements), notes=[],
    )


def _tax(hotel, pct=12.0, name="Government tax"):
    return Supplement(
        name=name, kind="tax", hotel_name=hotel, charge_type="Per Room Per Night",
        calculation_method="Standard", traveler_type="Traveller",
        supplier_cost=pct, customer_price=pct, cost_format="percentage",
    )


def test_source_prices_picks_money_not_dates_or_counts():
    text = "Villa 5 BR 07-Jan-25 $ 3,950.00 and 8 ,500.00; 10% service; 2025-2026; 7 nights; EUR 45"
    got = source_prices(text)
    assert {3950.0, 8500.0, 10.0, 45.0} <= got
    assert 2025.0 not in got and 7.0 not in got and 5.0 not in got


def test_coverage_lists_a_price_the_result_never_used():
    h = _hotel("Wind Chime", prices={("5 Bedroom Villa", "Low"): 3950, ("5 Bedroom Villa", "High"): 4450})
    x = _x([h])
    view = SourceView(engine="text", text="Low $3,950.00 High $4,450.00 New Year $8,150.00")
    assert coverage_notes(x, view) == 1
    assert "8,150" in x.notes[0].note


def test_coverage_is_quiet_when_everything_is_used():
    h = _hotel("Wind Chime", prices={("5 Bedroom Villa", "Low"): 3950, ("5 Bedroom Villa", "High"): 4450})
    x = _x([h], supplements=[_tax("Wind Chime", 12.0)])
    view = SourceView(engine="text", text="$3,950.00 $4,450.00 add 12% tax")
    assert coverage_notes(x, view) == 0 and not x.notes


def test_rules_report_missing_price_season_gap_bedroom_order_and_outlier():
    seasons = [
        Season(label="A", start_date="2025-01-01", end_date="2025-01-31"),
        Season(label="B", start_date="2025-02-10", end_date="2025-02-28"),  # gap 1-9 Feb
        Season(label="C", start_date="2025-03-01", end_date="2025-03-31"),
        Season(label="D", start_date="2025-04-01", end_date="2025-04-30"),
    ]
    rooms = ("5 Bedroom Villa", "6 Bedroom Villa")
    prices = {
        ("5 Bedroom Villa", "A"): 7000, ("5 Bedroom Villa", "B"): 7100,
        ("5 Bedroom Villa", "C"): 7200, ("5 Bedroom Villa", "D"): 72000,  # outlier
        ("6 Bedroom Villa", "A"): 8000, ("6 Bedroom Villa", "B"): 6900,  # cheaper than 5BR
        ("6 Bedroom Villa", "C"): 8200,                                 # D missing
    }
    x = _x([_hotel("Dune", rooms=rooms, seasons=seasons, prices=prices)])
    assert rule_notes(x) == 4
    text = " | ".join(n.note for n in x.notes)
    assert "6 Bedroom Villa / D / RO" in text
    assert "2025-02-01 to 2025-02-09" in text
    assert "6 Bedroom Villa 6900 < 5 Bedroom Villa 7100" in text
    assert "72000" in text


def test_rules_quiet_on_a_clean_grid():
    prices = {("5 Bedroom Villa", "Low"): 100, ("5 Bedroom Villa", "High"): 150}
    x = _x([_hotel("Clean", prices=prices)])
    assert rule_notes(x) == 0


def test_shared_tax_copied_to_the_one_hotel_without_it():
    names = ["A", "B", "C", "D", "E"]
    hotels = [_hotel(n, prices={("5 Bedroom Villa", "Low"): 1}) for n in names]
    supps = [_tax(n) for n in names if n != "E"]
    x = _x(hotels, supps)
    assert fill_shared_taxes(x) == 1
    assert any(s.hotel_name == "E" and s.supplier_cost == 12 for s in x.supplements)
    assert any(n.hotel_name == "E" and "copied" in n.note for n in x.notes)


def test_tax_not_copied_when_only_some_hotels_have_it():
    names = ["A", "B", "C", "D", "E"]
    hotels = [_hotel(n) for n in names]
    x = _x(hotels, [_tax("A"), _tax("B")])
    assert fill_shared_taxes(x) == 0


def test_unpriced_hotel_left_out_with_a_note():
    priced = _hotel("Solara", prices={("5 Bedroom Villa", "Low"): 7250})
    empty = HotelExtraction(metadata=HotelMetadata(name="Amazing Grace"), rooms=[], meal_plans=[],
                            seasons=[], rates=[], child_policy=[])
    x = _x([priced, empty], supplements=[_tax("Solara"), _tax("Amazing Grace")])
    from app.extraction.checks import drop_unpriced_hotels
    assert drop_unpriced_hotels(x) == 1
    assert [h.metadata.name for h in x.hotels] == ["Solara"]
    assert [s.hotel_name for s in x.supplements] == ["Solara"]
    assert any(n.hotel_name == "Amazing Grace" and "no prices" in n.note for n in x.notes)


def test_single_filled_from_a_single_double_line():
    from app.extraction.checks import fill_combined_single
    h = _hotel("Village", rooms=("Deluxe Room", "Family Room"),
               prices={("Deluxe Room", "Low"): 280, ("Family Room", "Low"): 500})
    view = SourceView(engine="text", text=(
        "Deluxe Room\nSingle/Double $280Nett $320Nett\nFamily Room\nTriple $500Nett $590Nett\n"))
    x = _x([h])
    assert fill_combined_single(x, view) == 1
    rates = {r.room_name: r for r in x.hotels[0].rates}
    assert rates["Deluxe Room"].sgl == 280
    assert rates["Family Room"].sgl is None  # its price is on a Triple line
    assert any("single or double" in n.note for n in x.notes)


def test_single_not_filled_without_a_combined_label():
    from app.extraction.checks import fill_combined_single
    h = _hotel("Hotel", prices={("5 Bedroom Villa", "Low"): 300})
    x = _x([h])
    assert fill_combined_single(x, SourceView(engine="text", text="Double $300\nSingle $250")) == 0
    assert x.hotels[0].rates[0].sgl is None


def test_single_filled_from_a_single_twin_column_heading():
    from app.extraction.checks import fill_combined_single
    from app.extraction.source_cells import SourceCell
    cells = {
        "h": SourceCell(id="h", group="t", row=0, column=1, content="Single / Twin"),
        "r": SourceCell(id="r", group="t", row=1, column=0, content="Sea Breeze Room"),
        "p": SourceCell(id="p", group="t", row=1, column=1, content="2,100"),
    }
    h = _hotel("Kata", rooms=("Sea Breeze Room",), prices={("Sea Breeze Room", "Low"): 2100})
    x = _x([h])
    assert fill_combined_single(x, SourceView(engine="t", text="x", cells=cells)) == 1
    assert x.hotels[0].rates[0].sgl == 2100
