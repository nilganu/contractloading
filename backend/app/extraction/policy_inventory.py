"""Source-first policy inventory. Exact excerpts are candidates, not rules
automatically imported into Moonstride. Preserve every identifiable clause,
including free/no-show rules and scope conditions that a price grid omits.
"""
from __future__ import annotations
import re
from collections import defaultdict
from .canonical import ContractExtraction, ExtractionNote, PolicyClause
from .reader import SourceView

PATTERNS = {
    "Cancellation": r"\bcancell?ation\b|\bcancelled\b|\bno[ -]?show\b|\bearly departure\b",
    "Child pricing": r"\bchild(?:ren)?\b|\binfant\b|\bteen(?:ager)?\b|\bextra bed\b",
    "Special offer": r"\bspecial offer\b|\bearly bird\b|\badvance purchase\b|\bstay\s+\d+\s*[,/]?\s*pay\b|\bfree nights?\b|\bpromotion\b|\bblackout\b|\bcombinable\b",
    "Supplement": r"\bsupplements?\b|\bsurcharges?\b|\bgala dinner\b|\bmeal upgrade\b|\btransfer fee\b|\bmandatory charge\b",
    "Payment and tax": r"\bpayment terms\b|\bdeposit\b|\bservice charge\b|\btourist tax\b|\bVAT\b",
    "Booking restrictions": r"\bminimum stay\b|\brelease period\b|\bstop sale\b|\bbooking window\b|\bcut[ -]?off\b",
}

def _categories(text: str):
    return [kind for kind, regex in PATTERNS.items() if re.search(regex, text, re.I)]

def collect_policy_clauses(view: SourceView | None) -> list[PolicyClause]:
    if not view:
        return []
    result = []
    seen = set()
    def add(ref, quote, kinds=None):
        quote = quote.strip()
        if not quote or len(quote)>16000:
            return
        for kind in kinds or _categories(quote):
            k=(ref,kind,quote)
            if k in seen:
                continue
            seen.add(k)
            # Retain the literal quote without reducing a threshold without
            # its operator (e.g. "within", "more than", inclusive/exclusive).
            result.append(PolicyClause(category=kind, source_ref=ref, quote=quote))
    # Addressed table row: maintain cell IDs and scope in the same excerpt.
    rows=defaultdict(list)
    for cell in view.cells.values():
        if not cell.cancelled:
            rows[(cell.group,cell.row)].append(cell)
    for _,cells in rows.items():
        cells.sort(key=lambda c:c.column)
        combined=" | ".join(c.content for c in cells)
        kinds=_categories(combined)
        if kinds:
            add(", ".join(c.id for c in cells),combined,kinds)
    # Keep a heading and its following non-empty lines, until another heading
    # or blank paragraph; do not infer that the excerpt itself is complete.
    sections=view.page_texts or ({"document":view.text} if not view.cells else {})
    for p,text in sections.items():
        lines=text.splitlines()
        for i,line in enumerate(lines):
            if "Addressed table cells" in line or "Addressed native PDF cells" in line:
                break
            kinds=_categories(line)
            if not kinds:
                continue
            quote=[line.strip()]
            for nxt in lines[i+1:i+4]:
                if not nxt.strip() or _categories(nxt) or nxt.startswith("<!--"):
                    break
                quote.append(nxt.strip())
            add(f"page:{p}" if p!="document" else "document:text","\n".join(quote),kinds)
    return result

def add_policy_inventory(extraction: ContractExtraction, view: SourceView | None):
    clauses=collect_policy_clauses(view)
    extraction.policy_clauses=clauses or None
    if clauses:
        counts=defaultdict(int)
        for c in clauses: counts[c.category]+=1
        extraction.notes.append(ExtractionNote(category="Source ambiguity", note=
            "Source policy excerpts require semantic review (including omitted, conditional, or non-importable clauses): "
            + "; ".join(f"{k}: {v}" for k,v in sorted(counts.items()))+". Compare every excerpt with the original contract."))
