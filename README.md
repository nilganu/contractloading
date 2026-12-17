# Hotel Contract Extraction & Review System

A full-stack system that ingests hotel supplier contracts (XLSX, XLS, PDF, DOCX, images),
extracts structured hotel / rate / room / child-policy data through a deterministic-first
pipeline with an OpenAI LLM extraction stage, lets humans review and edit the output, and
exports a Moonstride-compatible Excel import workbook.

## Architecture

```
Uploaded file
  -> file-type detection
  -> deterministic parser (openpyxl / pdfplumber / python-docx)
  -> OCR / vision fallback (only when needed)
  -> normalized intermediate representation (IR)
  -> OpenAI LLM extraction into strict JSON
  -> JSON schema validation (Pydantic)
  -> normalization + business validation
  -> human review UI (React)
  -> final XLSX export (openpyxl)
```

The LLM never writes the workbook directly. It returns JSON. The backend
validates, normalizes, and exports.

## Tech stack

- **Backend** : Python 3.11+, FastAPI, SQLite (SQLAlchemy), Pydantic v2,
  openpyxl, pdfplumber, python-docx, pillow, OpenAI SDK, pytest.
- **Frontend** : React 18, TypeScript, Vite, TanStack Table, TanStack Query,
  Vitest + React Testing Library.

## Repository layout

```
backend/                Python FastAPI backend
  app/
    api/                HTTP routes
    services/
      parsers/          excel, pdf, docx, image parsers
      classifier.py     sheet / page classifier
      ir_builder.py     normalized intermediate representation
      llm_extractor.py  OpenAI extraction wrapper
      normalizer.py     post-extraction normalization
      validator.py      business / blocking rule validator
      exporter.py       XLSX export
      jobs.py           in-memory + sqlite job service
      audit.py          audit log
    schemas/            Pydantic schemas (data model)
    db.py               SQLAlchemy / SQLite setup
    config.py           app config and .env loading
    main.py             FastAPI app
  prompts/              prompt files (versioned)
  storage/              uploads + exports (gitignored)
  tests/                pytest suite
  requirements.txt
  .env.example
frontend/               React + Vite + TS review UI
  src/
    pages/              Upload, Job, Review screens
    components/         Grid, Tabs, Source Preview, ...
    api/                fetch client wrapping backend
    hooks/              react-query hooks
    types/              shared TS types mirroring backend
  package.json
  vite.config.ts
fixtures/               Local sample contracts (do not commit supplier documents)
exports_samples/        Reference / generated XLSX exports
```

## Setup

### 1. Backend

```bash
cd backend
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt

cp .env.example .env
# edit .env and set OPENAI_API_KEY if you want real LLM extraction
# without an API key the system falls back to a deterministic stub extractor

uvicorn app.main:app --reload --port 8000
```

Backend runs on http://localhost:8000

### 2. Frontend

```bash
cd frontend
npm install
npm run dev
```

Frontend runs on http://localhost:5173 and proxies `/api` to the backend.

## Environment variables (`backend/.env`)

| Variable                | Purpose                                                  | Default              |
|-------------------------|----------------------------------------------------------|----------------------|
| `OPENAI_API_KEY`        | Required for LLM extraction                              | empty -> stub mode   |
| `OPENAI_MODEL`          | OpenAI chat completions model id                         | `gpt-4o`             |
| `OPENAI_VISION_MODEL`   | OpenAI vision-capable model id                           | `gpt-4o`             |
| `STORAGE_DIR`           | Where uploads + exports live                             | `./storage`          |
| `DATABASE_URL`          | SQLAlchemy URL                                           | `sqlite:///./hotel.db` |
| `CHILD_COLUMN_MODE`     | `dynamic_review` / `dynamic_export` / `strict_template`  | `dynamic_review`     |
| `PRESERVE_CHILD_POSITIONS` | `true` / `false`                                      | `true`               |
| `PROMPT_VERSION`        | Logged into audit                                        | `v1`                 |
| `PARSER_VERSION`        | Logged into audit                                        | `v1`                 |
| `ALLOWED_ORIGINS`       | CORS, comma separated                                    | `http://localhost:5173` |

## Run tests

