"""Raw archive: make sure every filing's complete submission is stored locally, and prove it is the
same document that was originally read.

When a filing was first read, the SHA-256 of the raw bytes was recorded. Archiving downloads the
submission again (if not yet archived), hashes it, and compares:
  raw_verified = true    the archive is byte-identical to what the extractors read
  raw_verified = false   SEC served different bytes: flagged, never silently replaced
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
    con.execute("UPDATE filings SET raw_bytes=%s, raw_verified=%s, archived_at=COALESCE(archived_at, %s) WHERE accession=%s",
                (len(raw), ok, datetime.now(timezone.utc), f["accession"]))
    con.commit()
    return ok, len(raw)


def archive_all(log=print) -> None:
    con = connect()
    todo = rows(con, """SELECT f.accession, i.cik, i.ticker, f.sha256 FROM filings f JOIN v_issuers i USING (issuer_id)
                        WHERE f.raw_verified IS NULL ORDER BY f.accepted_at""")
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
