"""Fork extension: counter-check R7 -> R8 -- no browser, no network.

(1) The message URN comes only from LinkedIn's answer to the send's own
    create call; a read-back never supplies it, and without it the attempt is
    "unverified" (phase clicked).
(3) A campaign canary counts only as verified with that URN.
(4) Invitation and InMail compare the expected profile URN before any click.
"""

from __future__ import annotations

import json

import pytest

from linkedin_mcp_server import ext_outreach as outreach
from linkedin_mcp_server.linkedin import ext_send_capture as cap

URN = "urn:li:msg_message:(urn:li:fsd_profile:ACoAAOwn000001,2-MTIzNDU2Nzg5)"
OTHER = "urn:li:msg_message:(urn:li:fsd_profile:ACoAAOwn000001,2-OTk5OTk5OTk5)"
CREATE = (
    "https://www.linkedin.com/voyager/api/voyagerMessagingDashMessengerMessages"
    "?action=createMessage"
)
TEXT = "Guten Tag, eine erfundene Testnachricht."
PARTNER = "urn:li:fsd_profile:ACoAAPartner01"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv(outreach.LEDGER_ENV, str(tmp_path / "ledger.jsonl"))
    monkeypatch.setenv(outreach.NOTES_ENV, str(tmp_path / "notes.json"))


# -- capture of the create answer ---------------------------------------------


class _Req:
    url: str

    def __init__(self, body, method="POST"):
        self.method = method
        self.post_data = json.dumps(body) if not isinstance(body, str) else body


class _Resp:
    def __init__(self, payload, body=None, url=CREATE, status=200):
        self.url = url
        self.status = status
        self.request = _Req(
            body
            if body is not None
            else {"message": {"body": {"text": TEXT}}, "hostRecipientUrns": [PARTNER]}
        )
        self.request.url = url
        self._payload = payload

    async def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def test_capture_rolls_back_partial_registration():
    class FailingPage(_Page):
        def on(self, event, fn):
            super().on(event, fn)
            if event == "response":
                raise RuntimeError("response registration failed")

    page = FailingPage()
    capture = cap.SendResponseCapture(page, TEXT)
    capture.arm()
    capture.disarm()
    assert page.handlers == {"request": [], "response": []}


def test_capture_detaches_response_even_if_request_removal_fails():
    class FailingPage(_Page):
        def remove_listener(self, event, fn):
            if event == "request":
                raise RuntimeError("request removal failed")
            super().remove_listener(event, fn)

    page = FailingPage()
    capture = cap.SendResponseCapture(page, TEXT)
    capture.arm()
    capture.disarm()
    assert page.handlers["response"] == []
    (leftover_callback,) = page.handlers["request"]
    leftover_callback(object())
    assert capture._started == []


class _Page:
    def __init__(self):
        self.handlers = {"request": [], "response": []}

    def on(self, event, fn):
        self.handlers[event].append(fn)

    def remove_listener(self, event, fn):
        self.handlers[event].remove(fn)

    def fire(self, resp, *, started=True):
        if started:
            for fn in list(self.handlers["request"]):
                fn(resp.request)
        for fn in list(self.handlers["response"]):
            fn(resp)


async def _urn_after(*responses, bind=("ACoAAPartner01",), early=()):
    page = _Page()
    c = cap.SendResponseCapture(page, TEXT)
    c.arm()
    for r in early:
        # request started before arm(): its answer arrives afterwards
        page.fire(r, started=False)
    for r in responses:
        page.fire(r)
    urn = await c.message_urn(bind=bind, wait=1.0)
    c.disarm()
    assert page.handlers == {"request": [], "response": []}
    return urn


async def test_capture_ignores_a_request_started_before_the_click():
    early = _Resp({"value": {"entityUrn": OTHER}})
    assert await _urn_after(early=[early]) is None
    assert await _urn_after(_Resp({"value": {"entityUrn": URN}}), early=[early]) == URN


async def test_capture_needs_the_target_in_the_request():
    assert await _urn_after(_Resp({"value": {"entityUrn": URN}}), bind=()) is None
    assert (
        await _urn_after(
            _Resp({"value": {"entityUrn": URN}}), bind=("ACoAAOther0001", "2-zzzzzzzz")
        )
        is None
    )
    # the confirmed thread id in the request binds it as well
    other_body = {"message": {"body": {"text": TEXT}}, "conversationUrn": "2-abcdefgh"}
    assert (
        await _urn_after(
            _Resp({"value": {"entityUrn": URN}}, body=other_body),
            bind=("ACoAAPartner01", "2-abcdefgh"),
        )
        == URN
    )


