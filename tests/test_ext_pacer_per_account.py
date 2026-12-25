"""Per-account pacer budgets and the /in/me/ slug fallback (2026-12-07)."""

from __future__ import annotations

import json

import pytest

from linkedin_mcp_server import ext_outreach as outreach
from linkedin_mcp_server.linkedin.person import resolve_self_slug, slug_source


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.delenv(outreach.ACCOUNT_ENV, raising=False)
    return outreach.Ledger(tmp_path / "outreach-ledger.jsonl")


def _book(ledger, slug, n, action="profile_cv_edit"):
    ledger.remember_account(slug)
    pacer = outreach.Pacer(ledger)
    for i in range(n):
        pacer.take(
            action,
            row={"kind": action, "attempt": f"{slug}-{i}", "status": "attempted"},
        )


def test_use_by_one_account_does_not_change_the_other(ledger):
    _book(ledger, "account-b", 0)
    before_b = outreach.Pacer(ledger).state("profile_cv_edit")["left"]
    _book(ledger, "account-a", 5)
    left_a = outreach.Pacer(ledger).state("profile_cv_edit")
    assert left_a["today"] == 5
    ledger.remember_account("account-b")
    after_b = outreach.Pacer(ledger).state("profile_cv_edit")
    assert after_b["today"] == 0
    assert after_b["left"] == before_b
    assert outreach.Pacer(ledger).summary()["account"] == "account-b"


def test_rows_carry_the_account_key(ledger):
    _book(ledger, "account-a", 1)
    rows = [json.loads(line) for line in ledger.path.read_text("utf-8").splitlines()]
    assert rows and all(r.get("account") == "account-a" for r in rows)


def test_legacy_rows_without_account_count_for_every_account(ledger):
    ledger.append({"kind": "profile_edit", "attempt": "old", "status": "attempted"})
    for slug in ("account-a", "account-b"):
        ledger.remember_account(slug)
        assert outreach.Pacer(ledger).state("profile_edit")["today"] == 1


def test_env_overrides_the_remembered_account(ledger, monkeypatch):
    ledger.remember_account("account-a")
    monkeypatch.setenv(outreach.ACCOUNT_ENV, "Account-X")
    assert ledger.account() == "account-x"


def test_me_is_never_an_account_key(ledger):
    ledger.remember_account("me")
    assert ledger.account() is None


def test_cv_budget_carries_three_complete_rewrites_a_day():
    budget = outreach.PACE_BUDGETS["profile_cv_edit"]
    assert budget["day"] >= 3 * 40 and budget["week"] >= 400
    assert outreach.PACE_BUDGETS["profile_edit"]["day"] >= 10


SECTIONS_DE = {
    "main_profile": "Name\n\nÖffentliches Profil und URL\n\n"
    "www.linkedin.com/in/some-member-123\n\nIhre Besucher:innen ..."
}
SECTIONS_EN = {"main_profile": "Public profile & URL\nlinkedin.com/in/other-member"}


def test_slug_from_public_profile_box():
    assert resolve_self_slug(SECTIONS_DE, None) == "some-member-123"
    assert slug_source(SECTIONS_DE, None) == "public_profile_url"
    assert resolve_self_slug(SECTIONS_EN, None) == "other-member"


def test_canonical_wins_and_me_is_ignored():
    assert (
        resolve_self_slug(SECTIONS_DE, "https://www.linkedin.com/in/canon/") == "canon"
    )
    assert resolve_self_slug({}, "https://www.linkedin.com/in/me/") is None
    assert resolve_self_slug({"main_profile": "keine URL"}, None) is None
