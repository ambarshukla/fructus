"""The site's pages and their addresses (D-035): no database needed, these are static files and redirects."""

from __future__ import annotations

from fastapi.testclient import TestClient

from fructus.app import app

client = TestClient(app)


def test_docs_page_is_the_sites_own_guide():
    r = client.get("/docs")
    assert r.status_code == 200
    assert "<h1>Docs</h1>" in r.text and 'id="markets"' in r.text
    assert 'class="card wide"' in r.text   # the markets table breaks out of the 900px text column


def test_api_reference_moved_under_docs():
    r = client.get("/docs/api")
    assert r.status_code == 200 and "swagger" in r.text.lower()
    assert client.get("/redoc").status_code == 404
    assert "/api/accuracy" not in client.get("/openapi.json").json()["paths"]


def test_old_pages_redirect_to_docs():
    assert client.get("/overview", follow_redirects=False).headers["location"] == "/docs"
    assert client.get("/markets", follow_redirects=False).headers["location"] == "/docs#markets"
    assert client.get("/static/index.html").status_code == 404


def test_nav_has_docs_and_no_api_or_old_tabs():
    js = client.get("/static/common.js").text
    assert '["/docs", "Docs"]' in js
    for gone in ('"Overview"', '"Markets"', '"API"'):
        assert gone not in js
