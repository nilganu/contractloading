"""Review-notes workbook shipped in the export ZIP.

Moonstride's import files have no place for the model's notes
(cancellation terms, ambiguities, amounts not found in the source), so
they go into a small separate workbook the reviewer reads before import.
"""
from __future__ import annotations

from pathlib import Path

from .canonical import ContractExtraction

HEADERS = ["Hotel", "Category", "Note"]
# Source ambiguities first: they are the ones that need action.
_ORDER = {"Source ambiguity": 0}


def write_review_notes(extraction: ContractExtraction, dest: Path) -> Path:
    import openpyxl
    from openpyxl.styles import Alignment, Font

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Review notes"
    ws.append(HEADERS)
    for c in ws[1]:
        c.font = Font(bold=True)
    notes = sorted(
        extraction.notes or [],
        key=lambda n: (_ORDER.get(n.category, 1), n.hotel_name or "", n.category),
    )
    for n in notes:
        ws.append([n.hotel_name or "", n.category, n.note])
    if not notes:
        ws.append(["", "", "No notes."])
    ws.column_dimensions["A"].width = 32
    ws.column_dimensions["B"].width = 18
    ws.column_dimensions["C"].width = 110
    for row in ws.iter_rows(min_row=2):
        row[2].alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "A2"
    prices = wb.create_sheet("Base rate review")
    prices.append(["Hotel", "Room or unit", "Bedrooms", "Season", "Start date", "End date",
                   "Meal", "Single", "Double", "Triple", "Quad", "Entire unit",
                   "Unavailable", "Source cell references"])
    for hotel in extraction.hotels:
        seasons = {s.label:s for s in hotel.seasons}
        rooms = {r.name:r for r in hotel.rooms}
        for rate in hotel.rates:
            season = seasons.get(rate.season_label)
            room = rooms.get(rate.room_name)
            prices.append([hotel.metadata.name, rate.room_name, room.bedrooms if room else None,
                           rate.season_label, season.start_date if season else None,
                           season.end_date if season else None, rate.meal_code,
                           rate.sgl, rate.dbl, rate.tpl, rate.qdp, rate.unit_rate,
                           bool(rate.unavailable),
                           "; ".join(f"{ref.field}: {ref.cell_id}" for ref in (rate.source_cells or []))])
    prices.freeze_panes = "A2"
    prices.auto_filter.ref = prices.dimensions
    for cell in prices[1]:
        cell.font = Font(bold=True)
    for name, width in {"A":30,"B":35,"D":35,"E":15,"F":15,"N":60}.items():
        prices.column_dimensions[name].width=width
    policies = wb.create_sheet("Policy source excerpts")
    policies.append(["Category", "Source", "Verbatim candidate excerpt"])
    for clause in extraction.policy_clauses or []:
        policies.append([clause.category, clause.source_ref, clause.quote])
    policies.freeze_panes = "A2"
    for col,width in {"A":25,"B":45,"C":110}.items():
        policies.column_dimensions[col].width=width
    for row in policies.iter_rows():
        row[-1].alignment = Alignment(wrap_text=True, vertical="top")
    # Contract strings are data, not spreadsheet formulas.
    for sheet in wb.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"
    wb.save(dest)
    return dest
