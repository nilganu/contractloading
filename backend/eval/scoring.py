"""Field-level scoring of a ContractExtraction against a verified one.

Matching is by normalised names, so cosmetic differences ("Superior GV"
vs "superior gv") don't count as errors, but wrong numbers do.

Scores (each a fraction 0..1, plus raw counts):
- hotels          recall of expected hotel names
- rooms/seasons   recall of expected room names / season date ranges
- rate_cells      expected non-empty sgl/dbl/tpl/qdp cells whose value
                  matches exactly (key: hotel, room, season dates, meal)
- extra_cells     non-empty cells in the output that don't exist in the
                  expected result (invented rows)
- supplements     expected supplements found by name with equal cost
- child_bands     expected child age bands found with equal value
"""
from __future__ import annotations

import re
from typing import Any, Dict, Tuple

from app.extraction.canonical import ContractExtraction

_CELLS = ("sgl", "dbl", "tpl", "qdp", "extra_bed_adult", "extra_bed_child")


def _n(s: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(s or "").lower())


def _eq(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(float(a) - float(b)) < 0.005


def _rate_cells(x: ContractExtraction) -> Dict[Tuple, float]:
    cells: Dict[Tuple, float] = {}
    for h in x.hotels:
        seasons = {s.label: (s.start_date, s.end_date) for s in h.seasons}
        for r in h.rates:
            dates = seasons.get(r.season_label, (r.season_label, ""))
            for f in _CELLS:
                v = getattr(r, f, None)
                if v is not None:
                    key = (_n(h.metadata.name), _n(r.room_name), dates, _n(r.meal_code), f)
                    cells[key] = v
    return cells


def _ratio(hit: int, total: int) -> float:
    return 1.0 if total == 0 else hit / total


def score(got: ContractExtraction, expected: ContractExtraction) -> Dict[str, Any]:
    g_hotels = {_n(h.metadata.name): h for h in got.hotels}
    e_hotels = {_n(h.metadata.name): h for h in expected.hotels}
    hotel_hits = [k for k in e_hotels if k in g_hotels]

    room_hit = room_tot = season_hit = season_tot = band_hit = band_tot = 0
    for k, eh in e_hotels.items():
        gh = g_hotels.get(k)
        g_rooms = {_n(r.name) for r in gh.rooms} if gh else set()
        g_seasons = {(s.start_date, s.end_date) for s in gh.seasons} if gh else set()
        g_bands = (
            {(b.age_from, b.age_to, b.value) for b in gh.child_policy} if gh else set()
        )
        for r in eh.rooms:
            room_tot += 1
            room_hit += _n(r.name) in g_rooms
        for s in eh.seasons:
            season_tot += 1
            season_hit += (s.start_date, s.end_date) in g_seasons
        for b in eh.child_policy:
            band_tot += 1
            band_hit += any(
                _eq(b.age_from, a) and _eq(b.age_to, t) and _eq(b.value, v)
                for a, t, v in g_bands
            )

    e_cells, g_cells = _rate_cells(expected), _rate_cells(got)
    cell_hit = sum(1 for k, v in e_cells.items() if k in g_cells and _eq(g_cells[k], v))
    wrong = sorted(
        (k, v, g_cells.get(k)) for k, v in e_cells.items()
        if not (k in g_cells and _eq(g_cells[k], v))
    )
    extra = [k for k in g_cells if k not in e_cells]

    # A supplement counts as found when the same hotel has one with the
    # same cost and either the same name or the same kind: names are
    # reworded freely ("Service Charge" / "10% service charge").
    g_supps = list(got.supplements or [])
    used: set = set()
    supp_hit = 0
    for s in expected.supplements or []:
        for i, g in enumerate(g_supps):
            if i in used or _n(g.hotel_name) != _n(s.hotel_name):
                continue
            if not _eq(g.supplier_cost, s.supplier_cost):
                continue
            if _n(g.name) == _n(s.name) or g.kind == s.kind:
                used.add(i)
                supp_hit += 1
                break
    supp_tot = len(expected.supplements or [])

    return {
        "hotels": _ratio(len(hotel_hits), len(e_hotels)),
        "rooms": _ratio(room_hit, room_tot),
        "seasons": _ratio(season_hit, season_tot),
        "rate_cells": _ratio(cell_hit, len(e_cells)),
        "extra_cells": len(extra),
        "supplements": _ratio(supp_hit, supp_tot),
        "child_bands": _ratio(band_hit, band_tot),
        "counts": {
            "rate_cells_expected": len(e_cells),
            "rate_cells_correct": cell_hit,
            "supplements_expected": supp_tot,
        },
        "extra_cells_sample": [
            {"key": list(map(str, k)), "got": g_cells[k]} for k in sorted(extra)[:20]
        ],
        "wrong_cells_sample": [
            {"key": list(map(str, k)), "expected": v, "got": g} for k, v, g in wrong[:20]
        ],
    }


def semantic_fields(extraction: ContractExtraction):
    """Multiset of business-field identities and literal values. Duplicate
    emitted records count as extras; no last-write-wins score inflation.
    Nulls are not expected fields; populated invented fields count as extras.
    """
    from collections import Counter
    from decimal import Decimal
    import json
    fields=Counter()
    def value(v):
        if isinstance(v,bool): return "true" if v else "false"
        if isinstance(v,(float,int)): return str(Decimal(str(v)).normalize())
        if isinstance(v,str): return " ".join(v.casefold().split())
        return json.dumps(v,sort_keys=True,ensure_ascii=False,separators=(",",":"))
    def emit(group,key,record,skip=()):
        for f,v in record.items():
            if f in {"source_cells","previous_rates","previous_rooms","previous_seasons"} or f in skip or v is None:
                continue
            if isinstance(v,list):
                for i,item in enumerate(v):
                    if isinstance(item,dict):
                        emit(group,key+(f,i),item)
                    else: fields[(group,key+(f,),value(item))]+=1
            else: fields[(group,key+(f,),value(v))]+=1
    for h in extraction.hotels:
        hotel=(_n(h.metadata.name),)
        emit("metadata",hotel,h.metadata.model_dump())
        seasons={s.label:(s.start_date,s.end_date) for s in h.seasons}
        for r in h.rooms: emit("room",hotel+(_n(r.name),),r.model_dump())
        for s in h.seasons: emit("season",hotel+(s.start_date,s.end_date),s.model_dump(),("label",))
        for m in h.meal_plans: emit("meal",hotel+(_n(m.code),),m.model_dump())
        for r in h.rates:
            dates=seasons.get(r.season_label,("unknown",r.season_label))
            emit("rate",hotel+(_n(r.room_name),*dates,_n(r.meal_code)),r.model_dump(),("room_name","season_label","meal_code"))
        for b in h.child_policy:
            emit("child",hotel+(_n(b.position),b.age_from,b.age_to,tuple(sorted(_n(x) for x in b.applies_to_rooms or []))),b.model_dump())
    for s in extraction.supplements:
        emit("supplement",(_n(s.hotel_name),_n(s.name),s.start_date,s.end_date,s.ordinal,_n(s.traveler_type),_n(s.rooms)),s.model_dump())
    # Exact note comparison is intentionally demanding; do not equate merely
    # shared keywords with verified cancellation/special-offer semantics.
    for n in extraction.notes:
        if n.category not in {"Other","Source ambiguity"}:
            emit("policy_note",(_n(n.hotel_name),n.category),{"note":n.note})
    emit("contract",(),{"detected_rate_type":extraction.detected_rate_type})
    return fields


def compare_fields(actual, expected):
    from collections import Counter
    correct=sum((actual & expected).values())
    ekeys=Counter();akeys=Counter()
    for (group,key,_),count in expected.items(): ekeys[group,key]+=count
    for (group,key,_),count in actual.items(): akeys[group,key]+=count
    present=sum((ekeys & akeys).values())
    e=sum(expected.values()); a=sum(actual.values())
    return {"expected":e,"extracted":a,"correct":correct,"present":present,
            "missing":e-present,"wrong":present-correct,"extra":a-present,
            "recall":correct/e if e else None,"precision":correct/a if a else None,
            "completeness":present/e if e else None}


def score_business_fields(got: ContractExtraction, expected: ContractExtraction):
    a=semantic_fields(got); e=semantic_fields(expected)
    groups=sorted({k[0] for k in a}|{k[0] for k in e})
    return {"overall":compare_fields(a,e),"by_category":{
        group:compare_fields(type(a)({k:v for k,v in a.items() if k[0]==group}),
                             type(e)({k:v for k,v in e.items() if k[0]==group})) for group in groups}}
