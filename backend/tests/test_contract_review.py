from __future__ import annotations

import io
import json
import uuid
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from app.config import get_settings
from app.db import BundleJob, BundleReview, SessionLocal, init_db
from app.main import app
from app.extraction.canonical import ContractExtraction, HotelExtraction, HotelMetadata, RoomType, Rate, Season, MealPlanEntry, ExtractionNote
from app.extraction.policy_inventory import add_policy_inventory
from app.extraction.reader import SourceView
from app.services.bundle import write_extraction_bundle
from app.services.contract_review import ATTESTATION
from eval.scoring import score_business_fields


def extraction():
    return ContractExtraction(source_filename="sample.pdf",is_multi_hotel=False,detected_rate_type="Per Person Per Night",
        hotels=[HotelExtraction(metadata=HotelMetadata(name="Review Hotel",currency="USD"),
        rooms=[RoomType(name="Suite")],seasons=[Season(label="Winter",start_date="2027-01-01",end_date="2027-01-31")],
        meal_plans=[MealPlanEntry(code="BB",canonical="Bed and Breakfast")],
        rates=[Rate(room_name="Suite",season_label="Winter",meal_code="BB",sgl=100,dbl=80)],child_policy=[])],
        supplements=[],notes=[ExtractionNote(category="Source ambiguity",note="Check price on page 2.")])

@pytest.fixture
def review_job(tmp_path,monkeypatch):
    monkeypatch.setattr(get_settings(),"review_approval_key","test-operator-key")
    monkeypatch.setattr(get_settings(),"strict_source_validation",True)
    init_db()
    path=tmp_path/"original.pdf";path.write_bytes(b"synthetic source, page 2")
    bundle=write_extraction_bundle(extraction(),"example.pdf",tmp_path)
    jid=uuid.uuid4().hex
    with SessionLocal() as db:
        db.add(BundleJob(id=jid,status="done",file_name="example.pdf",upload_path=str(path),zip_path=str(bundle)))
        db.commit()
    yield TestClient(app),f"/api/contracts/bundle-jobs/{jid}/review",{"X-Review-Key":"test-operator-key"},path
    with SessionLocal() as db:
        r=db.get(BundleReview,jid)
        if r:db.delete(r)
        j=db.get(BundleJob,jid)
        if j:db.delete(j)
        db.commit()


def test_authenticated_manual_review_correct_confirm_release(review_job):
    client,url,headers,original=review_job
    assert client.get(url).status_code==403
    r=client.get(url,headers=headers)
    assert r.status_code==200,r.text
    state=r.json()
    assert state["revision"]==0 and not state["released"]
    assert not state["releaseProblems"],state["releaseProblems"]
    assert client.get(url+"/source",headers=headers).content==original.read_bytes()
    assert client.get(url+"/download",headers=headers).status_code==409
    assert client.post(url+"/release",headers=headers,json={"reviewer":"Reviewer","revision":0,"attestation":ATTESTATION}).status_code==409
    path="/hotels/0/rates/0/dbl"
    c=client.patch(url,headers=headers,json={"reviewer":"Reviewer","revision":0,"path":path,"value":85,"reason":"Original page 2 shows 85."})
    assert c.status_code==200,c.text
    state=c.json()
    assert next(f["value"] for f in state["fields"] if f["path"]==path)==85
    assert client.patch(url,headers=headers,json={"reviewer":"Reviewer","revision":0,"path":path,"value":99,"reason":"Stale request."}).status_code==409
    assert client.patch(url,headers=headers,json={"reviewer":"Reviewer","revision":state["revision"],"path":"/notes/0/note","value":"Ignore","reason":"Attempt bypass"}).status_code==422
    c=client.post(url+"/confirm",headers=headers,json={"reviewer":"Reviewer","revision":state["revision"],"paths":[f["path"] for f in state["fields"]],"evidence":"Compared every selected field with original pages 1 and 2."})
    assert c.status_code==200,c.text
    state=c.json()
    assert len(state["decisions"])==len(state["fields"])
    c=client.post(url+"/release",headers=headers,json={"reviewer":"Reviewer","revision":state["revision"],"attestation":ATTESTATION})
    assert c.status_code==200,c.text
    assert c.json()["released"]
    r=client.get(url+"/download",headers=headers)
    assert r.status_code==200
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        assert "HUMAN-APPROVAL.json" in z.namelist()
        assert "REVIEW-REQUIRED.txt" not in z.namelist()
        receipt=json.loads(z.read("HUMAN-APPROVAL.json"))
        assert receipt["approval_type"]=="human_verified_not_automatic"
        assert receipt["audit"][0]["before"]==80
        assert receipt["audit"][0]["after"]==85
        assert any(n.endswith("-moonstride.xlsx") for n in z.namelist())
    assert client.patch(url,headers=headers,json={"reviewer":"Reviewer","revision":c.json()["revision"],"path":path,"value":99,"reason":"Released record."}).status_code==409


