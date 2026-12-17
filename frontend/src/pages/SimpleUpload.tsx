import ContractFieldReview from "../components/ContractFieldReview";
import { useCallback, useEffect, useRef, useState } from "react";

// In dev `/api` is proxied by Vite; in prod set VITE_API_BASE to the
// absolute backend URL, e.g. https://hotel-contract-backend.onrender.com/api.
const API_BASE = (import.meta as { env?: { VITE_API_BASE?: string } }).env?.VITE_API_BASE
  || "/api";

const POLL_MS = 3000;
// Stop checking if a job is still not finished this long after it started.
const GIVE_UP_MS = 45 * 60 * 1000;
const STORAGE_KEY = "contract-bundle-job";

type Phase = "idle" | "uploading" | "waiting" | "done" | "error";

type JobInfo = {
  id: string;
  status: "queued" | "running" | "done" | "failed";
  stage: string | null;
  fileName: string;
  error: string | null;
  queuePosition: number;
  elapsedSeconds: number;
  createdAt: string;
  reviewRequired?: boolean;
};

type Saved = { id: string; fileName: string; startedAt: number };

function loadSaved(): Saved | null {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    return raw ? (JSON.parse(raw) as Saved) : null;
  } catch {
    return null;
  }
}

function save(value: Saved | null) {
  try {
    if (value) window.localStorage.setItem(STORAGE_KEY, JSON.stringify(value));
    else window.localStorage.removeItem(STORAGE_KEY);
  } catch {
    /* storage blocked: the job still runs, it just won't survive a refresh */
  }
}

// Short, readable message for a failed response. The backend sends JSON
// {"detail": "..."}; a proxy in front of it sends a full HTML page.
async function errorMessage(res: Response): Promise<string> {
  const text = await res.text();
  try {
    const detail = JSON.parse(text)?.detail;
    if (detail) return typeof detail === "string" ? detail : JSON.stringify(detail);
  } catch {
    /* not JSON */
  }
  if (res.status === 502 || res.status === 503 || res.status === 504) {
    return "The server is restarting. Please try again in a minute.";
  }
  const plain = text.replace(/<[^>]*>/g, " ").replace(/\s+/g, " ").trim();
  return `Error ${res.status}: ${plain.slice(0, 200) || res.statusText}`;
}

function downloadUrl(id: string) {
  return `${API_BASE}/contracts/bundle-jobs/${id}/download`;
}

function startDownload(id: string) {
  // The server answers with "Content-Disposition: attachment", so the
  // browser saves the file and the page stays where it is.
  const a = document.createElement("a");
  a.href = downloadUrl(id);
  a.rel = "noopener";
  document.body.appendChild(a);
  a.click();
  a.remove();
}

