"""SEC EDGAR client: filing lists, full filing text, XBRL company facts.

Polite by design: identifies itself (SEC_USER_AGENT), stays under SEC's 10 requests/second
guidance, and caches every document on disk so a re-run fetches nothing it already has.
"""

from __future__ import annotations

import gzip
import hashlib
import html
import json
import re
import time
from pathlib import Path

import httpx

from .settings import RAW_DIR, SEC_USER_AGENT

_MIN_INTERVAL = 0.13  # seconds between requests (~7.5/s)
_last = 0.0
_client: httpx.Client | None = None


def _get(url: str) -> httpx.Response:
    global _last, _client
    if _client is None:
        _client = httpx.Client(headers={"User-Agent": SEC_USER_AGENT}, timeout=60, follow_redirects=True)
    for attempt in range(4):
        wait = _MIN_INTERVAL - (time.monotonic() - _last)
        if wait > 0:
            time.sleep(wait)
        _last = time.monotonic()
        r = _client.get(url)
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(2 ** attempt)
            continue
        r.raise_for_status()
        return r
    r.raise_for_status()
    return r


def _cached_json(url: str, path: Path, max_age_hours: float | None = 24) -> dict:
    if path.exists() and (max_age_hours is None or time.time() - path.stat().st_mtime < max_age_hours * 3600):
        return json.loads(path.read_text(encoding="utf-8"))
    data = _get(url).json()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return data


# ---------------------------------------------------------------- filing lists

def filings(cik: int, form: str, windows: list[list]) -> list[dict]:
    """All filings of `form` with a filing date inside any window. Pulls older pages only if needed."""
    base = f"https://data.sec.gov/submissions/CIK{cik:010d}.json"
    sub = _cached_json(base, RAW_DIR / str(cik) / "submissions.json")
    pages = [sub["filings"]["recent"]]
    earliest = min(str(w[0]) for w in windows)
    for f in sub["filings"].get("files", []):
        if f["filingTo"] >= earliest:
            pages.append(_cached_json(f"https://data.sec.gov/submissions/{f['name']}",
                                      RAW_DIR / str(cik) / f["name"], max_age_hours=None))
    out = []
    for p in pages:
        for i, fm in enumerate(p["form"]):
            if fm != form:
                continue
            d = p["filingDate"][i]
            if not any(str(w[0]) <= d <= str(w[1]) for w in windows):
                continue
            acc = p["accessionNumber"][i]
            out.append({
                "accession": acc,
                "form": fm,
                "filing_date": d,
                "accepted_at": p.get("acceptanceDateTime", [None] * len(p["form"]))[i],
                "items": p.get("items", [""] * len(p["form"]))[i] or "",
                "title": p.get("primaryDocDescription", [""] * len(p["form"]))[i] or "",
                "primary": p["primaryDocument"][i],
                "url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/{p['primaryDocument'][i]}",
                "index_url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/{acc}-index.htm",
            })
    return sorted(out, key=lambda x: x["filing_date"])


# ---------------------------------------------------------------- filing text

_DOC_RE = re.compile(r"<DOCUMENT>(.*?)</DOCUMENT>", re.S | re.I)
_TYPE_RE = re.compile(r"<TYPE>([^\n<]+)", re.I)
_FNAME_RE = re.compile(r"<FILENAME>([^\n<]+)", re.I)
_TEXT_RE = re.compile(r"<TEXT>(.*?)</TEXT>", re.S | re.I)
_SKIP_TYPES = ("GRAPHIC", "ZIP", "EXCEL", "PDF", "XML", "JSON", "EX-101", "EX-104")


def html_to_text(raw: str) -> str:
    s = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", " ", raw)
    s = re.sub(r"(?is)<ix:header>.*?</ix:header>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h\d|table)>", "\n", s)
    s = re.sub(r"(?i)</t[dh]>", " | ", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s).replace("\xa0", " ")
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r"\s*\n\s*", "\n", s)
    return s.strip()


def submission_url(cik: int, accession: str) -> str:
    return f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/{accession}.txt"


def raw_path(cik: int, accession: str) -> Path:
    return RAW_DIR / str(cik) / f"{accession}.submission.txt.gz"


def fetch_submission(cik: int, accession: str) -> bytes:
    """Download the complete submission (every document, images uuencoded) and archive it, gzipped,
    byte for byte. This archive is the root of the lineage: everything else is derived from it."""
    raw = _get(submission_url(cik, accession)).content
    p = raw_path(cik, accession)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(gzip.compress(raw, compresslevel=6))
    return raw


