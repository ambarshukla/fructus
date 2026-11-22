"""Paths and settings. Reads a local .env file (KEY=value lines) if present."""

from __future__ import annotations

import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = ROOT / "config"
DATA_DIR = ROOT / "data"
RAW_DIR = DATA_DIR / "raw"
DB_PATH = DATA_DIR / "fructus.db"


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


CODE_VERSION = _code_version()


def companies() -> list[dict]:
    return yaml.safe_load((CONFIG_DIR / "companies.yaml").read_text(encoding="utf-8"))["companies"]


def markets() -> dict:
    return yaml.safe_load((CONFIG_DIR / "markets.yaml").read_text(encoding="utf-8"))["markets"]


def company(ticker: str) -> dict:
    for c in companies():
        if c["ticker"] == ticker:
            return c
    raise KeyError(ticker)
