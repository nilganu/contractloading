"""Background bundle jobs: upload returns at once, the page polls, then
downloads. The real extraction is swapped for a fast fake."""
from __future__ import annotations

import time
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db import BundleJob, SessionLocal, init_db
from app.main import app
from app.services import bundle_jobs
from app.services.bundle import BundleError, friendly_error


def _fake_build(upload: Path, name: str, out_dir: Path) -> Path:
    assert upload.exists()
    out_dir.mkdir(parents=True, exist_ok=True)
    z = out_dir / f"{Path(name).stem}-{time.time_ns()}.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("hotel.xlsx", upload.read_bytes())
    return z


def _failing_build(upload: Path, name: str, out_dir: Path) -> Path:
    raise RuntimeError("model returned garbage")


@pytest.fixture
def client(monkeypatch):
    init_db()
    monkeypatch.setattr(bundle_jobs, "BUILD", _fake_build)
    return TestClient(app)


def _wait(client: TestClient, job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        info = client.get(f"/api/contracts/bundle-jobs/{job_id}").json()
        if info["status"] in ("done", "failed"):
            return info
        time.sleep(0.05)
    raise AssertionError(f"job not finished: {info}")


def test_upload_returns_at_once_then_download(client):
    r = client.post("/api/contracts/bundle-jobs", files={"file": ("KSB contract.pdf", b"%PDF-1.4 hello", "application/pdf")})
    assert r.status_code == 202, r.text
    job = r.json()
    assert len(job["id"]) == 32 and job["fileName"] == "KSB contract.pdf"

    info = _wait(client, job["id"])
    assert info["status"] == "done" and info["error"] is None

    d = client.get(f"/api/contracts/bundle-jobs/{job['id']}/download")
    assert d.status_code == 200
    assert d.headers["content-type"] == "application/zip"
    assert "KSB%20contract-moonstride-bundle.zip" in d.headers["content-disposition"]

    # The upload itself is deleted once the job is finished.
    with SessionLocal() as db:
        assert db.get(BundleJob, job["id"]).upload_path is None


def test_failed_job_reports_a_message(client, monkeypatch):
    monkeypatch.setattr(bundle_jobs, "BUILD", _failing_build)
    r = client.post("/api/contracts/bundle-jobs", files={"file": ("x.pdf", b"%PDF", "application/pdf")})
    info = _wait(client, r.json()["id"])
    assert info["status"] == "failed"
    assert "model returned garbage" in info["error"]
    assert client.get(f"/api/contracts/bundle-jobs/{info['id']}/download").status_code == 404


def test_rejects_bad_uploads(client, monkeypatch):
    r = client.post("/api/contracts/bundle-jobs", files={"file": ("virus.exe", b"MZ", "application/octet-stream")})
    assert r.status_code == 415
    r = client.post("/api/contracts/bundle-jobs", files={"file": ("empty.pdf", b"", "application/pdf")})
    assert r.status_code == 400
    monkeypatch.setattr(bundle_jobs.get_settings(), "max_upload_mb", 0)
    r = client.post("/api/contracts/bundle-jobs", files={"file": ("big.pdf", b"%PDF-1.4", "application/pdf")})
    assert r.status_code == 413


def test_unknown_job_is_404(client):
    assert client.get("/api/contracts/bundle-jobs/nope").status_code == 404
    assert client.get("/api/contracts/bundle-jobs/nope/download").status_code == 404


def test_recover_restarts_unfinished_jobs(client, tmp_path):
    upload = tmp_path / "left.pdf"
    upload.write_bytes(b"%PDF")
    gone = tmp_path / "gone.pdf"
    with SessionLocal() as db:
        db.add(BundleJob(id="a" * 32, status="running", attempts=1, file_name="left.pdf", upload_path=str(upload)))
        db.add(BundleJob(id="b" * 32, status="running", attempts=1, file_name="gone.pdf", upload_path=str(gone)))
        db.add(BundleJob(id="c" * 32, status="running", attempts=2, file_name="tried.pdf", upload_path=str(upload)))
        db.commit()
    try:
        bundle_jobs.recover()
        assert _wait(client, "a" * 32)["status"] == "done"
        b = client.get(f"/api/contracts/bundle-jobs/{'b' * 32}").json()
        c = client.get(f"/api/contracts/bundle-jobs/{'c' * 32}").json()
        assert b["status"] == "failed" and "restarted" in b["error"]
        assert c["status"] == "failed"
    finally:
        with SessionLocal() as db:
            for i in ("a", "b", "c"):
                job = db.get(BundleJob, i * 32)
                if job:
                    db.delete(job)
            db.commit()


def test_cleanup_removes_expired_jobs_and_files(client, tmp_path):
    z = tmp_path / "old.zip"
    z.write_bytes(b"zip")
    with SessionLocal() as db:
        db.add(BundleJob(id="d" * 32, status="done", file_name="old.pdf", zip_path=str(z),
                         created_at=datetime.utcnow() - timedelta(hours=48)))
        db.commit()
    assert bundle_jobs.cleanup_expired() >= 1
    assert not z.exists()
    with SessionLocal() as db:
        assert db.get(BundleJob, "d" * 32) is None


def test_friendly_errors():
    assert friendly_error(ValueError("bad file")).status_code == 400
    assert "out of credit" in str(friendly_error(Exception("insufficient_quota")))
    e = BundleError("x", 418)
    assert friendly_error(e) is e
