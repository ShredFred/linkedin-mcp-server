"""Properties of the whole configuration load, from environment and command line."""

from __future__ import annotations

import contextlib
import io
import os
import sys
from collections.abc import Sequence
from unittest.mock import patch

import pytest
from hypothesis import given, strategies as st

from linkedin_mcp_server import debug_trace, update_check
from linkedin_mcp_server.browser_import.discovery import SUPPORTED_BROWSERS
from linkedin_mcp_server.config import loaders
from linkedin_mcp_server.config.schema import (
    AppConfig,
    ConfigurationError,
)

Refused = None


def _spellings(words: Sequence[str]) -> st.SearchStrategy[str]:
    return st.builds(
        "{}{}{}".format,
        st.sampled_from(("", " ")),
        st.sampled_from(words).flatmap(
            lambda word: st.sampled_from((word, word.upper(), word.capitalize()))
        ),
        st.sampled_from(("", " ")),
    )


_Keys = loaders.EnvironmentKeys
_POSITIVE = st.integers(1, 10**4).map(str)
_NON_NEGATIVE = st.integers(0, 10**4).map(str)
_FLAGS = _spellings(loaders.TRUTHY_VALUES + loaders.FALSY_VALUES)
BOTH = {
    _Keys.PORT: ("--port", st.integers(1, 65535).map(str)),
    _Keys.HOST: ("--host", st.sampled_from(("localhost", "127.0.0.1"))),
    _Keys.HTTP_PATH: ("--path", st.sampled_from(("/mcp", "/other"))),
    _Keys.LOG_LEVEL: ("--log-level", st.sampled_from(("DEBUG", "INFO", "WARNING"))),
    _Keys.TRANSPORT: ("--transport", st.sampled_from(("stdio", "streamable-http"))),
    _Keys.SLOW_MO: ("--slow-mo", _NON_NEGATIVE),
    _Keys.TIMEOUT: ("--timeout", _POSITIVE),
    _Keys.TOOL_TIMEOUT: ("--tool-timeout", _POSITIVE),
    _Keys.LOGIN_TIMEOUT: ("--login-timeout", _POSITIVE),
    _Keys.LOGIN_INLINE_WAIT: ("--login-inline-wait", _NON_NEGATIVE),
    _Keys.BROWSER_WAIT: ("--browser-wait", _NON_NEGATIVE),
    _Keys.BROWSER_MIN_HOLD: ("--browser-min-hold", _NON_NEGATIVE),
    _Keys.BROWSER_IDLE_TIMEOUT: ("--browser-idle-timeout", _NON_NEGATIVE),
    _Keys.VIEWPORT: ("--viewport", st.sampled_from(("900x800", "1000x1000"))),
    _Keys.CHROME_PATH: ("--chrome-path", st.just(sys.executable)),
    _Keys.PROXY_SERVER: (
        "--proxy-server",
        st.sampled_from(("http://proxy:8080", "https://proxy:8081")),
    ),
    _Keys.PROXY_USERNAME: (
        "--proxy-username",
        st.from_regex(r"[a-z]{1,6}", fullmatch=True),
    ),
    _Keys.PROXY_BYPASS: (
        "--proxy-bypass",
        st.from_regex(r"[a-z]{1,6}\\.example", fullmatch=True),
    ),
    _Keys.IMPORT_FROM_BROWSER: (
        "--import-from-browser",
        st.sampled_from(tuple(SUPPORTED_BROWSERS)),
    ),
}
_ALONGSIDE = {
    _Keys.PROXY_USERNAME: {_Keys.PROXY_SERVER: "http://proxy:8080"},
    _Keys.PROXY_BYPASS: {_Keys.PROXY_SERVER: "http://proxy:8080"},
}
SWITCHED = {
    _Keys.HEADLESS: ("--no-headless",),
    _Keys.HIDDEN_WINDOW: ("--hidden-window",),
    _Keys.AUTO_IMPORT_FROM_BROWSER: ("--auto-import", "--no-auto-import"),
    _Keys.DAEMON_ENABLED: ("--daemon", "--no-daemon"),
}


def _load(env: dict[str, str], argv: Sequence[str] = ()) -> AppConfig | None:
    with (
        patch.dict(os.environ, env),
        contextlib.redirect_stderr(io.StringIO()),
    ):
        try:
            return loaders.load_config(list(argv))
        except (ConfigurationError, SystemExit):
            return Refused


def _env_layer(base: AppConfig, env: dict[str, str]) -> AppConfig | None:
    with patch.dict(os.environ, env):
        try:
            return loaders.load_from_env(base)
        except ConfigurationError:
            return Refused


@pytest.mark.parametrize("key", BOTH)
@given(data=st.data())
def test_environment_override_replaces_the_prior_value(
    key: str, data: st.DataObject
) -> None:
    _, values = BOTH[key]
    alongside = _ALONGSIDE.get(key, {})
    first = data.draw(values)
    last = data.draw(values)
    before = _env_layer(AppConfig(), {**alongside, key: first})
    expected = _env_layer(AppConfig(), {**alongside, key: last})
    assert before is not None and expected is not None
    assert _env_layer(before, {**alongside, key: last}) == expected


@pytest.mark.parametrize("key", BOTH)
@given(data=st.data())
def test_cli_and_environment_agree_and_cli_wins(key: str, data: st.DataObject) -> None:
    flag, values = BOTH[key]
    alongside = _ALONGSIDE.get(key, {})
    from_env = data.draw(values, label="environment")
    from_cli = data.draw(values, label="option")
    through_env = _load({**alongside, key: from_cli})
    through_cli = _load(alongside, [f"{flag}={from_cli}"])
    assert through_env is not None and through_cli is not None
    assert through_cli == through_env
    assert _load({**alongside, key: from_env}, [f"{flag}={from_cli}"]) == through_cli


@pytest.mark.parametrize("key", SWITCHED)
@given(environment=_FLAGS)
def test_a_given_switch_beats_its_variable(key: str, environment: str) -> None:
    for flag in SWITCHED[key]:
        expected = _load({}, [flag])
        assert expected is not None
        assert _load({key: environment}, [flag]) == expected


@given(
    value=_spellings(
        ("off", "false", "0", "no", "always", "keep", "persist", "on_error", "other")
    )
)
def test_trace_mode_is_normalized_at_its_own_boundary(value: str) -> None:
    with patch.dict(os.environ, {"LINKEDIN_TRACE_MODE": value}):
        in_use = debug_trace._trace_mode()
    normalized = value.strip().lower()
    if normalized in ("off", "false", "0", "no"):
        assert in_use == "off"
    elif normalized in ("always", "keep", "persist"):
        assert in_use == "always"
    else:
        assert in_use == "on_error"


@given(value=_FLAGS)
def test_update_check_reads_its_own_off_switch(value: str) -> None:
    with (
        patch.dict(os.environ, {"LINKEDIN_MCP_CHECK_FOR_UPDATES": value}),
        patch.object(update_check, "_is_source_install", return_value=False),
        patch.object(update_check, "__version__", "1.0.0"),
    ):
        os.environ.pop("CI", None)
        assert update_check._check_disabled() == (
            value.strip().lower() in loaders.FALSY_VALUES
        )
