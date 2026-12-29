# IRIS-BLP-SL — Planning & Environmental Notices Collector (Saarland)

Self-contained collector for planning notices (Bebauungspläne / Flächennutzungspläne / XPlanung)
and environmental-assessment data of the **Saarland**, harvested live from the public
**GeoPortal Saarland** (<https://geoportal.saarland.de>) and written as JSONL to
`/output/events.jsonl`.

```bash
docker build -t iris-collector .
docker run -v $(pwd)/output:/output iris-collector
```

---

## 1. Project overview

`collector.py` is a single Python script (two dependencies: `requests`, `pypdf`). On every run it

1. harvests all individual **Bebauungsplan** and **Flächennutzungsplan** records from the portal's
   catalogue service (CSW),
2. refines their procedure type with the official plan type published in the portal's
   **XPlanung**-based INSPIRE services (WFS),
3. collects the **wind-energy permitting procedures** layer, the portal's dataset that carries an
   environmental-assessment / permitting status (UVP),
4. downloads a budgeted number of plan documents (PDF) and extracts their text,
5. upserts everything into `events.jsonl` keyed by a deterministic SHA-256 id.

There is no database, no credential, no API key, no internal system and no mock or sample data:
every record comes from a live request to `geoportal.saarland.de` made during the run.

## 2. Objectives

| Requirement of the assignment | How it is met |
|---|---|
| Query the real live public source | Three public interfaces of `geoportal.saarland.de` (section 3/4); nothing is bundled or generated |
| Exactly the nine JSONL keys | Fixed key order, validated before writing (section 10) |
| Clean pagination | Three paginated interfaces, each with verified termination conditions (section 12) |
| Polite rate limiting | Sequential requests, 0.5 s pause, `Retry-After` honoured (section 14) |
| Deterministic `event_id_hash`, no duplicates on re-runs | `SHA-256(source_portal + unique source reference)`, upsert + atomic write (section 11) |
| Runs locally in Docker, writes `/output/events.jsonl` | `Dockerfile`, `OUTPUT_DIR=/output` (sections 7/8) |
| No access to internal systems / production databases | Only outbound HTTPS to the public portal |
| Exit code 0 on success | Exit codes in section 15 |

## 3. Verified data sources

All three were verified against the live portal on 2026-12-10 (requests, responses and paging
behaviour); none needs a login.

| # | Source (operator) | What it provides | Volume on 2026-12-10 | Access conditions stated by the source |
|---|---|---|---|---|
| 1 | **Katalogdienst der GDI Saarland (CSW 2.0.2)** — Landesamt für Vermessung, Geoinformation und Landentwicklung (LVGL) | One ISO 19139 metadata record per plan: title, municipality, dates, links to the plan documents (PDF) | 3,707 records match the Bebauungsplan query (35 of them are municipality-wide INSPIRE aggregates — keyword `inspireidentifiziert` or a title starting with `INSPIRE ` — and are skipped), 41 match the Flächennutzungsplan query | "Es gelten keine Zugriffsbeschränkungen. Für den CSW-Dienst gelten keine Nutzungsbeschränkungen." |
| 2 | **INSPIRE-WFS "Geplante Bodennutzung" (XPlanung-derived, INSPIRE PLU 4.0)** — one WFS 2.0 per municipality, LVGL | Official plan type of each plan (`plu:planTypeName`, XPlanung code list) and its official document link | 35 municipal services | Fees: "Keine"; "Alle Nutzungsarten sind frei, aber grundsätzlich wird nicht auf das Urheberrecht verzichtet." |
| 3 | **Windkraftanlagen Saarland** (layer `Energie_WFS:Windkraftanlagen`) — Landesamt für Umwelt- und Arbeitsschutz | Wind turbines with permitting procedure number and status `SACHSTAND` ("UVP Vorprüfungsverfahren", "laufendes Genehmigungsverfahren", "genehmigte Anlage") | 307 turbines in 124 procedures | "Es gelten keine Zugriffsbeschränkungen"; CC BY 4.0, attribution "© GDI-SL (Jahr)" |

The plan documents themselves (`https://geoportal.saarland.de/bplan/<Kommune>/….pdf`) are the
files linked from the catalogue records.

**Scope decisions (only what the source really supports):**

- *Environmental data.* The wind-turbine layer is the only dataset in the portal's catalogue whose
  records carry a procedure/assessment status: full-text searches of the catalogue on 2026-12-10
  for `UVP` and `Umweltverträglichkeit` match only this dataset and its services; `Umweltbericht`,
  `Umweltprüfung`, `Planfeststellung` and `Raumordnungsverfahren` match nothing. No further
  category is therefore produced. The environmental report of a Bebauungsplan is part of its
  Begründung PDF and is covered through `extracted_text` where that PDF has a text layer.
- *State-level plans* (Landesentwicklungsplan, Landschaftsprogramm) are static map layers, not
  notices, and are not collected.
- *XPlanung WFS as enrichment, not as a second record source.* Every plan in the WFS is also in the
  catalogue; emitting both would duplicate cases. The WFS therefore only refines `verfahrenstyp`.
- The portal has no `robots.txt` (HTTP 404); the collector stays far below any reasonable load
  (section 14).

## 4. API endpoints

All requests are `GET`. The collector does not use any other endpoint.

**4.1 Catalogue — CSW GetRecords** `https://geoportal.saarland.de/gdi-sl/csw`

| Parameter | Value |
|---|---|
| `service` / `version` / `request` | `CSW` / `2.0.2` / `GetRecords` |
| `typeNames`, `resultType`, `elementSetName` | `gmd:MD_Metadata`, `results`, `full` |
| `outputSchema` | `http://www.isotc211.org/2005/gmd` |
| `constraintLanguage`, `constraint_language_version` | `CQL_TEXT`, `1.1.0` |
| `constraint` (query 1) | `Type = 'dataset' AND (Title LIKE '%Bebauungsplan%' OR Subject = 'Bebauungsplan')` |
| `constraint` (query 2) | `Type = 'dataset' AND (Title LIKE '%Flächennutzungsplan%' OR Subject = 'Flächennutzungsplan')` |
| `startPosition`, `maxRecords`, `sortBy` | `1, 101, …`, `100`, `Identifier:A` |

```bash
curl -sG "https://geoportal.saarland.de/gdi-sl/csw" \
  --data-urlencode "service=CSW" --data-urlencode "version=2.0.2" \
  --data-urlencode "request=GetRecords" --data-urlencode "typeNames=gmd:MD_Metadata" \
  --data-urlencode "resultType=results" --data-urlencode "elementSetName=full" \
  --data-urlencode "outputSchema=http://www.isotc211.org/2005/gmd" \
  --data-urlencode "constraintLanguage=CQL_TEXT" --data-urlencode "constraint_language_version=1.1.0" \
  --data-urlencode "constraint=Type = 'dataset' AND (Title LIKE '%Bebauungsplan%' OR Subject = 'Bebauungsplan')" \
  --data-urlencode "startPosition=1" --data-urlencode "maxRecords=2" --data-urlencode "sortBy=Identifier:A"
```

The single record behind a catalogue event can be retrieved with
`…/gdi-sl/csw?service=CSW&version=2.0.2&request=GetRecordById&id=<fileIdentifier>&elementSetName=full&outputSchema=http%3A%2F%2Fwww.isotc211.org%2F2005%2Fgmd`
(this is the `pdf_oder_wfs_url` of records that have no PDF document).

**4.2 Service discovery — OGC API Features landing page**
`https://geoportal.saarland.de/spatial-objects/?f=json` lists the portal's WFS services (123 on
2026-12-10) with `id`, `title` and `accessUrl`. The collector takes the XPlanung services and the
id of the wind-energy service from this list instead of hard-coding them.

