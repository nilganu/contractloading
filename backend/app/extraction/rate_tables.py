"""Conservative, source-addressed rate matrix discovery.

Strategies describe *layouts*, never suppliers or filenames. An ambiguous
layout is not a match. Source-derived drafts are review-only until remaining
contract semantics (currency, rate basis, restrictions, scopes) are verified.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
import re
from typing import Optional

from .canonical import (
    AmountSource, ContractExtraction, ExtractionNote, HotelExtraction,
    HotelMetadata, MealPlanEntry, Rate, RoomType, Season,
)
from .reader import SourceView
from .source_cells import SourceCell, norm

BASE_FIELDS = ("sgl", "dbl", "tpl", "qdp", "unit_rate")
MEALS = {"BB": "Bed and Breakfast", "HB": "Half board", "FB": "Full board",
         "AI": "All inclusive", "RO": "Room only", "EP": "Room only"}
OCCUPANCY = {"sgl": "sgl", "single": "sgl", "dbl": "dbl", "double": "dbl",
             "tpl": "tpl", "triple": "tpl", "qdp": "qdp", "quad": "qdp"}
NA = {"na", "n/a", "not available", "unavailable"}


class AmbiguousTable(ValueError):
    pass


class Grid:
    def __init__(self, cells):
        self.cells = list(cells)
        self.rows = sorted({c.row for c in self.cells})
        self.cols = sorted({c.column for c in self.cells})
        self.index = defaultdict(list)
        for cell in self.cells:
            if not cell.cancelled and cell.content.strip():
                for row in range(cell.row, cell.row + cell.row_span):
                    for col in range(cell.column, cell.column + cell.column_span):
                        self.index[row, col].append(cell)

    def get(self, r, c):
        cells = self.index[r, c]
        if len(cells) > 1:
            raise AmbiguousTable("overlapping source cells")
        return cells[0] if cells else None

    def t(self, r, c):
        cell = self.get(r, c)
        return cell.content.strip() if cell else ""

    def row(self, r):
        return sorted([c for c in self.cells if c.row == r and not c.cancelled and c.content.strip()],
                      key=lambda c: c.column)


@dataclass
class Matrix:
    layout: str
    rooms: dict[str, RoomType] = field(default_factory=dict)
    seasons: dict[str, Season] = field(default_factory=dict)
    rates: dict[tuple[str, str, str], Rate] = field(default_factory=dict)
    meals: dict[str, MealPlanEntry] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    rate_type: Optional[str] = None

    def season(self, start, end, start_cell, end_cell, label=None, min_stay=None, min_cell=None):
        if start > end:
            raise AmbiguousTable("reversed dates")
        key = f"{start} – {end}" if not label else f"{label}: {start} – {end}"
        refs = [AmountSource(field="start_date", cell_id=start_cell.id),
                AmountSource(field="end_date", cell_id=end_cell.id)]
        if min_cell:
            refs.append(AmountSource(field="min_stay", cell_id=min_cell.id))
        self.seasons[key] = Season(label=key, start_date=start, end_date=end,
                                   source_cells=refs, min_stay=min_stay)
        return key

    def rate(self, room, season, meal, fld, cell, explicit_na=False):
        if cell is None:
            raise AmbiguousTable("missing price cell")
        key = (room, season, meal)
        rate = self.rates.setdefault(key, Rate(room_name=room, season_label=season,
                                               meal_code=meal, source_cells=[]))
        if explicit_na or cell.content.strip().casefold() in NA:
            if fld != "unit_rate":
                # An unavailable occupancy isn't a statement about the whole room.
                # It is preserved as a review finding; never turn it into zero.
                self.notes.append(f"Unavailable occupancy {room} / {season} / {fld}: {cell.id}.")
                return
            if any(getattr(rate, f) is not None for f in BASE_FIELDS):
                raise AmbiguousTable("conflicting unavailable and priced cell")
            rate.unavailable = True
            rate.source_cells.append(AmountSource(field="unavailable", cell_id=cell.id))
            return
        value = cell.amount()
        if value is None or not value.is_finite() or value < 0:
            raise AmbiguousTable("non-numeric or ambiguous price")
        if rate.unavailable or getattr(rate, fld) is not None:
            raise AmbiguousTable("duplicate or conflicting rate coordinate")
        setattr(rate, fld, float(value))
        rate.source_cells.append(AmountSource(field=fld, cell_id=cell.id))

    def meal(self, code):
        self.meals[code] = MealPlanEntry(code=code, canonical=MEALS.get(code, "Other"))


def _date(raw, *, day_first=None, year=None):
    raw = raw.strip()
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError:
        pass
    m = re.fullmatch(r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})", raw)
    if m:
        a, b, y = map(int, m.groups())
        if day_first is None:
            if a <= 12 and b <= 12 and a != b:
                raise AmbiguousTable("ambiguous numeric date order")
            if a <= 12 < b:
                a, b = b, a
        elif day_first is False:
            a, b = b, a
        try:
            return date(y, b, a).isoformat()
        except ValueError as exc:
            raise AmbiguousTable("invalid date") from exc
    m = re.fullmatch(r"(\d{1,2})[ -]?([A-Za-z]{3,9})(?:[ -]?(\d{2}|\d{4}))?", raw)
    if m:
        day, month, y = m.groups()
        if y is None and year is None:
            raise AmbiguousTable("missing date year")
        y = int(y) if y else year
        if y < 100:
            y += 2000
        for fmt in ("%d%b%Y", "%d%B%Y"):
            try:
                return datetime.strptime(f"{day}{month}{y}", fmt).date().isoformat()
            except ValueError:
                pass
    raise AmbiguousTable("unrecognized date")


def _day_first(values):
    # Establish a single date convention from all numeric tokens, not locale
    # guessed from a property name. Contradicting conventions fail closed.
    pairs = [(int(a), int(b)) for v in values for a, b in
             re.findall(r"(?<!\d)(\d{1,2})[./](\d{1,2})[./]\d{4}(?!\d)", v)]
    if any(a > 12 for a, b in pairs) and any(b > 12 for a, b in pairs):
        raise AmbiguousTable("mixed date order")
    if any(a > 12 for a,b in pairs):
        return True
    if any(b > 12 for a,b in pairs):
        return False
    return None


def _range(raw, day_first=None):
    # A date span with both endpoints printed. The separator may touch the dates.
    m = re.fullmatch(r"\s*(\d{1,2}[./]\d{1,2}[./]\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}[ -]?[A-Za-z]{3,9}[ -]?\d{2,4})\s*[-–—]\s*(\d{1,2}[./]\d{1,2}[./]\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}[ -]?[A-Za-z]{3,9}[ -]?\d{2,4})\s*", raw)
    if not m:
        raise AmbiguousTable("not a complete date range")
    return tuple(_date(v, day_first=day_first) for v in m.groups())


def _room_key(name):
    return re.sub(r"\broom\b", "", norm(name)).strip()


def _period_groups(grids, periods):
    """Cross-check shared disjoint periods using an independent header cell
    containing both printed day/month spans. Otherwise do not propagate prices."""
    result = {}
    for _, _, (start, end) in periods:
        result[start, end] = {(start, end)}
    for grid in grids:
        for c in grid.cells:
            if c.cancelled or "&" not in c.content:
                continue
            spans = re.findall(r"(\d{1,2})[./](\d{1,2})\s*[-–]\s*(\d{1,2})[./](\d{1,2})(?![./]\d)", c.content)
            found = set()
            for d1, m1, d2, m2 in spans:
                matching = [(a,b) for a,b in result if (int(a[8:]),int(a[5:7]),int(b[8:]),int(b[5:7])) == tuple(map(int,(d1,m1,d2,m2)))]
                if len(matching) == 1:
                    found.add(matching[0])
            if len(found) >= 2:
                for k in found:
                    result[k] = found
    return result


def _board_rows(grid, grids):
    # Date periods down the left, board codes down the next column, room
    # categories across the top, explicit single-use column and base occupancy.
    for header in grid.rows[:12]:
        if norm(grid.t(header, 0)) not in {"period", "periods", "date range", "dates", "season"} or norm(grid.t(header, 1)) not in {"room type", "room category", "room"}:
            continue
        room_cols = [c for c in grid.row(header) if c.column >= 2]
        if not room_cols:
            continue
        preamble = " ".join(c.content for c in grid.cells if header < c.row <= header + 3)
        if not re.search(r"minimum occupancy\s*2\s*(?:pax|adults|persons)", preamble, re.I):
            continue
        matrix = Matrix("period/board rows × room columns", rate_type="Per Person Per Day" if "per person per day" in norm(preamble) else None)
        columns = {}
        for c in room_cols:
            m = re.fullmatch(r"(.+?)\s+for\s+single(?:\s+use)?", c.content.strip(), re.I)
            room = m.group(1) if m else c.content.strip()
            key = _room_key(room)
            existing = next((x for x in matrix.rooms if _room_key(x) == key), None)
            room = existing or room
            matrix.rooms.setdefault(room, RoomType(name=room, min_adult=2))
            columns[c.column] = (room, "sgl" if m else "dbl")
            if m:
                matrix.rooms[room].min_adult = 1
        day_first = _day_first([c.content for c in grid.cells])
        periods = []
        for row in grid.rows:
            if row <= header:
                continue
            meal = grid.t(row, 1).upper()
            if meal not in MEALS:
                continue
            cell = grid.get(row, 0)
            if not cell:
                raise AmbiguousTable("board rate without period")
            pair = _range(cell.content, day_first)
            periods.append((row, cell, pair))
        if not periods:
            continue
        sharing = _period_groups(grids, periods)
        date_cells = {pair: cell for _, cell, pair in periods}
        for row, cell, pair in periods:
            meal = grid.t(row, 1).upper()
            matrix.meal(meal)
            for start,end in sorted(sharing[pair]):
                dc = date_cells[start,end]
                season = matrix.season(start,end,dc,dc)
                for col, (room, fld) in columns.items():
                    matrix.rate(room, season, meal, fld, grid.get(row,col))
        if len(matrix.rates) != len(matrix.rooms)*len(matrix.seasons)*len(matrix.meals):
            raise AmbiguousTable("incomplete room/period/board matrix")
        if any(len(v)>1 for v in sharing.values()):
            matrix.notes.append("Disjoint dates share board prices according to an independent grouped-period header; confirm the visual layout.")
        return matrix


def _occupancy_rows(grid, grids, default_meal):
    # Separate date legend with lettered period headers and two date columns;
    # a price table with explicit SGL/DBL/etc. row prefixes.
    rows = []
    for r in grid.rows:
        row = grid.row(r)
        if not row:
            continue
        match = re.fullmatch(r"(sgl|dbl|tpl|qdp|single|double|triple|quad)\s+(.+)", row[0].content.strip(), re.I)
        if match:
            prices = [c for c in row[1:] if c.amount() is not None and
                      re.search(r"[$€£]|\b(?:USD|EUR|GBP)\b", c.content, re.I)]
            if prices:
                rows.append((match.group(2), OCCUPANCY[match.group(1).lower()], prices))
    if len(rows)<2:
        return None
    legends = []
    for other in grids:
        for r in other.rows[:10]:
            periods = [c for c in other.row(r) if re.fullmatch(r"[A-Z]", c.content.strip()) and c.column_span == 2]
            if not periods:
                continue
            active = []
            day_first = _day_first([c.content for c in other.cells])
            for c in periods:
                ranges = []
                for rr in other.rows:
                    if rr <= r:
                        continue
                    a,b = other.get(rr,c.column), other.get(rr,c.column+1)
                    if a is None or b is None or a.id == b.id:
                        continue
                    try:
                        start,end = _date(a.content, day_first=day_first),_date(b.content, day_first=day_first)
                    except AmbiguousTable:
                        continue
                    ranges.append((start,end,a,b))
                if ranges:
                    active.append((c.content.strip(), ranges))
            if active and len(active)==len(rows[0][2]):
                legends.append(active)
    if len(legends)!=1:
        return None
    legend=legends[0]
    if any(len(prices)!=len(legend) for _,_,prices in rows):
        raise AmbiguousTable("inconsistent number of period prices")
    if len({tuple(c.column for c in prices) for _,_,prices in rows}) != 1:
        raise AmbiguousTable("inconsistent price columns")
    matrix=Matrix("occupancy rows × separate period legend")
    matrix.notes.append("Price columns are aligned to the unique active period legend by column order; confirm the original header alignment.")
    matrix.meal(default_meal)
    for room,fld,prices in rows:
        matrix.rooms.setdefault(room,RoomType(name=room))
        for (label,ranges),cell in zip(legend,prices):
            for start,end,a,b in ranges:
                season=matrix.season(start,end,a,b,label)
                matrix.rate(room,season,default_meal,fld,cell)
    return matrix


def _unit_rows(grid, default_meal):
    # Unit rows with a bedroom count or maximum occupancy axis. Neither is
    # an occupancy-price column. Keep literal prices in a separate field.
    for r in grid.rows[:12]:
        a,b=norm(grid.t(r,0)),norm(grid.t(r,1))
        bedrooms = a in {"villa","villas","room","room type","accommodation","unit"} and b in {"br","bedrooms","bedroom","bedroom count"}
        capacity = a in {"hotel categories","room categories","room category","room type","room types","accommodation","unit"} and b in {"max occupancy","maximum occupancy","max pax","max guests"}
        if not bedrooms and not capacity:
            continue
        matrix=Matrix("unit variants × date columns")
        matrix.meal(default_meal)
        columns=[]
        data_start=r+1
        if bedrooms:
            header=grid.row(r)
            explicit_years=re.findall(r"\b\d{1,2}[ -][A-Za-z]+[ -](\d{2,4})\b"," ".join(c.content for c in grid.cells if r<=c.row<=r+1))
            if not explicit_years:
                raise AmbiguousTable("date headers lack year anchors")
            year=int(explicit_years[0]); year+=2000 if year<100 else 0
            previous=None
            for c in header:
                if c.column<2:
                    continue
                end_cell=grid.get(r+1,c.column)
                if end_cell is None:
                    raise AmbiguousTable("missing end date")
                start=_date(c.content,year=year)
                if previous and start<previous:
                    year+=1
                    start=_date(c.content,year=year)
                end=_date(end_cell.content,year=year)
                if end<start:
                    end=_date(end_cell.content,year=year+1)
                if end<start or (previous and start<previous):
                    raise AmbiguousTable("non-monotonic date headers")
                previous=start
                label=grid.t(r+2,c.column)
                columns.append((c.column,start,end,c,end_cell,label))
            data_start=r+3
            matrix.notes.append("Date years omitted in some columns; inferred only from ordered year anchors. Confirm year and shared boundary-day convention.")
        else:
            day_first=_day_first([c.content for c in grid.row(r)])
            for c in grid.row(r):
                if c.column<2:
                    continue
                try:
                    start,end=_range(c.content,day_first)
                except AmbiguousTable:
                    continue
                columns.append((c.column,start,end,c,c,None))
        if not columns:
            continue
        for row in grid.rows:
            if row<data_start:
                continue
            name=grid.t(row,0)
            if norm(name) in {"minimum stay","min stay","minimum nights","mlos"}:
                for col,start,end,s,e,label in columns:
                    cell=grid.get(row,col)
                    m=re.fullmatch(r"(\d+)\s*(?:nights?|days?)?",cell.content.strip(),re.I) if cell else None
                    if m:
                        matrix.seasons[matrix.season(start,end,s,e,label,int(m.group(1)),cell)].min_stay=int(m.group(1))
                continue
            bcell=grid.get(row,1)
            if not name or not bcell:
                continue
            m=re.fullmatch(r"(\d+)((?:\s+N/?A)*)",bcell.content.strip(),re.I)
            if not m:
                if any(grid.get(row,col) and grid.get(row,col).amount() is not None for col,*_ in columns):
                    raise AmbiguousTable("priced row lacks explicit bedroom/capacity count")
                continue
            n=int(m.group(1))
            if n<=0:
                raise AmbiguousTable("invalid unit count")
            room=f"{name} ({n} bedrooms)" if bedrooms else name
            if room in matrix.rooms:
                raise AmbiguousTable("duplicate unit identity")
            matrix.rooms[room]=RoomType(name=room,bedrooms=n if bedrooms else None,max_pax=n if capacity else None)
            for col,start,end,s,e,label in columns:
                key=matrix.season(start,end,s,e,label)
                cell=grid.get(row,col)
                # OCR occasionally merges a count and consecutive NA flags.
                # Split only when the exact flag count equals the merged span.
                merged_na=bool(cell and cell.id==bcell.id and bedrooms and
                    bcell.column_span==1+len(re.findall(r"N/?A",m.group(2),re.I)) and m.group(2))
                matrix.rate(room,key,default_meal,"unit_rate",cell,merged_na)
        if matrix.rooms and matrix.rates:
            matrix.notes.append("Unit-level prices preserved literally; Moonstride occupancy import mapping is not established.")
            return matrix


def _direct_date_matrix(grid, default_meal):
    """Common row-oriented tables: room + explicit occupancy × dated columns.
    Room-only prices are accepted only with an explicit whole-unit price basis.
    Neither room category nor maximum guests is an occupancy-price signal.
    """
    for h in grid.rows[:30]:
        for rc in grid.row(h):
            if norm(rc.content) not in {"room", "room type", "room category", "room name",
                                         "accommodation", "unit", "room categories"}:
                continue
            col=rc.column
            occ_col=col+1
            explicit_occ=norm(grid.t(h,occ_col)) in {"occupancy","pax","adult count","adults","occupancy type"}
            header_text=" ".join(c.content for c in grid.cells if c.row<=h)
            whole_unit=bool(re.search(r"(?:per room|per unit|per villa)\s+per\s+(?:night|day|stay)|(?:nightly|daily)\s+(?:room|unit)\s+rate",header_text,re.I))
            if not explicit_occ and not whole_unit:
                continue
            columns=[]
            raw_headers=[c for c in grid.row(h) if c.column>col+(1 if explicit_occ else 0)]
            dfirst=_day_first([c.content for c in raw_headers])
            for c in raw_headers:
                try:
                    start,end=_range(c.content,dfirst)
                except AmbiguousTable:
                    continue
                columns.append((c.column,start,end,c))
            if not columns:
                continue
            m=Matrix("explicit occupancy/whole-unit rows × full date columns")
            m.meal(default_meal)
            for r in grid.rows:
                if r<=h:
                    continue
                room=grid.t(r,col)
                if not room:
                    continue
                if norm(room) in {"total","subtotal","tax","supplement","minimum stay","notes"}:
                    break
                if explicit_occ:
                    raw=norm(grid.t(r,occ_col))
                    fld=OCCUPANCY.get(raw) or {"1":"sgl","2":"dbl","3":"tpl","4":"qdp","1 pax":"sgl","2 pax":"dbl","3 pax":"tpl","4 pax":"qdp"}.get(raw)
                    if not fld:
                        if any(grid.get(r,c) and grid.get(r,c).amount() is not None for c,*_ in columns):
                            raise AmbiguousTable("priced row with unrecognized occupancy")
                        break
                else:
                    fld="unit_rate"
                if not any(grid.get(r,c) for c,*_ in columns):
                    break
                m.rooms.setdefault(room,RoomType(name=room))
                for c,start,end,cell in columns:
                    season=m.season(start,end,cell,cell)
                    m.rate(room,season,default_meal,fld,grid.get(r,c))
            if m.rates:
                return m



def discover_matrices(view: Optional[SourceView], default_meal="UNSPECIFIED"):
    if not view or not view.cells:
        return [], []
    groups=defaultdict(list)
    for c in view.cells.values():
        groups[c.group].append(c)
    grids=[]
    for cells in groups.values():
        # Normalize the origin while retaining exact source cell IDs.
        first_row=min(c.row for c in cells)
        first_col=min(c.column for c in cells)
        grids.append(Grid(replace(c,row=c.row-first_row,column=c.column-first_col) for c in cells))
    matrices,issues=[],[]
    for grid in grids:
        try:
            matrix=(_board_rows(grid,grids) or _unit_rows(grid,default_meal)
                    or _direct_date_matrix(grid,default_meal) or _occupancy_rows(grid,grids,default_meal))
            if matrix:
                matrices.append(matrix)
        except AmbiguousTable as exc:
            issues.append(f"Rate table {grid.cells[0].group}: {exc}.")
    return matrices,issues


def _base_room(name):
    return _room_key(re.sub(r"\s*\(\d+ bedrooms\)$", "", name, flags=re.I))


def reconcile_rate_tables(extraction: ContractExtraction, view: Optional[SourceView]) -> bool:
    """Replace a model matrix only when uniquely matched by its room set.
    Return True if a structural matrix was applied. Always retain review gates.
    """
    meals={p.code for h in extraction.hotels for p in h.meal_plans}
    default=next(iter(meals)) if len(meals)==1 else "UNSPECIFIED"
    matrices,issues=discover_matrices(view,default)
    for why in issues:
        extraction.notes.append(ExtractionNote(category="Source ambiguity",note=why))
    if not matrices:
        from ..config import get_settings
        if get_settings().strict_source_validation:
            extraction.notes.append(ExtractionNote(category="Source ambiguity",note="No independently enumerable base-rate table was recognized. Source completeness requires manual verification."))
        return False
    assignments=[]
    for matrix in matrices:
        source_names={_base_room(x) for x in matrix.rooms}
        targets=[h for h in extraction.hotels if source_names & {_base_room(r.name) for r in h.rooms}]
        if len(targets)!=1 or len(source_names & {_base_room(r.name) for r in targets[0].rooms}) < max(1,len(source_names)//2):
            extraction.notes.append(ExtractionNote(category="Source ambiguity",note="A structured source rate table could not be uniquely associated with a hotel; no automatic correction applied."))
            continue
        assignments.append((matrix,targets[0]))
    applied=False
    for matrix,hotel in assignments:
        if sum(h is hotel for _,h in assignments)!=1:
            extraction.notes.append(ExtractionNote(category="Source ambiguity",hotel_name=hotel.metadata.name,note="Multiple rate tables match this hotel; automatic replacement would risk discarding another tariff."))
            continue
        old_rooms={_base_room(r.name):r for r in hotel.rooms if r.bedrooms is None}
        # Preserve exact room metadata only where identity is unique; bedrooms
        # remain distinct, and never inherit an assumed pax count.
        new_rooms=[]
        renames={}
        for room in matrix.rooms.values():
            previous=old_rooms.get(_base_room(room.name))
            if previous and room.bedrooms is None:
                renames[room.name]=previous.name
                new_rooms.append(previous.model_copy(update={"min_adult":room.min_adult if room.min_adult is not None else previous.min_adult,"max_pax":room.max_pax if room.max_pax is not None else previous.max_pax}))
            else:
                new_rooms.append(room)
        for rate in matrix.rates.values():
            rate.room_name=renames.get(rate.room_name,rate.room_name)
        # Preserve original model rates in a separate audit field, not in the
        # export matrix. Review all linked policies after structural changes.
        hotel.previous_rates=hotel.rates
        hotel.previous_seasons=hotel.seasons
        hotel.previous_rooms=hotel.rooms
        old_seasons={(s.start_date,s.end_date):s for s in hotel.seasons}
        new_seasons=[]
        for s in matrix.seasons.values():
            old=old_seasons.get((s.start_date,s.end_date))
            if old:
                # Keep restrictions as review-only information from the model.
                if s.min_stay is None:
                    s.min_stay=old.min_stay
                s.release_period=old.release_period
            new_seasons.append(s)
        hotel.rooms=new_rooms
        hotel.seasons=new_seasons
        hotel.rates=list(matrix.rates.values())
        hotel.meal_plans=[next((p for p in hotel.meal_plans if p.code==meal.code),meal) for meal in matrix.meals.values()]
        # Rate basis is explicit only in some layouts; do not change global
        # metadata for a multi-property contract based on one table.
        if matrix.rate_type and len(extraction.hotels)==1:
            extraction.detected_rate_type=matrix.rate_type
        priced=sum(getattr(r,f) is not None for r in hotel.rates for f in BASE_FIELDS)
        extraction.notes.append(ExtractionNote(category="Other",hotel_name=hotel.metadata.name,note=f"Source table reconstruction ({matrix.layout}): {priced} literal price coordinates; {sum(bool(r.unavailable) for r in hotel.rates)} unavailable rows. Previous model rooms, seasons and rates retained in review JSON."))
        extraction.notes.append(ExtractionNote(category="Source ambiguity",hotel_name=hotel.metadata.name,note="Source matrix reconstructed. Confirm rate basis, currency, all linked child policies, supplements, room restrictions and completeness before import; original model rates retained for comparison."))
        for note in dict.fromkeys(matrix.notes):
            extraction.notes.append(ExtractionNote(category="Source ambiguity",hotel_name=hotel.metadata.name,note=note))
        applied=True
    return applied


def review_draft(filename: str, view: Optional[SourceView]) -> Optional[ContractExtraction]:
    matrices,issues=discover_matrices(view)
    if len(matrices)!=1:
        return None
    m=matrices[0]
    result=ContractExtraction(source_filename=filename,is_multi_hotel=False,
        detected_rate_type=m.rate_type or "Per Room Per Night",
        hotels=[HotelExtraction(metadata=HotelMetadata(name="Unverified property identity"),
            rooms=list(m.rooms.values()),seasons=list(m.seasons.values()),meal_plans=list(m.meals.values()),
            rates=list(m.rates.values()),child_policy=[])],supplements=[],notes=[])
    for note in ["AI extraction did not complete; locally reconstructed base prices only. Hotel identity, currency, rate/meal basis (required canonical rate type is a placeholder where not established), policies and all other contract content require review."]+m.notes+issues:
        result.notes.append(ExtractionNote(category="Source ambiguity",note=note))
    return result


def matrix_audit(hotel: HotelExtraction, view: Optional[SourceView]):
    """Independently re-enumerate a locally reconstructed source matrix and
    compare every coordinate, value and evidence reference; return verified
    amount keys and all differences. No trust in a model's audit fields."""
    if hotel.previous_rates is None:
        return set(), []
    codes={m.code for m in hotel.meal_plans}
    matrices,problems=discover_matrices(view,next(iter(codes)) if len(codes)==1 else "UNSPECIFIED")
    def key(name):
        return _room_key(name)
    names={key(r.name) for r in hotel.rooms}
    candidates=[m for m in matrices if {key(x) for x in m.rooms}==names]
    if len(candidates)!=1:
        return set(),["Unable to uniquely re-enumerate the reconstructed price matrix."]
    m=candidates[0]
    def amounts(rates,seasons):
        result={}
        duplicates=[]
        for r in rates:
            s=seasons.get(r.season_label)
            if s is None:
                duplicates.append("Rate with unknown season: "+r.season_label)
                continue
            for f in (*BASE_FIELDS,"unavailable"):
                v=getattr(r,f)
                if v is None or (f=="unavailable" and not v):
                    continue
                coord=(key(r.room_name),s.start_date,s.end_date,r.meal_code,f)
                refs=tuple(sorted({ref.cell_id for ref in (r.source_cells or []) if ref.field==f}))
                if coord in result:
                    duplicates.append("Duplicate rate coordinate: "+str(coord))
                result[coord]=(v,refs)
        return result,duplicates
    expected,d1=amounts(m.rates.values(),m.seasons)
    actual,d2=amounts(hotel.rates,{s.label:s for s in hotel.seasons})
    valid={k for k,v in expected.items() if actual.get(k)==v}
    discrepancies=problems+d1+d2
    missing=set(expected)-set(actual)
    extra=set(actual)-set(expected)
    changed={k for k in set(expected)&set(actual) if actual[k]!=expected[k]}
    for category,keys in (("missing",missing),("extra",extra),("conflicting value or source cell",changed)):
        if keys:
            discrepancies.append(f"{len(keys)} {category} source matrix coordinate(s): "+ "; ".join(str(k) for k in sorted(keys)[:10]))
    return valid,discrepancies


