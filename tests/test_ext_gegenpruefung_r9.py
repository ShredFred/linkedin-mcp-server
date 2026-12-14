"""Counter-check round 9 (fork side): breach tests.

(1) The create capture binds text and target on the SAME request, as whole
    tokens, and needs exactly one create answer; the read-back needs text and
    URN on the SAME structured message.
(4) The campaign canary is exclusive: re-checked under the pacer lock, so a
    second (parallel) call books nothing and sends nothing.
(5) The first create answer leaves a redacted shape record, never content.

All data is invented.
"""

from __future__ import annotations

import json

import pytest

from linkedin_mcp_server import ext_outreach as outreach
from linkedin_mcp_server.linkedin import ext_send_capture as cap
from tests.test_ext_gegenpruefung_r8 import (  # noqa: F401 -- autouse fixture
    CREATE,
    OTHER,
    PARTNER,
    TEXT,
    URN,
    _isolated,
    _Resp,
    _urn_after,
)


# -- (1) capture: text and target on the same request ---------------------------


async def test_two_bound_create_answers_are_ambiguous():
    a = _Resp({"value": {"entityUrn": URN}})
    b = _Resp({"value": {"entityUrn": OTHER}})
    assert await _urn_after(a, b) is None


async def test_create_for_another_target_with_same_text_blocks():
    # same text, other conversation: the window holds a second create answer
    other = _Resp(
        {"value": {"entityUrn": OTHER}},
        body={
            "message": {"body": {"text": TEXT}},
            "hostRecipientUrns": ["urn:li:fsd_profile:ACoAAOther0001"],
        },
    )
    assert await _urn_after(other, _Resp({"value": {"entityUrn": URN}})) is None


async def test_target_must_be_a_whole_token():
    longer = {"message": {"body": {"text": TEXT}}, "hostRecipientUrns": [PARTNER + "X"]}
    assert await _urn_after(_Resp({"value": {"entityUrn": URN}}, body=longer)) is None


async def test_target_only_inside_the_text_does_not_bind():
    body = {"message": {"body": {"text": TEXT}}, "x": "nothing"}
    resp = _Resp({"value": {"entityUrn": URN}}, body=body)
    assert await _urn_after(resp, bind=("ACoAAPartner01",)) is None


def test_request_binds_needs_text_exactly_once():
    twice = json.dumps({"a": TEXT, "b": TEXT, "r": PARTNER})
    assert not cap.request_binds(twice, TEXT, ["ACoAAPartner01"])
    once = json.dumps({"a": TEXT, "hostRecipientUrns": [PARTNER]})
    assert cap.request_binds(once, TEXT, ["ACoAAPartner01"])
    assert not cap.request_binds(once, TEXT, [])


# -- (1) read-back: text and URN on the same message -----------------------------


class _Ex:
    def __init__(self, conversation):
        self._conversation = conversation

        class S:
            class page:
                url = "https://www.linkedin.com/messaging/thread/2-abc/"

        self.ext_session = S()

    async def get_conversation(self, **_k):
        return self._conversation

    async def get_inbox(self, _n):
        return {"references": {"inbox": []}}


async def _read_back(monkeypatch, messages):
    import linkedin_mcp_server.tools.ext as m

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(m.asyncio, "sleep", no_sleep)
    ledger = outreach.Ledger.default()
    ledger.append({"attempt": "att-00000009", "kind": "message", "status": "sent"})
    conv = {"sections": {"conversation": f"Ich\n{TEXT}"}, "messages": messages}
    sent = {"sent": True, "thread_id": "2-abc", "message_urn": URN}
    return await m._read_back(_Ex(conv), ledger, "att-00000009", "anna", TEXT, sent)


async def test_text_on_a_and_urn_on_b_is_unverified(monkeypatch):
    out = await _read_back(
        monkeypatch,
        [{"message_urn": OTHER, "text": TEXT}, {"message_urn": URN, "text": "anders"}],
    )
    assert out["verified"] is False


async def test_text_and_urn_on_the_same_message_verifies(monkeypatch):
    out = await _read_back(monkeypatch, [{"message_urn": URN, "text": TEXT}])
    assert out["verified"] is True


async def test_longer_text_containing_the_message_is_not_it(monkeypatch):
    out = await _read_back(monkeypatch, [{"message_urn": URN, "text": TEXT + " PS"}])
    assert out["verified"] is False


# -- (4) canary exclusive under the pacer lock -----------------------------------


class _Sender:
    def __init__(self):
        self.calls = 0

    async def send_message(self, *_a, **_k):
        self.calls += 1
        raise RuntimeError("stop before any page")