**4.3 XPlanung / INSPIRE Planned Land Use — WFS 2.0 GetFeature**
`https://geoportal.saarland.de/gdi-sl/inspirewfs_Geplante_Bodennutzung_XPlan_<Kommune>` with
`SERVICE=WFS&VERSION=2.0.0&REQUEST=GetFeature&TYPENAMES=<type>&COUNT=500&STARTINDEX=<n>` for the
feature types `plu:OfficialDocumentation` and `plu:SpatialPlan`.

```bash
curl -s "https://geoportal.saarland.de/gdi-sl/inspirewfs_Geplante_Bodennutzung_XPlan_Merzig?SERVICE=WFS&VERSION=2.0.0&REQUEST=GetFeature&TYPENAMES=plu:SpatialPlan&COUNT=2&STARTINDEX=0"
```

**4.4 Wind-energy permitting procedures — OGC API Features**
`https://geoportal.saarland.de/spatial-objects/<service id>/collections/Energie_WFS:Windkraftanlagen/items`
with `f=json&limit=100&offset=<n>` (the service id is 240 on 2026-12-10 and is discovered at run time).

```bash
curl -s "https://geoportal.saarland.de/spatial-objects/240/collections/Energie_WFS:Windkraftanlagen/items?f=json&limit=5&offset=0"
```

**4.5 Plan documents** — the PDF links found in the catalogue records; on 2026-12-10 all of them
are below `https://geoportal.saarland.de/bplan/`.

## 5. Architecture