```bash
# Backend
cd backend
pytest -q

# Frontend
cd frontend
npm test
```

## Use it

1. Open http://localhost:5173
2. Drop or pick a contract (XLSX, XLS, PDF, DOCX, PNG, JPG, JPEG, TIFF).
3. Fill defaults (supplier, country, currency, etc.) and pick a child-column mode.
4. Submit. Watch the timeline.
5. Open the review screen. Tabs:
   - Extraction summary
   - Hotel rows (editable grid with dynamic child columns)
   - Child policies
   - Extraction notes
   - Source preview
   - Validation issues
   - Raw normalized JSON
   - Audit
6. Fix any blocking errors. Edit cells. Move ambiguous values to Extraction Notes.
7. Click "Export XLSX". You get a Moonstride-compatible workbook with
   `Hotel` and `Extraction Notes` sheets.

## Export modes

| Mode             | Behavior                                                              |
|------------------|------------------------------------------------------------------------|
| `dynamic_review` | Used in UI. Dynamic child + child-position columns visible.            |
| `dynamic_export` | XLSX includes dynamic child columns derived from the contract.        |
| `strict_template`| XLSX uses only the fixed template columns. Unsupported child bands are moved to `Extraction Notes` with a warning. |

## Generalization features

The pipeline is designed for different document layouts and has five features
that make it work across varied contracts:

### 1. PDF strategy router ([backend/app/services/pdf_strategy.py](backend/app/services/pdf_strategy.py))

Picks the right extraction path per PDF based on parser diagnostics:

| Detected layout | Strategy chosen |
|---|---|
| Clean digital PDF, real text + numeric tables | `native_text_llm` — cheap text→LLM path |
| Form-style PDF with merged cells / scrambled OCR'd text | `two_call_vision` — skeleton-then-fill |
| Pure scan / no text at all | `vision_only` |
| User picks `extractionMode=text_only` | forced `native_text_llm` |
| User picks `extractionMode=vision_required` | forced `vision_only` |

The selected strategy appears in the Audit tab as `pdf_strategy_selected`.

### 2. Two-call vision extraction (skeleton → fill)

For visually complex tables (merged period cells, multi-board rows, child
policy rows below the rate table), single-shot vision collapses rows. The
two-call path ([direct_vision_extractor.py](backend/app/services/direct_vision_extractor.py))
runs:

- **Call A** ([prompts/direct-vision-skeleton-v1.txt](backend/prompts/direct-vision-skeleton-v1.txt)):
  list the room types (from the occupancy table), period date ranges
  (expanding stacked dates into separate periods + shared `priceRowGroup`),
  meal plans, per-room child-policy literals.
- **Call B** ([prompts/direct-vision-fill-v1.txt](backend/prompts/direct-vision-fill-v1.txt)):
  given the skeleton as a hard constraint, produce exactly
  `rooms × periods × meals` rows with filled prices.

### 3. Defensive cell audit ([backend/app/services/cell_audit.py](backend/app/services/cell_audit.py))

After extraction, every numeric price cell in the source vision tables is
compared against the prices that ended up in any Hotel row. **Unmapped
source cells become Extraction Notes**, so a value visible in the PDF can
never silently disappear. The Audit tab shows the cell-audit stats:
`source_price_cells`, `mapped_price_values`, `unmapped_cells`, `rows_without_prices`.

### 4. Per-cell metadata + review state

`HotelRow._cellMeta` carries `{confidence, sourceRef}` per field. The
review grid colors low-confidence cells (yellow), tooltips show the
source reference, and `_reviewState` flips from `auto` → `edited` on user
edit (or `verified` when explicitly confirmed). Reviewers know what to
focus on.

### 5. Per-supplier template cache ([backend/app/services/supplier_templates.py](backend/app/services/supplier_templates.py))

On every successful export, the structural skeleton (rooms, periods,
meal plans, dynamic CHD columns) is persisted to
`backend/storage/templates/<supplier-slug>.json`. The next upload from
the same supplier passes this template into the LLM as a strong layout
hint so the model spends its budget on values, not on re-discovering the
structure.

### 6. Regression fixtures (`tests/regression/`)

Pytest-discovered regression suite. Each fixture is a directory with:

