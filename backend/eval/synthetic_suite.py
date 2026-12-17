"""Generate 40 synthetic contract files and test actual local readers.
Independent literal truth is written at generation time, not extracted from
the system's output. These are synthetic stress tests, NOT an unseen real
supplier holdout and NOT live model accuracy.
"""
from __future__ import annotations
from collections import Counter
from datetime import date
from pathlib import Path
import argparse
import json
import tempfile
import zipfile
from reportlab.pdfgen import canvas
import pdfplumber
from openpyxl import Workbook

from app.extraction.reader import read_excel, read_light, _attach_native_pdf_cells, SourceView
from app.extraction.page_fallback import recover_entire_pdf
from app.extraction.rate_tables import discover_matrices, review_draft
from app.extraction.policy_inventory import collect_policy_clauses
from app.extraction.canonical import ContractExtraction, HotelExtraction, HotelMetadata, RoomType, Rate, Season, MealPlanEntry, ExtractionNote
from app.services.bundle import write_extraction_bundle

def gen_matrix(i, kind):
    hotel=f"Synthetic Property {i:02d}"
    month=(i%4)*2+1
    dates=[(date(2027,month,1),date(2027,month,20)),(date(2027,month+1,1),date(2027,month+1,21))]
    date_headers=[a.strftime("%d%b%y")+" - "+b.strftime("%d%b%y") for a,b in dates]
    unit=kind=="unit_xlsx"
    rows=[["Room type","Max occupancy" if unit else "Occupancy",*date_headers]]
    expected={}
    room_names=[f"Courtyard {i%3}",f"Terrace {i%5}"]
    for ri,room in enumerate(room_names):
        for occ in ([4] if unit else [1,2]):
            vals=[]
            for si,(a,b) in enumerate(dates):
                price=100+i*7+ri*19+occ*13+si*51
                fld="unit_rate" if unit else ("sgl" if occ==1 else "dbl")
                if unit and ri==1 and si==1 and i%2==0:
                    vals.append("N/A");expected[(room,a.isoformat(),b.isoformat(),"BB","unavailable")]=True
                else:
                    vals.append(price)
                    expected[(room,a.isoformat(),b.isoformat(),"BB",fld)]=price
            rows.append([room,occ, *vals])
    policies=[
        ("Cancellation",f"Cancellation: within {i%15+3} days before arrival, 50% of stay."),
        ("Child pricing",f"Child pricing: age 2–11, 50% off adult rate; sharing existing bedding."),
        ("Special offer",f"Special offer: stay 7 pay 6; blackout 24Dec27; not combinable."),
        ("Supplement",f"Mandatory gala dinner supplement: USD {70+i} per adult."),
    ]
    return hotel,dates,room_names,rows,expected,policies

def make_pdf(path,hotel,rows,policies,scan=False):
    plain=path.with_name("temporary-native.pdf") if scan else path
    p=canvas.Canvas(str(plain),pagesize=(700,550))
    def text(x,y,content,size=10):
        p.setFont("Helvetica",size);p.drawString(x,550-y,str(content))
    text(36,35,hotel,15)
    text(36,56,"Currency USD | Board BB | Contract 2027")
    xs=[36,170,255,460,664]; top=80; rh=28
    p.setLineWidth(0.8)
    for x in xs:p.line(x,550-top,x,550-(top+rh*len(rows)))
    for i,row in enumerate(rows):
        y=top+i*rh
        p.line(xs[0],550-y,xs[-1],550-y)
        for col,value in enumerate(row): text(xs[col]+4,y+18,value)
    y=top+rh*len(rows);p.line(xs[0],550-y,xs[-1],550-y)
    for j,(_,clause) in enumerate(policies):text(36,y+32+j*27,clause.replace("–","-"))
    p.showPage();p.save()
    if scan:
        with pdfplumber.open(str(plain)) as pdf:
            pdf.pages[0].to_image(resolution=144).original.convert("RGB").save(path,"PDF",resolution=144.0)
        plain.unlink()

