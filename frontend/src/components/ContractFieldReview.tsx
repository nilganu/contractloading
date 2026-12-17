import { useMemo, useState } from "react";

type ReviewField = { path: string; value: unknown; refs: string[]; editable: boolean };
type ReviewState = {
  revision: number;
  fields: ReviewField[];
  collections: Record<string, unknown>;
  decisions: Record<string, { reviewer: string; evidence: string }>;
  releaseProblems: string[];
  released: boolean;
  attestation: string;
};
const PAGE_SIZE = 40;

function display(value: unknown) {
  return typeof value === "string" ? value : JSON.stringify(value, null, 2) ?? "";
}

export default function ContractFieldReview({ apiBase, jobId, fileName }: { apiBase: string; jobId: string; fileName?: string }) {
  const base = `${apiBase}/contracts/bundle-jobs/${jobId}/review`;
  const [key, setKey] = useState("");
  const [actor, setActor] = useState("");
  const [state, setState] = useState<ReviewState | null>(null);
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [query, setQuery] = useState("");
  const [pendingOnly, setPendingOnly] = useState(true);
  const [page, setPage] = useState(0);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [evidence, setEvidence] = useState("");
  const [edit, setEdit] = useState<{path: string; value: string} | null>(null);
  const [attested, setAttested] = useState(false);
  const remaining = state ? state.fields.filter(f => !state.decisions[f.path]).length : 0;
  const filtered = useMemo(() => (state?.fields || []).filter(f =>
    (!pendingOnly || !state?.decisions[f.path]) &&
    (f.path + " " + display(f.value)).toLowerCase().includes(query.toLowerCase())
  ), [state, pendingOnly, query]);
  const current = filtered.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE);

  async function request(suffix = "", method = "GET", payload?: unknown) {
    const res = await fetch(base + suffix, {
      method, headers: {"X-Review-Key": key, "Content-Type": "application/json"},
      cache: "no-store", ...(payload === undefined ? {} : {body: JSON.stringify(payload)}),
    });
    if (!res.ok) {
      let detail = `Review request failed (${res.status}).`;
      try { const d = (await res.json()).detail; detail = typeof d === "string" ? d : JSON.stringify(d); } catch { /* keep status */ }
      throw new Error(detail);
    }
    return res;
  }
  async function run(fn: () => Promise<void>) {
    setBusy(true); setMessage("");
    try { await fn(); }
    catch (error) { setMessage(error instanceof Error ? error.message : String(error)); }
    finally { setBusy(false); }
  }
  function adopt(next: ReviewState) {
    setState(next); setSelected(new Set()); setPage(0); setEvidence(""); setEdit(null); setAttested(false);
  }
  async function fetchFile(suffix: string, name: string) {
    const res = await request(suffix);
    const url = URL.createObjectURL(await res.blob());
    const a = document.createElement("a"); a.href = url; a.download = name; a.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  function toggle(path: string, checked: boolean) {
    setSelected(old => { const next = new Set(old); checked ? next.add(path) : next.delete(path); return next; });
  }

  return <section className="mt-6 rounded-xl border border-slate-300 bg-white p-5 shadow-sm space-y-4">
    <div className="flex justify-between items-start gap-4 flex-wrap">
      <div><h2 className="text-xl font-semibold text-slate-900">Contract review</h2>
        <p className="mt-1 text-sm text-slate-600">Compare every field and policy finding with the original source. Corrections reset previous confirmations.</p></div>
      {state && <span className="rounded-full bg-amber-50 px-3 py-1 text-sm font-medium text-amber-800">{state.released ? "Human approved" : `${remaining} remaining`}</span>}
    </div>
    <div className="grid gap-3 sm:grid-cols-2">
      <label className="text-sm">Reviewer name<input className="mt-1 w-full rounded border p-2" value={actor} onChange={e=>setActor(e.target.value)} /></label>
      <label className="text-sm">Reviewer credential<input className="mt-1 w-full rounded border p-2" type="password" autoComplete="off" value={key} onChange={e=>setKey(e.target.value)} /></label>
    </div>
    <div className="flex flex-wrap gap-2">
      <button className="rounded bg-slate-900 px-4 py-2 text-white disabled:opacity-50" disabled={busy || !key || !actor.trim()} onClick={()=>run(async()=>adopt(await (await request()).json()))}>{state ? "Reload review" : "Open review"}</button>
      {state && <button className="rounded border px-4 py-2" disabled={busy} onClick={()=>run(()=>fetchFile("/source",fileName || "original-contract"))}>Download original source</button>}
    </div>
    {message && <p role="alert" className="rounded bg-red-50 p-3 text-sm text-red-800">{message}</p>}
    {state && <>
      <div className="text-sm text-slate-600">Revision {state.revision} · {state.fields.length - remaining} / {state.fields.length} confirmed</div>
      <div className="h-2 rounded bg-slate-100 overflow-hidden"><div className="h-full bg-emerald-600" style={{width: `${state.fields.length ? 100*(state.fields.length-remaining)/state.fields.length : 0}%`}} /></div>
      {!state.released && <>
        <div className="flex flex-wrap items-center gap-3">
          <input aria-label="Filter fields" placeholder="Search field, value or policy" value={query} onChange={e=>{setQuery(e.target.value);setPage(0)}} className="min-w-56 flex-1 rounded border p-2 text-sm" />
          <label className="flex gap-2 text-sm"><input type="checkbox" checked={pendingOnly} onChange={e=>{setPendingOnly(e.target.checked);setPage(0)}}/> Unconfirmed only</label>
        </div>
        <div className="overflow-auto border rounded-lg max-h-[520px]">
          <table className="w-full text-sm text-left">
            <thead className="sticky top-0 bg-slate-100 text-slate-700"><tr><th className="p-2">Select</th><th className="p-2">Field</th><th className="p-2">Value / source</th><th className="p-2">Action</th></tr></thead>
            <tbody>{current.map(f=><tr className="border-t align-top" key={f.path}>
              <td className="p-2"><input aria-label={`Select ${f.path}`} type="checkbox" checked={selected.has(f.path)} disabled={!!state.decisions[f.path]} onChange={e=>toggle(f.path,e.target.checked)}/></td>
              <td className="p-2 break-all font-mono text-xs">{f.path}</td>
              <td className="p-2 min-w-36"><pre className="whitespace-pre-wrap break-words font-sans">{display(f.value)}</pre>{f.refs.length>0 && <div className="text-xs text-slate-500 mt-1">{f.refs.join(", ")}</div>}{state.decisions[f.path] && <span className="text-emerald-700 text-xs">Confirmed</span>}</td>
              <td className="p-2">{f.editable && <button className="underline text-blue-800" onClick={()=>setEdit({path:f.path,value:JSON.stringify(f.value,null,2)})}>Correct</button>}</td>
            </tr>)}</tbody>
          </table>
          {current.length===0 && <p className="p-4 text-sm text-slate-500">No matching fields.</p>}
        </div>
        <div className="flex items-center justify-between text-sm">
          <button className="rounded border px-3 py-1 disabled:opacity-40" disabled={!page} onClick={()=>setPage(p=>p-1)}>Previous</button>
          <span>{filtered.length ? page*PAGE_SIZE+1 : 0}–{Math.min((page+1)*PAGE_SIZE,filtered.length)} of {filtered.length}</span>
          <button className="rounded border px-3 py-1 disabled:opacity-40" disabled={(page+1)*PAGE_SIZE>=filtered.length} onClick={()=>setPage(p=>p+1)}>Next</button>
        </div>
        <label className="block text-sm font-medium">Source location and reason for selected confirmations
          <textarea className="mt-1 w-full rounded border p-2 font-normal" rows={2} placeholder="Source page or sheet/cell and what you checked" value={evidence} onChange={e=>setEvidence(e.target.value)} />
        </label>
        <button className="rounded bg-slate-900 text-white px-4 py-2 disabled:opacity-40" disabled={busy||!selected.size||evidence.trim().length<5||!actor.trim()} onClick={()=>run(async()=>adopt(await (await request("/confirm","POST",{revision:state.revision,reviewer:actor,paths:Array.from(selected),evidence})).json()))}>Confirm {selected.size} selected fields</button>
        <details className="rounded border p-3 text-sm"><summary className="cursor-pointer font-medium">Add or remove missing records (advanced)</summary>
          <p className="my-2 text-slate-600">Edit a complete record collection as JSON. Only use this for a source-supported correction.</p>
          <div className="flex flex-wrap gap-2">{Object.keys(state.collections).map(path=><button key={path} className="rounded border px-2 py-1 text-xs" onClick={()=>setEdit({path,value:JSON.stringify(state.collections[path],null,2)})}>{path}</button>)}</div>
        </details>
        {edit && <div className="rounded border-2 border-blue-200 p-3 space-y-2">
          <p className="font-medium text-sm">Correction: {edit.path}</p>
          <textarea aria-label="Corrected JSON value" rows={6} className="w-full rounded border p-2 font-mono text-sm" value={edit.value} onChange={e=>setEdit({...edit,value:e.target.value})}/>
          <p className="text-xs text-slate-500">Enter valid JSON (strings in quotes, null for unknown). Use the source location and reason above.</p>
          <div className="flex gap-2"><button className="rounded bg-blue-800 px-3 py-2 text-white disabled:opacity-40" disabled={busy||evidence.trim().length<5} onClick={()=>run(async()=>adopt(await (await request("","PATCH",{revision:state.revision,reviewer:actor,path:edit.path,value:JSON.parse(edit.value),reason:evidence})).json()))}>Save correction</button>
          <button className="rounded border px-3 py-2" onClick={()=>setEdit(null)}>Cancel</button></div>
        </div>}
        <div className="rounded border p-3 space-y-3">
          <h3 className="font-semibold">Release reviewed import</h3>
          {state.releaseProblems.length>0 && <div className="text-sm text-red-800"><p>Blocking structural or mapping issues:</p><ul className="list-disc pl-5">{state.releaseProblems.map(p=><li key={p}>{p}</li>)}</ul></div>}
          <label className="flex items-start gap-2 text-sm"><input className="mt-1" type="checkbox" checked={attested} onChange={e=>setAttested(e.target.checked)}/>{state.attestation}</label>
          <button className="rounded bg-emerald-700 text-white px-4 py-2 disabled:opacity-40" disabled={busy||remaining!==0||!!state.releaseProblems.length||!attested} onClick={()=>run(async()=>adopt(await (await request("/release","POST",{revision:state.revision,reviewer:actor,attestation:state.attestation})).json()))}>Approve and generate import ZIP</button>
        </div>
      </>}
      {state.released && <button className="rounded bg-emerald-700 px-4 py-2 text-white" disabled={busy} onClick={()=>run(()=>fetchFile("/download","human-approved-moonstride-bundle.zip"))}>Download human-approved ZIP</button>}
    </>}
  </section>;
}
