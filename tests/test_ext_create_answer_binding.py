"""Fork extension: the create ANSWER must not contradict the send -- no
browser, no network, invented ids only.

The request binding alone says which call was listened to. A present field
in the answer's message dict that names another text, another recipient or
another conversation turns the URN into None; absent fields change nothing.
"""

from __future__ import annotations

import pytest

from linkedin_mcp_server import ext_outreach as outreach
from linkedin_mcp_server.linkedin import ext_send_capture as cap

from tests.test_ext_gegenpruefung_r8 import OTHER, TEXT, URN, _Page, _Resp

REC = "urn:li:fsd_profile:ACoAAPartner01"
THREAD = "2-abcdefghij"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv(outreach.LEDGER_ENV, str(tmp_path / "ledger.jsonl"))
    monkeypatch.setenv(outreach.NOTES_ENV, str(tmp_path / "notes.json"))


async def _urn(payload, *, thread=THREAD):
    page = _Page()
    c = cap.SendResponseCapture(page, TEXT)
    c.arm()
    body = {
        "message": {"body": {"text": TEXT}},
        "hostRecipientUrns": [REC],
        "conversationUrn": f"urn:li:msg_conversation:{THREAD}",
    }
    page.fire(_Resp(payload, body=body))
    urn = await c.message_urn(recipient=REC, thread=thread, wait=1.0)
    c.disarm()
    return urn


async def test_answer_without_extra_fields_still_binds():
    assert await _urn({"value": {"entityUrn": URN}}) == URN


async def test_answer_echoing_the_same_text_and_target_binds():
    v = {
        "entityUrn": URN,
        "body": {"text": TEXT},
        "conversationUrn": f"urn:li:msg_conversation:{THREAD}",
    }
    assert await _urn({"value": v}) == URN


async def test_answer_with_another_text_is_another_message():
    v = {"entityUrn": URN, "body": {"text": "Eine ganz andere erfundene Nachricht."}}
    assert await _urn({"value": v}) is None


async def test_answer_naming_another_conversation_does_not_bind():
    v = {"entityUrn": URN, "conversationUrn": "urn:li:msg_conversation:2-zzzzzzzzzz"}
    assert await _urn({"value": v}) is None


async def test_conversation_field_without_confirmed_thread_does_not_bind():
    v = {"entityUrn": URN, "conversationUrn": f"urn:li:msg_conversation:{THREAD}"}
    assert await _urn({"value": v}, thread=None) is None


async def test_answer_naming_another_recipient_does_not_bind():
    v = {"entityUrn": URN, "recipientUrns": ["urn:li:fsd_profile:ACoAAOther0001"]}
    assert await _urn({"value": v}) is None


def test_two_holders_with_urns_are_ambiguous():
    payload = {"entityUrn": URN, "value": {"entityUrn": OTHER}}
    assert cap.answer_binds(payload, TEXT, recipient=REC, thread=THREAD) is False
