"""Fork extension, review round 15/14: the pre-click thread snapshot and the
remaining create-binding ambiguity -- no browser, no network, invented ids.

The service binds a later read-back only to a message whose URN was not in
the thread right before the click; the snapshot is read before the attempt
row (and its started_at) is booked, and a snapshot that cannot be read
completely refuses the send before any click.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from linkedin_mcp_server import ext_outreach as outreach
from linkedin_mcp_server.core.exceptions import ConversationNotFoundError
from linkedin_mcp_server.linkedin import ext_send_capture as cap

PARTNER = "ACoAAPartner01"
PARTNER_URN = f"urn:li:fsd_profile:{PARTNER}"
OLD = f"urn:li:msg_message:({PARTNER_URN},2-OLD)"
NEW = f"urn:li:msg_message:({PARTNER_URN},2-NEW)"
TEXT = "Hallo, eine erfundene Testnachricht."


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv(outreach.LEDGER_ENV, str(tmp_path / "ledger.jsonl"))
    monkeypatch.setenv(outreach.NOTES_ENV, str(tmp_path / "notes.json"))
    import linkedin_mcp_server.tools.ext as m

    class _NoWait:
        @staticmethod
        def uniform(a, b):
            return 0.0

    monkeypatch.setattr(m, "random", _NoWait)


def _rows():
    path = outreach.Ledger.default().path
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


class _Page:
    url = "https://www.linkedin.com/feed/"


class _Session:
    page = _Page()


def _thread(urns):
    return {
        "conversation_urn": "urn:li:msg_conversation:(urn:li:fsd_profile:ACoAAMe000001,2-T1)",
        "partner_profile_urns": [PARTNER_URN],
        "messages": [{"message_urn": u, "text": TEXT} for u in urns],
        "sections": {"c": TEXT},
    }


class _Ex:
    ext_session = _Session()

    def __init__(self, before, after_urns, create_urn):
        self.before = before
        self.after_urns = after_urns
        self.create_urn = create_urn
        self.clicked = False
        self.rows_at_snapshot = None

    async def get_conversation(self, **lookup):
        if not self.clicked:
            self.rows_at_snapshot = len(_rows())
            if isinstance(self.before, Exception):
                raise self.before
            return self.before
        return _thread(self.after_urns)

    async def send_message(self, username, message, *, confirm_send, **kw):  # noqa: ARG002
        self.clicked = True
        return {
            "sent": True,
            "message_urn": self.create_urn,
            "url": "/messaging/thread/2-T1/",
        }


def _send(ex):
    import linkedin_mcp_server.tools.ext as m

    return asyncio.run(
        m._send_and_verify(
            ex,
            outreach.Ledger.default(),
            "partner-slug",
            TEXT,
            campaign=None,
            profile_urn=PARTNER,
        )
    )


def test_no_thread_is_the_empty_set_and_lands_in_ledger_and_answer():
    import linkedin_mcp_server.tools.ext as m

    ex = _Ex(ConversationNotFoundError("none"), [NEW], NEW)
    out = _send(ex)
    assert out["verified"] is True
    assert out["pre_click_message_urns"] == []
    assert out["pre_click_message_urns_sha256"] == m.snapshot_hash([])
    attempted = [r for r in _rows() if r.get("status") == "attempted"]
    assert attempted[0]["pre_click_message_urns"] == []
    assert attempted[0]["pre_click_message_urns_sha256"] == m.snapshot_hash([])


def test_snapshot_is_read_before_the_attempt_row_and_started_at():
    ex = _Ex(_thread([OLD]), [OLD, NEW], NEW)
    _send(ex)
    assert ex.rows_at_snapshot == 0  # nothing booked yet when the snapshot ran
    attempted = [r for r in _rows() if r.get("status") == "attempted"][0]
    assert attempted["pre_click_message_urns"] == [OLD]
    assert attempted["started_at"]


def test_create_urn_already_in_the_thread_is_not_this_send():
    ex = _Ex(_thread([OLD]), [OLD], OLD)
    out = _send(ex)
    assert out["verified"] is False
    assert out["message_urn"] is None


def test_new_urn_outside_the_snapshot_verifies():
    ex = _Ex(_thread([OLD]), [OLD, NEW], NEW)
    out = _send(ex)
    assert out["verified"] is True and out["message_urn"] == NEW


@pytest.mark.parametrize(
    "before",
    [
        RuntimeError("page did not load"),
        {"error": "x"},
        {"conversation_urn": None, "partner_profile_urns": None, "messages": []},
        {**_thread([OLD]), "messages": [{"message_urn": None, "text": TEXT}]},
        {
            **_thread([OLD]),
            "partner_profile_urns": ["urn:li:fsd_profile:ACoAAOther0001"],
        },
        {**_thread([OLD]), "owner_conflict": True},
    ],
)
def test_incomplete_snapshot_refuses_before_the_click(before):
    ex = _Ex(before, [NEW], NEW)
    out = _send(ex)
    assert out["status"] == "pre_click_snapshot_failed"
    assert out["retry_safe"] is True
    assert ex.clicked is False
    assert not any(r.get("status") == "attempted" for r in _rows())


# ---- Sol R14: remaining create-binding ambiguity


def test_matching_previous_thread_beside_another_conversation_does_not_bind():
    body = {
        "message": {"body": {"text": TEXT}},
        "previousThread": "urn:li:msg_conversation:2-abcdefghij",
        "conversationUrn": "urn:li:msg_conversation:2-zzzzzzzzzz",
    }
    assert cap.request_binds(json.dumps(body), TEXT, [PARTNER, "2-abcdefghij"]) is False


def test_all_target_fields_naming_the_send_still_bind():
    body = {
        "message": {"body": {"text": TEXT}},
        "hostRecipientUrns": [PARTNER_URN],
        "conversationUrn": "urn:li:msg_conversation:2-abcdefghij",
    }
    assert cap.request_binds(json.dumps(body), TEXT, [PARTNER, "2-abcdefghij"]) is True


async def test_second_started_create_request_without_answer_is_ambiguous():
    from tests.test_ext_gegenpruefung_r8 import (
        _Page as _CapPage,
        _Req,
        _Resp,
        URN,
        CREATE,
    )

    page = _CapPage()
    c = cap.SendResponseCapture(page, TEXT)
    c.arm()
    body = {"message": {"body": {"text": TEXT}}, "hostRecipientUrns": [PARTNER_URN]}
    page.fire(_Resp({"value": {"entityUrn": URN}}, body=body))
    pending = _Req(body)
    pending.url = CREATE
    for fn in list(page.handlers["request"]):
        fn(pending)  # started, its answer still outstanding
    assert await c.message_urn(recipient=PARTNER, wait=1.0) is None
    c.disarm()