async def test_capture_takes_the_create_answer_urn():
    assert await _urn_after(_Resp({"value": {"entityUrn": URN}})) == URN


async def test_capture_ignores_a_call_for_another_text():
    other = _Resp(
        {"value": {"entityUrn": OTHER}}, body={"text": "anderer Text", "r": PARTNER}
    )
    assert await _urn_after(other, _Resp({"value": {"entityUrn": URN}})) == URN


@pytest.mark.parametrize(
    "responses",
    [
        [],
        [_Resp({"value": {}})],
        [_Resp({"value": {"entityUrn": URN}}, status=500)],
        [_Resp(ValueError("no json"))],
        [_Resp({"value": {"entityUrn": URN}}), _Resp({"value": {"entityUrn": OTHER}})],
        [
            _Resp(
                {"value": {"entityUrn": URN}}, url=CREATE.replace("createMessage", "x")
            )
        ],
        [_Resp({"value": {"entityUrn": URN}}, body="not json")],
        # A URN somewhere else in the body is not the created message.
        [_Resp({"value": {"elements": [{"entityUrn": URN}]}})],
    ],
)
async def test_capture_fails_closed(responses):
    assert await _urn_after(*responses) is None


def test_create_call_needs_post_on_linkedin():
    assert cap.is_create_call("POST", CREATE)
    assert not cap.is_create_call("GET", CREATE)
    assert not cap.is_create_call(
        "POST", CREATE.replace("www.linkedin.com", "evil.example")
    )


# -- read-back: verified only with the send's own URN --------------------------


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


def _conversation(urns=(OTHER,)):
    # The read-back shows the text, and even a structured own message with
    # another URN: neither may become the attempt's URN.
    return {
        "sections": {"conversation": f"Ich\n{TEXT}"},
        "messages": [{"message_urn": u, "text": TEXT} for u in urns],
    }


