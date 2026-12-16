"""Fork extension: structured message fields from payloads the page fetched.

get_conversation returns the thread as rendered text. A caller that has to
prove *who* wrote a message and *when* cannot rely on that text: a day
separator or a sender name inside a message body looks exactly like the real
one. LinkedIn's messaging page loads the thread as JSON; this module reads
those bodies passively (a response listener, no request of our own -- see
docs/decisions/2026-09-16-rendered-page.md) and lifts four fields per message:

- ``message_urn``: the message entity URN,
- ``sender_profile_urn``: the sender's ``urn:li:fsd_profile:...``,
- ``created_at``: ``deliveredAt`` (epoch ms) as ISO-8601 UTC,
- ``text``: the message body text.

A field that cannot be read unambiguously from the payload is ``None``.
Nothing is ever reconstructed from rendered text. Messages whose conversation
cannot be tied to the opened thread are dropped: the inbox sidebar loads the
newest message of every other thread too.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Iterable
from urllib.parse import unquote, urlparse

PROFILE_URN_RE = re.compile(r"urn:li:fsd_profile:([A-Za-z0-9_-]+)")
_CONVERSATION_URN_RE = re.compile(r"urn:li:msg_conversation:\([^()]*\)")
_MAX_BODY_BYTES = 8 * 1024 * 1024

# Path markers of the messaging payloads the page loads itself.
_PAYLOAD_MARKERS = (
    "/voyager/api/voyagermessaginggraphql",
    "/voyager/api/messaging",
)


def is_messaging_payload_response(url: str) -> bool:
    """True for a messaging JSON response worth parsing (path match only)."""
    try:
        path = urlparse(url).path.lower()
    except ValueError:
        return False
    return any(marker in path for marker in _PAYLOAD_MARKERS)


def decode_payload(body: bytes | None) -> Any | None:
    """JSON from a response body; None for empty, oversized or non-JSON."""
    if not body or len(body) > _MAX_BODY_BYTES:
        return None
    try:
        return json.loads(body.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, ValueError):
        return None


def _walk(node: Any) -> Iterable[dict[str, Any]]:
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            yield current
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)


def _profile_urns(value: Any) -> set[str]:
    """Every fsd_profile URN found in a value (string or nested structure)."""
    found: set[str] = set()
    if isinstance(value, str):
        found.update(
            f"urn:li:fsd_profile:{m}" for m in PROFILE_URN_RE.findall(unquote(value))
        )
    elif isinstance(value, list):
        for item in value:
            found |= _profile_urns(item)
    elif isinstance(value, dict):
        for item in value.values():
            found |= _profile_urns(item)
    return found


def is_message_urn(value: Any) -> bool:
    """A message entity URN (urn:li:msg_message:...), nothing looser."""
    return (
        isinstance(value, str)
        and value.startswith("urn:li:msg_message:")
        and len(value) > len("urn:li:msg_message:")
        and not any(c.isspace() for c in value)
    )


def _is_message(node: dict[str, Any]) -> bool:
    kind = str(node.get("$type") or node.get("_type") or "")
    urn = node.get("entityUrn")
    if kind.endswith("messenger.Message"):
        return True
    return isinstance(urn, str) and urn.startswith("urn:li:msg_message:")


def _iso_utc(epoch_ms: Any) -> str | None:
    if isinstance(epoch_ms, bool) or not isinstance(epoch_ms, (int, float)):
        return None
    if epoch_ms <= 0:
        return None
    try:
        moment = datetime.fromtimestamp(epoch_ms / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _sender_urn(node: dict[str, Any]) -> str | None:
    """The sender's profile URN; None unless exactly one is present."""
    for key in ("sender", "*sender", "actor", "*actor"):
        if key in node:
            urns = _profile_urns(node[key])
            return urns.pop() if len(urns) == 1 else None
    return None


def _conversation_urn(node: dict[str, Any]) -> str | None:
    for key in ("conversation", "*conversation", "backendConversationUrn"):
        value = node.get(key)
        if isinstance(value, dict):
            value = value.get("entityUrn") or value.get("backendUrn")
        if isinstance(value, str):
            match = _CONVERSATION_URN_RE.search(unquote(value))
            if match:
                return match.group(0)
    return None


def _text(node: dict[str, Any]) -> str | None:
    body = node.get("body")
    if isinstance(body, dict) and isinstance(body.get("text"), str):
        return body["text"]
    if isinstance(body, str):
        return body
    return None


def conversation_thread_id(conversation_urn: str | None) -> str | None:
    """The backend thread id of ``urn:li:msg_conversation:(<owner>,<thread>)``."""
    if not conversation_urn:
        return None
    match = re.fullmatch(
        r"urn:li:msg_conversation:\(urn:li:fsd_profile:[A-Za-z0-9_-]+,([^(),]+)\)",
        unquote(conversation_urn),
    )
    return match.group(1) if match else None


