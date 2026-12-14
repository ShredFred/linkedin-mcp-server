"""Attempt ids and phases on every write call (2026-12-12).

Every send_message / send_inmail / connect_with_person call carries an
attempt_id (the caller's client_attempt_id, else a fresh UUID) and a phase in
its answer and in every ledger row -- a refusal before the click included,
which is booked as pre_click_aborted. A caller-chosen id that is already in
the ledger is refused without a row. Invented names and URNs only.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest

from linkedin_mcp_server import ext_outreach as outreach
from linkedin_mcp_server.tools import ext as ext_tools

TEXT = "Guten Tag, eine kurze Frage zu Ihrem Labor. Beste Grüße"
URN = "ACoAABcdEfGhIjKlMnOpQrStUvWxYz0123456"
OTHER_URN = "ACoAAZyxWvUtSrQpOnMlKjIhGfEdCb9876543"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv(outreach.LEDGER_ENV, str(tmp_path / "ledger.jsonl"))
    monkeypatch.setenv(outreach.NOTES_ENV, str(tmp_path / "notes.json"))

    class _NoWait:
        @staticmethod
        def uniform(a, b):
            return 0.0

    monkeypatch.setattr(ext_tools, "random", _NoWait)


class _Capture:
    def __init__(self):
        self.fns = {}

    def tool(self, *args, **kwargs):
        def register(fn):
            self.fns[fn.__name__] = fn
            return fn

        return register

    def __getattr__(self, name):
        return lambda *a, **k: lambda fn: fn


def _tools():
    from linkedin_mcp_server.tools.ext_inmail import register_ext_inmail_tools

    cap = _Capture()
    ext_tools.register_ext_tools(cap)
    register_ext_inmail_tools(cap)
    return cap.fns


def _rows():
    return outreach.Ledger.default().rows()


class _Page:
    url = "https://www.linkedin.com/messaging/compose/"


class _Session:
    page = _Page()


class _SendEx:
    """A sender that refuses before the click (URN mismatch) or confirms."""

    ext_session = _Session()
    ext_navigator = None

    def __init__(self, landed_urn: str) -> None:
        self.landed_urn = landed_urn
        self.message_submit_dispatched = False
        self.calls: list[dict] = []

    async def send_message(self, username, message, *, confirm_send, profile_urn=None):
        self.calls.append({"profile_urn": profile_urn})
        if profile_urn is not None and profile_urn != self.landed_urn:
            return {
                "status": "recipient_resolution_failed",
                "sent": False,
                "retry_safe": True,
            }
        self.message_submit_dispatched = True
        return {
            "status": "sent",
            "sent": True,
            "retry_safe": False,
            "thread_id": "2-abc",
        }

    async def get_conversation(self, **lookup):
        return {"sections": {"conversation": TEXT}, "references": {}}

    async def get_inbox(self, limit):
        return {"references": {"inbox": []}}


def _with(monkeypatch, ex):
    async def ready(ctx, tool_name=None):
        return ex

    monkeypatch.setattr(ext_tools, "get_ready_extractor", ready)
    monkeypatch.setattr(ext_tools, "_pace", lambda *a, **k: None)


def test_phase_mapping_fails_closed():
    assert outreach.attempt_phase("not_sent") == "pre_click_aborted"
    assert outreach.attempt_phase("aborted_pre_click") == "pre_click_aborted"
    assert outreach.attempt_phase("unverified") == "clicked"
    assert outreach.attempt_phase("verified") == "verified"
    for status in ("attempted", "unknown", "skipped", "duplicate", None, "new_value"):
        assert outreach.attempt_phase(status) == "unknown"


def test_refusal_before_click_is_booked_with_id(monkeypatch):
    fn = _tools()["send_message"]
    res = asyncio.run(
        fn(ctx=None, linkedin_username="erika-beispiel", message="", confirm_send=True)
    )
    assert res["phase"] == "pre_click_aborted"
    uuid.UUID(hex=res["attempt_id"])
    rows = _rows()
    assert len(rows) == 1
    assert rows[0]["attempt_id"] == res["attempt_id"]
    assert rows[0]["phase"] == "pre_click_aborted"
    assert rows[0]["recipient"] == "erika-beispiel"


def test_client_attempt_id_is_taken_and_reuse_refused(monkeypatch):
    fn = _tools()["send_message"]
    cid = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    res = asyncio.run(
        fn(
            ctx=None,
            linkedin_username="erika-beispiel",
            message="",
            confirm_send=True,
            client_attempt_id=cid,
        )
    )
    assert res["attempt_id"] == cid and res["phase"] == "pre_click_aborted"
    before = len(_rows())
    again = asyncio.run(
        fn(
            ctx=None,
            linkedin_username="erika-beispiel",
            message=TEXT,
            confirm_send=True,
            client_attempt_id=cid,
        )
    )
    assert again["status"] == "attempt_id_reused"
    assert again["retry_safe"] is False
    assert len(_rows()) == before  # no row under a reused id


def test_invalid_client_attempt_id_refused_without_row():
    fn = _tools()["send_message"]
    res = asyncio.run(
        fn(
            ctx=None,
            linkedin_username="erika-beispiel",
            message=TEXT,
            confirm_send=True,
            client_attempt_id="kurz",
        )
    )
    assert res["status"] == "invalid_input" and res["field"] == "client_attempt_id"
    assert _rows() == []


def test_urn_mismatch_aborts_before_click(monkeypatch):
    ex = _SendEx(landed_urn=OTHER_URN)
    _with(monkeypatch, ex)
    fn = _tools()["send_message"]
    res = asyncio.run(
        fn(
            ctx=None,
            linkedin_username="erika-beispiel",
            message=TEXT,
            confirm_send=True,
            recipient_profile_urn=f"urn:li:fsd_profile:{URN}",
        )
    )
    assert ex.calls == [{"profile_urn": URN}]
    assert res["status"] == "not_sent"
    assert res["phase"] == "pre_click_aborted"
    rows = [r for r in _rows() if r.get("attempt_id") == res["attempt_id"]]
    assert [r["phase"] for r in rows] == ["unknown", "pre_click_aborted"]
    assert rows[0]["recipient_urn"] == f"urn:li:fsd_profile:{URN}"


def test_confirmed_send_has_clicked_or_verified_phase(monkeypatch):
    ex = _SendEx(landed_urn=URN)
    _with(monkeypatch, ex)
    fn = _tools()["send_message"]
    res = asyncio.run(
        fn(
            ctx=None,
            linkedin_username="erika-beispiel",
            message=TEXT,
            confirm_send=True,
            recipient_profile_urn=URN,
        )
    )
    assert res["phase"] in {"clicked", "verified"}
    assert all(r.get("attempt_id") == res["attempt_id"] for r in _rows())


def test_bad_recipient_urn_refused():
    fn = _tools()["send_message"]
    res = asyncio.run(
        fn(
            ctx=None,
            linkedin_username="erika-beispiel",
            message=TEXT,
            confirm_send=True,
            recipient_profile_urn="/in/erika-beispiel",
        )
    )
    assert res["status"] == "invalid_input"


def test_exception_before_booking_seals_attempt(monkeypatch):
    async def ready(ctx, tool_name=None):
        raise asyncio.CancelledError()

    monkeypatch.setattr(ext_tools, "get_ready_extractor", ready)
    monkeypatch.setattr(ext_tools, "_pace", lambda *a, **k: None)
    fn = _tools()["connect_with_person"]
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(fn(ctx=None, linkedin_username="erika-beispiel", confirm_send=True))
    rows = _rows()
    assert len(rows) == 1 and rows[0]["phase"] == "pre_click_aborted"
    assert rows[0]["status"] == "aborted_pre_click"


def test_inmail_refusal_carries_attempt():
    fn = _tools()["send_inmail"]
    res = asyncio.run(
        fn(subject="", body=TEXT, ctx=None, linkedin_username="erika-beispiel")
    )
    assert res["phase"] == "pre_click_aborted" and res["attempt_id"]
    assert _rows()[0]["kind"] == "inmail"


def test_unparseable_recipient_row_has_no_send_kind():
    fn = _tools()["send_message"]
    asyncio.run(fn(ctx=None, linkedin_username="", message=TEXT, confirm_send=True))
    row = _rows()[0]
    assert row["kind"] == "message_refused" and row["recipient"] is None


def test_dry_run_books_nothing():
    fn = _tools()["send_message"]
    res = asyncio.run(
        fn(
            ctx=None,
            linkedin_username="erika-beispiel",
            message=TEXT,
            confirm_send=False,
        )
    )
    assert res["status"] == "dry_run" and res["attempt_id"] and _rows() == []


def test_junk_status_maps_to_unknown():
    assert outreach.attempt_phase(["not_sent"]) == "unknown"
    assert outreach.attempt_phase({"a": 1}) == "unknown"


def test_seal_unbooked_never_overwrites_a_booked_attempt(tmp_path):
    from linkedin_mcp_server import ext_outreach as o

    ledger = o.Ledger(tmp_path / "l.jsonl")
    ledger.append(
        {"attempt": "att-booked-0001", "kind": "message", "status": "attempted"}
    )
    state = ledger.seal_unbooked(
        "att-booked-0001",
        {
            "attempt": "att-booked-0001",
            "kind": "message",
            "status": "aborted_pre_click",
        },
    )
    assert state["status"] == "attempted"
    rows = (tmp_path / "l.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1