```
                 ┌──────────────────────── collector.py ────────────────────────┐
 /spatial-objects/?f=json ──► discover_services()                               │
                 │                                                              │
 CSW GetRecords ─┼─► iter_csw_records() ─► parse_catalogue_record() ─┐          │
 (2 queries)     │                                                   ├─► events (dict keyed by event_id_hash)
 OGC API items ──┼─► iter_api_features() ─► collect_wind() ──────────┘          │
                 │                                                              │
 XPlanung WFS ───┼─► iter_wfs_features() ─► collect_xplan_index() ─► apply_plan_types()   (verfahrenstyp)
                 │                                                              │
 plan PDFs ──────┼─► DocumentExtractor (budget, cache) ─► extract_pdf_text()    (extracted_text)
                 │                                                              │
                 │   load_existing() + upsert ─► write_events() (sorted, atomic) ─► /output/events.jsonl
                 └──────────────────────────────────────────────────────────────┘
```

- `HttpClient` — the only place that talks to the network: timeouts, retries with exponential
  backoff, rate limit, size and wall-clock caps, XML/JSON response validation.
- Each source has an iterator that owns its pagination and a collector that maps source records
  to `Event` objects. Sources are independent: a failing source does not discard the others.
- `Event.to_record()` produces the nine-key output object; `write_events()` validates, sorts and
  writes atomically.

**Field mapping**

| Key | Catalogue records (Bebauungsplan / Flächennutzungsplan) | Wind-energy procedures |
|---|---|---|
| `event_id_hash` | `SHA-256(source_portal + "csw:" + fileIdentifier in lower case)` | `SHA-256(source_portal + "Energie_WFS:Windkraftanlagen/VERFAHRENS/" + procedure number)` |
| `source_portal` | `https://geoportal.saarland.de` | same |
| `bundesland` | `Saarland` | same |
| `kommune` | named geographic extent of the record (`EX_GeographicDescription`), else city of the record's contact; verbatim | `null` — the layer has no municipality attribute |
| `verfahrenstyp` | plan type from the XPlanung service if the plan is found there (e.g. `Qualifizierter Bebauungsplan`, `Vorhabenbezogener Bebauungsplan`), otherwise `Bebauungsplan` / `Flächennutzungsplan` | `Windkraftanlagen: <SACHSTAND>`, e.g. `Windkraftanlagen: laufendes Genehmigungsverfahren` |
| `titel` | `gmd:title`, original German wording | `NAMEN` (name of the wind farm), verbatim; `null` if the source has none |
| `datum` | publication date, else revision date, else creation date of the plan (`YYYY-MM-DD`); `null` if the source has no plausible date | earliest `IB_Datum` of the procedure's turbines; `null` for procedures without one (e.g. still running) |
| `pdf_oder_wfs_url` | the plan document (PDF): the one the text was extracted from, else the best-ranked one (text part > Begründung > drawing). Records without any PDF: the CSW `GetRecordById` URL of the record | the OGC API Features URL of the layer |
| `extracted_text` | text layer of the PDF in `pdf_oder_wfs_url` (`null` until extracted, or if it has none). Records without any PDF: the abstract of the catalogue record | the attribute values of all turbines of the procedure, one line per turbine |

`extracted_text` always stems from the resource named in `pdf_oder_wfs_url` of the same line; it
is never taken from anywhere else and never generated.

