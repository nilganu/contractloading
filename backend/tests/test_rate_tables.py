"""Synthetic layout tests: no supplier-specific text or source documents."""
from pathlib import Path
from unittest.mock import patch
import zipfile

import pytest

from app.config import get_settings
from app.extraction.canonical import (
    ContractExtraction, HotelExtraction, HotelMetadata, MealPlanEntry, RoomType,
    Rate, Season, AmountSource,
)
from app.extraction.rate_tables import discover_matrices, reconcile_rate_tables, review_draft
from app.extraction.reader import SourceView
from app.extraction.source_cells import SourceCell
from app.extraction.moonstride_mapper import map_extraction
from app.extraction.cleanup import expand_season_ranges, close_season_boundaries
from app.services.bundle import build_bundle, friendly_error


def view(*tables, offset=0):
    cells={}
    for t,table in enumerate(tables):
        for row,col,content,*span in table:
            ident=f"table{t}!{row}:{col}"
            cells[ident]=SourceCell(id=ident,group=f"table{t}",row=row+offset,column=col+offset,
                content=str(content),row_span=span[0] if span else 1,column_span=span[1] if span else 1)
    return SourceView(engine="test",text="",cells=cells)


def model(rooms):
    return ContractExtraction(source_filename="arbitrary.pdf",is_multi_hotel=False,
        detected_rate_type="Per Person Per Night",hotels=[HotelExtraction(
            metadata=HotelMetadata(name="Example Property"),rooms=[RoomType(name=r) for r in rooms],
            seasons=[Season(label="Old",start_date="2026-01-01",end_date="2026-02-01")],
            meal_plans=[MealPlanEntry(code="BB",canonical="Bed and Breakfast")],
            rates=[Rate(room_name=rooms[0],season_label="Old",meal_code="BB",sgl=999)],
            child_policy=[])],supplements=[],notes=[])


def test_explicit_occupancy_grid_at_offset():
    v=view([(0,0,"Room type"),(0,1,"Occupancy"),(0,2,"01Jan26 - 20Jan26"),
        (0,3,"01Feb26 - 20Feb26"),(1,0,"Garden Suite",2,1),(1,1,"1 Pax"),
        (1,2,"$175"),(1,3,"$250"),(2,1,"2 Pax"),(2,2,"$115"),(2,3,"$145")],offset=7)
    matrices,issues=discover_matrices(v,"BB")
    assert not issues and len(matrices)==1
    assert [(r.sgl,r.dbl) for r in matrices[0].rates.values()]==[(175,115),(250,145)]
    e=model(["Garden Suite"])
    assert reconcile_rate_tables(e,v)
    assert e.hotels[0].previous_rates[0].sgl==999
    assert e.hotels[0].rates[0].source_cells[0].cell_id=="table0!1:2"
    assert any(n.category=="Source ambiguity" for n in e.notes)


def test_board_matrix_disjoint_seasons_and_no_invented_single():
    v=view([(0,0,"Period"),(0,1,"Room Type"),(0,2,"Standard for Single"),
        (0,3,"Standard"),(0,4,"Deluxe"),(1,1,"Prices per person per day - minimum occupancy 2 pax"),
        (2,0,"01.01.2026 - 20.01.2026"),(2,1,"BB"),(2,2,"80"),(2,3,"40"),(2,4,"60"),
        (3,0,"01.03.2026 - 25.03.2026"),(3,1,"HB"),(3,2,"90"),(3,3,"50"),(3,4,"70")],
        [(0,0,"01/01-20/01 & 01/03-25/03")])
    matrices,issues=discover_matrices(v)
    assert not issues and len(matrices)==1
    m=matrices[0]
    assert len(m.seasons)==2 and len(m.rates)==8
    assert all(r.sgl is None for r in m.rates.values() if r.room_name=="Deluxe")
    assert {r.dbl for r in m.rates.values() if r.room_name=="Deluxe"}=={60,70}