function clock(seconds: number) {
  const m = Math.floor(seconds / 60);
  const s = seconds % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

export default function SimpleUpload() {
  const [file, setFile] = useState<File | null>(null);
  const [phase, setPhase] = useState<Phase>("idle");
  const [error, setError] = useState<string | null>(null);
  const [job, setJob] = useState<JobInfo | null>(null);
  const [saved, setSaved] = useState<Saved | null>(null);
  const [connectionTrouble, setConnectionTrouble] = useState(false);
  const timer = useRef<number | null>(null);
  const failures = useRef(0);
  // Bumped whenever polling stops, so a request still in flight from an
  // older loop does not start a second loop when it returns.
  const generation = useRef(0);

  const stopPolling = () => {
    generation.current += 1;
    if (timer.current !== null) window.clearTimeout(timer.current);
    timer.current = null;
  };

  const finish = useCallback((next: Phase, message: string | null = null) => {
    stopPolling();
    save(null);
    setPhase(next);
    setError(message);
  }, []);

  const poll = useCallback(
    async (current: Saved, gen: number) => {
      if (gen !== generation.current) return;
      if (Date.now() - current.startedAt > GIVE_UP_MS) {
        finish("error", "This is taking much longer than expected. Please upload the file again.");
        return;
      }
      try {
        const res = await fetch(`${API_BASE}/contracts/bundle-jobs/${current.id}`);
        if (res.status === 404) {
          finish("error", await errorMessage(res));
          return;
        }
        if (!res.ok) throw new Error(await errorMessage(res));
        const info = (await res.json()) as JobInfo;
        if (gen !== generation.current) return;
        failures.current = 0;
        setConnectionTrouble(false);
        setJob(info);
        if (info.status === "done") {
          finish("done");
          if (info.reviewRequired) save(current);
          else startDownload(info.id);
          return;
        }
        if (info.status === "failed") {
          finish("error", info.error || "Extraction failed.");
          return;
        }
      } catch {
        // The job keeps running on the server, so a dropped connection is
        // not a failure: keep checking.
        failures.current += 1;
        if (failures.current >= 2) setConnectionTrouble(true);
      }
      if (gen !== generation.current) return;
      timer.current = window.setTimeout(() => poll(current, gen), POLL_MS);
    },
    [finish],
  );

  // Pick up a job that was running when the page was closed or refreshed.
  useEffect(() => {
    const previous = loadSaved();
    if (previous) {
      setSaved(previous);
      setPhase("waiting");
      poll(previous, generation.current);
    }
    return stopPolling;
  }, [poll]);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!file) return;
    stopPolling();
    setPhase("uploading");
    setError(null);
    setJob(null);
    setConnectionTrouble(false);
    failures.current = 0;

    const fd = new FormData();
    fd.append("file", file);
    try {
      const res = await fetch(`${API_BASE}/contracts/bundle-jobs`, { method: "POST", body: fd });
      if (!res.ok) throw new Error(await errorMessage(res));
      const info = (await res.json()) as JobInfo;
      const current: Saved = { id: info.id, fileName: file.name, startedAt: Date.now() };
      save(current);
      setSaved(current);
      setJob(info);
      setPhase("waiting");
      const gen = generation.current;
      timer.current = window.setTimeout(() => poll(current, gen), POLL_MS);
    } catch (err) {
      setPhase("error");
      setError(
        err instanceof TypeError
          ? "Could not reach the server to upload the file. Check your connection and try again."
          : err instanceof Error
            ? err.message
            : String(err),
      );
    }
  }

  function reset() {
    stopPolling();
    save(null);
    setPhase("idle");
    setError(null);
    setJob(null);
    setSaved(null);
    setFile(null);
  }

  const busy = phase === "uploading" || phase === "waiting";
  const shownName = job?.fileName || saved?.fileName || file?.name;

  return (
    <main className={job?.reviewRequired && phase==="done" ? "mx-auto max-w-6xl p-6" : "mx-auto max-w-md p-8"}>
      <h1 className="text-2xl font-semibold text-slate-900">
        Hotel Contract Extractor
      </h1>
      <p className="mt-2 text-sm text-slate-600">
        Upload a hotel contract (PDF, Excel, Word or image). You get a ZIP
        with the moonstride hotel file, the supplements file and review notes.
      </p>

      <form
        onSubmit={submit}
        className="mt-6 space-y-4 rounded-lg border border-slate-200 bg-white p-6 shadow-sm"
      >
        <label className="block">
          <span className="text-sm font-medium text-slate-700">Contract file</span>
          <input
            id="contract-file"
            type="file"
            accept=".pdf,.doc,.docx,.odt,.rtf,.xls,.xlsx,.xlsm,.csv,.tsv,.ods,.ppt,.pptx,.odp,.txt,.md,.html,.htm,.json,.xml,.eml,.png,.jpg,.jpeg,.webp,.gif,.tif,.tiff,.bmp"
            onChange={(e) => setFile(e.target.files?.[0] ?? null)}
            disabled={busy}
            className="mt-2 block w-full rounded-md border border-slate-300 px-3 py-2 text-sm file:mr-3 file:rounded file:border-0 file:bg-slate-100 file:px-3 file:py-1.5 file:text-slate-700"
          />
          {file && (
            <span className="mt-1 block text-xs text-slate-500">
              {file.name} ({(file.size / 1024).toFixed(0)} KB)
            </span>
          )}
        </label>

        <button
          type="submit"
          disabled={!file || busy}
          className="w-full rounded-md bg-slate-900 px-4 py-2.5 text-sm font-medium text-white hover:bg-slate-800 disabled:cursor-not-allowed disabled:bg-slate-400"
        >
          {phase === "uploading"
            ? "Uploading…"
            : phase === "waiting"
              ? "Working…"
              : "Generate Bundle (ZIP)"}
        </button>

        {phase === "waiting" && (
          <div className="space-y-1 rounded border border-slate-200 bg-slate-50 px-3 py-2 text-sm text-slate-700">
            <p className="font-medium">{shownName}</p>
            <p>
              {job?.status === "queued"
                ? `Waiting for a free slot (number ${job.queuePosition} in line).`
                : `${job?.stage || "Reading the contract"}… ${job ? clock(job.elapsedSeconds) : ""}`}
            </p>
            <p className="text-xs text-slate-500">
              This usually takes 1 to 3 minutes, longer for big Excel files.
              You can leave this page open or come back to it later; the work
              carries on and the ZIP downloads when it is ready.
            </p>
            {connectionTrouble && (
              <p className="text-xs text-amber-700">
                Connection lost. Still trying; your contract is still being read.
              </p>
            )}
          </div>
        )}

        {error && (
          <div className="rounded border border-red-300 bg-red-50 px-3 py-2 text-sm text-red-700">
            {error}
          </div>
        )}

        {phase === "done" && job && (
          <div className="space-y-2 rounded border border-emerald-300 bg-emerald-50 px-3 py-2 text-sm text-emerald-800">
            <p>{job.reviewRequired ? "Review required. Import workbooks have been withheld. Download the review ZIP or review the source fields below." : "Verified bundle ready. Your ZIP should have started downloading."}</p>
            <p>
              If it didn't,{" "}
              <a className="font-medium underline" href={downloadUrl(job.id)}>
                download it here
              </a>
              . The link works for 24 hours.
            </p>
          </div>
        )}

        {(phase === "done" || phase === "error") && (
          <button
            type="button"
            onClick={reset}
            className="w-full rounded-md border border-slate-300 px-4 py-2 text-sm text-slate-700 hover:bg-slate-50"
          >
            Upload another contract
          </button>
        )}
      </form>
      {phase === "done" && job?.reviewRequired && <ContractFieldReview apiBase={API_BASE} jobId={job.id} fileName={job.fileName}/>}
    </main>
  );
}