def consolidate_shared_source(extraction: ContractExtraction, view: Optional[SourceView],
                              *, identical_page_scope: bool) -> bool:
    """Prevent repeated extraction of a single source matrix as several
    properties when the outline workers all read the same pages.

    This is a review-only source inventory, not a decision about property
    identity. Unassociated model candidates remain intact in the audit JSON.
    Distinct page scopes or more than one recognized matrix are not collapsed.
    """
    if not identical_page_scope or len(extraction.hotels)<2:
        return False
    codes={p.code for h in extraction.hotels for p in h.meal_plans}
    matrices,problems=discover_matrices(view,next(iter(codes)) if len(codes)==1 else "UNSPECIFIED")
    if len(matrices)!=1 or problems:
        return False
    m=matrices[0]
    # A unit-variant matrix is a single priced inventory. When each subfile
    # includes that same grid, a villa label may be hallucinated as a property.
    if not any(room.bedrooms is not None for room in m.rooms.values()):
        return False
    verified=[]
    for hotel in extraction.hotels:
        coords,issues=matrix_audit(hotel,view)
        if coords and not issues:
            verified.append(hotel)
    if len(verified)==1:
        chosen=verified[0]
    else:
        # Without a proven matrix-bearing model hotel, use a neutral review
        # grouping only if every source unit name independently matches an
        # outlined candidate name. Never infer a property identity.
        model_names={_base_room(h.metadata.name) for h in extraction.hotels}
        if not {_base_room(room) for room in m.rooms}.issubset(model_names):
            return False
        draft=review_draft(extraction.source_filename,view)
        if draft is None:
            return False
        chosen=draft.hotels[0]
        extraction.notes.extend(draft.notes)
    extraction.unassigned_hotels=[h for h in extraction.hotels if h is not chosen]
    extraction.hotels=[chosen]
    extraction.is_multi_hotel=False
    extraction.notes.append(ExtractionNote(category="Source ambiguity",hotel_name=chosen.metadata.name,
        note=f"All outline workers read identical source pages containing one bedroom-variant rate inventory. {len(extraction.unassigned_hotels)} other model property candidates retained in unassigned_hotels for review, not counted as independently priced properties. Confirm actual property structure, supplements and policies before import."))
    return True