async def test_second_canary_call_books_and_sends_nothing():
    import linkedin_mcp_server.tools.ext as m

    ledger = outreach.Ledger.default()
    sha = outreach.text_sha(TEXT)
    # the parallel call booked first (attempted, under the lock)
    ledger.append(
        {
            "attempt": "att-0000000a",
            "kind": "message",
            "status": "attempted",
            "recipient": outreach.recipient_key("canary-test"),
            "text_sha": sha,
        }
    )
    ex = _Sender()
    out = await m._send_and_verify(
        ex, ledger, "canary-test", TEXT, campaign="c", canary_once=True
    )
    assert out["status"] == "duplicate"
    assert ex.calls == 0


async def test_canary_aborted_before_click_may_be_retried():
    import linkedin_mcp_server.tools.ext as m

    ledger = outreach.Ledger.default()
    sha = outreach.text_sha(TEXT)
    ledger.append(
        {
            "attempt": "att-0000000b",
            "kind": "message",
            "status": "not_sent",
            "recipient": outreach.recipient_key("canary-test"),
            "text_sha": sha,
        }
    )
    ex = _Sender()
    with pytest.raises(RuntimeError):
        await m._send_and_verify(
            ex, ledger, "canary-test", TEXT, campaign="c", canary_once=True
        )
    assert ex.calls == 1


# -- (5) redacted shape record of the first create answer ------------------------


async def test_shape_record_is_written_once_without_content(tmp_path, monkeypatch):
    monkeypatch.setenv(cap.SHAPE_DIR_ENV, str(tmp_path / "shape"))
    payload = {"value": {"entityUrn": URN, "body": {"text": TEXT}, "n": 3}}
    assert await _urn_after(_Resp(payload)) == URN
    path = tmp_path / "shape" / cap.SHAPE_FILE
    raw = path.read_text(encoding="utf-8")
    record = json.loads(raw)
    assert record["bound_to_target_and_text"] is True
    assert record["message_urn_count"] == 1
    assert record["response_shape"]["value"]["entityUrn"] == "urn:li:msg_message:<id>"
    for secret in (TEXT, "ACoAAPartner01", "ACoAAOwn000001", "MTIzNDU2Nzg5"):
        assert secret not in raw
    # a second send never overwrites the first record
    assert await _urn_after(_Resp({"value": {"entityUrn": OTHER}})) == OTHER
    assert path.read_text(encoding="utf-8") == raw


async def test_no_shape_record_without_env(tmp_path, monkeypatch):
    monkeypatch.delenv(cap.SHAPE_DIR_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    assert await _urn_after(_Resp({"value": {"entityUrn": URN}})) == URN
    assert not list(tmp_path.rglob(cap.SHAPE_FILE))


def test_create_url_constant_is_the_r8_one():
    assert cap.is_create_call("POST", CREATE)


# -- round 10 findings --------------------------------------------------------


async def test_our_id_outside_the_recipient_field_does_not_bind():
    body = {
        "message": {"body": {"text": TEXT}},
        "hostRecipientUrns": ["urn:li:fsd_profile:ACoAAOther0001"],
        "trackingNote": PARTNER,
    }
    assert await _urn_after(_Resp({"value": {"entityUrn": URN}}, body=body)) is None


async def test_recipient_field_naming_another_beside_ours_does_not_bind():
    body = {
        "message": {"body": {"text": TEXT}},
        "hostRecipientUrns": [PARTNER, "urn:li:fsd_profile:ACoAAOther0001"],
    }
    assert await _urn_after(_Resp({"value": {"entityUrn": URN}}, body=body)) is None


async def test_shape_record_drops_unknown_keys_and_bools(tmp_path, monkeypatch):
    monkeypatch.setenv(cap.SHAPE_DIR_ENV, str(tmp_path / "s"))
    payload = {"value": {"entityUrn": URN, "MaxMustermann": {"Erika": True}}}
    assert await _urn_after(_Resp(payload)) == URN
    raw = (tmp_path / "s" / cap.SHAPE_FILE).read_text(encoding="utf-8")
    assert "MaxMustermann" not in raw and "Erika" not in raw
    assert "true" not in json.dumps(json.loads(raw)["response_shape"])


async def test_no_shape_record_when_ambiguous(tmp_path, monkeypatch):
    monkeypatch.setenv(cap.SHAPE_DIR_ENV, str(tmp_path / "s"))
    a = _Resp({"value": {"entityUrn": URN}})
    b = _Resp({"value": {"entityUrn": OTHER}})
    assert await _urn_after(a, b) is None
    assert not (tmp_path / "s" / cap.SHAPE_FILE).exists()