```
tests/regression/fixtures/<name>/
  input.<xlsx|pdf|docx|png>     # source contract
  options.json                  # optional upload-form defaults
  expected.json                 # known-good normalized output
```

To add a fixture:

```bash
mkdir backend/tests/regression/fixtures/my-supplier
cp /path/to/contract.xlsx backend/tests/regression/fixtures/my-supplier/input.xlsx
# review the result, then capture expected.json:
cd backend
python -m tests.regression.runner --record my-supplier
# commit input.xlsx, options.json (optional), expected.json
```

The runner uses the deterministic **stub extractor** (no live OpenAI
calls), so the test is reproducible across machines and CI. Any code or
prompt change that breaks a contract's expected output fails fast.

Run only regression tests:

```bash
cd backend
pytest tests/test_regression.py -v
```

## Document reader (live `/extract-and-export` path)

Before anything goes to OpenAI, [backend/app/extraction/reader.py](backend/app/extraction/reader.py)
builds an addressed text view of the contract:

| Input | Engine | What the model receives |
|---|---|---|
| `.xlsx` (and `.xls`, converted first) | own openpyxl grid | every visible cell as `F14=120`, formula results, merged ranges, `~~struck~~` cells, comments; hidden sheets/rows/columns left out. No file upload. |
| `.pdf` | Docling (layout + TableFormer, OCR only for scanned/image pages) | the PDF **and** per-page Markdown with tables |
| images, `.docx`, `.pptx`, `.html`, `.eml` | Docling | text/tables (+ the file where OpenAI accepts it) |

After extraction, [grounding.py](backend/app/extraction/grounding.py) checks every
extracted price against the numbers found in the source. Amounts not found, and
reader warnings (e.g. "values were OCR'd"), are listed in
`<name>-review-notes.xlsx`, the third file in the export ZIP.

- Docling is optional: `pip install -r requirements.txt -r requirements-docling.txt`.
  Without it PDFs/images go to OpenAI as raw files, as before. It needs about
  2 GB RAM, so on Render it needs a bigger plan than Starter. On a laptop CPU,
  a digital PDF takes about 5 s/page and a scanned one about 35 s/page (OCR).
- `READER_MODE=raw` in `backend/.env` turns the reader off (file-only, old behaviour).

### Accuracy benchmark

`backend/eval/` scores the pipeline field by field (hotels, rooms, seasons,
every rate cell, supplements, child bands) against **human-verified** answers:

```bash
cd backend
python -m eval.run_eval --draft my-case        # needs eval/cases/my-case/input.<ext>
# check draft.json against the contract, fix it, save as expected.json
python -m eval.run_eval --modes parsed raw     # A/B: reader vs raw file
```

Live OpenAI calls; costs the same as a normal extraction per case and mode.

## Known limitations

- OCR / vision uses OpenAI vision; if `OPENAI_API_KEY` is unset the image
  parser returns empty text and the LLM stage uses a deterministic stub.
- XLS (legacy) is parsed through openpyxl when possible, then through
  `xlrd` for `.xls` files. Encrypted workbooks are not supported.
- PDF table extraction uses pdfplumber's heuristics. Very visual PDFs fall
  back to vision automatically when `extraction_mode != text_only`.
- The shipping prompt is conservative: ambiguous rows go to Extraction Notes
  rather than fabricating numbers.

## Next recommended improvements

- Move job state from SQLite to Postgres + a real queue (rq / celery / arq).
- Plug Camelot / Tabula in for high-quality PDF table extraction (an
  additional `native_text_llm` enrichment before LLM).
- User accounts + scoped supplier-template store (so multiple users don't
  share a single template namespace).
- Persist edited rows as training data and replay them on future uploads
  from the same supplier (auto-correct from review history).
- Side-by-side source preview alignment: click a cell, show its source
  bbox highlighted on the rendered PDF page.
- Diff view between raw LLM output and edited result for audit trails.


## Source-grounded reader and review-only protection (opt-in rollout)

The existing Python/FastAPI and React architecture remains unchanged. Excel
uses its original visible cell grid; native PDF table cells now get stable
page/table/row/column IDs and bounding boxes. Azure Document Intelligence
Layout v4 (`2024-11-30`) is an optional alternate reader for PDF and image
inputs. Its row/column spans and polygons are retained, and pages are
scoped to the hotel where the existing splitter can identify them.

