"""Versioned human review of strict canonical bundles.

No client can directly mark a document verified or supply an export receipt.
The server requires source-backed per-field approvals, all outstanding notes,
policy excerpts, and a final explicit completeness attestation. Reviewers are
authorized with an operator credential; production deployments should replace
it with authenticated per-user RBAC.
"""
from __future__ import annotations

from datetime import datetime, date, timezone
from hashlib import sha256
from pathlib import Path
import copy
import json
import math
import zipfile
from typing import Any

from fastapi import HTTPException
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from pydantic import ValidationError

from ..db import BundleJob, BundleReview
from ..extraction.canonical import ContractExtraction
from ..extraction.validators import validate_hotel
from .bundle import write_extraction_bundle

# All active business fields, including nulls and lists, are visible. Original
# audit material, source references and review findings cannot be overwritten.
ROOTS = {"detected_rate_type", "hotels", "supplements"}
EXCLUDED = {"previous_rates","previous_rooms","previous_seasons","source_cells"}
EDIT_LISTS = {"rooms","seasons","meal_plans","rates","child_policy","supplements"}
ATTESTATION = "I compared this complete contract against the original source, including all pages, tables, hidden/active terms, and policy conditions, and confirm this corrected snapshot is complete and accurate for import."

def _hash(path: Path) -> str:
    h=sha256()
    with path.open("rb") as f:
        for block in iter(lambda:f.read(1024*1024),b""):
            h.update(block)
    return h.hexdigest()

def _canonical(d: dict) -> ContractExtraction:
    try:
        return ContractExtraction.model_validate(d)
    except ValidationError as exc:
        raise HTTPException(422, "Correction does not satisfy the canonical field schema.") from exc

def _pointer(path):
    return "/" + "/".join(str(p).replace("~","~0").replace("/","~1") for p in path)

def _parts(pointer):
    return [p.replace("~1","/").replace("~0","~") for p in pointer.split("/")[1:]]

def _locate(obj, parts):
    for p in parts:
        obj=obj[int(p)] if isinstance(obj,list) else obj[p]
    return obj

def _set(obj, pointer, value):
    *prefix,last=_parts(pointer)
    parent=_locate(obj,prefix)
    if isinstance(parent,list):
        parent[int(last)]=value
    else:
        parent[last]=value

def fields(document: dict) -> list[dict]:
    out=[]
    def walk(obj,path,refs=None):
        if isinstance(obj,dict):
            local=obj.get("source_cells") or []
            for k,v in obj.items():
                if k not in EXCLUDED:
                    walk(v,path+[k],[r["cell_id"] for r in local if r.get("field")==k] or refs)
        elif isinstance(obj,list):
            # Empty lists are meaningful; the operator must confirm absence.
            if not obj:
                out.append({"path":_pointer(path),"value":[],"refs":refs or [],"editable":True})
            else:
                for i,v in enumerate(obj): walk(v,path+[i],refs)
        else:
            out.append({"path":_pointer(path),"value":obj,"refs":refs or [],"editable":True})
    for name in sorted(ROOTS):
        walk(document[name],[name])
    for name in ("notes","policy_clauses"):
        for i,entry in enumerate(document.get(name) or []):
            out.append({"path":_pointer([name,i]),"value":entry,
                        "refs":[entry["source_ref"]] if entry.get("source_ref") else [],"editable":False})
    return out

def collection_paths(document):
    items={"/supplements"}
    for i,h in enumerate(document["hotels"]):
        for k in EDIT_LISTS - {"supplements"}:
            items.add(f"/hotels/{i}/{k}")
    return items

