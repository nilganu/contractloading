"""moonstride import rules from the Dec 2026 feedback on the PML files."""
from __future__ import annotations

from app.extraction.canonical import (
    ContractExtraction, HotelExtraction, HotelMetadata, MealPlanEntry, Rate,
    RoomType, Season, Supplement,
)
from app.extraction.checks import share_supplier, tax_rule_notes
from app.extraction.moonstride_mapper import build_hotel_rows, build_supplement_rows


def _villa(name, supplier=None, rooms=("4 Bedroom Villa",), **room):
    return HotelExtraction(
        metadata=HotelMetadata(name=name, supplier=supplier, currency="USD"),
        rooms=[RoomType(name=r, **room) for r in rooms],
        seasons=[Season(label="Winter", start_date="2025-01-07", end_date="2025-02-14")],
        meal_plans=[MealPlanEntry(code="RO", canonical="Room only")],
        rates=[Rate(room_name=r, season_label="Winter", meal_code="RO", dbl=3950.0) for r in rooms],
        child_policy=[])


def _x(hotels, supplements=()):
    return ContractExtraction(
        source_filename="c.pdf", is_multi_hotel=len(hotels) > 1,
        detected_rate_type="Per Room Per Night", hotels=list(hotels),
        supplements=list(supplements), notes=[])


def _supp(hotel, name, kind, cost):
    return Supplement(name=name, kind=kind, hotel_name=hotel, charge_type="Per Room Per Night",
                      calculation_method="Standard", traveler_type="Traveller",
                      supplier_cost=cost, customer_price=cost, cost_format="percentage")


def test_hotel_file_columns_follow_moonstride_rules():
    _, rows = build_hotel_rows(_x([_villa("Wind Chime", supplier="PAVILION MANAGEMENT LTD.")]))
    r = rows[0]
    assert r["Hotel Code"] is None                     # 2. generated on import
    assert r["Supplier"] == "PAVILION MANAGEMENT LTD."  # 3.
    assert r["Rate Type"] == "Per Room Per Night (Pax count)"  # 4.
    assert r["Min Adult"] == 1                         # 5.
    assert r["Max Pax"] == 8 and r["Max Adult"] == 8   # 6. two per bedroom
    assert (r["Start Date"], r["End Date"]) == ("07-01-2025", "14-02-2025")  # 7.
    assert r["Rate Plan"] is None                      # 8. DEFAULT rate plan


def test_contract_occupancy_wins_over_defaults():
    _, rows = build_hotel_rows(_x([_villa("Solara", rooms=("5 Bedroom Villa",),
                                          min_adult=2, max_pax=12, max_adult=10)]))
    assert (rows[0]["Min Adult"], rows[0]["Max Pax"], rows[0]["Max Adult"]) == (2, 12, 10)


def test_room_without_bedrooms_gets_no_made_up_maximum():
    _, rows = build_hotel_rows(_x([_villa("Hotel", rooms=("Deluxe Room",))]))
    assert rows[0]["Max Pax"] is None and rows[0]["Min Adult"] == 1


def test_taxes_and_service_charges_not_in_supplement_file():
    x = _x([_villa("Wind Chime")], [
        _supp("Wind Chime", "10% service charge", "other", 10),
        _supp("Wind Chime", "12% government tax", "tax", 12),
        _supp("Wind Chime", "Christmas gala dinner", "gala_dinner", 150),
    ])
    names = [r["Supplement Name"] for r in build_supplement_rows(x)]
    assert names == ["Christmas gala dinner"]
    assert tax_rule_notes(x) == 1
    assert "Rules screen" in x.notes[0].note and "12% government tax (12%)" in x.notes[0].note


def test_supplier_shared_across_hotels_of_one_document():
    x = _x([_villa("CABUYA", supplier="PAVILION MANAGEMENT LTD."), _villa("Solara"), _villa("Milestone")])
    assert share_supplier(x) == 2
    assert {h.metadata.supplier for h in x.hotels} == {"PAVILION MANAGEMENT LTD."}


def test_supplier_not_shared_when_hotels_disagree():
    x = _x([_villa("A", supplier="Company One"), _villa("B", supplier="Company Two"), _villa("C")])
    assert share_supplier(x) == 0 and x.hotels[2].metadata.supplier is None


def test_supplier_spelled_one_way_for_all_hotels():
    x = _x([_villa("A", supplier="PAVILION MANAGEMENT LTD."), _villa("B", supplier="PAVILION MANAGEMENT LTD."),
            _villa("C", supplier="Pavilion Management Ltd."), _villa("D")])
    assert share_supplier(x) == 2
    assert {h.metadata.supplier for h in x.hotels} == {"PAVILION MANAGEMENT LTD."}
