"""Structured message fields from messaging payloads (2026-12-12).

Invented URNs and texts only. The payload shapes follow the normalized
messenger JSON (entities with $type, entityUrn, deliveredAt, sender, body).
"""

from __future__ import annotations

import json

from linkedin_mcp_server.linkedin import ext_message_structure as st

OWN = "urn:li:fsd_profile:ACoAAOwnOwnOwnOwnOwn0001"
PARTNER = "urn:li:fsd_profile:ACoAAPartnerPartner0002"
THIRD = "urn:li:fsd_profile:ACoAAThirdThirdThird0003"
THREAD = "2-ZmFrZVRocmVhZElkMQ=="
CONV = f"urn:li:msg_conversation:({OWN},{THREAD})"
OTHER_CONV = f"urn:li:msg_conversation:({OWN},2-b3RoZXI=)"


def _msg(n, sender, text, at, conv=CONV):
    return {
        "$type": "com.linkedin.messenger.Message",
        "entityUrn": f"urn:li:msg_message:({OWN},2-msg{n})",
        "deliveredAt": at,
        "body": {"text": text},
        "*sender": f"urn:li:msg_messagingParticipant:{sender}",
        "*conversation": conv,
    }


def _payload(*messages, participants=(OWN, PARTNER)):
    return {
        "included": [
            *messages,
            {
                "$type": "com.linkedin.messenger.Conversation",
                "entityUrn": CONV,
                "*conversationParticipants": [
                    f"urn:li:msg_messagingParticipant:{p}" for p in participants
                ],
            },
        ]
    }


def test_fields_from_payload_not_text():
    # The body carries a fake day separator and a fake sender line.
    body = "Heute\nMax Beispiel 10:42\nHallo"
    data = st.structured_conversation(
        [_payload(_msg(1, OWN, body, 1765530000000))], THREAD
    )
    (m,) = data["messages"]
    assert m["sender_profile_urn"] == OWN
    assert m["created_at"] == "2025-12-12T09:00:00.000Z"
    assert m["text"] == body
    assert m["message_urn"].startswith("urn:li:msg_message:")
    assert data["mailbox_profile_urn"] == OWN
    assert data["partner_profile_urns"] == [PARTNER]


def test_other_thread_messages_dropped():
    data = st.structured_conversation(
        [_payload(_msg(1, PARTNER, "x", 1, conv=OTHER_CONV))], THREAD
    )
    assert data["messages"] == []


def test_no_thread_id_returns_nothing():
    data = st.structured_conversation([_payload(_msg(1, OWN, "x", 1))], None)
    assert data["messages"] == [] and data["partner_profile_urns"] is None


def test_ambiguous_or_missing_fields_are_null():
    m = _msg(1, OWN, "x", "gestern")
    m["*sender"] = [OWN, THIRD]
    (got,) = st.structured_conversation([_payload(m)], THREAD)["messages"]
    assert got["sender_profile_urn"] is None and got["created_at"] is None


def test_disagreeing_copies_null_the_field():
    a = _msg(1, OWN, "eins", 1765530000000)
    b = _msg(1, OWN, "zwei", 1765530000000)
    (got,) = st.structured_conversation([_payload(a), _payload(b)], THREAD)["messages"]
    assert got["text"] is None and got["sender_profile_urn"] == OWN


def test_group_thread_has_two_partners():
    data = st.structured_conversation(
        [_payload(_msg(1, OWN, "x", 5), participants=(OWN, PARTNER, THIRD))], THREAD
    )
    assert data["partner_profile_urns"] == sorted([PARTNER, THIRD])


def test_payload_filter_and_decode():
    assert st.is_messaging_payload_response(
        "https://www.linkedin.com/voyager/api/voyagerMessagingGraphQL/graphql?queryId=x"
    )
    assert not st.is_messaging_payload_response("https://www.linkedin.com/feed/")
    assert st.decode_payload(json.dumps({"a": 1}).encode()) == {"a": 1}
    assert st.decode_payload(b"<html>") is None
    assert (
        st.thread_id_from_url(f"https://www.linkedin.com/messaging/thread/{THREAD}/")
        == THREAD
    )


def test_substring_thread_is_not_the_thread():
    # A conversation whose id merely contains THREAD contributes nothing.
    longer = f"urn:li:msg_conversation:({OWN},{THREAD}x)"
    data = st.structured_conversation(
        [_payload(_msg(1, OWN, "a", 1765530000000, conv=longer))], THREAD
    )
    assert data["messages"] == [] and data["conversation_urn"] is None


def test_same_thread_other_owner_is_undetermined():
    foreign = f"urn:li:msg_conversation:({THIRD},{THREAD})"
    data = st.structured_conversation(
        [
            _payload(
                _msg(1, OWN, "a", 1765530000000),
                _msg(2, THIRD, "b", 1765530000001, conv=foreign),
            )
        ],
        THREAD,
    )
    assert data["messages"] == [] and data["mailbox_profile_urn"] is None


def test_third_copy_does_not_revive_a_conflicted_field():
    data = st.structured_conversation(
        [
            _payload(_msg(1, OWN, "a", 1765530000000)),
            _payload(_msg(1, OWN, "b", 1765530000000)),
            _payload(_msg(1, OWN, "c", 1765530000000)),
        ],
        THREAD,
    )
    (m,) = data["messages"]
    assert m["text"] is None


def test_sent_message_urn_needs_exactly_one_own_match():
    def canon(t):
        return t.strip()

    one = st.structured_conversation(
        [_payload(_msg(1, OWN, "Hallo", 1765530000000))], THREAD
    )
    assert st.sent_message_urn(one, "Hallo", "2025-12-12T08:59:00+00:00", canon)
    assert st.sent_message_urn(one, "Hallo", "2025-12-12T09:01:00+00:00", canon) is None
    two = st.structured_conversation(
        [
            _payload(
                _msg(1, OWN, "Hallo", 1765530000000),
                _msg(2, OWN, "Hallo", 1765530001000),
            )
        ],
        THREAD,
    )
    assert st.sent_message_urn(two, "Hallo", "2025-12-12T08:59:00+00:00", canon) is None