Configure `backend/.env`:

```dotenv
# parsed = local reader; raw = existing raw-only route; azure = opt-in cloud layout
READER_MODE=azure
AZURE_DOCUMENT_ENDPOINT=https://YOUR-RESOURCE.cognitiveservices.azure.com
AZURE_DOCUMENT_KEY=YOUR-RESOURCE-KEY
AZURE_DOCUMENT_TIMEOUT=180
# Default true; keep enabled for production.
STRICT_SOURCE_VALIDATION=true
# Optional one additional OpenAI pass for disputed occupancy prices only.
SOURCE_EVIDENCE_RETRY=true
```

Never commit resource credentials or confidential contract fixtures. Azure
is used only if explicitly selected. Before enabling it, obtain approval
for supplier document processing in your Azure region and configure data
retention/security according to your requirements.

The canonical response includes optional `source_cells` claims. Hotel metadata absent from the contract is left null rather than guessed; use a separately verified enrichment source if needed. The
backend validates exact active cell literals and the room/season/occupancy
context rather than accepting the same amount anywhere in a file. Exact
season dates require unambiguous dated source cells. Locale-ambiguous
amounts, cancelled cells, missing formula caches, unsupported or derived
amounts, incomplete hotels, verifier findings and unread pages produce
review notes. Child and supplement amounts remain review-required because
cell-level value equality does not prove every age/date/room/charge rule.
When the optional retry is enabled, only the disputed occupancy fields are
replaced and only when the replacement passes the independent check.

Strict mode withholds both import XLSX files while there is a `Source
ambiguity` finding. The ZIP instead contains `REVIEW-REQUIRED.txt`, the
review workbook and the canonical JSON. This is a conservative safety gate,
not a claim of 100% accuracy or a complete manual approval UI. With strict
mode explicitly off, legacy unstructured exports may continue with review notes; structurally reconstructed or whole-unit drafts always remain review-only. Never treat warnings as a successful verified import. Some
valid complex contracts will intentionally need review. Native table
coordinates can be incomplete and Azure OCR itself can be wrong.

Run the new offline regressions (no API keys):

```sh
cd backend
python -m unittest tests.test_source_evidence -v
pytest -q
```

For the live accuracy evaluation, use locally maintained, human-verified
`backend/eval/cases/<case>/expected.json` and the corresponding input;
compare against the same contracts and score each cell and missing/extra
records, not just the numeric values present in any position.

```sh
python -m eval.run_eval --modes parsed raw azure
```

This live benchmark requires configured OpenAI and Azure credentials, and
incurs provider charges. The Azure mode sends PDF/images to Azure; Excel
remains native and is not billed to Azure by this reader. No live benchmark
is implied by successful offline tests.


### Source-first structural matrix reader

The reader now re-enumerates base rates directly from source grid coordinates
when a table has a supported structural pattern. No supplier or hotel name,
filename, or fixed tariff values are used. The strategies cover dated
room/occupancy grids, period-by-board rows with explicit occupancy, a
separate period legend, and unit/bedroom-variant grids. Merged cells are
interpreted by their actual row/column spans, explicit unavailable values
are not zero prices, and disjoint periods are preserved separately.
Conflicting/unknown layouts require review rather than inferred prices.

Structural reconciliation replaces the model price matrix only on a unique
room-set association; the original model rooms, seasons, and rates are saved
in the review JSON. The matrix is independently re-enumerated and exact
coordinates, values and source references are compared. Corrected matrices
remain review-only while property identity, rate basis, currency, child
policies, supplements and restrictions are not fully verified. Entire-unit
prices (including bedroom variants) have a separate canonical field; the
Moonstride occupancy templates are not used to silently convert those
prices. A successful review bundle has a Base rate review worksheet with
the original cell references. An exhausted AI credit balance can yield a
locally reconstructed **review-only** draft when a unique matrix is found.

