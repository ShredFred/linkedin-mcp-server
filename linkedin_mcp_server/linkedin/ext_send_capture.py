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
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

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


def _mark_re(mark: str) -> re.Pattern[str]:
    # The id as a whole token inside a URN or id string, never as a substring
    # of a longer id.
    return re.compile(r"(?<![A-Za-z0-9_=-])" + re.escape(mark) + r"(?![A-Za-z0-9_=-])")


_TARGET_KEY = re.compile(r"recipient|conversation|thread", re.IGNORECASE)


def _keyed_strings(node: Any, key: str = "") -> list[tuple[str, str]]:
    """(nearest dict key, string value) pairs."""
    if isinstance(node, str):
        return [(key, node)]
    if isinstance(node, dict):
        return [p for k, v in node.items() for p in _keyed_strings(v, str(k))]
    if isinstance(node, list):
        return [p for v in node for p in _keyed_strings(v, key)]
    return []


def request_binds(post_data: str | None, message: str, marks: list[str]) -> bool:
    """True when ONE parsed JSON create body holds the typed text exactly once
    as a string value AND its target fields name this send's target.

    Target fields are values under a key naming a recipient, conversation or
    thread. At least one must hold a mark as a whole token, and every
    recipient field must: a body that names another recipient there, with our
    id anywhere else, does not bind.
    """
    if not isinstance(post_data, str) or not message.strip() or not marks:
        return False
    try:
        body = json.loads(post_data)
    except ValueError:
        return False
    pairs = _keyed_strings(body)
    wanted = message.strip()
    if sum(1 for _k, v in pairs if v.strip() == wanted) != 1:
        return False
    patterns = [_mark_re(m) for m in marks]
    hit = lambda v: any(p.search(v) for p in patterns)  # noqa: E731
    target = [(k, v) for k, v in pairs if _TARGET_KEY.search(k) and v.strip() != wanted]
    if not any(hit(v) for _k, v in target):
        return False
    # Sol R14: EVERY target field must name this send's target -- a matching
    # previousThread beside a conversationUrn of another thread does not bind.
    return all(hit(v) for _k, v in target)


#: Env var naming a local directory for the one-time shape record of the
#: first create answer (structure only, every value redacted).
SHAPE_DIR_ENV = "LINKEDIN_SEND_SHAPE_DIR"
SHAPE_FILE = "create-response-shape.json"


#: Schema keys kept verbatim in the shape record; any other key (it may be a
#: name or id) is replaced by its position.
_SHAPE_KEYS = frozenset(
    "value data included elements entityUrn backendUrn $type $recipeType body "
    "text attributes message conversationUrn conversation hostRecipientUrns "
    "recipientUrns recipients sender actor deliveredAt createdAt "
    "originToken dedupeByClientGeneratedToken trackingId status paging "
    "metadata renderContent subject mailboxUrn messageUrn backendConversationUrn "
    "conversationState participants hostIdentityUrn".split()
)


def redacted_shape(node: Any, depth: int = 0) -> Any:
    """The structure of *node* with every content value replaced by its type.

    URN strings keep their type prefix (``urn:li:msg_message:<id>``) so the URN
    mapping can be checked; any other string, number, and dict key that looks
    like an id or URN is redacted. No text, name or id leaves the call.
    """
    if depth > 12:
        return "<deep>"
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            key = str(k)
            if key not in _SHAPE_KEYS:
                key = f"<key#{len(out)}>"
            out[key] = redacted_shape(v, depth + 1)
        return out
    if isinstance(node, list):
        return {
            "<list>": len(node),
            "items": [redacted_shape(v, depth + 1) for v in node[:3]],
        }
    if node is None:
        return None
    if isinstance(node, bool):
        return "<bool>"
    if isinstance(node, (int, float)):
        return f"<{type(node).__name__}>"
    if isinstance(node, str):
        m = re.match(r"^(urn:li:[A-Za-z_]+:)", node)
        return f"{m.group(1)}<id>" if m else f"<str:{len(node)}>"
    return f"<{type(node).__name__}>"


def record_shape_once(
    request_body: Any, status: Any, payload: Any, bound: bool, urns: set[str]
) -> None:
    """Write the redacted shape of the first create answer, once per dir.

    Only when ``LINKEDIN_SEND_SHAPE_DIR`` is set. Exclusive create: a second
    send never overwrites the first record. Failure is silent (no effect on
    the send's result).
    """
    target = os.environ.get(SHAPE_DIR_ENV, "").strip()
    if not target:
        return
    try:
        path = Path(target) / SHAPE_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "schema": "send-create-shape.v1",
            "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "http_status": status if isinstance(status, int) else None,
            "bound_to_target_and_text": bool(bound),
            "message_urn_count": len(urns),
            "request_shape": redacted_shape(request_body),
            "response_shape": redacted_shape(payload),
        }
        with open(path, "x", encoding="utf-8") as fh:
            json.dump(record, fh, ensure_ascii=False, indent=1)
    except FileExistsError:
        return
    except Exception:
        logger.debug("send shape record failed", exc_info=True)


