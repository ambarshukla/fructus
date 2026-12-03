"""Paths and settings. Reads a local .env file (KEY=value lines) if present."""

from __future__ import annotations

import os
from pathlib import Path

import yaml

# The project folder (config/, data/). In a checkout it is two levels above this file; an installed
# copy (the Docker image) says where it is with FRUCTUS_ROOT.
ROOT = Path(os.environ.get("FRUCTUS_ROOT") or Path(__file__).resolve().parents[2])
CONFIG_DIR = ROOT / "config"
DATA_DIR = ROOT / "data"
RAW_DIR = DATA_DIR / "raw"
# The raw archive (several GB) lives with the pipeline, not on the web host. FRUCTUS_ARCHIVE=0 says
# "not here": pages then show stored context and link to sec.gov.
ARCHIVE_ENABLED = os.environ.get("FRUCTUS_ARCHIVE", "1") != "0"


def _load_dotenv() -> None:
    env = ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv()

SEC_USER_AGENT = os.environ.get("SEC_USER_AGENT", "fructus-research-project")
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen2.5-coder:7b")
# A review decision changes published events, so committing one needs this key (sent as X-Review-Key).
# Unset means locked: the public site stays read-only unless the host sets it (D-036).
REVIEW_KEY = os.environ.get("REVIEW_KEY", "")


def _code_version() -> str:
    """Git commit of the code doing the extracting, recorded on every statement (lineage).
    '-dirty' means uncommitted changes were present, so the commit alone doesn't reproduce it."""
    import subprocess
    try:
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True, timeout=5).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--", "src", "config"], cwd=ROOT, capture_output=True, text=True, timeout=5).stdout.strip()
        return (sha or "unknown") + ("-dirty" if dirty else "")
    except Exception:
        return "unknown"


CODE_VERSION = os.environ.get("CODE_VERSION") or _code_version()


def _rules_version() -> str:
    """Version of the rule extractor = a hash of its source. A statement's natural key includes this, so
    re-running the same rules adds nothing, and only a change to the rules themselves (not to any other
    file) produces a new reading of each filing."""
    import hashlib
    # line endings normalised: the same rules checked out on Windows (CRLF) and Linux (LF) are one version
    src = b"".join(p.read_bytes().replace(b"\r\n", b"\n") for p in (Path(__file__).parent / "rules.py", CONFIG_DIR / "markets.yaml"))
    return "rules@" + hashlib.sha256(src).hexdigest()[:10]


RULES_VERSION = _rules_version()
SQLITE_PATH = DATA_DIR / "fructus.db"   # the v1 database, read once by scripts/import_v1.py


def companies(include_retired: bool = False) -> list[dict]:
    """The companies in companies.yaml. A company marked `retired: <reason>` is left out (D-038): only the reference
    step asks for it, to keep issuers.retired_at in step with the file."""
    allc = yaml.safe_load((CONFIG_DIR / "companies.yaml").read_text(encoding="utf-8"))["companies"]
    return allc if include_retired else [c for c in allc if not c.get("retired")]


def markets() -> dict:
    return yaml.safe_load((CONFIG_DIR / "markets.yaml").read_text(encoding="utf-8"))["markets"]


def company(ticker: str) -> dict:
    for c in companies():
        if c["ticker"] == ticker:
            return c
    raise KeyError(ticker)
