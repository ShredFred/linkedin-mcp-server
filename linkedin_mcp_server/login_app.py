"""Validate login view input without starting a view or opening a browser."""

from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_EVENTS = 64
MAX_TEXT = 4096
_NAMED_KEYS = frozenset(
    {
        "Enter",
        "Tab",
        "Backspace",
        "Delete",
        "Escape",
        "ArrowUp",
        "ArrowDown",
        "ArrowLeft",
        "ArrowRight",
        "Home",
        "End",
        "PageUp",
        "PageDown",
    }
)


class Click(BaseModel):
    """A click at a point given as fractions of the frame, clamped to it."""

    model_config = ConfigDict(extra="forbid")
    type: Literal["click"]
    x: float = Field(allow_inf_nan=False)
    y: float = Field(allow_inf_nan=False)
    button: Literal["left", "middle", "right"] = "left"


class Wheel(BaseModel):
    """A vertical scroll of *dy* CSS pixels over a point of the frame."""

    model_config = ConfigDict(extra="forbid")
    type: Literal["wheel"]
    x: float = Field(allow_inf_nan=False)
    y: float = Field(allow_inf_nan=False)
    dy: float = Field(allow_inf_nan=False)


class Key(BaseModel):
    """A named key, or one character with modifiers for a shortcut.

    ``Meta`` presses Control on Linux and Command on macOS, so a shortcut a Mac
    user types does what they meant in the login browser.
    """

    model_config = ConfigDict(extra="forbid")
    type: Literal["key"]
    key: str = Field(min_length=1, max_length=16)
    modifiers: list[Literal["Alt", "Control", "Meta", "Shift"]] = Field(
        default_factory=list, max_length=4
    )

    @field_validator("key")
    @classmethod
    def _a_key_the_page_can_press(cls, key: str) -> str:
        if key in _NAMED_KEYS or len(key) == 1:
            return key
        raise ValueError("not a supported key")


class TypeText(BaseModel):
    """Characters typed one by one, as key events."""

    model_config = ConfigDict(extra="forbid")
    type: Literal["type"]
    text: str = Field(min_length=1, max_length=MAX_TEXT)


class Paste(BaseModel):
    """Text inserted at once, the way a paste lands, for any UTF-8 text."""

    model_config = ConfigDict(extra="forbid")
    type: Literal["paste"]
    text: str = Field(min_length=1, max_length=MAX_TEXT)


InputEvent = Annotated[
    Click | Wheel | Key | TypeText | Paste, Field(discriminator="type")
]


_AttemptId = Annotated[str, Field(max_length=64)]
_GrantText = Annotated[str, Field(max_length=128)]
_Events = Annotated[list[InputEvent], Field(min_length=1, max_length=MAX_EVENTS)]
_PageId = Annotated[str, Field(max_length=16)]
_Geometry = Annotated[str, Field(pattern=r"^[0-9]{1,5}x[0-9]{1,5}$")]


class _InputArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    grant: _GrantText
    attempt_id: _AttemptId
    page_id: _PageId
    geometry: _Geometry
    events: _Events