def make_case(root,i,kind):
    folder=root/f"{i:02d}-{kind}";folder.mkdir(parents=True,exist_ok=True)
    hotel,dates,names,rows,expected,policies=gen_matrix(i,kind)
    if kind=="ambiguous_xlsx":
        # True source value is 1,250, but the text deliberately does not resolve
        # the separator convention. Failing closed is safer than guessing.
        rows[1][2]="1,250"
        first=next(iter(expected));expected[first]=1250
    if kind.endswith("xlsx"):
        path=folder/"input.xlsx";w=Workbook();s=w.active;s.title=hotel[:31]
        s.append([hotel]);s.append(["Currency","USD"]);s.append(["Meal plan","BB"])
        for row in rows:s.append(row)
        s.append(["Notes"])
        for _,clause in policies:s.append([clause])
        w.save(path);w.close()
    else:
        path=folder/"input.pdf";make_pdf(path,hotel,rows,policies,scan=kind=="scan_pdf")
    # Stable independent structural expectations from generator values.
    rates={}
    for (room,a,b,meal,field),v in expected.items():
        rate=rates.setdefault((room,a,b,meal),Rate(room_name=room,season_label=f"{a} to {b}",meal_code=meal))
        setattr(rate,field,v)
    reference=ContractExtraction(source_filename=path.name,is_multi_hotel=False,detected_rate_type="Per Room Per Night" if kind=="unit_xlsx" else "Per Person Per Night",
        hotels=[HotelExtraction(metadata=HotelMetadata(name=hotel,currency="USD"),rooms=[RoomType(name=n,max_pax=4 if kind=="unit_xlsx" else None) for n in names],
        seasons=[Season(label=f"{a} to {b}",start_date=a.isoformat(),end_date=b.isoformat()) for a,b in dates],
        meal_plans=[MealPlanEntry(code="BB",canonical="Bed and Breakfast")],rates=list(rates.values()),child_policy=[])],
        supplements=[],notes=[ExtractionNote(category="Cancellation",note=policies[0][1],hotel_name=hotel),ExtractionNote(category="Special offer",note=policies[2][1],hotel_name=hotel)])
    # This reference is a base-grid/policy-text label, not a full semantic rule
    # ground truth. Separate live scorer must not treat it as full contract truth.
    (folder/"expected-base.json").write_text(reference.model_dump_json(indent=2))
    (folder/"expected-policy.json").write_text(json.dumps(policies,ensure_ascii=False,indent=2))
    return folder,path,expected,policies

def score_case(folder,path,expected,policies,kind):
    if kind.endswith("xlsx"): view=read_excel(path)
    elif kind=="scan_pdf": view=recover_entire_pdf(path)
    else: view=_attach_native_pdf_cells(path,read_light(path))
    matrices,issues=discover_matrices(view,"BB")
    actual=Counter()
    for m in matrices:
        for rate in m.rates.values():
            season=m.seasons[rate.season_label]
            for f in ("sgl","dbl","tpl","qdp","unit_rate","unavailable"):
                v=getattr(rate,f)
                if v is not None and (f!="unavailable" or v is True):
                    key=(rate.room_name,season.start_date,season.end_date,rate.meal_code,f)
                    actual[(key,v)]+=1
    truth=Counter(expected.items())
    correct=sum((actual&truth).values())
    # Every policy category independently authored in source must at least
    # have a candidate quote. This is NOT semantic parsing accuracy.
    clauses=collect_policy_clauses(view)
    kinds={c.category for c in clauses}
    found=sum(kind in kinds for kind,_ in policies)
    # Actual production draft writer, not mocked approval. If no draft exists,
    # the local parser cannot export anything.
    draft=review_draft(path.name,view)
    approved=False
    if draft:
        with tempfile.TemporaryDirectory() as tmp:
            out=write_extraction_bundle(draft,path.name,Path(tmp))
            with zipfile.ZipFile(out) as z: approved="REVIEW-REQUIRED.txt" not in z.namelist()
    return {"case":folder.name,"kind":kind,"expected":len(expected),"extracted":sum(actual.values()),
            "correct":correct,"present":len(set(k for k,v in actual)&set(expected)),
            "policy_categories_expected":len(policies),"policy_categories_found":found,
            "fallback_pages":sorted(view.fallback_pages),"unread_pages":view.unread_pages,
            "detected_matrices":len(matrices),"issues":issues,"automatic_local_approval":approved}

def main():
    ap=argparse.ArgumentParser();ap.add_argument("--out",type=Path,required=True);ap.add_argument("--count",type=int,default=40);args=ap.parse_args()
    args.out.mkdir(parents=True,exist_ok=True)
    kinds=["occupancy_xlsx","occupancy_pdf","unit_xlsx","scan_pdf","ambiguous_xlsx"]
    cases=[]
    for i in range(1,args.count+1):
        kind=kinds[(i-1)%len(kinds)]
        folder,path,expected,policies=make_case(args.out,i,kind)
        r=score_case(folder,path,expected,policies,kind);cases.append(r)
        print(folder.name,r["correct"],"/",r["expected"],"policy",r["policy_categories_found"],flush=True)
    def summarize(rows):
        t={k:sum(r[k] for r in rows) for k in ("expected","extracted","correct","present","policy_categories_expected","policy_categories_found")}
        return {**t,"count":len(rows),"precision":t["correct"]/t["extracted"] if t["extracted"] else None,
            "recall":t["correct"]/t["expected"],"completeness":t["present"]/t["expected"],
            "automatic_local_approval_rate":sum(r["automatic_local_approval"] for r in rows)/len(rows)}
    (args.out/"report.json").write_text(json.dumps({"scope":"synthetic local structured reader, not live AI or real supplier accuracy",
      "overall":summarize(cases),"by_layout":{k:summarize([r for r in cases if r["kind"]==k]) for k in kinds if any(r["kind"]==k for r in cases)},"cases":cases},indent=2))
if __name__=="__main__":main()
