"""Committing a review decision needs the reviewer key (D-036): the public site is read-only without it."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from fructus import app as app_module

client = TestClient(app_module.app)
DECISION = {"decision": "ignore"}


def test_no_key_configured_means_locked(monkeypatch):
    monkeypatch.setattr(app_module, "REVIEW_KEY", "")
    r = client.post("/api/review/1", json=DECISION, headers={"X-Review-Key": "anything"})
    assert r.status_code == 403 and "switched off" in r.json()["detail"]


@pytest.mark.parametrize("headers", [{}, {"X-Review-Key": "wrong"}, {"X-Review-Key": ""}])
def test_missing_or_wrong_key_is_refused(monkeypatch, headers):
    monkeypatch.setattr(app_module, "REVIEW_KEY", "s3cret-key")
    r = client.post("/api/review/1", json=DECISION, headers=headers)
    assert r.status_code == 403


def test_right_key_reaches_the_decision(monkeypatch, con):
    # an empty test database has no review item 1: getting past the key check means a 404, not a 403
    monkeypatch.setattr(app_module, "REVIEW_KEY", "s3cret-key")
    r = client.post("/api/review/1", json=DECISION, headers={"X-Review-Key": "s3cret-key"})
    assert r.status_code == 404


def test_page_has_the_commit_step():
    html = client.get("/review").text
    assert "Commit decision" in html and "X-Review-Key" in html