`verfahrenstyp` values use the names of the official XPlanung/INSPIRE code list
[`PlanTypeNameValue`](https://registry.gdi-de.org/codelist/de.xleitstelle.inspire_plu/PlanTypeNameValue)
verbatim, including its ASCII spellings (`Ergaenzungssatzung`, `Aussenbereichssatzung`,
`Sonstiges Planwerk Staedtebaurecht`).

## 6. Installation (without Docker)

Python 3.12 (the version used for all tests and in the Docker image):

```bash
python -m venv .venv
. .venv/bin/activate            # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
OUTPUT_DIR=./output python collector.py
```

Windows PowerShell:

```powershell
$env:OUTPUT_DIR = "./output"; python collector.py
```

Without `OUTPUT_DIR` the script writes to `/output` (the container path).

**Configuration** — every setting is an optional environment variable:

| Variable | Default | Meaning |
|---|---|---|
| `OUTPUT_DIR` | `/output` | Directory of `events.jsonl` |
| `REQUEST_DELAY_SECONDS` | `0.5` | Pause between two requests |
| `HTTP_CONNECT_TIMEOUT_SECONDS` | `15` | Connect timeout |
| `HTTP_READ_TIMEOUT_SECONDS` | `120` | Read timeout (per socket read) |
| `HTTP_MAX_RETRIES` | `4` | Retries per request (exponential backoff) |
| `CSW_PAGE_SIZE` | `100` | Catalogue page size (1–200) |
| `MAX_RECORDS` | `0` | Cap per catalogue query, `0` = unlimited (for quick smoke tests) |
| `ENABLE_XPLAN_WFS` | `1` | Refine `verfahrenstyp` through the XPlanung services |
| `ENABLE_WIND` | `1` | Collect the wind-energy procedures |
| `PDF_MAX_DOCUMENTS` | `25` | Maximum PDF downloads per run (`0` = none) |
| `PDF_MAX_BYTES` | `8000000` | PDFs larger than this are skipped |
| `PDF_TIME_BUDGET_SECONDS` | `420` | No new PDF download is started after this time in the PDF phase |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |

## 7. Docker build

```bash
docker build -t iris-collector .
```

The image is `python:3.12-slim` plus the two pinned packages from `requirements.txt` and
`collector.py`. No system packages, no build tools, no secrets. Built and tested with Docker
Engine 29.10.1: the build takes about one minute (base image pull included) and the image is
186 MB (section 18).

## 8. Docker run

```bash
docker run -v $(pwd)/output:/output iris-collector
```

Windows PowerShell: `docker run --rm -v "${PWD}/output:/output" iris-collector`

If the project path contains spaces, quote the volume argument in bash as well:
`docker run -v "$(pwd)/output:/output" iris-collector`. `--rm` only removes the stopped
container afterwards.

The run needs outbound HTTPS to `geoportal.saarland.de` only and takes 11 to 18 minutes with the
default settings, depending on how fast the portal answers: 4–6 minutes for the 39 catalogue
pages (the service needs several seconds per page), 2–4 minutes for the 35 XPlanung services and
up to ~7.5 minutes for the PDF phase (measured, section 18). Result: `./output/events.jsonl`.
Logs go to stdout.

Useful variations:

```bash
# quick smoke test (0.5 to 3 minutes, depending on the PDFs): 100 records per query, no WFS enrichment, 3 PDFs
docker run -e MAX_RECORDS=100 -e ENABLE_XPLAN_WFS=0 -e PDF_MAX_DOCUMENTS=3 -v $(pwd)/output:/output iris-collector

# spend more time on document text (results accumulate over runs, see section 13)
docker run -e PDF_MAX_DOCUMENTS=80 -e PDF_TIME_BUDGET_SECONDS=1800 -v $(pwd)/output:/output iris-collector

# metadata only, no PDF downloads
docker run -e PDF_MAX_DOCUMENTS=0 -v $(pwd)/output:/output iris-collector
```

`docker stop` (SIGTERM) and Ctrl+C are handled gracefully: the current request is finished and the
records collected so far are written (exit code 130).

## 9. Output format

- File: `<OUTPUT_DIR>/events.jsonl` (`/output/events.jsonl` in the container).
- UTF-8 without BOM, `\n` line ends, exactly one compact JSON object per line, no blank lines.
- German text is written as real characters (`ensure_ascii=False`), never escaped or transliterated.
- Every object has exactly the nine keys, always in the same order. Unknown values are `null`,
  never an empty string and never a made-up value.
- Deterministic order: `datum` descending (records without date last), then `kommune`, `titel`,
  `event_id_hash`.
- A second, small file `<OUTPUT_DIR>/.collector_state.json` remembers which PDFs turned out to be
  scans or too large, so they are not downloaded again. It is a cache, not a deliverable; deleting
  it is harmless.

Example line (real record from the live run on 2026-12-10, `extracted_text` shortened here):

```json
{"event_id_hash":"e09c4db03674463ed0d7f4cd540e39a414856048640bdd4926b42cefaa37724d","source_portal":"https://geoportal.saarland.de","bundesland":"Saarland","kommune":"Kirkel","verfahrenstyp":"Bebauungsplan","titel":"Bebauungsplan \"Sportanlage Palatia Limbach\"","datum":"2026-05-29","pdf_oder_wfs_url":"https://geoportal.saarland.de/bplan/Kirkel/BBPL_Begruendung/BBPL_Begruendung_PDF_Kirkel/Bplan_Sportanlage_Palatia_Limbach_10045115_76_Plan_Begruendung.pdf","extracted_text":"GEMEINDE KIRKEL
Ortsteil Limbach

Begründung zum Bebauungsplan
„Sportanlage Palatia Limbach“

… (20,730 characters in the file)"}
```

## 10. Schema

| Key | Type | Content |
|---|---|---|
| `event_id_hash` | string, 64 hex characters | SHA-256 id (section 11) |
| `source_portal` | string | `https://geoportal.saarland.de` |
| `bundesland` | string | `Saarland` |
| `kommune` | string or null | Municipality as named by the source |
| `verfahrenstyp` | string | Plan / procedure type (section 5) |
| `titel` | string or null | Original German title |
| `datum` | string `YYYY-MM-DD` or null | Date of the plan / procedure (section 5) |
| `pdf_oder_wfs_url` | string | URL of the document (PDF) or of the source record / feature service |
| `extracted_text` | string or null | Text extracted from the resource in `pdf_oder_wfs_url` |

`write_events()` refuses to write a record that does not have exactly these keys.

## 11. Idempotency

```python
event_id_hash = hashlib.sha256((source_portal + reference).encode("utf-8")).hexdigest()
```

- `source_portal` is `https://geoportal.saarland.de`.
- `reference` is the persistent identifier of the case in the source:
  `csw:<fileIdentifier of the catalogue record, lower case>` or
  `Energie_WFS:Windkraftanlagen/VERFAHRENS/<procedure number>`.
  Example: `sha256("https://geoportal.saarland.decsw:1cde054c-098f-4579-901a-9b3c8148a239")`
  = `169570ae99dafc939eabb1ebaa8ca0c2e9b86353656eb053e33e389419f82b0f` (the Flächennutzungsplan "Regionalverband Saarbrücken").
- The identifier, not a document URL, is hashed on purpose. A record keeps its id when its
  documents change or when a different PDF of the plan becomes the `pdf_oder_wfs_url`, and
  distinct cases stay distinct: in the collected data 75 document URLs are shared by 2–8 different
  plans (a plan and its amendments often link one consolidated text document), and all 124 wind
  procedures share the URL of their layer. A URL-based id would merge those cases.

Repeated runs never create duplicates:

1. Within a run, events live in a dictionary keyed by `event_id_hash`; records delivered twice
   (page overlaps, a record matching both catalogue queries) collapse into one.
2. At the end, the existing `events.jsonl` is loaded and **upserted**: a record with a known id
   replaces the old line, a new id adds a line.
3. The file is rewritten completely in the deterministic order through a temporary file and an
   atomic rename, so an interrupted run never leaves a half-written file.

Two consecutive runs produce a byte-identical file when the source has not changed and no new
PDF text was extracted (verified, section 18). Records that disappear from the source are kept:
the file is an archive of collected notices, a run never deletes lines.

## 12. Pagination

| Interface | Mechanism | Termination |
|---|---|---|
| CSW GetRecords | `startPosition` / `maxRecords=100`, stable order through `sortBy=Identifier:A`; the next position is taken from the response attribute `nextRecord` | `nextRecord = 0`, empty page, `nextRecord` not advancing, or `nextRecord > numberOfRecordsMatched`; a warning is logged if fewer records than `numberOfRecordsMatched` were delivered |
| WFS 2.0 GetFeature (XPlanung) | `COUNT=500` / `STARTINDEX`; these services report `numberMatched="unknown"` | page shorter than `COUNT`, or a page without any new `gml:id` |
| OGC API Features (wind) | `limit=100` / `offset`; the portal only accepts fixed `limit` values and sends a `rel="next"` link even on the last page, so the link is not followed | page shorter than `limit`, or `offset >= numberMatched` |

Every loop additionally has a hard stop (1,000 pages) and de-duplicates by the record's own
identifier, so an unstable order on the server side cannot produce duplicates.

## 13. PDF extraction

- Library: `pypdf` (pure Python). It reads the **text layer** of a PDF.
- Document choice per plan: text part (*Textteil / Textliche Festsetzungen*) first, then
  *Begründung*, then the plan drawing. The PDF phase first tries the textual parts of all plans,
  newest plan first, and only then drawings.
- Budget per run: `PDF_MAX_DOCUMENTS` downloads, `PDF_TIME_BUDGET_SECONDS`, `PDF_MAX_BYTES` per file
  (checked against `Content-Length` before the body is transferred; the number of attempts
  including such size checks is limited to 4 × `PDF_MAX_DOCUMENTS`, at least 20) and 240 s per
  transfer. The
  budget exists because the document server is slow (single files below 8 MB took up to 2.5
  minutes) and many files are 10–60 MB; fetching the documents of all ~3,700 plans is a matter of
  many hours, not of one run.
- **Results accumulate.** Text extracted in an earlier run is reused from `events.jsonl`; files
  known to be scans or too large are remembered in `.collector_state.json`. A later run therefore
  continues with the next documents instead of repeating downloads. With the output directory
  mounted as a volume, running the container repeatedly (e.g. daily) fills in more text each time.
- **Measured on 2026-12-10** (269 different documents tried, the textual parts of the newest
  plans): 151 were larger than the 8 MB default limit and were not transferred, 118 were
  downloaded; 44 of those had a text layer, 74 were scans. Raising `PDF_MAX_BYTES` includes the
  larger files at the price of several minutes per file.
- **Scanned documents.** Many plans, and nearly all older ones, are scanned images without a text
  layer. For these `extracted_text` stays `null`. OCR was evaluated and deliberately not included: it needs the
  Tesseract engine with German language data and a PDF rasteriser in the image and minutes of CPU
  time for a single large plan sheet, which contradicts a small, quick, self-contained collector.
- Corrupt, encrypted or unreachable PDFs are logged and leave `extracted_text` at `null`; they are
  retried in a later run. A single unreadable page is reported as a warning and the remaining
  pages are kept. Text is never invented, summarised or translated.

## 14. Rate limiting

- Strictly sequential, one connection, one request at a time.
- At least `REQUEST_DELAY_SECONDS` (0.5 s) between the end of one request and the start of the
  next — for API calls, PDF downloads and retries alike.
- A default run sends about 140 requests in total (138 measured).
- HTTP 429/503 `Retry-After` headers are honoured; retries use exponential backoff (section 15).
- The client identifies itself with a descriptive `User-Agent`.

## 15. Error handling

| Situation | Behaviour |
|---|---|
| Connection error, timeout, truncated body, HTTP 408/425/429/500/502/503/504 | Retry with exponential backoff (1 s, 2 s, 4 s, 8 s; `Retry-After` if larger; max. 60 s), `HTTP_MAX_RETRIES` times |
| Other HTTP errors (e.g. 404) | No retry; reported |
| Invalid XML/JSON, OGC `ExceptionReport` (the CSW sends these with HTTP 200) | Treated as a source error with the service's message |
| One catalogue record cannot be parsed | Logged, skipped, the rest of the page is kept |
| One catalogue query or the wind layer fails | The other sources are still collected and written; exit code **2** |
| One XPlanung service fails | Warning only; the affected records keep the generic type `Bebauungsplan` |
| A PDF is too large, too slow, corrupt, encrypted or unreachable | Logged, `extracted_text` stays `null` |
| SIGINT / SIGTERM | Current request finishes, collected records are written, exit code **130** |
| Output directory not writable | Error message, exit code **1** |
| Nothing could be collected at all | Existing output is left untouched, exit code **1** |

Exit codes: `0` success · `1` fatal, nothing written · `2` partial result written, at least one
primary source failed · `130` interrupted.

## 16. Limitations

- **Text coverage is partial by design.** Only a budgeted number of PDFs is processed per run and
  scanned documents yield no text (no OCR). Records without text have `"extracted_text": null`.
- **Environmental data** is limited to what the portal publishes in structured form: the
  wind-energy permitting procedures. On 2026-12-10 the layer contains the statuses "genehmigte
  Anlage" and "laufendes Genehmigungsverfahren"; no feature currently has "UVP Vorprüfungsverfahren".
- **Wind records** have no municipality (`kommune` is `null`), share one `pdf_oder_wfs_url` (the
  layer) and are distinguished by their procedure number. `IB_Datum` is the layer's only date
  attribute; reading it as commissioning date is an interpretation (the metadata does not define it).
- **Source data is passed through as it is**, including its flaws: a few wind-farm names contain a
  literal `?` where the source lost an umlaut (e.g. `WP B?ckweiler`), some plan titles are file-like
  (`Bebauungsplan "Noerdlich_Amselweg"`), and municipality names are not harmonised (`Dillingen`
  and `Dillingen/Saar`, `Losheim` and `Losheim am See`).
- **Dates.** `datum` is the plan's publication date where the catalogue has one. Obvious errors in
  the source (years such as 0201 or 2036, the placeholder 1900-01-01) are not exported; the next
  date type is used or `datum` is `null`.
- **Plan types.** `verfahrenstyp` is refined only for plans whose document is found in the XPlanung
  service of the municipality; the others keep the generic `Bebauungsplan`.
- **Duplicates in the source.** Four pairs of catalogue records have the same title, municipality
  and date but different identifiers. They are separate records in the source and are kept as such.
- **No deletions.** Records removed from the source stay in `events.jsonl`.
- The portal's interfaces are not versioned for this purpose; if the operator changes them, the
  collector reports a source error instead of writing wrong data.

## 17. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `Output directory /output is not writable` | Mount a writable host directory: `-v $(pwd)/output:/output`. With SELinux add `:z`. On Windows PowerShell use `${PWD}` instead of `$(pwd)` |
| `docker: invalid reference format` or a wrong mount | The project path contains spaces; quote the volume argument: `-v "${PWD}/output:/output"` (PowerShell) or `-v "$(pwd)/output:/output"` (bash) |
| Run takes long | The catalogue service needs several seconds per page; the PDF phase is bounded by `PDF_TIME_BUDGET_SECONDS` (a transfer that has already started may finish, at most 240 s). For a quick check use `MAX_RECORDS=100`, `ENABLE_XPLAN_WFS=0`, `PDF_MAX_DOCUMENTS=0` |
| Files in `./output` belong to root (Linux) | The container runs as root so that it can write to any mounted directory; change the owner afterwards with `sudo chown -R $(id -u):$(id -g) output` |
| Many `"extracted_text": null` | Expected (section 13). Run again or raise `PDF_MAX_DOCUMENTS` / `PDF_TIME_BUDGET_SECONDS` |
| `Request failed (...); retry n/4` warnings | Transient network/server problem; handled automatically |
| Exit code 2 | A primary source failed after all retries; the log names it. The written file is valid but incomplete — run again later |
| Exit code 1, `No records collected` | No connection to `geoportal.saarland.de` (DNS, firewall, proxy). `requests` honours `HTTPS_PROXY`: `docker run -e HTTPS_PROXY=http://proxy:3128 …` |
| TLS errors behind an intercepting proxy | Mount the proxy CA and set `REQUESTS_CA_BUNDLE`: `-v /path/ca.pem:/ca.pem -e REQUESTS_CA_BUNDLE=/ca.pem` |
| Start from scratch | Delete `output/events.jsonl` and `output/.collector_state.json` |
| More detail | `-e LOG_LEVEL=DEBUG` |

## 18. Validation results

Everything in this section was executed on 2026-12-10 against the live portal. Nothing here is
estimated. Runs A–C were made before the final review; afterwards two log statements were changed
in `collector.py` (an unreadable PDF page and a skipped XPlanung enrichment are now reported as
warnings) and nothing else. Run D, the Linux checks, the static checks and all Docker tests were
made with the `collector.py` of this archive.

**Environment.** Docker Desktop 4.102.0 with the WSL 2 backend on Windows 11 (Docker Engine
29.10.1), image `python:3.12-slim` (Python 3.12.16), `requests` 2.32.5, `pypdf` 5.9.0.
Without Docker: Windows 11, Python 3.12.10, same package versions (runs A–D);
Ubuntu 26.04 under WSL 2, Python 3.14.4, same package versions (Linux checks).

**Docker** — `docker build -t iris-collector .` finished with exit code 0 in 69 s with the
`Dockerfile` of this archive; image 186 MB.

| Docker test | Command (PowerShell, project root) | Result |
|---|---|---|
| Run 1 | `docker run --rm -v "${PWD}/output:/output" iris-collector`, `./output` empty | Exit code 0 after 13.3 min, 152 requests. `events.jsonl` created on the host with 3,836 records: 38 + 1 catalogue pages (3,707 of 3,707 and 41 of 41 records delivered), 4 wind pages (307 of 307), 35 XPlanung services, plan type refined for 2,984 plans. PDF phase: 25 downloaded (15 with text, 10 scans), 13 over the size limit. No warning, no error. Same 3,836 ids as runs A–D; records differ only where one file has document text the other has not yet |
| Run 2 | same command, `./output` holding the 3,836 records of runs A–D | Exit code 0 after 11.0 min, 151 requests. 0 new, 3,836 updated, still 3,836 lines and the same ids. 42 texts reused without download, 25 further PDFs downloaded (2 with text, 23 scans), 12 over the size limit. Exactly 2 records changed (they gained text) |
| Run 3 | same command with `-e PDF_MAX_DOCUMENTS=0` | Exit code 0 after 9.4 min, 114 requests. 0 new, 3,836 updated. **File byte-identical to run 2** (SHA-256 `7ef1368d3babb132b0a2b8dd42bfcc1ddd37a481fcff43fa9cf2f78d1ad2eca1`) |
| No network | `docker run --rm --network none -e HTTP_MAX_RETRIES=1 …` into an empty directory | Every request retried once, each source reported as failed, exit code 1 after 7 s, no file written |
| Timeout | `-e HTTP_CONNECT_TIMEOUT_SECONDS=0.001 -e HTTP_READ_TIMEOUT_SECONDS=0.001 -e HTTP_MAX_RETRIES=1` | `ConnectTimeout` on every request, retried, exit code 1, no file written |
| `docker stop` | container stopped 26 s after start | Stopped within 3 s, exit code 130, the 295 records collected until then written as valid JSONL |
| Rate limit | 8 consecutive live requests through the collector's `HttpClient` inside the image | Pause between the end of one request and the start of the next: 0.500–0.501 s. Run 1 averaged one request per 5.2 s |

Before Docker run 2 the output of runs A–D was put back into `./output`, so that the document
text already extracted was reused instead of downloading the same PDFs from the portal again
(the 15 texts extracted in Docker run 1 are identical to those of the earlier runs).

**Static checks.** `python -m py_compile collector.py` — ok; `pyflakes` 4.1.0 — no findings;
`mypy` 2.4.1 — "no issues found".

**Runs without Docker** (all with exit code 0):

| Run | Settings | Result |
|---|---|---|
| A | defaults, empty output directory | 17.6 min, 138 requests. 3,836 records written (3,836 new): 3,712 plans from the catalogue (3,672 + 40; 35 aggregates skipped, 1 record matched by both queries collapsed) and 124 wind procedures (307 turbines). Plan type refined for 2,984 plans from 35 XPlanung services. PDF phase: 24 documents tried — 9 with text, 4 scans, 11 over the size limit. No warning, no error |
| B | same output directory, `PDF_MAX_DOCUMENTS=80`, `PDF_TIME_BUDGET_SECONDS=1800` | 31 min, 324 requests. Still 3,836 lines (0 new, 3,836 updated) with the identical set of ids. 9 texts reused without download; 80 further PDFs downloaded — 33 with text, 47 scans; 128 over the size limit. Compared with run A exactly 33 records differ, only in `extracted_text` (and `pdf_oder_wfs_url` for 9 of them). Two dropped connections were retried successfully |
| C | same output directory, `PDF_MAX_DOCUMENTS=0` | 6.4 min, 114 requests. 0 new, 3,836 updated, 42 texts reused, no download. **File byte-identical to run B** (SHA-256 `bde5f10a3ef15a481ab2b38d53ece35cae7a0f7deb7ac5ef7755eed7016090d7`) |
| D | same output directory, `PDF_MAX_DOCUMENTS=0`, final `collector.py` | 6.6 min, 114 requests. 0 new, 3,836 updated, 42 texts reused, no download. File again byte-identical (same SHA-256) |
| Linux | `MAX_RECORDS=100`, `ENABLE_XPLAN_WFS=0`, `PDF_MAX_DOCUMENTS=3`, empty directory | 36 s, 14 requests, 262 records, 3 PDFs downloaded (1 with text, 2 scans). Repeated with `PDF_MAX_DOCUMENTS=0`: 0 new, 262 updated, file byte-identical. (The same check with the pre-review code took 166 s and produced the identical file) |
| Linux, SIGTERM | defaults without XPlanung, `kill -TERM` after 24 s | exit code 130; the 197 records collected until then were written as valid JSONL |
| WFS paging | `iter_wfs_features()` on the Merzig service with page size 60 instead of 500 | 4 requests per feature type; exactly the same 193 features as with a single page, no duplicate |

**The sample `output/events.jsonl`** delivered with this submission (next to the archive, not
inside it) is the file written by Docker run 3. Checked with a separate validation script:

- 3,836 lines, 5,375,341 bytes, valid UTF-8 without BOM, every line a JSON object with exactly the
  nine keys in the required order; 3,836 distinct `event_id_hash` values (64 hex characters).
- The hash was recomputed from the formula in section 11 outside the collector: for the 42
  `GetRecordById` records from their own URL, and for 3,694 catalogue identifiers and 124 wind
  procedure numbers that had been harvested separately before the collector was written — every
  computed id is present in the file.
- `source_portal` and `bundesland` constant; every `pdf_oder_wfs_url` starts with
  `https://geoportal.saarland.de/`; all `datum` values are `YYYY-MM-DD` (1950-07-14 … 2026-05-29);
  the file is in the documented sort order.
- `verfahrenstyp`: Qualifizierter Bebauungsplan 1,956 · Bebauungsplan 1,060 · Einfacher
  Bebauungsplan 227 · Vorhabenbezogener Bebauungsplan 223 · Windkraftanlagen: genehmigte Anlage 111 ·
  Ergaenzungssatzung 90 · Innenbereichssatzung 63 · Flächennutzungsplan 41 · Sonstiges Planwerk
  Staedtebaurecht 27 · Windkraftanlagen: laufendes Genehmigungsverfahren 13 · Klarstellungssatzung 12 ·
  Aussenbereichssatzung 11 · Entwicklungssatzung 2.
- `null` values: `kommune` 124 (the wind procedures), `titel` 3 (wind procedures without a name in
  the source), `datum` 45, `extracted_text` 3,626.
- `extracted_text` is filled for 210 records: 44 plan documents (15,843 to 170,514 characters each,
  3.34 million characters in total, plans from 2017–2026), 124 wind procedures and 42 catalogue
  records without a PDF.

Quick re-check of any output file:

```bash
python -c "import json; rows=[json.loads(l) for l in open('output/events.jsonl', encoding='utf-8')]; print(len(rows), 'records,', len({r['event_id_hash'] for r in rows}), 'unique ids')"
```

**Logic checks** (throw-away scripts, not part of the archive): hash formula; URL canonicalisation;
date plausibility; document ranking and the plan join key; schema validation; upsert and
re-serialisation of the 3,836 real records without any change of the file; order, cache and budget
behaviour of the PDF phase with a stubbed HTTP client; parsing of 3,679 real catalogue records.

**Not implemented.** OCR (section 13). **Not tested:** Docker on a native Linux or macOS host —
the Docker tests ran on Docker Desktop for Windows with its Linux (WSL 2) engine.