MISS_FILE = "create-miss-shape.json"

# An id-like path segment: a URN, anything with '=' or '%', or one carrying a
# digit beyond a short version marker. Endpoint names have no digits.
_ID_SEGMENT = re.compile(r"urn:.*|.*[=%].*|(?=.{6,})(?=.*\d).*", re.DOTALL)


def _redacted_path(url: Any) -> str:
    """Host-local path with id-like segments replaced; query keys only, plus
    the value of ``action`` (an endpoint verb, never content)."""
    try:
        parsed = urlparse(str(url))
    except Exception:
        return "<unparsable>"
    segs = ["<id>" if _ID_SEGMENT.fullmatch(s) else s for s in parsed.path.split("/")]
    keys = []
    for part in parsed.query.split("&"):
        key, _, value = part.partition("=")
        if not key:
            continue
        keys.append(f"action={value}" if key == "action" and value.isalnum() else key)
    return "/".join(segs) + ("?" + "&".join(sorted(keys)) if keys else "")


def record_miss_once(requests: list[Any], message: str, matched: int) -> None:
    """When no single create answer was captured: which POSTs the page started
    after arm() (redacted path, whether each counts as a create call, whether
    its body carries the typed text as a bool). Only when
    ``LINKEDIN_SEND_SHAPE_DIR`` is set; exclusive create; never a body value,
    id, name or text. Failure is silent."""
    target = os.environ.get(SHAPE_DIR_ENV, "").strip()
    if not target:
        return
    try:
        posts = []
        for req in requests[:40]:
            try:
                if (req.method or "").upper() != "POST":
                    continue
                host = urlparse(req.url).hostname or ""
                posts.append(
                    {
                        "host_linkedin": host.endswith("linkedin.com"),
                        "path": _redacted_path(req.url),
                        "is_create_call": is_create_call(req.method, req.url),
                        "carries_text": request_carries_text(req.post_data, message),
                        "frame_is_main": _is_main_frame(req),
                    }
                )
            except Exception:
                posts.append({"unreadable": True})
        path = Path(target) / MISS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "schema": "send-create-miss.v1",
            "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "matched_create_answers": matched,
            "requests_after_arm": len(requests),
            "posts": posts,
        }
        with open(path, "x", encoding="utf-8") as fh:
            json.dump(record, fh, ensure_ascii=False, indent=1)
    except FileExistsError:
        return
    except Exception:
        logger.debug("send miss record failed", exc_info=True)


def _is_main_frame(req: Any) -> bool | None:
    try:
        frame = req.frame
        return frame.parent_frame is None
    except Exception:
        return None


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


_TEXT_KEY = re.compile(r"^text$", re.IGNORECASE)
_RECIPIENT_KEY = re.compile(r"recipient", re.IGNORECASE)
_CONVERSATION_KEY = re.compile(r"conversation|thread", re.IGNORECASE)


def _answer_holder(payload: Any) -> Any:
    """The dict that carries the created message's ``entityUrn`` (same
    traversal as ``created_message_urns``); None unless exactly one does."""
    if not isinstance(payload, dict):
        return None
    holders = []
    for holder in (payload, payload.get("value"), payload.get("data")):
        if isinstance(holder, dict):
            if isinstance(holder.get("value"), dict):
                holder = holder["value"]
            urn = holder.get("entityUrn")
            if isinstance(urn, str) and urn.startswith(_MESSAGE_URN_PREFIX):
                if not any(holder is h for h in holders):
                    holders.append(holder)
    return holders[0] if len(holders) == 1 else None


