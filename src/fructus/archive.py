"""Raw archive: make sure every filing's complete submission is stored locally, and prove it is the
same document that was originally read.

When a filing was first read, the SHA-256 of the raw bytes was recorded. Archiving downloads the
submission again (if not yet archived), hashes it, and compares:
  raw_verified = 1   the archive is byte-identical to what the extractors read
  raw_verified = 0   SEC served different bytes: flagged, never silently replaced
EDGAR submissions are immutable once accepted, so a mismatch would be news worth looking at.
"""

from __future__ import annotations

from datetime import datetime, timezone

from . import sec
from .db import connect, rows


def verify_one(con, f: dict) -> tuple[bool, int]:
    raw = sec.submission(f["cik"], f["accession"])
    if raw is None:
        raw = sec.fetch_submission(f["cik"], f["accession"])
    ok = sec.sha256(raw) == f["sha256"]
    con.execute("UPDATE filings SET raw_bytes=?, raw_verified=?, archived_at=COALESCE(archived_at, ?) WHERE accession=?",
                (len(raw), int(ok), datetime.now(timezone.utc).isoformat(timespec="seconds"), f["accession"]))
    con.commit()
    return ok, len(raw)


def archive_all(log=print) -> None:
    con = connect()
    todo = rows(con, "SELECT accession, cik, ticker, sha256 FROM filings WHERE sha256 IS NOT NULL AND raw_verified IS NULL ORDER BY filing_date")
    log(f"archive: {len(todo)} filings to archive + verify")
    n_ok = n_bad = total = 0
    for i, f in enumerate(todo, 1):
        try:
            ok, size = verify_one(con, f)
        except Exception as e:
            log(f"  ! {f['ticker']} {f['accession']}: {e}")
            continue
        total += size
        n_ok += ok
        n_bad += not ok
        if not ok:
            log(f"  MISMATCH {f['ticker']} {f['accession']}: archive hash differs from the hash recorded at first read")
        if i % 100 == 0:
            log(f"  {i}/{len(todo)} done, {total / 1e6:.0f} MB raw so far")
    log(f"archive: verified {n_ok}, mismatched {n_bad}, {total / 1e6:.0f} MB raw (stored gzipped)")
