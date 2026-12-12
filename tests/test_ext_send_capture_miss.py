"""Opt-in miss record of the send capture: structure only, off without the env var."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from linkedin_mcp_server.linkedin import ext_send_capture as cap

TEXT = "Hello from a made-up test sender 2031"


def _req(method, url, body=None):
    frame = SimpleNamespace(parent_frame=None)
    return SimpleNamespace(method=method, url=url, post_data=body, frame=frame)


def _requests():
    body = json.dumps(
        {
            "message": {"body": {"text": TEXT}},
            "hostRecipientUrns": ["urn:li:fsd_profile:ACoAAInventedId000001"],
        }
    )
    return [
        _req("GET", "https://www.linkedin.com/voyager/api/me"),
        _req(
            "POST",
            "https://www.linkedin.com/voyager/api/voyagerMessagingGraphQL/graphql"
            "?queryId=messengerMessages.abc123&variables=(conversationUrn:urn%3Ali%3Ax)",
            body,
        ),
        _req("POST", "https://www.linkedin.com/li/track", "[]"),
    ]


def _capture(reqs):
    c = cap.SendResponseCapture(page=SimpleNamespace(), message=TEXT)
    c._started = list(reqs)
    return c


def test_miss_record_is_off_without_env(tmp_path, monkeypatch):
    monkeypatch.delenv(cap.SHAPE_DIR_ENV, raising=False)
    assert (
        asyncio.run(_capture(_requests()).message_urn(bind=("ACoAAInventedId000001",)))
        is None
    )
    assert not (tmp_path / cap.MISS_FILE).exists()


def test_miss_record_holds_structure_but_no_content(tmp_path, monkeypatch):
    monkeypatch.setenv(cap.SHAPE_DIR_ENV, str(tmp_path))
    assert (
        asyncio.run(_capture(_requests()).message_urn(bind=("ACoAAInventedId000001",)))
        is None
    )
    rec = json.loads((tmp_path / cap.MISS_FILE).read_text(encoding="utf-8"))
    assert rec["schema"] == "send-create-miss.v1" and rec["matched_create_answers"] == 0
    assert rec["requests_after_arm"] == 3 and len(rec["posts"]) == 2
    graph = rec["posts"][0]
    assert graph["carries_text"] is True and graph["is_create_call"] is False
    assert (
        graph["path"]
        == "/voyager/api/voyagerMessagingGraphQL/graphql?queryId&variables"
    )
    raw = (tmp_path / cap.MISS_FILE).read_text(encoding="utf-8")
    for secret in (TEXT, "ACoAAInventedId000001", "abc123", "conversationUrn"):
        assert secret not in raw
    # exclusive: a second miss never overwrites the first record
    asyncio.run(_capture(_requests()[:1]).message_urn())
    assert (
        json.loads((tmp_path / cap.MISS_FILE).read_text(encoding="utf-8"))[
            "requests_after_arm"
        ]
        == 3
    )


def test_redacted_path_replaces_ids_and_keeps_action_verb():
    p = cap._redacted_path(
        "https://www.linkedin.com/voyager/api/voyagerMessagingDashMessengerMessages"
        "?action=createMessage&x=1"
    )
    assert (
        p == "/voyager/api/voyagerMessagingDashMessengerMessages?action=createMessage&x"
    )
    assert "<id>" in cap._redacted_path(
        "https://www.linkedin.com/messaging/thread/2-ZmFrZUlkSW52ZW50ZWQ=/"
    )