def test_labeled_period_legend_and_row_occupancies():
    v=view([(0,0,"Periods"),(1,2,"X",1,2),(1,4,"Y",1,2),
        (2,2,"01/01/2026"),(2,3,"20/01/2026"),(2,4,"21/01/2026"),(2,5,"31/01/2026"),
        (3,2,"01/03/2026"),(3,3,"31/03/2026")],
        [(0,0,"SGL Garden"),(0,2,"$150"),(0,3,"$180"),(1,0,"DBL Garden"),
         (1,2,"$90"),(1,3,"$120")])
    ms,issues=discover_matrices(v,"BB")
    assert not issues and len(ms)==1
    assert len(ms[0].seasons)==3
    assert [(r.sgl,r.dbl) for r in ms[0].rates.values()]==[(150,90),(150,90),(180,120)]


def test_bedrooms_not_pax_and_merged_unavailable():
    v=view([(0,0,"Villa",3,1),(0,1,"BR",3,1),(0,2,"01-Jan-26"),(0,3,"01-Feb"),(0,4,"01-Mar"),
        (1,2,"31-Jan"),(1,3,"28-Feb"),(1,4,"31-Mar-26"),(2,2,"A"),(2,3,"B"),(2,4,"C"),
        (3,0,"Ocean House",2,1),(3,1,"3 NA NA",1,3),(3,4,"$3,000",2,1),
        (4,1,"4"),(4,2,"$4,000"),(4,3,"$4,500")])
    ms,issues=discover_matrices(v)
    assert not issues and len(ms)==1
    m=ms[0]
    assert len(m.rooms)==2
    assert all(r.max_pax is None for r in m.rooms.values())
    assert {r.bedrooms for r in m.rooms.values()}=={3,4}
    assert sum(r.unavailable is True for r in m.rates.values())==2
    assert sum(r.unit_rate==3000 for r in m.rates.values())==2
    draft=review_draft("random.pdf",v)
    # NA rows stay out.
    mapped=map_extraction(draft)
    # A whole-villa price sits in the column for the villa's maximum guests.
    prices=sorted((k, v) for r in mapped.hotel_rows for k, v in r.items()
                  if k.endswith(" Pax") and k[0].isdigit() and v is not None)
    assert sorted(v for _, v in prices)==[3000,3000,4000,4500]
    assert {k for k, _ in prices} <= {"6 Pax", "8 Pax"}
    assert draft.hotels[0].rates[0].dbl is None  # the canonical result is unchanged


def test_missing_price_and_ambiguous_table_not_reconstructed():
    v=view([(0,0,"Room"),(0,1,"Occupancy"),(0,2,"01Jan26 - 20Jan26"),
        (0,3,"01Feb26 - 20Feb26"),(1,0,"Suite"),(1,1,"1 Pax"),(1,2,"120")])
    ms,issues=discover_matrices(v)
    assert not ms and issues
    e=model(["Suite"])
    assert not reconcile_rate_tables(e,v)
    assert e.hotels[0].rates[0].sgl==999


def test_unrelated_rates_not_assigned_to_other_property():
    v=view([(0,0,"Room type"),(0,1,"Occupancy"),(0,2,"01Jan26 - 20Jan26"),
        (1,0,"Another room"),(1,1,"2"),(1,2,"120")])
    e=model(["Suite"])
    assert not reconcile_rate_tables(e,v)
    assert e.hotels[0].rates[0].sgl==999


def test_structural_draft_blocks_even_legacy_mode(tmp_path):
    v=view([(0,0,"Room type"),(0,1,"Occupancy"),(0,2,"01Jan26 - 20Jan26"),
        (1,0,"Suite"),(1,1,"2"),(1,2,"120")])
    e=model(["Suite"])
    assert reconcile_rate_tables(e,v)
    with patch("app.services.bundle.orchestrate_extraction",return_value=e), patch.object(get_settings(),"strict_source_validation",False):
        out=build_bundle(Path("arbitrary.pdf"),"arbitrary.pdf",tmp_path)
    with zipfile.ZipFile(out) as z:
        assert "REVIEW-REQUIRED.txt" in z.namelist()
        assert not any(n.endswith("-moonstride.xlsx") for n in z.namelist())
        import openpyxl,io
        wb=openpyxl.load_workbook(io.BytesIO(z.read("arbitrary-review-notes.xlsx")))
        assert wb["Base rate review"].max_row==2


