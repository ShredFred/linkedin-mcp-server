"""A participant without any thread is a read result, not a failure."""

from __future__ import annotations

import pytest
from fastmcp import Client, FastMCP

from linkedin_mcp_server.core.exceptions import (
    ConversationNotFoundError,
    LinkedInOperationError,
)
from linkedin_mcp_server.exceptions import SessionExpiredError
import linkedin_mcp_server.tools.messaging as messaging


class _Ex:
    def __init__(self, exc: Exception | None):
        self.exc = exc

    async def get_conversation(self, **lookup):
        if self.exc:
            raise self.exc
        return {
            "url": "https://www.linkedin.com/messaging/thread/2-x/",
            "sections": {"conversation": "Hi"},
        }


def _server(monkeypatch, exc):
    async def ready(ctx, tool_name=None):
        return _Ex(exc)

    async def paced(kind, tool, fn):
        return await fn()

    monkeypatch.setattr(messaging, "get_ready_extractor", ready)
    monkeypatch.setattr(messaging, "paced_read", paced)
    mcp = FastMCP("t")
    messaging.register_messaging_tools(mcp)
    return mcp


async def _call(mcp):
    async with Client(mcp) as c:
        return await c.call_tool(
            "get_conversation",
            {"linkedin_username": "erika-muster-123"},
            raise_on_error=False,
        )


@pytest.mark.anyio
async def test_missing_thread_is_structured_status(monkeypatch):
    mcp = _server(
        monkeypatch,
        ConversationNotFoundError(
            "Could not find a conversation for erika-muster-123."
        ),
    )
    res = await _call(mcp)
    assert not res.is_error
    assert res.structured_content["status"] == "no_conversation"
    assert res.structured_content["sections"] == {}
    assert res.structured_content["linkedin_username"] == "erika-muster-123"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "exc",
    [
        SessionExpiredError("x"),
        LinkedInOperationError("Could not resolve a display name for x."),
    ],
)
async def test_other_failures_stay_errors(monkeypatch, exc):
    res = await _call(_server(monkeypatch, exc))
    assert res.is_error


def test_not_found_is_an_operation_error():
    assert issubclass(ConversationNotFoundError, LinkedInOperationError)
