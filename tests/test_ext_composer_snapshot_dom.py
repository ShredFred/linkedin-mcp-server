"""Privacy contract for the composer snapshot, evaluated against synthetic DOM."""

from __future__ import annotations

import json

import pytest
from patchright.async_api import Error, async_playwright

from linkedin_mcp_server.linkedin.ext_composer_probe import _TYPEAHEAD_REPORT_JS

pytestmark = [pytest.mark.browser_dom, pytest.mark.xdist_group("browser_runtime")]


async def test_snapshot_uses_only_roles_and_bounded_identity() -> None:
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(
                channel="chromium", headless=True
            )
        except Error as exc:
            pytest.skip(f"Chromium unavailable: {exc}")
        try:
            page = await browser.new_page()
            await page.set_content("""
            <div class="typeahead" data-private="outside-marker">outside-marker</div>
            <div role="dialog" aria-label="dialog-marker">
              <div data-ext-probe-editor>draft-marker</div>
              <div role="listbox" aria-busy="true">
                <div role="option" aria-selected="true" data-private="option-marker">
                  private-text-marker
                  <a href="/in/invented-person/">private-name-marker</a>
                  <span data-entity-urn="urn:li:member:synth_42">ignored</span>
                  <a href="/in/example/?token=href-marker">not sent</a>
                  <span data-entity-id="bad id-marker">not sent</span>
                </div>
              </div>
            </div>
            """)
            report = await page.evaluate(_TYPEAHEAD_REPORT_JS)
            assert report == {
                "containers": [
                    {
                        "role": "listbox",
                        "busy": True,
                        "selected": False,
                        "in_dialog": True,
                    }
                ],
                "options": [
                    {
                        "role": "option",
                        "busy": False,
                        "selected": True,
                        "in_dialog": True,
                        "identities": [
                            {"href": "/in/invented-person/"},
                            {"data-entity-urn": "urn:li:member:synth_42"},
                        ],
                    }
                ],
                "editor_present": True,
            }
            assert "marker" not in json.dumps(report)
        finally:
            await browser.close()