def test_credit_balance_error_not_transient():
    assert friendly_error(RuntimeError("credit_balance_exhausted")).status_code==402


def test_expansion_refers_to_real_additional_dates_and_strict_preserves_overlap():
    from app.extraction.canonical import DateRange
    e=model(["Suite"])
    s=e.hotels[0].seasons[0]
    s.additional_ranges=[DateRange(start_date="2026-02-01",end_date="2026-03-01")]
    s.source_cells=[AmountSource(field="start_date",cell_id="A"),
                    AmountSource(field="additional_ranges.0.start_date",cell_id="B"),
                    AmountSource(field="additional_ranges.0.end_date",cell_id="C")]
    assert expand_season_ranges(e)==1
    assert {r.field:r.cell_id for r in e.hotels[0].seasons[1].source_cells}=={"start_date":"B","end_date":"C"}
    with patch.object(get_settings(),"strict_source_validation",True):
        assert close_season_boundaries(e)==0
    assert s.end_date=="2026-02-01"


def test_reenumeration_detects_missing_extra_and_swapped_price_even_when_number_exists():
    from app.extraction.rate_tables import matrix_audit
    v=view([(0,0,"Room"),(0,1,"Occupancy"),(0,2,"01Jan26 - 20Jan26"),
        (0,3,"01Feb26 - 20Feb26"),(1,0,"Suite"),(1,1,"2"),(1,2,"120"),(1,3,"140")])
    e=model(["Suite"])
    assert reconcile_rate_tables(e,v)
    h=e.hotels[0]
    valid,issues=matrix_audit(h,v)
    assert len(valid)==2 and not issues
    h.rates[0].dbl=140
    h.rates[0].sgl=120
    h.rates.pop()
    valid,issues=matrix_audit(h,v)
    assert not valid
    assert any("missing" in i for i in issues)
    assert any("extra" in i for i in issues)
    assert any("conflicting" in i for i in issues)


def test_shared_page_villa_outline_does_not_duplicate_inventory():
    from app.extraction.rate_tables import consolidate_shared_source
    v=view([(0,0,"Villa",3,1),(0,1,"Bedrooms",3,1),(0,2,"01-Jan-26"),
        (1,2,"31-Jan-26"),(2,2,"Winter"),(3,0,"Ocean House"),(3,1,"3"),(3,2,"$1500"),
        (4,0,"Hill House"),(4,1,"4"),(4,2,"$2500")])
    e=model(["Ocean House","Hill House"])
    assert reconcile_rate_tables(e,v)
    other=model(["Ocean House"]).hotels[0]
    other.metadata.name="Ocean House"
    e.hotels.append(other)
    assert not consolidate_shared_source(e,v,identical_page_scope=False)
    assert consolidate_shared_source(e,v,identical_page_scope=True)
    assert len(e.hotels)==1
    assert len(e.hotels[0].rates)==2
    assert len(e.unassigned_hotels)==1
    assert e.unassigned_hotels[0].rates[0].sgl==999


def test_villa_collection_keeps_each_villa_as_a_property():
    """One shared table, one block of bedroom rows per villa, and the AI
    named each villa as its own property: they are real, keep them all."""
    from app.extraction.rate_tables import consolidate_shared_source
    v=view([(0,0,"Villa",3,1),(0,1,"Bedrooms",3,1),(0,2,"01-Jan-26"),
        (1,2,"31-Jan-26"),(2,2,"Winter"),(3,0,"Ocean House"),(3,1,"3"),(3,2,"$1500"),
        (4,0,"Hill House"),(4,1,"4"),(4,2,"$2500")])
    e=model(["3 Bedroom Villa"])
    e.hotels[0].metadata.name="Ocean House"
    hill=model(["4 Bedroom Villa"]).hotels[0]
    hill.metadata.name="Hill House"
    e.hotels.append(hill)
    assert not consolidate_shared_source(e,v,identical_page_scope=True)
    assert [h.metadata.name for h in e.hotels]==["Ocean House","Hill House"]
    assert not e.unassigned_hotels