Strict source validation defaults to enabled. Unread pages, hidden sheets,
rows or columns, and unrecognized source matrix coverage are review
findings. Exact source season dates are not silently shortened in strict
mode. The generic strategies are deliberately conservative; no guarantee
is made for arbitrary unseen contracts, OCR accuracy or prices embedded in
free-form prose. A production release still requires blind, independently
labeled tests across suppliers, explicit import mapping for whole-unit
rates, and a human approval workflow for unresolved source findings.

Offline synthetic layout tests:

```sh
cd backend
pytest tests/test_rate_tables.py tests/test_source_evidence.py -q
```

### Human source review, local PDF recovery and quality benchmarks

The canonical background upload workflow now attempts native PDF text and
local Tesseract OCR on missing/unread Azure pages. Local recovery never
fabricates table coordinates and is always a source-review finding. Install
the Tesseract system executable and language packs on the backend host
(e.g. tesseract-ocr and tesseract-ocr-eng on Debian/Ubuntu). PDF rendering
uses the existing pdfplumber/PDFium dependency. Without the executable the
native text fallback still works, but scans may remain unread. Limits:
LOCAL_PAGE_FALLBACK=true, LOCAL_FALLBACK_MAX_PAGES=64,
LOCAL_OCR_LANGUAGE=eng, LOCAL_OCR_TIMEOUT=20 (seconds per OCR page).
The fallback does not measure OCR correctness or verify every table cell.

The policy inventory preserves source excerpts and source references for
child/infant pricing, special offers, mandatory/optional supplements,
cancellation/no-show, payment/tax and booking restrictions. The independent
verifier checks semantic scope, including age/dates/blackouts/charge basis.
The excerpts are lexical candidates, not a guarantee of complete semantic
extraction. Cancellation and free-form offer terms remain review data rather
than being silently converted to rate rows.

For a review-required background bundle:

1. Configure a strong REVIEW_APPROVAL_KEY on the backend only; never
   commit the key or expose it as a Vite environment variable. Access over
   HTTPS. If unset, approval routes are disabled.
2. Upload through the simple canonical bundle page. A withheld ZIP is still
   downloadable. Open the review panel with the operator credential and
   download the immutable original source (retained with the review job
   under the existing retention policy).
3. Correct individual fields or explicitly replace a record collection JSON
   to add/remove rows. Review notes and policy excerpts are immutable.
   Each change clears prior field confirmations (dependencies may have
   changed), invalidates altered source-cell claims and increments revision.
4. Compare selected fields against the source, enter the source location
   and reasoning, and confirm. All fields, including null/empty values,
   original findings and policy excerpts, must be confirmed. Concurrent
   stale changes are rejected.
5. After complete-source attestation, the server validates the canonical
   mapping and writes a separate, immutable human-approved ZIP with
   HUMAN-APPROVAL.json (revision, source/document hashes, actor, evidence and
   correction audit). No export if required confirmations or structural
   checks remain. Whole-unit pricing without an approved template mapping,
   duplicate/orphan coordinates and unassigned property candidates remain
   hard blockers. The original review ZIP remains unchanged.

The shared operator credential is a deployment-level guard, not per-user
authentication; reviewer names are self-declared. Integrate the application's
SSO/RBAC and production audit/retention controls before multi-user deployment.
The legacy JSON job export route is disallowed while strict validation is
enabled; use the canonical upload/review path instead. Strict source validation
defaults to true and is enabled in the deployment template.

**Benchmark** (local only, does not request cloud credentials):

    cd backend
    pip install -r requirements.txt -r requirements-eval.txt
    python -m eval.synthetic_suite --out /tmp/synthetic-contracts --count 40

This creates original synthetic Excel/PDF and scan fixtures plus independent
base-grid expectations, testing the local structured reader and policy-category
candidate coverage. Scan/ambiguous inputs deliberately test abstention. Do not
interpret the result as live Azure/OpenAI or unseen real supplier accuracy.
For independently human-labeled complete contracts, run
python -m eval.run_eval --case-dir /private/holdout --modes azure.
Each directory must contain one input file and human-verified expected.json.
Metrics include exact business-field precision, recall, completeness,
wrong/missing/extra fields, actual automatic export rate and false automatic
approvals. Synthetic base references (expected-base.json) are not full-contract
truth and must not be fed into the full scorer as such.
Private fixtures and outputs are excluded from Git.