def release_problems(document: dict) -> list[str]:
    e=_canonical(document)
    errors=[]
    def fail(s): errors.append(s)
    if not e.hotels or e.unassigned_hotels:
        fail("Property identity or unassigned property candidates must be resolved in the source extraction before export.")
    hotel_names=[h.metadata.name for h in e.hotels]
    if len(hotel_names)!=len(set(hotel_names)):
        fail("Duplicate hotel identity.")
    for h in e.hotels:
        name=h.metadata.name
        if not name.strip() or name=="Unverified property identity":
            fail("Unverified hotel identity.")
        if not h.metadata.currency or not (len(h.metadata.currency)==3 and h.metadata.currency.isalpha()):
            fail(f"{name}: valid three-letter currency required.")
        ids=[r.name for r in h.rooms]; ss=[s.label for s in h.seasons]; ms=[m.code for m in h.meal_plans]
        if not ids or not ss or not ms or not h.rates or any(len(x)!=len(set(x)) for x in (ids,ss,ms)):
            fail(f"{name}: incomplete or duplicate room/season/meal identity.")
        for s in h.seasons:
            for a,b in [(s.start_date,s.end_date)]+[(r.start_date,r.end_date) for r in s.additional_ranges or []]:
                try:
                    if date.fromisoformat(a)>date.fromisoformat(b): raise ValueError()
                except ValueError:
                    fail(f"{name}: invalid season date range.")
        seen=set()
        priced=0
        for r in h.rates:
            key=(r.room_name,r.season_label,r.meal_code)
            if key in seen or r.room_name not in ids or r.season_label not in ss or r.meal_code not in ms:
                fail(f"{name}: duplicate or orphan rate coordinate.")
            seen.add(key)
            vals=[r.sgl,r.dbl,r.tpl,r.qdp,r.extra_bed_adult,r.extra_bed_child]
            if r.unit_rate is not None:
                fail(f"{name}: entire-unit pricing has no approved Moonstride import mapping.")
            if any(v is not None and (not math.isfinite(v) or v<0) for v in vals):
                fail(f"{name}: invalid base or extra-bed price.")
            if r.unavailable and any(v is not None for v in vals):
                fail(f"{name}: unavailable row also contains prices.")
            if not r.unavailable and not any(v is not None for v in vals[:4]):
                fail(f"{name}: unpriced active rate row.")
            if not r.unavailable and any(v is not None for v in vals[:4]): priced+=1
        if not priced:
            fail(f"{name}: no importable rates.")
        for issue in validate_hotel(h):
            fail(issue.message)
        for b in h.child_policy:
            if not 0<=b.age_from<=b.age_to<=120 or (b.applies_to_rooms and set(b.applies_to_rooms)-set(ids)):
                fail(f"{name}: invalid child rule age or room scope.")
            if b.value is not None and (not math.isfinite(b.value) or b.value<0 or (b.value_type in {"discount_percentage","percentage_of_adult"} and b.value>100)):
                fail(f"{name}: invalid child price/discount.")
    for s in e.supplements:
        if s.hotel_name not in hotel_names:
            fail("Supplement refers to an unknown hotel.")
        if s.start_date and s.end_date:
            try:
                if date.fromisoformat(s.start_date)>date.fromisoformat(s.end_date): raise ValueError()
            except ValueError: fail("Invalid supplement date range.")
        if s.age_min is not None and s.age_max is not None and not 0<=s.age_min<=s.age_max<=120:
            fail("Invalid supplement age band.")
        if any(v is not None and not math.isfinite(v) for v in [s.supplier_cost,s.customer_price]):
            fail("Non-finite supplement value.")
    return list(dict.fromkeys(errors))

def _job(db, job_id):
    from .bundle_jobs import needs_review
    job=db.get(BundleJob,job_id)
    if not job or job.status!="done" or not job.zip_path or not needs_review(Path(job.zip_path)):
        raise HTTPException(404,"No review-required bundle found.")
    if not job.upload_path or not Path(job.upload_path).is_file():
        raise HTTPException(409,"Original source expired or was not retained. Upload again for review.")
    return job

def state(db: Session, job_id: str):
    j=_job(db,job_id)
    r=db.get(BundleReview,job_id)
    if not r:
        with zipfile.ZipFile(j.zip_path) as z:
            names=[n for n in z.namelist() if n.endswith("-canonical-review.json")]
            if len(names)!=1:
                raise HTTPException(409,"Canonical review snapshot unavailable.")
            d=_canonical(json.loads(z.read(names[0]))).model_dump(mode="json")
        r=BundleReview(job_id=job_id,revision=0,document=d,decisions={},audit=[],source_sha=_hash(Path(j.upload_path)))
        db.add(r)
        try: db.commit()
        except IntegrityError:
            db.rollback()
            r=db.get(BundleReview,job_id)
            if r is None: raise
    if _hash(Path(j.upload_path))!=r.source_sha:
        raise HTTPException(409,"Original source changed; review cannot continue.")
    return j,r

def public(r):
    return {"revision":r.revision,"fields":fields(r.document),"collections":{p:_locate(r.document,_parts(p)) for p in sorted(collection_paths(r.document))},
            "decisions":r.decisions,"audit":r.audit,"releaseProblems":release_problems(r.document),
            "released":bool(r.approved_zip),"attestation":ATTESTATION}