async def _read_back(monkeypatch, sent, urns=(OTHER,)):
    import linkedin_mcp_server.tools.ext as m

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(m.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(outreach, "delivered_in_conversation", lambda *_a: True)
    ledger = outreach.Ledger.default()
    ledger.append({"attempt": "att-00000001", "kind": "message", "status": "sent"})
    out = await m._read_back(
        _Ex(_conversation(urns)), ledger, "att-00000001", "anna", TEXT, sent
    )
    return out, ledger.latest_by_attempt()["att-00000001"]


async def test_read_back_without_send_urn_is_unverified(monkeypatch):
    out, row = await _read_back(monkeypatch, {"sent": True, "thread_id": "2-abc"})
    assert out["verified"] is False and out["message_urn"] is None
    assert row["status"] == "unverified"
    assert outreach.attempt_phase(row["status"]) == outreach.PHASE_CLICKED


async def test_read_back_needs_the_send_urn_in_the_thread(monkeypatch):
    # text matches, but the thread holds only another URN: not verified
    out, row = await _read_back(
        monkeypatch, {"sent": True, "thread_id": "2-abc", "message_urn": URN}
    )
    assert out["verified"] is False and row["status"] == "unverified"


async def test_read_back_keeps_the_send_urn_not_a_read_one(monkeypatch):
    out, row = await _read_back(
        monkeypatch,
        {"sent": True, "thread_id": "2-abc", "message_urn": URN},
        urns=(OTHER, URN),
    )
    assert out["verified"] is True and out["message_urn"] == URN
    assert row["status"] == "verified" and row["message_urn"] == URN
    assert row["urn_source"] == "create_response"


async def test_read_back_rejects_a_malformed_send_urn(monkeypatch):
    out, _row = await _read_back(
        monkeypatch, {"sent": True, "thread_id": "2-abc", "message_urn": "urn:li:x:1"}
    )
    assert out["verified"] is False and out["message_urn"] is None


# -- (3) canary ----------------------------------------------------------------


def test_canary_needs_the_urn():
    ledger = outreach.Ledger.default()
    sha = outreach.text_sha(TEXT)
    key = outreach.recipient_key("anna")
    base = {"kind": "message", "recipient": key, "text_sha": sha, "status": "verified"}
    ledger.append({**base, "attempt": "att-00000002"})
    assert not ledger.canary_verified(sha, "anna")
    # an older verified row with a read-back URN (before e0b1c33e) is no canary
    ledger.append({**base, "attempt": "att-00000003", "message_urn": URN})
    assert not ledger.canary_verified(sha, "anna")
    ledger.append(
        {
            **base,
            "attempt": "att-00000004",
            "message_urn": URN,
            "urn_source": "create_response",
        }
    )
    assert ledger.canary_verified(sha, "anna")


def test_owner_conflict_is_reported():
    from linkedin_mcp_server.linkedin import ext_message_structure as st

    def msg(owner):
        conv = f"urn:li:msg_conversation:(urn:li:fsd_profile:{owner},2-abc)"
        return {
            "$type": "com.linkedin.messenger.Message",
            "entityUrn": f"urn:li:msg_message:(urn:li:fsd_profile:{owner},2-x)",
            "conversation": {"entityUrn": conv},
            "*conversation": conv,
        }

    out = st.structured_conversation(
        [{"included": [msg("ACoAAOwn000001"), msg("ACoAAForeign01")]}], "2-abc"
    )
    assert out.get("owner_conflict") is True and out["mailbox_profile_urn"] is None


# -- (4) invitation and InMail: URN before the click ---------------------------


class _UrnPage:
    def __init__(self, urns):
        self.urns = urns

    async def evaluate(self, _js, _slug):
        if isinstance(self.urns, Exception):
            raise self.urns
        return self.urns


@pytest.mark.parametrize(
    "urns,ok",
    [
        (["ACoAAPartner01"], True),
        (["ACoAAOther0001"], False),
        (["ACoAAPartner01", "ACoAAOther0001"], False),
        ([], False),
        (RuntimeError("page gone"), False),
    ],
)
async def test_profile_urn_matches(urns, ok):
    from linkedin_mcp_server.linkedin.ext_inmail import profile_urn_matches

    got = await profile_urn_matches(
        _UrnPage(urns), "erika-muster", "urn:li:fsd_profile:ACoAAPartner01"
    )
    assert got is ok


async def test_invite_mismatch_clicks_nothing(monkeypatch):
    from linkedin_mcp_server.linkedin import connection_actions as ca

    class Session:
        page = _UrnPage(["ACoAAOther0001"])

    actions = ca.__dict__[
        next(
            n
            for n, v in vars(ca).items()
            if isinstance(v, type) and hasattr(v, "connect_with_person")
        )
    ].__new__(
        next(
            v
            for v in vars(ca).values()
            if isinstance(v, type) and hasattr(v, "connect_with_person")
        )
    )
    actions._session = Session()

    async def profile(_u):
        return {"sections": {"main_profile": "Erika Muster"}}

    async def signals(_u):  # pragma: no cover - must not be reached
        raise AssertionError("read past the URN check")

    actions._read_main_profile = profile
    actions._read_action_signals = signals
    out = await actions.connect_with_person(
        "erika-muster", expected_profile_urn="urn:li:fsd_profile:ACoAAPartner01"
    )
    assert out["status"] == "recipient_mismatch"
    assert actions.send_clicked is False


def test_recipient_mismatch_is_pre_click_for_invites():
    import linkedin_mcp_server.tools.ext as m

    assert "recipient_mismatch" in m._CLICK_DECIDES


async def test_inmail_lead_link_with_other_urn_is_mismatch():
    from linkedin_mcp_server.linkedin.ext_inmail import _URN_RE  # noqa: F401
    from linkedin_mcp_server.linkedin import ext_inmail as ei

    class Reader(ei.ExtInmail):
        _page = None  # plain attribute instead of the session-bound property

    reader = object.__new__(Reader)
    reader._page = _UrnPage(["ACoAAPartner01"])
    want = "urn:li:fsd_profile:ACoAAPartner01"
    view_link = {"sales_url": "https://www.linkedin.com/sales/lead/ACwAAView01,NAME"}
    other_link = {
        "sales_url": "https://www.linkedin.com/sales/people/ACoAAOther0001,name"
    }
    own_link = {
        "sales_url": "https://www.linkedin.com/sales/people/ACoAAPartner01,name"
    }
    assert not await reader.target_urn_matches("erika-muster", other_link, want)
    assert not await reader.target_urn_matches("erika-muster", view_link, want)
    assert await reader.target_urn_matches("erika-muster", own_link, want)
    reader._page = _UrnPage(["ACoAAOther0001"])
    assert not await reader.target_urn_matches("erika-muster", own_link, want)
