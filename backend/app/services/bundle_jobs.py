"""Background bundle jobs.

The upload request saves the file, records a job and returns at once. A
small worker pool runs the extraction; the page polls the job and downloads
the ZIP when it is ready. Jobs live in the database on the persistent disk,
so a page refresh, a dropped connection or a server restart does not lose
them.
"""
from __future__ import annotations

import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from ..config import get_settings
from ..db import BundleJob, BundleReview, SessionLocal
import zipfile
from .bundle import BundleError, build_bundle, friendly_error

log = logging.getLogger("bundle_jobs")

# A job that was running when the server stopped is tried again this many
# times in total before it is marked failed.
MAX_ATTEMPTS = 2

STAGE_QUEUED = "Waiting for a free slot"
STAGE_RUNNING = "Reading the contract"
STAGE_DONE = "Ready to download"

# Replaced in tests with a fast fake.
BUILD: Callable[[Path, str, Path], Path] = build_bundle

_executor: Optional[ThreadPoolExecutor] = None
_executor_lock = threading.Lock()


def _pool() -> ThreadPoolExecutor:
    global _executor
    with _executor_lock:
        if _executor is None:
            workers = max(1, get_settings().max_concurrent_jobs)
            _executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="bundle")
        return _executor


def _jobs_dir(kind: str) -> Path:
    p = get_settings().storage_path / kind / "jobs"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _unlink(path: Optional[str]) -> None:
    if path:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            pass


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------

def submit(content: bytes, file_name: str) -> str:
    """Save the upload, record a queued job, start it, return its id."""
    cleanup_expired()
    job_id = uuid.uuid4().hex
    suffix = Path(file_name).suffix.lower() or ".bin"
    upload = _jobs_dir("uploads") / f"{job_id}{suffix}"
    upload.write_bytes(content)
    with SessionLocal() as db:
        db.add(BundleJob(
            id=job_id, status="queued", stage=STAGE_QUEUED,
            file_name=file_name, file_size=len(content), upload_path=str(upload),
        ))
        db.commit()
    log.info("job %s queued: %s (%d bytes)", job_id, file_name, len(content))
    _pool().submit(_run, job_id)
    return job_id


def get(job_id: str) -> Optional[Dict[str, Any]]:
    with SessionLocal() as db:
        job = db.get(BundleJob, job_id)
        if job is None:
            return None
        ahead = 0
        if job.status == "queued":
            ahead = (
                db.query(BundleJob)
                .filter(BundleJob.status == "queued", BundleJob.created_at < job.created_at)
                .count()
            )
        return _public(job, ahead)


def zip_for(job_id: str) -> Optional[tuple[Path, str]]:
    """(zip path, original file name) for a finished job, else None."""
    with SessionLocal() as db:
        job = db.get(BundleJob, job_id)
        if job is None or job.status != "done" or not job.zip_path:
            return None
        path = Path(job.zip_path)
        if not path.exists():
            return None
        return path, job.file_name


def recover() -> None:
    """Called at startup: restart work the previous process left unfinished."""
    cleanup_expired()
    restart: list[str] = []
    with SessionLocal() as db:
        for job in db.query(BundleJob).filter(BundleJob.status.in_(("queued", "running"))):
            upload_ok = bool(job.upload_path) and Path(job.upload_path).exists()
            if upload_ok and job.attempts < MAX_ATTEMPTS:
                job.status, job.stage = "queued", STAGE_QUEUED
                restart.append(job.id)
            else:
                _fail(job, "The server restarted while reading this contract. Please upload it again.")
        db.commit()
    for job_id in restart:
        log.info("job %s restarted after server restart", job_id)
        _pool().submit(_run, job_id)


def cleanup_expired() -> int:
    """Delete jobs, uploads and ZIPs older than the retention period."""
    hours = get_settings().bundle_retention_hours
    cutoff = datetime.utcnow() - timedelta(hours=hours)
    removed = 0
    with SessionLocal() as db:
        old = (
            db.query(BundleJob)
            .filter(BundleJob.created_at < cutoff, BundleJob.status.in_(("done", "failed")))
            .all()
        )
        for job in old:
            review = db.get(BundleReview, job.id)
            if review:
                _unlink(review.approved_zip)
                db.delete(review)
            _unlink(job.zip_path)
            _unlink(job.upload_path)
            db.delete(job)
            removed += 1
        db.commit()
    if removed:
        log.info("removed %d expired job(s)", removed)
    return removed


# --------------------------------------------------------------------------
# Worker
# --------------------------------------------------------------------------

def _run(job_id: str) -> None:
    with SessionLocal() as db:
        job = db.get(BundleJob, job_id)
        if job is None or job.status != "queued":
            return
        job.status, job.stage = "running", STAGE_RUNNING
        job.attempts += 1
        job.started_at = datetime.utcnow()
        db.commit()
        upload, name = Path(job.upload_path or ""), job.file_name

    log.info("job %s started: %s", job_id, name)
    zip_path: Optional[Path] = None
    error: Optional[str] = None
    try:
        zip_path = BUILD(upload, name, _jobs_dir("exports"))
    except BaseException as exc:  # noqa: BLE001 - every failure is reported to the page
        error = str(friendly_error(exc))
        if isinstance(exc, BundleError):  # expected, e.g. not a hotel contract
            log.warning("job %s failed: %s", job_id, exc)
        else:
            log.exception("job %s failed", job_id)

    with SessionLocal() as db:
        job = db.get(BundleJob, job_id)
        if job is None:  # deleted meanwhile
            _unlink(str(zip_path) if zip_path else None)
            return
        if error is None and zip_path is not None:
            job.status, job.stage = "done", STAGE_DONE
            job.zip_path = str(zip_path)
            job.finished_at = datetime.utcnow()
        else:
            _fail(job, error or "Extraction failed.")
        # Preserve the original source for human comparison only for a
        # review-required job, under the existing retention window.
        if not (zip_path and error is None and needs_review(zip_path)):
            _unlink(job.upload_path)
            job.upload_path = None
        db.commit()
    log.info("job %s finished: %s", job_id, "done" if error is None else "failed")


def _fail(job: BundleJob, message: str) -> None:
    job.status, job.stage = "failed", None
    job.error = message
    job.finished_at = datetime.utcnow()


def needs_review(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as zf:
            return "REVIEW-REQUIRED.txt" in zf.namelist()
    except (OSError, zipfile.BadZipFile):
        return False


def _public(job: BundleJob, ahead: int = 0) -> Dict[str, Any]:
    end = job.finished_at or datetime.utcnow()
    elapsed = int((end - job.started_at).total_seconds()) if job.started_at else 0
    return {
        "id": job.id,
        "status": job.status,
        "stage": job.stage,
        "fileName": job.file_name,
        "error": job.error,
        "queuePosition": ahead + 1 if job.status == "queued" else 0,
        "elapsedSeconds": max(0, elapsed),
        "createdAt": job.created_at.isoformat() + "Z",
        "reviewRequired": bool(job.status == "done" and job.zip_path and needs_review(Path(job.zip_path))),
    }