def _check(r, revision):
    if r.approved_zip:
        raise HTTPException(409,"This review was released and is immutable.")
    if r.revision!=revision:
        raise HTTPException(409,"Review changed; reload before continuing.")

def _save(db,r,values):
    old=r.revision
    res=db.execute(update(BundleReview).where(BundleReview.job_id==r.job_id,BundleReview.revision==old,
                   BundleReview.approved_zip.is_(None)).values(**values,revision=old+1))
    if res.rowcount!=1:
        db.rollback()
        raise HTTPException(409,"Review changed; reload before continuing.")
    db.commit()
    db.expire_all()
    return db.get(BundleReview,r.job_id)

def _entry(actor, event, **details):
    return {"at":datetime.now(timezone.utc).isoformat(),"reviewer":actor,"event":event,**details}

def change(db,job_id,revision,actor,path,value,reason):
    _,r=state(db,job_id)
    _check(r,revision)
    if not actor.strip() or len(reason.strip())<5:
        raise HTTPException(422,"Reviewer and source correction reason required.")
    valid={f["path"] for f in fields(r.document) if f["editable"]} | collection_paths(r.document)
    if path not in valid or path == "/hotels":
        raise HTTPException(422,"Field is not editable.")
    d=copy.deepcopy(r.document)
    before=_locate(d,_parts(path))
    _set(d,path,value)
    d=_canonical(d).model_dump(mode="json")
    # A collection replacement cannot inject protected source references or
    # override prior audit fields. We clear all source refs on changed records
    # and require fresh manual evidence for every active field.
    # Existing refs are retained only for scalar edits that have not touched a
    # source reference; edited records still require review.
    if path in collection_paths(r.document):
        def strip(o):
            if isinstance(o,dict):
                for k in EXCLUDED:
                    if k in o: o[k]=None
                for v in o.values(): strip(v)
            elif isinstance(o,list):
                for v in o: strip(v)
        strip(_locate(d,_parts(path)))
    else:
        # A changed value must not appear to be certified by its old cell.
        prefix=_parts(path)
        for length in range(len(prefix)-1,0,-1):
            obj=_locate(d,prefix[:length])
            if isinstance(obj,dict) and "source_cells" in obj:
                obj["source_cells"]=None
                break
    event=_entry(actor,"corrected",path=path,before=before,after=_locate(d,_parts(path)),reason=reason)
    return public(_save(db,r,{"document":d,"decisions":{},"audit":r.audit+[event]}))

def confirm(db,job_id,revision,actor,paths,evidence):
    _,r=state(db,job_id);_check(r,revision)
    if not actor.strip() or len(evidence.strip())<5:
        raise HTTPException(422,"Reviewer and source evidence required.")
    valid={f["path"] for f in fields(r.document)}
    if not paths or len(paths)!=len(set(paths)) or set(paths)-valid:
        raise HTTPException(422,"Invalid or duplicate field approval selection.")
    d=copy.deepcopy(r.decisions)
    for p in paths:
        d[p]=_entry(actor,"confirmed",evidence=evidence)
    return public(_save(db,r,{"decisions":d,"audit":r.audit+[_entry(actor,"confirmed_fields",paths=paths,evidence=evidence)]}))

def release(db,job_id,revision,actor,attestation):
    j,r=state(db,job_id);_check(r,revision)
    if not actor.strip() or attestation!=ATTESTATION:
        raise HTTPException(422,"Explicit source completeness attestation required.")
    required={f["path"] for f in fields(r.document)}
    missing=required-set(r.decisions)
    if missing:
        raise HTTPException(409,f"{len(missing)} fields or source findings remain unconfirmed.")
    problems=release_problems(r.document)
    if problems:
        raise HTTPException(422,{"message":"Import mapping/structural validation failed","problems":problems})
    receipt={"approval_type":"human_verified_not_automatic","reviewer":actor,"approved_at":datetime.now(timezone.utc).isoformat(),
             "revision":r.revision,"source_sha256":r.source_sha,"attestation":attestation,
             "document_sha256":sha256(json.dumps(r.document,sort_keys=True,ensure_ascii=False).encode()).hexdigest(),
             "decisions":r.decisions,"audit":r.audit}
    out=write_extraction_bundle(_canonical(r.document),j.file_name,Path(j.zip_path).parent,approval_receipt=receipt)
    try:
        updated=_save(db,r,{"approved_zip":str(out),"audit":r.audit+[_entry(actor,"released",revision=r.revision)]})
    except BaseException:
        out.unlink(missing_ok=True)
        raise
    return public(updated)