def submission(cik: int, accession: str) -> bytes | None:
    """The archived raw submission, or None if it was never archived."""
    p = raw_path(cik, accession)
    return gzip.decompress(p.read_bytes()) if p.exists() else None


def sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def filing_text(cik: int, accession: str) -> tuple[str, str]:
    """Plain text of every text document in a filing, plus SHA-256 of the raw submission.

    Uses the complete submission file (<accession>.txt): one request returns the cover document
    and all exhibits, which is where press releases usually sit. The raw bytes are archived
    (fetch_submission); the extracted text is cached separately for speed.
    """
    path = RAW_DIR / str(cik) / f"{accession}.txt.gz"
    meta = path.with_suffix(".sha256")
    if path.exists() and meta.exists():
        return gzip.decompress(path.read_bytes()).decode("utf-8"), meta.read_text().strip()
    raw = submission(cik, accession) or fetch_submission(cik, accession)
    digest = sha256(raw)
    body = raw.decode("utf-8", errors="replace")
    parts = []
    for doc in _DOC_RE.findall(body):
        dtype = (_TYPE_RE.search(doc).group(1).strip().upper() if _TYPE_RE.search(doc) else "")
        fname = (_FNAME_RE.search(doc).group(1).strip() if _FNAME_RE.search(doc) else "")
        if dtype.startswith(_SKIP_TYPES) or fname.lower().endswith((".pdf", ".jpg", ".gif", ".png", ".xml", ".xsd", ".zip", ".xlsx", ".json")):
            continue
        m = _TEXT_RE.search(doc)
        if not m:
            continue
        parts.append(f"=== {dtype} {fname} ===\n{html_to_text(m.group(1))}")
    text = "\n\n".join(parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(text.encode("utf-8")))
    meta.write_text(digest)
    return text, digest


_DESC_RE = re.compile(r"<DESCRIPTION>([^\n<]+)", re.I)
_SEQ_RE = re.compile(r"<SEQUENCE>([^\n<]+)", re.I)


def documents(raw: bytes) -> list[dict]:
    """Every document inside a complete submission: sequence, type, filename, description, and its body."""
    body = raw.decode("utf-8", errors="replace")
    out = []
    for doc in _DOC_RE.findall(body):
        g = lambda rx: (rx.search(doc).group(1).strip() if rx.search(doc) else "")  # noqa: E731
        m = _TEXT_RE.search(doc)
        out.append({"sequence": g(_SEQ_RE), "type": g(_TYPE_RE), "filename": g(_FNAME_RE),
                    "description": g(_DESC_RE), "body": m.group(1) if m else ""})
    return out


def uudecode(body: str) -> bytes:
    """Images inside EDGAR submissions are uuencoded text. Decode them back to bytes."""
    import binascii
    out, inside = bytearray(), False
    for line in body.splitlines():
        if line.startswith("begin "):
            inside = True
            continue
        if not inside:
            continue
        if line.strip() == "end":
            break
        if not line:
            continue
        try:
            out += binascii.a2b_uu(line)
        except binascii.Error:  # some encoders pad lines oddly; recompute the length from the first char
            nbytes = (((ord(line[0]) - 32) & 63) * 4 + 5) // 3
            out += binascii.a2b_uu(line[:nbytes])
    return bytes(out)


def primary_document(cik: int, accession: str, url: str) -> bytes:
    """The filing's primary document exactly as filed (HTML or text), cached on first view.
    Used by the source viewer so a person can see what the issuer actually published."""
    path = RAW_DIR / str(cik) / f"{accession}.primary"
    if path.exists():
        return path.read_bytes()
    raw = _get(url).content
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return raw


def locate(text: str, quote: str) -> int:
    """Character offset of a quote in the extracted text, tolerant of whitespace and line-wrap differences."""
    words = re.findall(r"\S+", quote or "")[:14]
    if not words:
        return -1
    m = re.search(r"\s+".join(map(re.escape, words)), text, re.I)
    return m.start() if m else -1


# ---------------------------------------------------------------- XBRL facts

DIVIDEND_CONCEPTS = ("CommonStockDividendsPerShareDeclared", "CommonStockDividendsPerShareCashPaid",
                     # earnings per share, for the payout-ratio model and the risk scorecard
                     "EarningsPerShareDiluted", "EarningsPerShareBasic")


def company_facts(cik: int) -> dict:
    url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
    return _cached_json(url, RAW_DIR / str(cik) / "companyfacts.json", max_age_hours=24 * 7)