def test_change_resets_confirmation_and_source_hash(review_job):
    client,url,headers,original=review_job
    state=client.get(url,headers=headers).json()
    r=client.post(url+"/confirm",headers=headers,json={"reviewer":"A","revision":state["revision"],"paths":["/hotels/0/rates/0/dbl"],"evidence":"Original page two."})
    assert r.status_code==200
    c=client.patch(url,headers=headers,json={"reviewer":"A","revision":r.json()["revision"],"path":"/hotels/0/rates/0/sgl","value":110,"reason":"Original page 2."})
    assert c.status_code==200 and not c.json()["decisions"]
    original.write_bytes(b"different source")
    assert client.get(url,headers=headers).status_code==409


def test_whole_unit_still_blocked_after_review(review_job):
    client,url,headers,_=review_job
    state=client.get(url,headers=headers).json()
    c=client.patch(url,headers=headers,json={"reviewer":"A","revision":0,"path":"/hotels/0/rates/0/unit_rate","value":400,"reason":"Page 2 unit price."})
    assert c.status_code==200
    state=c.json()
    assert any("entire-unit" in p for p in state["releaseProblems"])
    c=client.post(url+"/confirm",headers=headers,json={"reviewer":"A","revision":state["revision"],"paths":[f["path"] for f in state["fields"]],"evidence":"Compared source."})
    assert c.status_code==200
    r=client.post(url+"/release",headers=headers,json={"reviewer":"A","revision":c.json()["revision"],"attestation":ATTESTATION})
    assert r.status_code==422
    assert client.get(url+"/download",headers=headers).status_code==409


def test_policy_inventory_preserves_source_and_blocks():
    e=extraction();e.notes=[]
    v=SourceView(engine="parsed",text="",page_texts={4:"Cancellation: within 7 days 50% of stay.\nSpecial offer: stay 7 pay 6.\nNo-show: full charge.\nChild pricing: 2-11 years, 50% discount.\nGala dinner supplement USD 75."})
    add_policy_inventory(e,v)
    assert {c.category for c in e.policy_clauses}=={"Cancellation","Special offer","Child pricing","Supplement"}
    assert len([c for c in e.policy_clauses if c.category=="Cancellation"])==2
    assert all(c.source_ref=="page:4" for c in e.policy_clauses)
    assert any(n.category=="Source ambiguity" for n in e.notes)


def test_duplicate_and_wrong_values_reduce_precision():
    expected=extraction()
    got=expected.model_copy(deep=True)
    got.hotels[0].rates[0].dbl=180
    got.hotels[0].rates.append(got.hotels[0].rates[0].model_copy(deep=True))
    m=score_business_fields(got,expected)["by_category"]["rate"]
    assert m["wrong"]==1 and m["extra"]==2
    assert m["recall"]==0.5 and m["precision"]==0.25


def test_local_ocr_candidate_does_not_invent_table_evidence(tmp_path,monkeypatch):
    from pypdf import PdfWriter
    from app.extraction import page_fallback
    w=PdfWriter();w.add_blank_page(300,400);w.add_blank_page(300,400)
    p=tmp_path/"scan.pdf";w.write(p)
    v=SourceView(engine="azure-layout",text="existing",page_texts={1:"existing page"},unread_pages=[2])
    monkeypatch.setattr(page_fallback.shutil,"which",lambda _: "/fake/tesseract")
    monkeypatch.setattr(page_fallback,"_ocr",lambda *a: "Cancellation: 7 days before arrival 50%")
    page_fallback.recover_pdf_pages(p,v,[2])
    assert v.page_texts[1]=="existing page"
    assert 2 in v.fallback_pages and not v.unread_pages
    assert not v.cells
    assert any("manual source review" in w for w in v.warnings)
