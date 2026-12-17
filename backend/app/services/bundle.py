"""Contract file -> moonstride ZIP (hotel file, supplements file, review notes).

Shared by the background job runner and the old synchronous endpoint, so
both produce exactly the same bundle.
"""
from __future__ import annotations

import uuid
import zipfile
from pathlib import Path

from ..config import get_settings
from ..extraction.moonstride_mapper import map_extraction
from ..extraction.orchestrator import orchestrate_extraction
from ..extraction.review_notes import write_review_notes
from .moonstride_templates import write_raw_rows
from .supplement_template import write_supplement_rows


class BundleError(Exception):
    """A failure with a message that is safe and useful to show the user."""

    def __init__(self, message: str, status_code: int = 500) -> None:
        super().__init__(message)
        self.status_code = status_code


def friendly_error(exc: BaseException) -> BundleError:
    """Turn any extraction failure into a short message for the page.

    OpenAI raises RateLimitError / AuthenticationError / APIError, none of
    which subclass RuntimeError, so they are matched by name."""
    if isinstance(exc, BundleError):
        return exc
    if isinstance(exc, ValueError):
        return BundleError(str(exc), 400)
    msg = f"{type(exc).__name__}: {exc}"
    if any(token in msg.lower() for token in ("insufficient_quota", "credit_balance_exhausted", "credit balance")):
        return BundleError(
            "The OpenAI account is out of credit. Ask an admin to top it up.", 402
        )
    if "RateLimitError" in msg:
        return BundleError(
            "OpenAI is busy right now. Please try again in a few minutes.", 429
        )
    if "AuthenticationError" in msg or "Incorrect API key" in msg:
        return BundleError(
            "The server's OpenAI key was rejected. Ask an admin to check it.", 401
        )
    if isinstance(exc, RuntimeError):
        return BundleError(f"Extraction failed: {exc}", 500)
    return BundleError(f"Extraction failed: {msg}", 500)


def build_bundle(input_path: Path, original_name: str, out_dir: Path) -> Path:
    """Run the whole pipeline and return the path of the finished ZIP.

    Raises BundleError (or lets the pipeline's own exception through, which
    the caller passes to friendly_error)."""
    stem = Path(original_name or "contract").stem or "contract"
    out_dir.mkdir(parents=True, exist_ok=True)
    run_id = uuid.uuid4().hex[:8]
    hotel_path = out_dir / f"{stem}-moonstride-{run_id}.xlsx"
    supp_path = out_dir / f"{stem}-supplements-{run_id}.xlsx"
    notes_path = out_dir / f"{stem}-review-notes-{run_id}.xlsx"
    zip_path = out_dir / f"{stem}-bundle-{run_id}.zip"

    try:
        extraction = orchestrate_extraction(input_path, options={})
        if not extraction.hotels:
            raise BundleError(
                "No hotel could be found in this file. Check it is a hotel contract.",
                502,
            )
        blockers = [n for n in extraction.notes if n.category == "Source ambiguity"]
        # Structural drafts and unit prices must never bypass the review gate,
        # even when a legacy deployment has disabled strict validation.
        mandatory_review = bool(extraction.unassigned_hotels) or any(h.previous_rates is not None or h.metadata.name == "Unverified property identity"
                               or any(r.unit_rate is not None or r.unavailable for r in h.rates)
                               for h in extraction.hotels)
        if mandatory_review or (get_settings().strict_source_validation and blockers):
            write_review_notes(extraction, notes_path)
            with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("REVIEW-REQUIRED.txt", (
                    f"{len(blockers)} unresolved source/validation findings.\n"
                    "No Moonstride import workbooks were generated.\n"
                    "Check the original document against the review notes and canonical JSON. "
                    "Resolve discrepancies before importing.\n"
                ))
                zf.write(notes_path, arcname=f"{stem}-review-notes.xlsx")
                zf.writestr(f"{stem}-canonical-review.json", extraction.model_dump_json(indent=2))
            return zip_path
        mapped = map_extraction(extraction)
        write_raw_rows(mapped.hotel_rows, mapped.template_id, hotel_path)
        # Always written, even with no supplements: a header-only file shows
        # "no supplements" rather than "failed".
        write_supplement_rows(mapped.supplement_rows, supp_path)
        write_review_notes(extraction, notes_path)
        with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(hotel_path, arcname=f"{stem}-moonstride.xlsx")
            zf.write(supp_path, arcname=f"{stem}-supplements.xlsx")
            zf.write(notes_path, arcname=f"{stem}-review-notes.xlsx")
        return zip_path
    except BaseException:
        zip_path.unlink(missing_ok=True)
        raise
    finally:
        for p in (hotel_path, supp_path, notes_path):
            p.unlink(missing_ok=True)


def bundle_download_name(original_name: str) -> str:
    stem = Path(original_name or "contract").stem or "contract"
    return f"{stem}-moonstride-bundle.zip"