def answer_binds(
    payload: Any, message: str, *, recipient: str | None, thread: str | None
) -> bool:
    """The create ANSWER itself must not contradict this send.

    The request binding (``request_binds``) says which call we listened to;
    this checks what LinkedIn answered for it, on the dict holding the
    created message's URN (fields outside it are not looked at):

    * every string under a ``text`` key equals the typed text (an answer that
      echoes another text is another message);
    * every value under a recipient key names the recipient profile id;
    * every value under a conversation/thread key (``entityUrn`` excluded)
      names the confirmed thread id, when one is known. Without a confirmed
      thread a conversation field cannot be checked and does not bind, so the
      answer is accepted only if it carries no conversation field at all.

    Absent fields are not evidence either way; a present, contradicting
    field is. The live answer shape is still unrecorded, so this only ever
    narrows: it can turn a URN into None, never the other way round.
    """
    holder = _answer_holder(payload)
    if holder is None or not message.strip():
        return False
    # one message URN in the whole answer: a second one anywhere (e.g. a
    # top-level entityUrn beside value.entityUrn) makes it ambiguous
    if len({s for s in _strings(payload) if s.startswith(_MESSAGE_URN_PREFIX)}) != 1:
        return False
    wanted = message.strip()
    rec = (
        _mark_re(recipient)
        if isinstance(recipient, str) and len(recipient) >= 8
        else None
    )
    thr = _mark_re(thread) if isinstance(thread, str) and len(thread) >= 8 else None
    for key, value in _keyed_strings(
        {k: v for k, v in holder.items() if k != "entityUrn"}
    ):
        if _TEXT_KEY.search(key) and value.strip() != wanted:
            return False
        if _RECIPIENT_KEY.search(key) and not (rec and rec.search(value)):
            return False
        if _CONVERSATION_KEY.search(key) and not (thr and thr.search(value)):
            return False
    return True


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
        self._listeners = (
            ("request", self._on_request),
            ("response", self._on_response),
        )

    def arm(self) -> None:
        """Arm immediately before the submit click."""
        if self._armed:
            return
        try:
            for event, callback in self._listeners:
                self._page.on(event, callback)
            self._armed = True
        except Exception:
            logger.debug("send response capture could not be armed", exc_info=True)
            self._remove_listeners()

    def disarm(self) -> None:
        if not self._armed:
            return
        self._armed = False
        self._remove_listeners()

    def _remove_listeners(self) -> None:
        for event, callback in self._listeners:
            try:
                self._page.remove_listener(event, callback)
            except Exception:
                logger.debug(
                    "send capture listener could not be removed", exc_info=True
                )

    def _on_request(self, request: Any) -> None:
        if self._armed:
            self._started.append(request)

    def _create_requests_started(self) -> int:
        """Create calls carrying this text started after arm(), answered or not."""
        n = 0
        for request in list(self._started):
            try:
                if is_create_call(request.method, request.url) and request_carries_text(
                    request.post_data, self._message
                ):
                    n += 1
            except Exception:
                n += 1  # unreadable: counts against uniqueness (fail closed)
        return n

    def _on_response(self, response: Any) -> None:
        if not self._armed:
            return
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
        self,
        *,
        bind: tuple[str | None, ...] = (),
        recipient: str | None = None,
        thread: str | None = None,
        wait: float = 3.0,
    ) -> str | None:
        """The one URN this send created, or None.

        *bind*: identifiers of this send's target (recipient profile id,
        confirmed thread id). Exactly one captured create answer must exist,
        and its request must carry the typed text and name one of them as a
        whole token in the same body (``request_binds``). A second create
        answer with the same text in the window makes the URN ambiguous.
        """
        if recipient is None and thread is None and bind:
            # positional form (recipient, thread) kept for older callers
            recipient = bind[0] if len(bind) > 0 else None
            thread = bind[1] if len(bind) > 1 else None
        marks = [b for b in (recipient, thread) if isinstance(b, str) and len(b) >= 8]
        responses = list(self._responses)
        if len(responses) != 1:
            # ambiguous or nothing: no URN and no shape record; only the
            # opt-in miss record says which POSTs were seen (no content)
            record_miss_once(list(self._started), self._message, len(responses))
            return None
        if self._create_requests_started() != 1:
            # Sol R14: a second create request with this text that started
            # after arm() makes the answer ambiguous even while its own
            # response is still outstanding.
            return None
        response = responses[0]
        found: set[str] = set()
        with anyio.move_on_after(wait) as scope:
            payload, bound = await self._record(response, marks)
            # recount after the await: a second answer that arrived meanwhile
            # makes it ambiguous
            if (
                len(self._responses) != 1
                or self._create_requests_started() != 1
                or not bound
                or payload is None
            ):
                return None
            try:
                if not 200 <= int(response.status) < 300:
                    return None
            except Exception:
                return None
            found = created_message_urns(payload)
            if not answer_binds(
                payload, self._message, recipient=recipient, thread=thread
            ):
                return None
        if scope.cancelled_caught or len(found) != 1:
            return None
        return next(iter(found))

    async def _record(self, response: Any, marks: list[str]) -> tuple[Any, bool]:
        """Read the answer once, check the binding, and leave the redacted
        shape record (first send only)."""
        try:
            post = response.request.post_data
        except Exception:
            return None, False
        bound = request_binds(post, self._message, marks)
        try:
            payload = await response.json()
        except Exception:
            payload = None
        try:
            body = json.loads(post) if isinstance(post, str) else None
        except ValueError:
            body = None
        if len(self._responses) != 1:
            return payload, False
        record_shape_once(
            body,
            getattr(response, "status", None),
            payload,
            bound,
            created_message_urns(payload),
        )
        return payload, bound