def mailbox_profile_urn(conversation_urn: str | None) -> str | None:
    """The mailbox owner named in a conversation URN (first fsd_profile)."""
    if not conversation_urn:
        return None
    urns = PROFILE_URN_RE.findall(conversation_urn)
    return f"urn:li:fsd_profile:{urns[0]}" if len(urns) == 1 else None


def _participants(payloads: list[Any], conversation_urn: str) -> set[str] | None:
    """Participant profile URNs of the conversation entity, if it is present."""
    found: set[str] | None = None
    for payload in payloads:
        for node in _walk(payload):
            if node.get("entityUrn") != conversation_urn:
                continue
            for key in ("conversationParticipants", "*conversationParticipants"):
                if key in node:
                    urns = _profile_urns(node[key])
                    found = (found or set()) | urns
    return found


def _undetermined(
    conversation: str | None, *, owner_conflict: bool = False
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "conversation_urn": None,
        "mailbox_profile_urn": None,
        "participant_profile_urns": None,
        "partner_profile_urns": None,
        "messages": [],
    }
    if owner_conflict:
        # The same thread id under two mailbox owners: a contradiction the
        # caller must see, not a field that merely could not be read.
        result["owner_conflict"] = True
    return result


def sent_message_urn(
    conversation: dict[str, Any], text: str, started_at: str | None, canon: Any
) -> str | None:
    """The one own message with this text delivered at or after ``started_at``.

    Own = sender is the mailbox owner. None unless exactly one matches.
    """
    own = conversation.get("mailbox_profile_urn")
    try:
        start = datetime.fromisoformat(str(started_at)).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None
    hits = []
    for m in conversation.get("messages") or []:
        if not isinstance(m, dict) or not own or m.get("sender_profile_urn") != own:
            continue
        if not m.get("message_urn") or not isinstance(m.get("text"), str):
            continue
        if canon(m["text"]) != canon(text):
            continue
        try:
            at = datetime.fromisoformat(str(m.get("created_at")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if at.tzinfo is None or at < start:
            continue
        hits.append(m["message_urn"])
    return hits[0] if len(hits) == 1 else None


def structured_conversation(
    payloads: list[Any], thread_id: str | None
) -> dict[str, Any]:
    """Structured messages of one thread out of the captured payloads.

    ``thread_id`` binds the result to the opened thread: a message whose
    conversation URN does not contain it is dropped. Without a thread id
    nothing is returned (no guess which thread the page shows).
    """
    by_urn: dict[str, dict[str, Any]] = {}
    conflicted: dict[str, set[str]] = {}
    unbound: list[dict[str, Any]] = []
    conversation: str | None = None
    wanted = unquote(thread_id) if thread_id else None
    for payload in payloads:
        for node in _walk(payload):
            if not _is_message(node):
                continue
            conv = _conversation_urn(node)
            # Exact thread id, never a substring: another conversation whose
            # id merely contains this one must not contribute messages.
            if not conv or not wanted or conversation_thread_id(conv) != wanted:
                continue
            if conversation is not None and unquote(conv) != unquote(conversation):
                # Same thread id under another owner: not one conversation.
                return _undetermined(conversation, owner_conflict=True)
            conversation = conversation or conv
            urn = node.get("entityUrn")
            item = {
                "message_urn": urn if isinstance(urn, str) else None,
                "sender_profile_urn": _sender_urn(node),
                "created_at": _iso_utc(node.get("deliveredAt")),
                "text": _text(node),
            }
            if item["message_urn"]:
                previous = by_urn.get(item["message_urn"])
                if previous:
                    # Copies of one message must agree; a field they ever
                    # disagree on stays undeterminable for good.
                    bad = conflicted.setdefault(item["message_urn"], set())
                    for key, value in item.items():
                        if key in bad:
                            continue
                        if previous.get(key) is None:
                            previous[key] = value
                        elif value is not None and previous[key] != value:
                            previous[key] = None
                            bad.add(key)
                else:
                    by_urn[item["message_urn"]] = item
            else:
                unbound.append(item)
    messages = list(by_urn.values()) + unbound
    messages.sort(key=lambda m: (m["created_at"] is None, m["created_at"] or ""))
    mailbox = mailbox_profile_urn(conversation)
    participants = _participants(payloads, conversation) if conversation else None
    partners = (
        sorted(participants - {mailbox})
        if participants is not None and mailbox
        else None
    )
    return {
        "conversation_urn": conversation,
        "mailbox_profile_urn": mailbox,
        "participant_profile_urns": sorted(participants) if participants else None,
        "partner_profile_urns": partners,
        "messages": messages,
    }


def payload_types(payloads: list[Any]) -> list[str]:
    """Entity type names seen in the payloads (diagnostics; no values)."""
    kinds = {
        str(node.get("$type"))
        for payload in payloads
        for node in _walk(payload)
        if isinstance(node.get("$type"), str)
    }
    return sorted(kinds)[:40]


def thread_id_from_url(url: str) -> str | None:
    match = re.search(r"/messaging/thread/([^/?#]+)", url or "")
    return unquote(match.group(1)) if match else None
