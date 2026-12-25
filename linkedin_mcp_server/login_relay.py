"""Pure framing and envelope validation. No listener or login transport."""

from __future__ import annotations

import json
import math
import struct
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

MAX_MESSAGE_BYTES = 1024 * 1024
_HEADER = struct.Struct(">I")


class RelayProtocolError(Exception):
    """A relay message that this protocol cannot have produced."""


@dataclass(frozen=True, slots=True)
class Envelope:
    """One view tool result on the wire.

    The error flag travels on its own, because an error result's text and its
    ``_meta`` do not say it is one. *image* is the JPEG already in base64.
    """

    is_error: bool
    text: str
    image: str | None = None
    meta: dict[str, Any] | None = None

    def to_wire(self) -> dict[str, object]:
        return {
            "is_error": self.is_error,
            "text": self.text,
            "image": self.image,
            "meta": self.meta,
        }

    @classmethod
    def from_wire(cls, content: Mapping[str, object]) -> Envelope:
        is_error, text = content.get("is_error"), content.get("text")
        image, meta = content.get("image"), content.get("meta")
        if (
            set(content) != {"is_error", "text", "image", "meta"}
            or not isinstance(is_error, bool)
            or not isinstance(text, str)
            or not (image is None or isinstance(image, str))
            or not (meta is None or isinstance(meta, dict))
        ):
            raise RelayProtocolError("A relay reply has the wrong shape")
        return cls(is_error, text, image, meta)


def encode(content: Mapping[str, object]) -> bytes:
    """One message: a 4-byte big-endian length, then the JSON body."""
    body = json.dumps(
        content, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")
    if not 0 < len(body) <= MAX_MESSAGE_BYTES:
        raise RelayProtocolError(f"A relay message of {len(body)} bytes is too large")
    return _HEADER.pack(len(body)) + body


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    content: dict[str, Any] = {}
    for key, value in pairs:
        if key in content:
            raise RelayProtocolError("A relay message repeats a key")
        content[key] = value
    return content


def _no_constant(name: str) -> object:
    raise RelayProtocolError(f"A relay message carries the non-JSON constant {name}")


def _finite_number(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise RelayProtocolError("A relay number is not finite")
    return value


def decode(body: bytes) -> dict[str, object]:
    """Read a bounded JSON object with unique keys and finite numbers."""
    if not 0 < len(body) <= MAX_MESSAGE_BYTES:
        raise RelayProtocolError("Invalid relay body size")
    try:
        content = json.loads(
            body.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_no_constant,
            parse_float=_finite_number,
        )
    except RelayProtocolError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise RelayProtocolError("A relay message is not valid JSON") from exc
    if not isinstance(content, dict):
        raise RelayProtocolError("A relay message is not an object")
    return content
