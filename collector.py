#!/usr/bin/env python3
"""IRIS-BLP-SL - Planning & Environmental Notices Collector for Saarland.

Collects real, public planning and environmental-assessment records from the
GeoPortal Saarland (https://geoportal.saarland.de) and writes them as an
idempotent JSONL dataset to ``<OUTPUT_DIR>/events.jsonl``.

Live interfaces used (all verified against the portal, no credentials needed):

1. CSW 2.0.2 catalogue ``/gdi-sl/csw`` (GetRecords, ISO 19139 full records)
   -> one record per Bebauungsplan / Flaechennutzungsplan incl. municipality,
   publication date and links to the plan documents (PDF).
2. INSPIRE "Geplante Bodennutzung" WFS 2.0 services (XPlanung-derived, one per
   municipality, discovered through ``/spatial-objects/``) -> official plan
   type (e.g. "Vorhabenbezogener Bebauungsplan") used to refine the
   ``verfahrenstyp`` of the catalogue records.
3. OGC API Features ``/spatial-objects/<id>/collections/
   Energie_WFS:Windkraftanlagen/items`` -> wind-energy permitting procedures
   with their procedural status (UVP pre-assessment / running / approved).

The script is self-contained: no database, no credentials, no mock data.

Exit codes: 0 = success, 1 = fatal (nothing collected), 2 = partial (output
written, but at least one primary source failed), 130 = interrupted.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import signal
import sys
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple
from urllib.parse import quote, urlsplit, urlunsplit

import requests
from pypdf import PdfReader

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

SOURCE_PORTAL = "https://geoportal.saarland.de"
BUNDESLAND = "Saarland"
CSW_URL = f"{SOURCE_PORTAL}/gdi-sl/csw"
FEATURE_API_URL = f"{SOURCE_PORTAL}/spatial-objects/"
USER_AGENT = "saarland-planning-notices-collector/1.0 (python-requests; public open-data harvest)"

OUTPUT_FILENAME = "events.jsonl"
STATE_FILENAME = ".collector_state.json"
SCHEMA_KEYS: Tuple[str, ...] = (
    "event_id_hash",
    "source_portal",
    "bundesland",
    "kommune",
    "verfahrenstyp",
    "titel",
    "datum",
    "pdf_oder_wfs_url",
    "extracted_text",
)

GMD_NS = "http://www.isotc211.org/2005/gmd"
NS = {
    "csw": "http://www.opengis.net/cat/csw/2.0.2",
    "gmd": GMD_NS,
    "gco": "http://www.isotc211.org/2005/gco",
    "gmx": "http://www.isotc211.org/2005/gmx",
    "wfs": "http://www.opengis.net/wfs/2.0",
    "gml": "http://www.opengis.net/gml/3.2",
    "plu": "http://inspire.ec.europa.eu/schemas/plu/4.0",
    "base2": "http://inspire.ec.europa.eu/schemas/base2/2.0",
}
XLINK_HREF = "{http://www.w3.org/1999/xlink}href"
GML_ID = "{http://www.opengis.net/gml/3.2}id"

# Page sizes accepted by the portal's OGC API Features proxy (it rejects others).
FEATURE_API_LIMITS = (1, 5, 10, 20, 50, 100, 200, 500, 1000, 2500)
WFS_PAGE_SIZE = 500
PDF_DOWNLOAD_SECONDS = 240.0  # wall-clock limit for one PDF transfer (the server is slow)
MAX_PAGES = 1000  # hard safety stop for every pagination loop
RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}

WIND_SERVICE_MARKER = "/Energie_WFS/"
WIND_SERVICE_FALLBACK_ID = "240"  # id observed live; only used if discovery fails
WIND_COLLECTION = "Energie_WFS:Windkraftanlagen"
XPLAN_SERVICE_MARKER = "inspirewfs_Geplante_Bodennutzung_XPlan_"

# Names of the XPlanung/INSPIRE code list "PlanTypeNameValue", verbatim as
# published (including its ASCII spellings such as "Ergaenzungssatzung"):
# https://registry.gdi-de.org/codelist/de.xleitstelle.inspire_plu/PlanTypeNameValue
PLAN_TYPE_LABELS = {
    "5_2_FPlan": "Flächennutzungsplan",
    "6_Bebauungsplan": "Bebauungsplan",
    "6_1_QualifizierterBPlan": "Qualifizierter Bebauungsplan",
    "6_2_VorhabenbezogenerBPlan": "Vorhabenbezogener Bebauungsplan",
    "6_3_EinfacherBPlan": "Einfacher Bebauungsplan",
    "6_4_Gruenordnungsplan": "Gruenordnungsplan",
    "6_5_VorhabenUndErschliessungsplan": "Vorhaben- Und Erschliessungsplan",
    "6_6_BebauungsplanZurWohnraumversorgung": "Bebauungsplan Zur Wohnraumversorgung",
    "7_InnenbereichsSatzung": "Innenbereichssatzung",
    "7_1_KlarstellungsSatzung": "Klarstellungssatzung",
    "7_2_EntwicklungsSatzung": "Entwicklungssatzung",
    "7_3_ErgaenzungsSatzung": "Ergaenzungssatzung",
    "8_AussenbereichsSatzung": "Aussenbereichssatzung",
    "9_SonstigeRaumbezogenePlanwerke": "Sonstige raumbezogene Planwerke",
    "9_2_SonstigesPlanwerkStaedtebaurecht": "Sonstiges Planwerk Staedtebaurecht",
    "9_4_ErhaltungssatzungVerordnungStaedtebaulicheGestalt": "Erhaltungssatzung/-verordnung Städtebauliche Gestalt",
    "9_5_ErhaltungssatzungVerordnungWohnbevoelkerung": "Erhaltungssatzung/-verordnung Wohnbevölkerung",
    "9_6_ErhaltungssatzungVerordnungUmstrukturierung": "Erhaltungssatzung/-verordnung Umstrukturierung",
    "9_7_VerordnungGebietMitAngespanntemWohnungsmarkt": "Verordnung Gebiet mit angespanntem Wohnungsmarkt",
}
PLACEHOLDER_DATE = date(1900, 1, 1)  # the catalogue uses 1900-01-01 for "date unknown"

log = logging.getLogger("collector")
STOP = threading.Event()  # set by SIGINT/SIGTERM -> graceful shutdown


class CollectorError(Exception):
    """Base class for all expected collector errors."""


class FetchError(CollectorError):
    """A HTTP request failed permanently (after retries)."""


class TooLargeError(FetchError):
    """A response body exceeded the configured size limit."""


class TooSlowError(FetchError):
    """A response body could not be transferred within the time limit."""


class SourceError(CollectorError):
    """A source answered, but not with a usable/valid payload."""


class Interrupted(CollectorError):
    """Raised when a shutdown signal was received."""


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        raise SystemExit(f"Invalid integer for {name}: {raw!r}")


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        raise SystemExit(f"Invalid number for {name}: {raw!r}")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    return default if not raw else raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Config:
    """Runtime configuration; every value can be overridden by an env variable."""

    output_dir: Path
    request_delay: float      # polite pause between two requests (seconds)
    connect_timeout: float
    read_timeout: float
    max_retries: int          # retries per request (exponential backoff)
    csw_page_size: int
    max_records: int          # 0 = unlimited; cap per catalogue query (smoke tests)
    enable_xplan: bool
    enable_wind: bool
    pdf_max_documents: int    # max. PDF downloads per run (0 disables downloads)
    pdf_max_bytes: int        # skip PDFs larger than this
    pdf_time_budget: float    # seconds; no new PDF download after this
    log_level: str

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            output_dir=Path(os.environ.get("OUTPUT_DIR", "").strip() or "/output"),
            request_delay=max(0.0, _env_float("REQUEST_DELAY_SECONDS", 0.5)),
            connect_timeout=_env_float("HTTP_CONNECT_TIMEOUT_SECONDS", 15.0),
            read_timeout=_env_float("HTTP_READ_TIMEOUT_SECONDS", 120.0),
            max_retries=max(0, _env_int("HTTP_MAX_RETRIES", 4)),
            csw_page_size=min(200, max(1, _env_int("CSW_PAGE_SIZE", 100))),
            max_records=max(0, _env_int("MAX_RECORDS", 0)),
            enable_xplan=_env_bool("ENABLE_XPLAN_WFS", True),
            enable_wind=_env_bool("ENABLE_WIND", True),
            pdf_max_documents=max(0, _env_int("PDF_MAX_DOCUMENTS", 25)),
            pdf_max_bytes=max(1, _env_int("PDF_MAX_BYTES", 8_000_000)),
            pdf_time_budget=max(0.0, _env_float("PDF_TIME_BUDGET_SECONDS", 420.0)),
            log_level=os.environ.get("LOG_LEVEL", "").strip().upper() or "INFO",
        )


# --------------------------------------------------------------------------- #
# HTTP client: timeouts, retries with exponential backoff, polite rate limit
# --------------------------------------------------------------------------- #


@dataclass
class Response:
    """Fully-read HTTP response."""

    url: str
    status: int
    headers: Dict[str, str]
    content: bytes


class HttpClient:
    """Sequential HTTP client that spaces requests and retries transient errors."""

    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": USER_AGENT, "Accept": "*/*"})
        self._last_request_end = 0.0
        self.request_count = 0

    def _pause(self, seconds: float) -> None:
        """Sleep, but wake up immediately on a shutdown signal."""
        if seconds > 0 and STOP.wait(seconds):
            raise Interrupted()
        if STOP.is_set():
            raise Interrupted()

    def _throttle(self) -> None:
        self._pause(self._last_request_end + self._cfg.request_delay - time.monotonic())

    def _attempt(self, method: str, url: str, params: Optional[Dict[str, Any]],
                 max_bytes: Optional[int], max_seconds: Optional[float]) -> Response:
        """One request attempt. Raises requests exceptions / FetchError."""
        timeout = (self._cfg.connect_timeout, self._cfg.read_timeout)
        started = time.monotonic()
        with self._session.request(method, url, params=params, timeout=timeout,
                                   stream=True, allow_redirects=True) as resp:
            if resp.status_code >= 400:
                raise requests.HTTPError(f"HTTP {resp.status_code}", response=resp)
            declared = resp.headers.get("Content-Length", "")
            if max_bytes and declared.isdigit() and int(declared) > max_bytes:
                raise TooLargeError(f"{declared} bytes declared (limit {max_bytes})")
            chunks: List[bytes] = []
            size = 0
            if method != "HEAD":
                for chunk in resp.iter_content(chunk_size=65536):
                    size += len(chunk)
                    if max_bytes and size > max_bytes:
                        raise TooLargeError(f"body exceeds limit of {max_bytes} bytes")
                    chunks.append(chunk)
                    if STOP.is_set():
                        raise Interrupted()
                    if max_seconds and time.monotonic() - started > max_seconds:
                        raise TooSlowError(f"transfer exceeded {max_seconds:.0f}s")
            return Response(resp.url, resp.status_code, dict(resp.headers), b"".join(chunks))

    def request(self, method: str, url: str, params: Optional[Dict[str, Any]] = None,
                max_bytes: Optional[int] = None, max_seconds: Optional[float] = None,
                retries: Optional[int] = None) -> Response:
        """Perform a rate-limited request; retry transient failures with backoff."""
        retries = self._cfg.max_retries if retries is None else retries
        for attempt in range(retries + 1):
            self._throttle()
            self.request_count += 1
            retry_after = 0.0
            try:
                return self._attempt(method, url, params, max_bytes, max_seconds)
            except (TooLargeError, TooSlowError, Interrupted):
                raise
            except requests.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else 0
                if status not in RETRY_STATUS:
                    raise FetchError(f"{method} {url} -> HTTP {status}") from exc
                header = exc.response.headers.get("Retry-After", "") if exc.response is not None else ""
                retry_after = float(header) if header.isdigit() else 0.0
                reason = f"HTTP {status}"
            except requests.RequestException as exc:  # connection, timeout, truncated body ...
                reason = f"{type(exc).__name__}: {exc}"
            finally:
                self._last_request_end = time.monotonic()
            if attempt >= retries:
                raise FetchError(f"{method} {url} failed after {attempt + 1} attempt(s): {reason}")
            backoff = min(60.0, max(retry_after, 2.0 ** attempt))
            log.warning("Request failed (%s); retry %d/%d in %.0fs: %s",
                        reason, attempt + 1, retries, backoff, url)
            self._pause(backoff)
        raise FetchError(f"{method} {url} failed")  # pragma: no cover - loop always returns/raises

    def get_xml(self, url: str, params: Optional[Dict[str, Any]] = None,
                retries: Optional[int] = None) -> ET.Element:
        """GET and parse XML (encoding taken from the XML declaration)."""
        resp = self.request("GET", url, params=params, retries=retries)
        try:
            root = ET.fromstring(resp.content)
        except ET.ParseError as exc:
            raise SourceError(f"Invalid XML from {resp.url}: {exc}") from exc
        if root.tag.endswith("ExceptionReport"):
            detail = " ".join("".join(root.itertext()).split())[:300]
            raise SourceError(f"Service exception from {resp.url}: {detail}")
        return root

    def get_json(self, url: str, params: Optional[Dict[str, Any]] = None) -> Any:
        resp = self.request("GET", url, params=params)
        try:
            return json.loads(resp.content)
        except ValueError as exc:
            snippet = resp.content[:200].decode("utf-8", "replace")
            raise SourceError(f"Invalid JSON from {resp.url}: {snippet!r}") from exc


# --------------------------------------------------------------------------- #
# Normalisation helpers
# --------------------------------------------------------------------------- #

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ufeff]")


def clean_line(value: Optional[str]) -> Optional[str]:
    """Normalise a single-line field (NFC, collapsed whitespace); '' -> None."""
    if value is None:
        return None
    value = unicodedata.normalize("NFC", _CONTROL_CHARS.sub(" ", value))
    return " ".join(value.split()) or None


def clean_text(value: Optional[str]) -> Optional[str]:
    """Normalise multi-line text, keeping paragraph breaks; '' -> None."""
    if not value:
        return None
    value = value.encode("utf-8", "ignore").decode("utf-8")  # drop lone surrogates
    value = unicodedata.normalize("NFC", value).replace("\r\n", "\n").replace("\r", "\n")
    value = _CONTROL_CHARS.sub("", value)
    lines = [" ".join(line.split()) for line in value.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip() or None


def canonical_url(url: Optional[str]) -> Optional[str]:
    """Canonicalise a URL without dropping meaningful parts.

    Lower-cases scheme/host, upgrades http->https for the portal host (the
    portal redirects), percent-encodes unsafe characters, drops the fragment.
    Path and query are otherwise kept verbatim.
    """
    if not url:
        return None
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return None
    host = parts.netloc.lower()
    scheme = "https" if host == urlsplit(SOURCE_PORTAL).netloc else parts.scheme.lower()
    path = quote(parts.path, safe="/%:@!$&'()*+,;=~-._")
    query = quote(parts.query, safe="/%:@!$&'()*+,;=~-._?")
    return urlunsplit((scheme, host, path, query, ""))


def parse_date(value: Optional[str]) -> Optional[date]:
    """Parse the date part of an ISO date/datetime; None if absent or invalid."""
    match = re.match(r"\s*(\d{4})-(\d{2})-(\d{2})", value or "")
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def pick_datum(dates: Dict[str, str], today: date) -> Optional[str]:
    """Publication date, else revision, else creation - plausible values only.

    The catalogue contains a few obvious typos (years 0201 or 2036) and the
    placeholder 1900-01-01; such values are skipped instead of being exported.
    """
    for kind in ("publication", "revision", "creation"):
        parsed = parse_date(dates.get(kind))
        if parsed and PLACEHOLDER_DATE < parsed <= today:
            return parsed.isoformat()
    return None


def make_event_id(reference: str) -> str:
    """Deterministic id: SHA-256 of source portal + unique source reference.

    The reference is the persistent identifier of the case in the source (the
    catalogue's fileIdentifier / the permitting procedure number), never a
    value that changes between runs.
    """
    return hashlib.sha256(f"{SOURCE_PORTAL}{reference}".encode("utf-8")).hexdigest()


def plan_key(pdf_url: str) -> Tuple[str, str]:
    """Join key for a plan document: (municipality folder, file stem), lower-case.

    Plan documents live under /bplan/<Kommune>/.../<stem>.pdf; drawing, text
    part and explanatory report of one plan share the same stem.
    """
    segments = [s for s in urlsplit(pdf_url).path.split("/") if s]
    folder = segments[1] if len(segments) > 2 and segments[0].lower() == "bplan" else ""
    stem = re.sub(r"\.pdf$", "", segments[-1] if segments else "", flags=re.I)
    return folder.lower(), stem.lower()


def document_rank(name: Optional[str], url: str) -> int:
    """Order the documents of a plan: textual parts first, drawings last."""
    probe = f"{name or ''} {url}".lower()
    if re.search(r"te?xt|texliche|festse", probe):
        return 0  # Textliche Festsetzungen / Textteil
    if "begr" in probe:
        return 1  # Begruendung
    if re.search(r"erg(ae|ä)nz|erl(ae|ä)ut", probe):
        return 2  # Ergaenzungen und Erlaeuterungen
    if "legende" in probe:
        return 4
    return 3  # plan drawing


# --------------------------------------------------------------------------- #
# Event model
# --------------------------------------------------------------------------- #


@dataclass
class Event:
    """One collected source record plus the working data needed to finish it."""

    reference: str                      # unique source reference (hash input)
    kommune: Optional[str]
    verfahrenstyp: Optional[str]
    titel: Optional[str]
    datum: Optional[str]
    record_url: str                     # the source record itself (CSW record / WFS items)
    record_text: Optional[str]          # text of that source record (abstract / attributes)
    documents: List[str] = field(default_factory=list)  # linked PDF urls, best first
    textual: int = 0                    # how many leading documents are textual parts
    pdf_url: Optional[str] = None       # PDF the text was extracted from
    pdf_text: Optional[str] = None      # text layer of that PDF

    @property
    def event_id(self) -> str:
        return make_event_id(self.reference)

    def to_record(self) -> Dict[str, Optional[str]]:
        """Serialise; extracted_text always stems from the resource in pdf_oder_wfs_url.

        Records with documents point to a PDF and carry that PDF's text layer
        (None until it has been extracted). Records without any document point
        to the source record itself and carry its own descriptive text.
        """
        if self.documents:
            url, text = self.pdf_url or self.documents[0], self.pdf_text
        else:
            url, text = self.record_url, self.record_text
        return {
            "event_id_hash": self.event_id,
            "source_portal": SOURCE_PORTAL,
            "bundesland": BUNDESLAND,
            "kommune": self.kommune,
            "verfahrenstyp": self.verfahrenstyp,
            "titel": self.titel,
            "datum": self.datum,
            "pdf_oder_wfs_url": url,
            "extracted_text": text,
        }


# --------------------------------------------------------------------------- #
# Source 1: CSW catalogue (Bebauungsplaene / Flaechennutzungsplaene)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CatalogueQuery:
    key: str
    verfahrenstyp: str
    constraint: str  # CQL_TEXT filter (the service does not support NOT)


CATALOGUE_QUERIES: Tuple[CatalogueQuery, ...] = (
    CatalogueQuery(
        "bebauungsplan", "Bebauungsplan",
        "Type = 'dataset' AND (Title LIKE '%Bebauungsplan%' OR Subject = 'Bebauungsplan')"),
    CatalogueQuery(
        "flaechennutzungsplan", "Flächennutzungsplan",
        "Type = 'dataset' AND (Title LIKE '%Flächennutzungsplan%' OR Subject = 'Flächennutzungsplan')"),
)


def _child_text(element: Optional[ET.Element]) -> Optional[str]:
    """Text of an ISO property (value sits in a gco:/gmx:/gmd: child element)."""
    if element is None:
        return None
    for child in element:
        if child.text and child.text.strip():
            return child.text.strip()
    return (element.text or "").strip() or None


def iter_csw_records(http: HttpClient, query: CatalogueQuery, cfg: Config) -> Iterator[ET.Element]:
    """Yield every gmd:MD_Metadata record of a catalogue query, page by page.

    Pagination follows the service contract verified live: ``startPosition`` /
    ``maxRecords`` with a stable ``sortBy=Identifier:A`` order; the response
    reports ``numberOfRecordsMatched`` and ``nextRecord`` (0 on the last page).
    """
    start, delivered = 1, 0
    seen: Set[str] = set()
    for _ in range(MAX_PAGES):
        params = {
            "service": "CSW", "version": "2.0.2", "request": "GetRecords",
            "typeNames": "gmd:MD_Metadata", "resultType": "results",
            "elementSetName": "full", "outputSchema": GMD_NS,
            "constraintLanguage": "CQL_TEXT", "constraint_language_version": "1.1.0",
            "constraint": query.constraint, "startPosition": start,
            "maxRecords": cfg.csw_page_size, "sortBy": "Identifier:A",
        }
        root = http.get_xml(CSW_URL, params)
        results = root.find("csw:SearchResults", NS)
        if results is None:
            raise SourceError(f"CSW response without SearchResults (startPosition={start})")
        try:
            matched = int(results.get("numberOfRecordsMatched", ""))
            next_record = int(results.get("nextRecord", "0") or 0)
        except ValueError as exc:
            raise SourceError(f"CSW paging attributes invalid (startPosition={start})") from exc
        records = results.findall("gmd:MD_Metadata", NS)
        fresh = 0
        for record in records:
            identifier = _child_text(record.find("gmd:fileIdentifier", NS))
            if identifier and identifier.lower() in seen:
                continue  # duplicate across page boundaries
            seen.add((identifier or "").lower())
            fresh += 1
            delivered += 1
            yield record
            if cfg.max_records and delivered >= cfg.max_records:
                log.info("[%s] MAX_RECORDS=%d reached - stopping early", query.key, cfg.max_records)
                return
        log.info("[%s] page startPosition=%d: %d records (%d new), %d/%d collected",
                 query.key, start, len(records), fresh, delivered, matched)
        if not records or next_record == 0 or next_record <= start or next_record > matched:
            if delivered < matched:
                log.warning("[%s] pagination ended at %d of %d matched records",
                            query.key, delivered, matched)
            return
        start = next_record
    raise SourceError(f"[{query.key}] pagination did not terminate after {MAX_PAGES} pages")


def parse_catalogue_record(record: ET.Element, query: CatalogueQuery, today: date) -> Optional[Event]:
    """Turn one ISO 19139 record into an Event; None for aggregate datasets."""
    identifier = _child_text(record.find("gmd:fileIdentifier", NS))
    if not identifier:
        raise ValueError("record without fileIdentifier")
    ident = record.find("gmd:identificationInfo/*", NS)
    citation = ident.find("gmd:citation/gmd:CI_Citation", NS) if ident is not None else None
    if ident is None or citation is None:
        raise ValueError(f"record {identifier} without citation")

    title = clean_line(_child_text(citation.find("gmd:title", NS)))
    keywords = {(_child_text(k) or "").lower()
                for k in ident.findall("gmd:descriptiveKeywords/gmd:MD_Keywords/gmd:keyword", NS)}
    if "inspireidentifiziert" in keywords or (title or "").startswith("INSPIRE "):
        return None  # municipality-wide INSPIRE aggregate, not an individual plan

    dates: Dict[str, str] = {}
    for ci_date in citation.findall("gmd:date/gmd:CI_Date", NS):
        code = ci_date.find("gmd:dateType/gmd:CI_DateTypeCode", NS)
        value = _child_text(ci_date.find("gmd:date", NS))
        if code is not None and value:
            dates.setdefault(code.get("codeListValue", ""), value)

    # Municipality: named geographic extent of the plan, else the contact's city.
    places = [_child_text(code) for code in ident.findall(
        ".//gmd:EX_GeographicDescription/gmd:geographicIdentifier/gmd:MD_Identifier/gmd:code", NS)]
    kommune = next((p for p in places if p and not p.isdigit() and p.strip() != BUNDESLAND), None) or _child_text(
        ident.find("gmd:pointOfContact/gmd:CI_ResponsibleParty//gmd:city", NS))

    documents: List[Tuple[int, int, str]] = []
    for position, resource in enumerate(record.findall(".//gmd:distributionInfo//gmd:CI_OnlineResource", NS)):
        url = canonical_url(_child_text(resource.find("gmd:linkage", NS)))
        if url and urlsplit(url).path.lower().endswith(".pdf"):
            name = _child_text(resource.find("gmd:name", NS))
            documents.append((document_rank(name, url), position, url))
    ordered = list(dict.fromkeys(url for _, _, url in sorted(documents)))
    textual = len({url for rank, _, url in documents if rank <= 2})  # these sort first

    lowered = (title or "").lower()
    if "flächennutzungsplan" in lowered:
        verfahrenstyp = "Flächennutzungsplan"
    elif "bebauungsplan" in lowered:
        verfahrenstyp = "Bebauungsplan"
    else:
        verfahrenstyp = query.verfahrenstyp

    record_url = (f"{CSW_URL}?service=CSW&version=2.0.2&request=GetRecordById"
                  f"&id={quote(identifier)}&elementSetName=full&outputSchema={quote(GMD_NS, safe='')}")
    kommune = re.sub(r"\s*\((?:ARS|AGS|RS)\b[^)]*\)\s*$", "", kommune or "")  # "St. Wendel (ARS: 1004...)"
    return Event(
        reference=f"csw:{identifier.lower()}",
        kommune=clean_line(kommune),
        verfahrenstyp=verfahrenstyp,
        titel=title,
        datum=pick_datum(dates, today),
        record_url=record_url,
        record_text=clean_text(_child_text(ident.find("gmd:abstract", NS))),
        documents=ordered,
        textual=textual,
    )


def collect_catalogue(http: HttpClient, cfg: Config, query: CatalogueQuery,
                      events: Dict[str, Event], today: date) -> None:
    """Harvest one catalogue query into ``events`` (keyed by event id)."""
    added = skipped = duplicates = failed = 0
    for record in iter_csw_records(http, query, cfg):
        try:
            event = parse_catalogue_record(record, query, today)
        except Exception as exc:  # one broken record must not sink the dataset
            failed += 1
            log.warning("[%s] skipping unparsable record: %s", query.key, exc)
            continue
        if event is None:
            skipped += 1
        elif event.event_id in events:
            duplicates += 1  # same record matched by another query
        else:
            events[event.event_id] = event
            added += 1
    log.info("[%s] done: %d events, %d aggregate datasets skipped, %d cross-query duplicates, "
             "%d unparsable", query.key, added, skipped, duplicates, failed)


# --------------------------------------------------------------------------- #
# Service discovery (OGC API Features landing page of the portal)
# --------------------------------------------------------------------------- #


def discover_services(http: HttpClient) -> List[Dict[str, Any]]:
    """List the WFS services the portal exposes through /spatial-objects/."""
    payload = http.get_json(FEATURE_API_URL, {"f": "json"})
    services = payload.get("service") if isinstance(payload, dict) else None
    if not isinstance(services, list):
        raise SourceError("feature API landing page has no 'service' list")
    return [s for s in services if isinstance(s, dict) and s.get("accessUrl")]


# --------------------------------------------------------------------------- #
# Source 2: INSPIRE "Geplante Bodennutzung" WFS (XPlanung) - plan types
# --------------------------------------------------------------------------- #


def iter_wfs_features(http: HttpClient, base_url: str, type_name: str) -> Iterator[ET.Element]:
    """Yield all features of a WFS 2.0 feature type using COUNT/STARTINDEX.

    These services report numberMatched="unknown"; paging therefore stops on a
    short page or on a page that brings no new gml:id.
    """
    start = 0
    seen: Set[Optional[str]] = set()
    for _ in range(MAX_PAGES):
        root = http.get_xml(base_url, {
            "SERVICE": "WFS", "VERSION": "2.0.0", "REQUEST": "GetFeature",
            "TYPENAMES": type_name, "COUNT": WFS_PAGE_SIZE, "STARTINDEX": start}, retries=1)
        if not root.tag.endswith("FeatureCollection"):
            raise SourceError(f"unexpected WFS root element {root.tag}")
        features = [member[0] for member in root.findall("wfs:member", NS) if len(member)]
        fresh = [f for f in features if f.get(GML_ID) not in seen]
        seen.update(f.get(GML_ID) for f in fresh)
        yield from fresh
        if len(features) < WFS_PAGE_SIZE or not fresh:
            return
        start += len(features)
    raise SourceError(f"WFS pagination did not terminate for {base_url}")


def collect_xplan_index(http: HttpClient, services: Sequence[Dict[str, Any]]) -> Dict[Tuple[str, str], str]:
    """Map plan_key -> PlanTypeNameValue code (e.g. 6_1_QualifizierterBPlan).

    Each plu:SpatialPlan references a plu:OfficialDocumentation feature whose
    document link is the same plan PDF the catalogue record links to.
    """
    index: Dict[Tuple[str, str], str] = {}
    targets = sorted((s for s in services if XPLAN_SERVICE_MARKER in str(s["accessUrl"])),
                     key=lambda s: str(s["accessUrl"]))
    for number, service in enumerate(targets, 1):
        base_url = str(service["accessUrl"]).rstrip("?&")
        try:
            links = {}
            for doc in iter_wfs_features(http, base_url, "plu:OfficialDocumentation"):
                link = canonical_url(doc.findtext(".//base2:DocumentCitation/base2:link", None, NS))
                if link:
                    links[doc.get(GML_ID)] = link
            plans = 0
            for plan in iter_wfs_features(http, base_url, "plu:SpatialPlan"):
                plans += 1
                type_element = plan.find("plu:planTypeName", NS)
                href = type_element.get(XLINK_HREF, "") if type_element is not None else ""
                plan_type = href.rstrip("/").rsplit("/", 1)[-1]
                if not plan_type:
                    continue
                for reference in plan.findall("plu:officialDocument", NS):
                    link = links.get(reference.get(XLINK_HREF, "").rsplit("#", 1)[-1])
                    if link:
                        index.setdefault(plan_key(link), plan_type)
            log.info("[xplan] %d/%d %s: %d plans, %d documents",
                     number, len(targets), service.get("title") or base_url, plans, len(links))
        except (FetchError, SourceError) as exc:  # enrichment only -> keep going
            log.warning("[xplan] skipping %s: %s", base_url, exc)
    return index


def apply_plan_types(events: Dict[str, Event], index: Dict[Tuple[str, str], str]) -> int:
    """Refine verfahrenstyp of Bebauungsplan events via their XPlanung twin."""
    matched = 0
    for event in events.values():
        if event.verfahrenstyp != "Bebauungsplan":
            continue
        plan_type = next((index[key] for key in map(plan_key, event.documents) if key in index), None)
        if plan_type:
            matched += 1
            event.verfahrenstyp = PLAN_TYPE_LABELS.get(
                plan_type, re.sub(r"^[\d_]+", "", plan_type) or "Bebauungsplan")
    return matched


# --------------------------------------------------------------------------- #
# Source 3: OGC API Features - wind-energy permitting procedures (UVP status)
# --------------------------------------------------------------------------- #


def iter_api_features(http: HttpClient, items_url: str, limit: int = 100) -> Iterator[Dict[str, Any]]:
    """Yield all features of an OGC API Features collection (limit/offset).

    The portal keeps sending a rel="next" link even on the last page, so the
    loop terminates on counts (short/empty page, numberMatched) instead.
    """
    if limit not in FEATURE_API_LIMITS:
        raise ValueError(f"limit must be one of {FEATURE_API_LIMITS}")
    offset = 0
    for _ in range(MAX_PAGES):
        page = http.get_json(items_url, {"f": "json", "limit": limit, "offset": offset})
        features = page.get("features") if isinstance(page, dict) else None
        if not isinstance(features, list):
            raise SourceError(f"feature API page without 'features' (offset={offset})")
        yield from (f for f in features if isinstance(f, dict))
        offset += len(features)
        matched = page.get("numberMatched")
        log.info("[wind] page offset=%d: %d features (numberMatched=%s)",
                 offset - len(features), len(features), matched)
        if len(features) < limit or (isinstance(matched, int) and offset >= matched):
            return
    raise SourceError("feature API pagination did not terminate")


def _format_number(value: Any) -> str:
    return str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)


def collect_wind(http: HttpClient, services: Sequence[Dict[str, Any]], events: Dict[str, Event],
                 today: date) -> None:
    """Collect wind-turbine permitting procedures (one event per VERFAHRENS number).

    The layer's SACHSTAND attribute carries the procedural status documented in
    the dataset metadata: "UVP Vorpruefungsverfahren", "laufendes
    Genehmigungsverfahren" or "genehmigte Anlage".
    """
    service_id = next((str(s.get("id")) for s in services
                       if WIND_SERVICE_MARKER in str(s["accessUrl"]) and s.get("id")), None)
    if service_id is None:
        service_id = WIND_SERVICE_FALLBACK_ID
        log.warning("[wind] service not found in discovery list; trying id %s", service_id)
    items_url = f"{FEATURE_API_URL}{service_id}/collections/{WIND_COLLECTION}/items"
    public_url = f"{items_url}?f=json"

    groups: Dict[str, List[Dict[str, Any]]] = {}
    seen: Set[str] = set()
    for feature in iter_api_features(http, items_url):
        props = feature.get("properties") or {}
        feature_id = str(props.get("gml_id") or feature.get("id") or "")
        if not feature_id or feature_id in seen:
            continue  # duplicate across pages / unusable feature
        seen.add(feature_id)
        procedure = props.get("VERFAHRENS")
        key = f"VERFAHRENS/{_format_number(procedure)}" if procedure is not None else f"feature/{feature_id}"
        groups.setdefault(key, []).append(props)

    for key, turbines in groups.items():
        turbines.sort(key=lambda p: (p["LFDNR"] if isinstance(p.get("LFDNR"), (int, float)) else float("inf"),
                                     str(p.get("gml_id"))))
        status = sorted({clean_line(str(p["SACHSTAND"])) or "" for p in turbines if p.get("SACHSTAND")})
        commissioned = sorted(d.isoformat() for d in (parse_date(str(p.get("IB_Datum") or "")) for p in turbines)
                              if d and PLACEHOLDER_DATE < d <= today)
        lines = []
        for props in turbines:
            pairs = [f"{name}: {_format_number(value)}" for name, value in props.items()
                     if value is not None and name not in {"gml_id", "OBJECTID", "RW", "HW"}]
            lines.append("; ".join(pairs))
        event = Event(
            reference=f"{WIND_COLLECTION}/{key}",
            kommune=None,  # the layer has no municipality attribute
            verfahrenstyp="Windkraftanlagen" + (f": {' / '.join(s for s in status if s)}" if status else ""),
            titel=next((clean_line(str(p["NAMEN"])) for p in turbines if p.get("NAMEN")), None),
            datum=commissioned[0] if commissioned else None,  # earliest IB_Datum (commissioning)
            record_url=public_url,
            record_text=clean_text("\n".join(lines)),
        )
        events.setdefault(event.event_id, event)
    log.info("[wind] done: %d turbines in %d procedures", len(seen), len(groups))


# --------------------------------------------------------------------------- #
# Document text extraction (PDF)
# --------------------------------------------------------------------------- #


def extract_pdf_text(data: bytes) -> Optional[str]:
    """Extract the text layer of a PDF; None if there is none (e.g. a scan)."""
    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError("PDF is password protected")
    pages = []
    for number, page in enumerate(reader.pages, 1):
        try:
            pages.append(page.extract_text() or "")
        except Exception as exc:  # a single broken page must not lose the rest
            log.warning("[pdf] page %d is unreadable and missing from the extracted text: %s: %s",
                        number, type(exc).__name__, exc)
    text = clean_text("\n\n".join(pages))
    return text if text and len(text) >= 20 else None


class DocumentExtractor:
    """Downloads plan PDFs within a budget and extracts their text.

    Nothing is downloaded twice: text extracted in earlier runs is reused from
    events.jsonl, and documents known to be unusable (no text layer / larger
    than the size limit) are remembered in a small state file next to it.
    """

    CANDIDATES_PER_EVENT = 2

    def __init__(self, http: HttpClient, cfg: Config, state: Dict[str, Dict[str, Any]],
                 cached_text: Dict[str, str]) -> None:
        self._http, self._cfg, self._state, self._cached = http, cfg, state, cached_text
        self._memo: Dict[str, Optional[str]] = {}
        self._started = time.monotonic()
        self._max_probes = max(20, 4 * cfg.pdf_max_documents)
        self.probes = self.downloads = self.cache_hits = 0
        self.scanned = self.too_large = self.errors = 0

    def _budget_left(self) -> bool:
        return (self.downloads < self._cfg.pdf_max_documents and self.probes < self._max_probes
                and time.monotonic() - self._started < self._cfg.pdf_time_budget)

    def _download(self, url: str) -> Optional[str]:
        self.probes += 1
        try:
            data = self._http.request("GET", url, max_bytes=self._cfg.pdf_max_bytes,
                                      max_seconds=PDF_DOWNLOAD_SECONDS, retries=1).content
        except TooLargeError as exc:  # detected from the headers, body not transferred
            self.too_large += 1
            self._state[url] = {"status": "too_large", "limit": self._cfg.pdf_max_bytes}
            log.info("[pdf] skipped (too large, %s): %s", exc, url)
            return None
        except FetchError as exc:
            self.errors += 1
            log.warning("[pdf] download failed: %s", exc)
            return None
        self.downloads += 1
        try:
            text = extract_pdf_text(data)
        except Exception as exc:  # corrupt / unsupported PDF
            self.errors += 1
            log.warning("[pdf] unreadable PDF %s: %s: %s", url, type(exc).__name__, exc)
            return None
        if text is None:
            self.scanned += 1
            self._state[url] = {"status": "no_text"}
            log.info("[pdf] no text layer (scanned document): %s", url)
            return None
        self._state.pop(url, None)
        log.info("[pdf] extracted %d characters: %s", len(text), url)
        return text

    def _resolve(self, url: str) -> Optional[str]:
        if url in self._memo:
            return self._memo[url]
        verdict = self._state.get(url, {})
        status = verdict.get("status")
        if url in self._cached:
            self.cache_hits += 1
            text: Optional[str] = self._cached[url]
        elif status == "no_text" or (status == "too_large"
                                     and verdict.get("limit", 0) >= self._cfg.pdf_max_bytes):
            text = None
        elif self._budget_left():
            text = self._download(url)
        else:
            return None  # not attempted: do not memoise, a later run will try
        self._memo[url] = text
        return text

    def run(self, events: Sequence[Event]) -> None:
        """Two passes, each newest plan first (recent plans are born-digital).

        Pass 1 tries the textual parts (Textteil / Begruendung) of every plan,
        pass 2 the plan drawings - those are mostly large scans, so the budget
        is spent on them only once no textual part is left to try.
        """
        ordered = sorted((e for e in events if e.documents), key=lambda e: e.event_id)
        ordered.sort(key=lambda e: e.datum or "", reverse=True)
        for textual_pass in (True, False):
            for event in ordered:
                if event.pdf_text:
                    continue
                head = event.documents[:self.CANDIDATES_PER_EVENT]
                for url in head[:event.textual] if textual_pass else head[event.textual:]:
                    text = self._resolve(url)
                    if text:
                        event.pdf_text, event.pdf_url = text, url
                        break
        log.info("[pdf] done: %d downloaded, %d reused from earlier runs, %d without text layer, "
                 "%d over size limit, %d errors",
                 self.downloads, self.cache_hits, self.scanned, self.too_large, self.errors)


# --------------------------------------------------------------------------- #
# Persistence: idempotent JSONL output + small state file
# --------------------------------------------------------------------------- #


def validate_record(record: Any) -> bool:
    """True if ``record`` matches the required schema exactly."""
    return (isinstance(record, dict) and tuple(record.keys()) == SCHEMA_KEYS
            and isinstance(record["event_id_hash"], str)
            and re.fullmatch(r"[0-9a-f]{64}", record["event_id_hash"]) is not None
            and all(value is None or isinstance(value, str) for value in record.values()))


def load_existing(path: Path) -> Dict[str, Dict[str, Optional[str]]]:
    """Read a previous events.jsonl (keyed by event id); invalid lines are dropped."""
    records: Dict[str, Dict[str, Optional[str]]] = {}
    if not path.exists():
        return records
    invalid = 0
    with path.open("r", encoding="utf-8", newline="\n") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError:
                record = None
            if validate_record(record):
                records[record["event_id_hash"]] = record
            else:
                invalid += 1
    log.info("Existing output: %d valid records%s", len(records),
             f", {invalid} invalid lines dropped" if invalid else "")
    return records


def load_state(path: Path) -> Dict[str, Dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        documents = payload.get("documents", {})
        return documents if isinstance(documents, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def _atomic_write(path: Path, text: str) -> None:
    """Write via a temporary file so a crash never leaves a truncated output."""
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def sort_records(records: List[Dict[str, Optional[str]]]) -> List[Dict[str, Optional[str]]]:
    """Deterministic order: newest datum first (undated last), then stable keys."""
    records.sort(key=lambda r: (r["kommune"] or "", r["titel"] or "", r["event_id_hash"]))
    records.sort(key=lambda r: r["datum"] or "", reverse=True)
    return records


def write_events(path: Path, records: List[Dict[str, Optional[str]]]) -> None:
    lines = []
    for record in sort_records(records):
        if not validate_record(record):
            raise CollectorError(f"refusing to write invalid record: {record.get('event_id_hash')}")
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        lines.append(line.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))
    _atomic_write(path, "".join(line + "\n" for line in lines))


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #


def _install_signal_handlers() -> None:
    def handler(signum: int, _frame: Any) -> None:
        if STOP.is_set():
            raise KeyboardInterrupt  # second signal: abort immediately
        log.warning("Signal %d received - finishing current request, then writing output", signum)
        STOP.set()

    for name in ("SIGINT", "SIGTERM"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), handler)


def run(cfg: Config) -> int:
    """Run the whole collection; returns the process exit code."""
    started = time.monotonic()
    output_path = cfg.output_dir / OUTPUT_FILENAME
    state_path = cfg.output_dir / STATE_FILENAME
    try:
        cfg.output_dir.mkdir(parents=True, exist_ok=True)
        probe = cfg.output_dir / ".write_test"
        probe.write_text("", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        log.error("Output directory %s is not writable: %s", cfg.output_dir, exc)
        return 1

    existing = load_existing(output_path)
    state = load_state(state_path)
    http = HttpClient(cfg)
    today = date.today()
    events: Dict[str, Event] = {}
    failures: List[str] = []
    interrupted = False
    extractor: Optional[DocumentExtractor] = None
    xplan_matches = 0

    try:
        services: List[Dict[str, Any]] = []
        if cfg.enable_xplan or cfg.enable_wind:
            try:
                services = discover_services(http)
                log.info("Discovered %d WFS services via %s", len(services), FEATURE_API_URL)
            except (FetchError, SourceError) as exc:
                log.warning("Service discovery failed: %s", exc)

        for query in CATALOGUE_QUERIES:
            try:
                collect_catalogue(http, cfg, query, events, today)
            except (FetchError, SourceError) as exc:
                failures.append(f"catalogue/{query.key}: {exc}")
                log.error("[%s] source failed - keeping records collected so far: %s", query.key, exc)

        if cfg.enable_wind:
            try:
                collect_wind(http, services, events, today)
            except (FetchError, SourceError) as exc:
                failures.append(f"wind: {exc}")
                log.error("[wind] source failed: %s", exc)

        if cfg.enable_xplan and services and events:
            xplan_matches = apply_plan_types(events, collect_xplan_index(http, services))
            log.info("[xplan] plan type assigned to %d catalogue records", xplan_matches)
        elif cfg.enable_xplan and events:
            log.warning("[xplan] no service list - plan types are not refined in this run")

        # Text of a record whose url is a PDF can only stem from that PDF.
        cached_text = {r["pdf_oder_wfs_url"]: r["extracted_text"] for r in existing.values()
                       if r["pdf_oder_wfs_url"] and r["extracted_text"]
                       and urlsplit(r["pdf_oder_wfs_url"]).path.lower().endswith(".pdf")}
        extractor = DocumentExtractor(http, cfg, state, cached_text)
        extractor.run(list(events.values()))
    except Interrupted:
        interrupted = True
        log.warning("Interrupted - writing the records collected so far")

    if not events:
        log.error("No records collected%s - output left untouched",
                  f" ({'; '.join(failures)})" if failures else "")
        return 130 if interrupted else 1

    fresh = {event_id: event.to_record() for event_id, event in events.items()}
    merged = {**existing, **fresh}  # upsert: same event id -> one line, never a duplicate
    write_events(output_path, list(merged.values()))
    try:
        _atomic_write(state_path, json.dumps({"version": 1, "documents": state},
                                             ensure_ascii=False, indent=1, sort_keys=True))
    except OSError as exc:
        log.warning("Could not write state file %s: %s", state_path, exc)

    by_type: Dict[str, int] = {}
    for record in fresh.values():
        by_type[record["verfahrenstyp"] or "-"] = by_type.get(record["verfahrenstyp"] or "-", 0) + 1
    pdf_text = sum(1 for event in events.values() if event.pdf_text)
    with_text = sum(1 for record in fresh.values() if record["extracted_text"])
    log.info("Run summary: %d records collected this run (%d new, %d updated), %d carried over "
             "from earlier runs, %d lines written to %s",
             len(fresh), len(fresh.keys() - existing.keys()), len(fresh.keys() & existing.keys()),
             len(existing.keys() - fresh.keys()), len(merged), output_path)
    log.info("Text: %d records with text extracted from their PDF, %d document-less records with "
             "the text of the source record itself, %d records without text yet",
             pdf_text, with_text - pdf_text, len(fresh) - with_text)
    log.info("By verfahrenstyp: %s", ", ".join(f"{k}={v}" for k, v in sorted(by_type.items())))
    log.info("HTTP requests: %d, runtime: %.0fs", http.request_count, time.monotonic() - started)

    if interrupted:
        return 130
    if failures:
        log.error("Finished with failed sources (partial output): %s", "; ".join(failures))
        return 2
    return 0


def main() -> int:
    cfg = Config.from_env()
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(errors="backslashreplace")  # exotic characters must not break logging
    logging.basicConfig(level=getattr(logging, cfg.log_level, logging.INFO), stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%S")
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    _install_signal_handlers()
    log.info("Collector started: portal=%s output=%s", SOURCE_PORTAL, cfg.output_dir / OUTPUT_FILENAME)
    try:
        return run(cfg)
    except KeyboardInterrupt:
        log.error("Aborted")
        return 130
    except Exception:  # unexpected defect: report clearly, exit non-zero
        log.exception("Unrecoverable error")
        return 1


if __name__ == "__main__":
    sys.exit(main())
