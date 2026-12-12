"""Fork extension: server_version of the running worker -- no browser."""

from __future__ import annotations

import json

from linkedin_mcp_server import ext_version


class _Dist:
    def __init__(self, text):
        self.text = text

    def read_text(self, _name):
        return self.text


def _with(monkeypatch, text):
    monkeypatch.setattr(ext_version.metadata, "distribution", lambda _d: _Dist(text))
    return ext_version.own_commit()


def test_commit_from_direct_url(monkeypatch):
    raw = json.dumps(
        {"url": "git+https://example.invalid/x", "vcs_info": {"commit_id": "abc123"}}
    )
    assert _with(monkeypatch, raw) == "abc123"


def test_editable_or_missing_is_none(monkeypatch):
    assert _with(monkeypatch, json.dumps({"dir_info": {"editable": True}})) is None
    assert _with(monkeypatch, None) is None
    assert _with(monkeypatch, "kaputt") is None


def test_version_info_has_pid(monkeypatch):
    monkeypatch.setattr(ext_version, "own_commit", lambda: "abc123")
    info = ext_version.version_info()
    assert info["loaded_commit"] == "abc123" and info["source"] == "worker"
    assert isinstance(info["worker_pid"], int)
