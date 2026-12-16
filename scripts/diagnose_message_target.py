"""Diagnose the profile Message action without sending anything.

Opens a profile page with the configured browser profile (the same code path as
production), runs ``_PROFILE_MESSAGE_TARGET_JS`` and lists every candidate
Message button or compose link with the facts the resolver uses: text,
aria-label, target, section, whether it counts as a suggestion rail or upsell.

Nothing is clicked and nothing is typed. Recipient identifiers in compose links
are replaced by a short hash unless ``--raw`` is given, so the output can be
pasted into an issue.

Run: uv run python scripts/diagnose_message_target.py <profile-slug> [--raw]
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from linkedin_mcp_server.drivers.browser import (  # noqa: E402
    close_browser,
    ensure_authenticated,
    get_or_create_browser,
    set_headless,
)
from linkedin_mcp_server.linkedin.message_sender import (  # noqa: E402
    _PROFILE_MESSAGE_TARGET_JS,
    PROFILE_MESSAGE_CANDIDATES_JS,
)


def _anonymize(value: str) -> str:
    def repl(match: re.Match[str]) -> str:
        digest = hashlib.sha256(match.group(2).encode()).hexdigest()[:8]
        return f"{match.group(1)}<{digest}>"

    return re.sub(
        r"((?:recipient|profileUrn)=(?:urn%3Ali%3Afsd_profile%3A|urn:li:fsd_profile:)?)([A-Za-z0-9_-]+)",
        repl,
        value,
    )


async def diagnose(slug: str, raw: bool) -> dict:
    set_headless(True)
    try:
        await ensure_authenticated()
        browser = await get_or_create_browser()
        page = browser.page
        await page.goto(
            f"https://www.linkedin.com/in/{slug}/", wait_until="domcontentloaded"
        )
        await page.wait_for_selector("main", timeout=15_000)
        await page.wait_for_timeout(6_000)
        result = await page.evaluate(_PROFILE_MESSAGE_TARGET_JS)
        candidates = await page.evaluate(PROFILE_MESSAGE_CANDIDATES_JS)
    finally:
        await close_browser()
    out = {"resolver": result, "candidates": candidates}
    text = json.dumps(out, ensure_ascii=False, indent=1)
    return json.loads(text if raw else _anonymize(text))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("slug")
    parser.add_argument("--raw", action="store_true", help="keep recipient ids")
    args = parser.parse_args()
    out = asyncio.run(diagnose(args.slug, args.raw))
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
