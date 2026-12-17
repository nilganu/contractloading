"""Accuracy benchmark for the extraction pipeline (live OpenAI calls).

Layout:
    backend/eval/cases/<case-name>/
        input.<pdf|xlsx|xls|docx|png|...>   the supplier contract
        expected.json                        HUMAN-VERIFIED ContractExtraction

Usage (from backend/, with backend/.env holding OPENAI_API_KEY):

    # 1. Draft an expected result for a new case, then check and correct
    #    it by hand against the contract and save it as expected.json:
    python -m eval.run_eval --draft my-case

    # 2. Score every case with the new reader and the old raw-file path:
    python -m eval.run_eval --modes parsed raw

A report is written to backend/eval/reports/<timestamp>.json. Never
copy draft.json to expected.json without checking it: the benchmark is
only as good as the answers it is checked against.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from app.config import get_settings  # noqa: E402
from app.extraction.canonical import ContractExtraction  # noqa: E402
from app.extraction.orchestrator import orchestrate_extraction  # noqa: E402
from eval.scoring import score, score_business_fields, compare_fields, semantic_fields
from app.services.bundle import write_extraction_bundle
import tempfile
import zipfile  # noqa: E402

CASES = HERE / "cases"
REPORTS = HERE / "reports"


def _input_of(case: Path) -> Path:
    files = [p for p in case.iterdir() if p.stem == "input"]
    if not files:
        raise SystemExit(f"{case.name}: no input.* file")
    return files[0]


def _run(case: Path, mode: str) -> tuple[ContractExtraction, float]:
    os.environ["READER_MODE"] = mode
    os.environ["STRICT_SOURCE_VALIDATION"] = "true"
    get_settings.cache_clear()
    t = time.time()
    result = orchestrate_extraction(_input_of(case), options={})
    return result, time.time() - t


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--case-dir", type=Path, default=CASES, help="directory of locally labeled holdout contracts")
    ap.add_argument("--draft", metavar="CASE", help="write cases/CASE/draft.json")
    ap.add_argument("--modes", nargs="+", default=["parsed"], choices=["parsed", "raw", "azure", "auto"])
    ap.add_argument("--cases", nargs="*", help="limit to these case names")
    ap.add_argument(
        "--min-rates", type=float, default=None,
        help="exit with an error if any case scores below this share of rate "
             "cells right (e.g. 0.98), or has invented cells; use before deploying",
    )
    args = ap.parse_args()

    if args.draft:
        case = args.case_dir / args.draft
        result, secs = _run(case, "parsed")
        (case / "draft.json").write_text(result.model_dump_json(indent=2), encoding="utf-8")
        print(f"wrote {case / 'draft.json'} in {secs:.0f}s - verify it, then save as expected.json")
        return

    cases = sorted(
        c for c in args.case_dir.iterdir()
        if c.is_dir() and (c / "expected.json").exists()
        and (not args.cases or c.name in args.cases)
    ) if args.case_dir.exists() else []
    if not cases:
        raise SystemExit("no cases with expected.json under eval/cases/")

    # Duplicate source files would inflate measured coverage.
    seen = {}
    for case in cases:
        digest = hashlib.sha256(_input_of(case).read_bytes()).hexdigest()
        if digest in seen:
            raise SystemExit(f"duplicate source files: {seen[digest]} and {case.name}")
        seen[digest] = case.name
    report = {"modes": args.modes, "cases": {}}
    for case in cases:
        expected = ContractExtraction.model_validate_json(
            (case / "expected.json").read_text(encoding="utf-8")
        )
        report["cases"][case.name] = {}
        for mode in args.modes:
            try:
                got, secs = _run(case, mode)
                REPORTS.mkdir(exist_ok=True)
                (REPORTS / f"{case.name}-{mode}-output.json").write_text(
                    got.model_dump_json(indent=1), encoding="utf-8"
                )
                s = score(got, expected)
                s["field_metrics"] = score_business_fields(got,expected)
                with tempfile.TemporaryDirectory() as tmp:
                    export = write_extraction_bundle(got, _input_of(case).name, Path(tmp))
                    with zipfile.ZipFile(export) as bundle:
                        s["automatic_approval"] = "REVIEW-REQUIRED.txt" not in bundle.namelist()
                overall = s["field_metrics"]["overall"]
                s["false_automatic_approval"] = s["automatic_approval"] and (overall["correct"] != overall["expected"] or overall["correct"] != overall["extracted"])
                s["source_readers"] = sorted({n.note.removeprefix("Source reader: ") for n in got.notes if n.note.startswith("Source reader: ")})
                if mode == "azure" and _input_of(case).suffix.lower() in {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"} and s["source_readers"] != ["azure-layout"]:
                    s["reader_warning"] = "Azure did not handle every extracted hotel; do not treat this as an Azure-only benchmark."
                s["seconds"] = round(secs, 1)
            except Exception as e:  # noqa: BLE001
                # Count failed documents as missing fields rather than dropping
                # them from the recall denominator.
                fields = semantic_fields(expected)
                empty = type(fields)()
                groups = sorted({k[0] for k in fields})
                metrics = {"overall": compare_fields(empty, fields), "by_category": {
                    group: compare_fields(empty, type(fields)({k:v for k,v in fields.items() if k[0] == group}))
                    for group in groups}}
                s = {"error": type(e).__name__, "field_metrics": metrics,
                     "automatic_approval": False, "false_automatic_approval": False}
            report["cases"][case.name][mode] = s
            print(
                f"{case.name:30} {mode:6} "
                + (
                    s.get("error")
                    or "rates {rate_cells:.0%}  rooms {rooms:.0%}  seasons {seasons:.0%}  "
                       "supps {supplements:.0%}  child {child_bands:.0%}  extra {extra_cells}  "
                       "{seconds}s".format(**s)
                )
            )

    report["summary"] = {}
    for mode in args.modes:
        rows=[c[mode] for c in report["cases"].values()]
        successful=[r for r in rows if "error" not in r]
        totals={k:sum(r["field_metrics"]["overall"][k] for r in rows) for k in ("expected","extracted","correct","present","missing","wrong","extra")}
        report["summary"][mode]={"attempted":len(rows),"completed":len(successful),"failed":len(rows)-len(successful),"automatic_approval_rate":sum(bool(r.get("automatic_approval")) for r in rows)/len(rows),"false_automatic_approvals":sum(bool(r.get("false_automatic_approval")) for r in rows),"scored_fields":totals,"precision":totals["correct"]/totals["extracted"] if totals["extracted"] else None,"recall":totals["correct"]/totals["expected"] if totals["expected"] else None,"completeness":totals["present"]/totals["expected"] if totals["expected"] else None}
    failed = []
    if args.min_rates is not None:
        for name, modes in report["cases"].items():
            for mode, s in modes.items():
                if "error" in s or s["rate_cells"] < args.min_rates or s["extra_cells"]:
                    failed.append(f"{name} ({mode})")

    REPORTS.mkdir(exist_ok=True)
    out = REPORTS / f"{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(f"report: {out}")
    if failed:
        raise SystemExit("below the bar: " + ", ".join(failed))


if __name__ == "__main__":
    main()
