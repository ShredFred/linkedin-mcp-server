"""Fork extension: the message URN from LinkedIn's own answer to the send.

The read-back after a send finds messages by sender, text and time. That cannot
tell this send apart from a parallel or manual one with the same text, so its
URN is no proof of *this* send. The capture here listens on the sending page
from just before the click until confirmation and keeps the server's answer to
the messaging create call whose request body carries exactly the typed text.

Only the answer to that call counts. Exactly one distinct
``urn:li:msg_message:`` URN across all matching answers is a result; none, two,
an unreadable body or a request without the text yields ``None``. ``None`` is
not an error: the caller reports the send as clicked, never as verified, and
there is no fallback to a later search by text or time.

The response shape is not verified against a live send (no send was made for
this change). The extractor therefore accepts the URN only under the keys the
messaging create answer is known to use (``entityUrn`` of the created message,
directly or under ``value``/``data``), never anywhere in the body.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import unquote, urlparse

import anyio

logger = logging.getLogger(__name__)

_MESSAGE_URN_PREFIX = "urn:li:msg_message:"


def is_create_call(method: str | None, url: str | None) -> bool:
    """True for a POST to a Voyager messaging create endpoint."""
    if (method or "").upper() != "POST" or not isinstance(url, str):
        return False
    parsed = urlparse(url)
    if parsed.hostname not in ("www.linkedin.com", "linkedin.com"):
        return False
    path, query = parsed.path, parsed.query
    if not path.startswith("/voyager/api/"):
        return False
    if (
        "voyagerMessagingDashMessengerMessages" in path
        and "action=createMessage" in query
    ):
        return True
    return "/messaging/" in path and "action=create" in query.split("&")


def _strings(node: Any) -> list[str]:
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict):
        return [s for v in node.values() for s in _strings(v)]
    if isinstance(node, list):
        return [s for v in node for s in _strings(v)]
    return []


def request_carries_text(post_data: str | None, message: str) -> bool:
    """True when the JSON request body holds the typed text as one string value."""
    if not isinstance(post_data, str) or not message.strip():
        return False
    try:
        body = json.loads(post_data)
    except ValueError:
        return False
    wanted = message.strip()
    return any(s.strip() == wanted for s in _strings(body))


def created_message_urns(payload: Any) -> set[str]:
    """Message URNs under the create answer's known keys, nothing else."""
    found: set[str] = set()
    if not isinstance(payload, dict):
        return found
    for holder in (payload, payload.get("value"), payload.get("data")):
        if isinstance(holder, dict):
            if isinstance(holder.get("value"), dict):
                holder = holder["value"]
            urn = holder.get("entityUrn")
            if isinstance(urn, str) and urn.startswith(_MESSAGE_URN_PREFIX):
                found.add(urn)
    return found


class SendResponseCapture:
    """Listen on one page for the answer to this send's create call."""

    def __init__(self, page: Any, message: str) -> None:
        self._page = page
        self._message = message
        self._responses: list[Any] = []
        # Requests started after arm(): an answer to a request that was
        # already on its way before the click is not this send's answer.
        self._started: list[Any] = []
        self._armed = False

    def arm(self) -> None:
        """Arm immediately before the submit click."""
        try:
            self._page.on("request", self._on_request)
            self._page.on("response", self._on_response)
            self._armed = True
        except Exception:
            logger.debug("send response capture could not be armed", exc_info=True)

    def disarm(self) -> None:
        if not self._armed:
            return
        self._armed = False
        try:
            self._page.remove_listener("request", self._on_request)
            self._page.remove_listener("response", self._on_response)
        except Exception:
            logger.debug("send response capture could not be removed", exc_info=True)

    def _on_request(self, request: Any) -> None:
        self._started.append(request)

    def _on_response(self, response: Any) -> None:
        # Synchronous on purpose: the body is read in message_urn() inside the
        # call, never in a task detached from it.
        try:
            request = response.request
            if not any(request is seen for seen in self._started):
                return
            if not is_create_call(request.method, response.url):
                return
            if not request_carries_text(request.post_data, self._message):
                return
        except Exception:
            return
        self._responses.append(response)

    async def message_urn(
        self, *, bind: tuple[str | None, ...] = (), wait: float = 3.0
    ) -> str | None:
        """The one URN this send created, or None.

        *bind*: identifiers of this send's target (recipient profile id,
        confirmed thread id). The create request must name at least one of
        them; a create call for another conversation is not this send.
        """
        marks = [b for b in bind if isinstance(b, str) and len(b) >= 8]
        if not marks:
            return None
        urns: set[str] = set()
        with anyio.move_on_after(wait) as scope:
            for response in list(self._responses):
                try:
                    body = unquote(str(response.request.post_data or ""))
                except Exception:
                    return None
                if not any(m in body for m in marks):
                    return None
                try:
                    if not 200 <= int(response.status) < 300:
                        return None
                    found = created_message_urns(await response.json())
                except Exception:
                    return None
                if not found:
                    return None
                urns |= found
        if scope.cancelled_caught or len(urns) != 1:
            return None
        return next(iter(urns))
