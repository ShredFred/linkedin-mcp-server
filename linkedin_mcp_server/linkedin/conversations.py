"""Messaging inbox, thread and conversation-search workflows."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote_plus

import asyncio
import logging
import re

from patchright.async_api import TimeoutError as PlaywrightTimeoutError

from linkedin_mcp_server.core.exceptions import (
    ConversationNotFoundError,
    InvalidReferenceError,
    LinkedInOperationError,
)
from linkedin_mcp_server.linkedin import ext_message_structure as structure
from linkedin_mcp_server.linkedin.content import PageContentReader
from linkedin_mcp_server.linkedin.identifiers import (
    messaging_thread_url,
    normalize_person_identifier,
    normalize_thread_id,
    person_profile_url,
)
from linkedin_mcp_server.linkedin.link_metadata import (
    Reference,
    build_references,
    dedupe_references,
)
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.profile_page import ProfilePageReader
from linkedin_mcp_server.linkedin.session import PageSession
from linkedin_mcp_server.linkedin.text import (
    strip_conversation_chrome,
    strip_linkedin_noise,
)

logger = logging.getLogger(__name__)

# Row aria-labels carry a locale-dependent selection verb around the
# participant name. The browser is asked for en-US, but a persistent profile
# can still render LinkedIn in the account's own language: measured
# 2026-12-11, a German account labels rows "Unterhaltung mit <Name>
# auswählen". A label no pattern recognizes is counted, never guessed, and a
# scan that met one cannot prove that a participant has no thread.
_ROW_LABEL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^Select conversation with(?:\s+(?P<name>.*?))?\s*$", re.IGNORECASE),
    re.compile(
        r"^Unterhaltung mit(?:\s+(?P<name>.*?))?\s+auswählen\s*$", re.IGNORECASE
    ),
)
# The same patterns for the in-page scan (JavaScript source, kept in step).
_ROW_LABEL_PATTERNS_JS = [
    [r"^Select conversation with(?:\s+(.*?))?\s*$", "i"],
    [r"^Unterhaltung mit(?:\s+(.*?))?\s+auswählen\s*$", "i"],
]


def participant_from_row_label(aria_label: str) -> str | None:
    """The participant name of one row label, or None for an unknown locale."""
    for pattern in _ROW_LABEL_PATTERNS:
        match = pattern.match(aria_label)
        if match:
            return (match.group("name") or "").strip()
    return None


def strip_select_conversation_prefix(aria_label: str) -> str:
    """Drop a known selection verb from one row's aria-label, else keep it."""
    name = participant_from_row_label(aria_label)
    return name if name is not None else aria_label.strip()


# Click scans start here, never on bare `/messaging/`: that page opens a
# thread before the rows attach, and a click on the already-open row leaves the
# pathname unchanged, so it cannot be verified. Measured 2026-09-25, see
# docs/decisions/2026-09-25-fail-closed-thread-attribution.md.
_COMPOSE_URL = "https://www.linkedin.com/messaging/compose/"

_SCAN_STARTED_ON_THREAD = (
    " The scan began on a thread path. An unchanged pre-click thread ID was"
    " not accepted as evidence for a row."
)
_BYPASS_ROW_ATTRIBUTION = (
    " Use get_conversation(thread_id=...) with a known thread id to bypass"
    " row attribution."
)


@dataclass(frozen=True)
class _StoppedRow:
    """The row whose click did not open a different thread path.

    ``position`` counts considered labels, matching or not, so it orders a
    stop against an index gap from the same scan.
    """

    aria_label: str
    position: int


@dataclass(frozen=True)
class _IndexGap:
    """The first name-matching row that had no click target.

    ``preceded_by`` is how many rows had been attributed when it was skipped,
    which is where the index-eligible prefix ends.
    """

    aria_label: str
    position: int
    preceded_by: int


@dataclass(frozen=True)
class _ThreadRefScan:
    """One click scan: attributed rows plus why it may be incomplete.

    ``rows_available`` is false only when no row attached before the wait
    expired, in which case nothing was evaluated and ``start_thread_id`` is
    unknown rather than measured.
    """

    refs: list[Reference]
    stopped_at: _StoppedRow | None = None
    first_index_gap: _IndexGap | None = None
    start_thread_id: str | None = None
    rows_available: bool = True
    labels_seen: int = 0
    unrecognized_labels: int = 0
    near_misses: int = 0


_BarrierReason = Literal["navigation", "missing_target", "name_rejected"]


@dataclass(frozen=True)
class _Barrier:
    reason: _BarrierReason
    verified_before: int


@dataclass(frozen=True)
class _ThreadResolution:
    """Thread URLs a username index may select, and where they stop.

    ``eligible_urls`` is the gap-free prefix of matching rows in scan order.
    With a barrier, a matching row at the next position could not be
    verified, so no later row may be numbered.
    """

    eligible_urls: list[str]
    barrier: _Barrier | None = None
    start_thread_id: str | None = None
    # True only when a fully loaded inbox list, every row of it in a known
    # locale, held neither the participant nor a near miss. Nothing else --
    # an empty search page in particular -- proves that no thread exists.
    absence_proven: bool = False


def _thread_attribution_stopped_error(scan: _ThreadRefScan) -> dict[str, str]:
    """The ``section_errors`` entry for a click scan that stopped at a row."""
    assert scan.stopped_at is not None
    row_name = (
        strip_select_conversation_prefix(scan.stopped_at.aria_label) or "(unnamed row)"
    )
    message = (
        f'Click-derived conversation references stop before "{row_name}": '
        "clicking that row did not open a different thread path within the "
        "poll budget. No later rows were clicked by this scan."
    )
    if scan.start_thread_id is not None:
        message += _SCAN_STARTED_ON_THREAD
    return {
        "error_type": "thread_attribution_stopped",
        "error_message": message + _BYPASS_ROW_ATTRIBUTION,
    }


def _conversation_rows_unavailable_error() -> dict[str, str]:
    """The ``section_errors`` entry for an inbox scan whose rows never attached.

    Only `get_inbox` reports it: its text and its click scan come from two
    different pages, so the text alone cannot show that the references are
    missing. A timeout does not prove the list is empty.
    """
    return {
        "error_type": "conversation_rows_unavailable",
        "error_message": (
            "No conversation rows attached within 10 s after requesting "
            f"{_COMPOSE_URL}, so no click-derived conversation references were "
            "produced. This can mean an empty list or a list that was "
            "unavailable. Inbox text and any anchor-derived references were read "
            "from https://www.linkedin.com/messaging/." + _BYPASS_ROW_ATTRIBUTION
        ),
    }


def _listing_section_errors(
    section: str, scan: _ThreadRefScan, *, report_unavailable_rows: bool
) -> dict[str, dict[str, str]] | None:
    if scan.stopped_at is not None:
        return {section: _thread_attribution_stopped_error(scan)}
    if report_unavailable_rows and not scan.rows_available:
        return {section: _conversation_rows_unavailable_error()}
    return None


def _resolution_from_scan(display_name: str, scan: _ThreadRefScan) -> _ThreadResolution:
    """Convert a filtered scan into the prefix an index may select from.

    The prefix ends at the earliest of: a matching row without a click target,
    a click that did not open a different thread, or an attributed row that
    fails the exact display-name check below. Rows after that point are never
    renumbered into it, because a caller's ``index`` would then open a
    different conversation than the one at that position.
    """
    target_name = display_name.strip().lower()
    gap, stop = scan.first_index_gap, scan.stopped_at
    reason: _BarrierReason | None = None
    candidates = len(scan.refs)
    if gap is not None and (stop is None or gap.position < stop.position):
        reason, candidates = "missing_target", gap.preceded_by
    elif stop is not None:
        reason = "navigation"

    eligible: list[str] = []
    for ref in scan.refs[:candidates]:
        # name_filter already gated the clicks; this enforces exact equality
        # Python-side. The browser collapses whitespace and this does not, so
        # a row it admitted can still fail here, and that ends the prefix.
        if (ref.get("text") or "").strip().lower() != target_name:
            return _ThreadResolution(
                eligible,
                _Barrier("name_rejected", len(eligible)),
                scan.start_thread_id,
            )
        eligible.append(f"https://www.linkedin.com{ref['url']}")
    barrier = None if reason is None else _Barrier(reason, len(eligible))
    return _ThreadResolution(eligible, barrier, scan.start_thread_id)


_UNVERIFIED_REASONS: dict[_BarrierReason, str] = {
    "navigation": (
        " that did not open a different thread within the poll budget. It may"
        " already be open, or the click may not have navigated in time."
    ),
    "missing_target": (
        " that has no click target, so later rows cannot be numbered safely."
    ),
    "name_rejected": (
        " that did not pass the exact display-name check, so later rows cannot"
        " be numbered safely."
    ),
}


def _unverified_index_message(
    index: int, username: str, resolution: _ThreadResolution
) -> str:
    barrier = resolution.barrier
    assert barrier is not None
    message = (
        f"Could not verify conversation index {index} for {username}: "
        f"{barrier.verified_before} conversation(s) were verified before a "
        f"matching row{_UNVERIFIED_REASONS[barrier.reason]}"
    )
    if resolution.start_thread_id is not None:
        message += _SCAN_STARTED_ON_THREAD
    return message + " Pass a known thread_id instead."


class ConversationReader:
    """Own every workflow whose subject is a LinkedIn messaging thread.

    The sidebar is the reason this reads the page directly rather than through
    `SectionCapture`: LinkedIn renders conversation rows with no anchor href,
    no thread-id attribute and no embedded URN, so a thread id can only be had
    by clicking a row and reading the SPA URL the click lands on. That click
    may mark the row read, which is the closest thing to a write anywhere in
    this module and why every caller filters by participant name *before* a
    row is ever clicked.
    """

    def __init__(
        self,
        session: PageSession,
        navigator: PageNavigator,
        content: PageContentReader,
        profile_page: ProfilePageReader,
    ):
        self._session = session
        self._navigator = navigator
        self._content = content
        self._profile_page = profile_page

    @staticmethod
    def _single_section_result(
        url: str,
        section_name: str,
        text: str,
        references: list[Reference] | None = None,
    ) -> dict[str, Any]:
        """Build a standard single-section page response."""
        result: dict[str, Any] = {"url": url, "sections": {}}
        if text:
            result["sections"][section_name] = text
            if references:
                result["references"] = {section_name: references}
        return result

    async def _wait_for_main_text(
        self,
        *,
        minimum_length: int = 100,
        timeout: int = 10000,
        log_context: str,
    ) -> None:
        """Wait for main content to populate enough text to read."""
        try:
            await self._session.page.wait_for_function(
                """({ minimumLength }) => {
                    const main = document.querySelector('main');
                    if (!main) return false;
                    return main.innerText.length > minimumLength;
                }""",
                arg={"minimumLength": minimum_length},
                timeout=timeout,
            )
        except PlaywrightTimeoutError:
            logger.debug("%s content did not appear", log_context)

    async def _scroll_main_scrollable_region(
        self,
        *,
        position: Literal["top", "bottom"],
        attempts: int,
        pause_time: float = 0.5,
    ) -> None:
        """Scroll the largest scrollable region inside main when one exists."""
        for _ in range(attempts):
            await self._session.run_on_linkedin(
                """({ position }) => {
                    const main = document.querySelector('main');
                    if (!main) return false;

                    const isScrollable = element => {
                        const style = window.getComputedStyle(element);
                        return (
                            (style.overflowY === 'auto' || style.overflowY === 'scroll') &&
                            element.scrollHeight > element.clientHeight + 20
                        );
                    };

                    const candidates = [main, ...main.querySelectorAll('*')].filter(isScrollable);
                    const target = candidates.sort(
                        (left, right) => right.scrollHeight - left.scrollHeight
                    )[0] || main;
                    target.scrollTop = position === 'top' ? 0 : target.scrollHeight;
                    return true;
                }""",
                {"position": position},
            )
            await self._session.delay(pause_time)

    # Fork extension (#1150): LinkedIn renders about 20 conversation rows and
    # appends more only when the list's own scroller reaches its end or the
    # "Load more conversations" button is pressed. A fixed number of scrolls
    # stopped short of the limit and silently returned fewer rows.
    _LOAD_MORE_STAGNANT_ROUNDS = 3
    _LOAD_MORE_MAX_ROUNDS = 30
    # Rows loaded before a username lookup may call a participant threadless.
    _ABSENCE_ROW_CAP = 1000

    _LOAD_MORE_ROUND_JS = r"""({ target, act }) => {
        // Rows and the load-more button are looked up inside the conversation
        // list scroller only -- the nearest ancestor of the last list row that
        // holds every row -- never in the open thread pane, where a message
        // bubble may carry its own "See more" / "Mehr anzeigen" button.
        const main = document.querySelector('main');
        if (!main) return 0;
        const listRows = () => main.querySelectorAll('li label[aria-label]');
        const labels = listRows();
        const before = labels.length;
        if (!act || before >= target) return before;
        const last = labels[labels.length - 1];
        if (!last) return before;
        let list = last.closest('ul, ol') || last.parentElement;
        while (list && list !== main && list.querySelectorAll('li label[aria-label]').length < before) {
            list = list.parentElement;
        }
        // Scroll every scrollable ancestor of the last row, not only the
        // largest region of main: the conversation list is a nested scroller.
        let scroller = null;
        let element = last.parentElement;
        while (element && element !== document.body) {
            const style = window.getComputedStyle(element);
            if (
                (style.overflowY === 'auto' || style.overflowY === 'scroll') &&
                element.scrollHeight > element.clientHeight
            ) {
                element.scrollTop = element.scrollHeight;
                // Only a scroller that holds conversation rows and nothing
                // else in list items -- a region that also wraps the thread's
                // message items is not the list scroller.
                if (
                    !scroller && element !== main && element.contains(list) &&
                    Array.from(element.querySelectorAll('li')).every(
                        item => item.querySelector('label[aria-label]')
                    )
                ) scroller = element;
            }
            element = element.parentElement;
        }
        if (last.scrollIntoView) last.scrollIntoView({block: 'end'});
        // Candidates: buttons inside the list scroller, plus buttons that sit
        // directly beside the list (a direct child of one of its ancestors up
        // to main). A button nested in another subtree -- the thread pane, a
        // message bubble -- is never a candidate.
        const candidates = [];
        if (scroller) candidates.push(...scroller.querySelectorAll('button'));
        let ancestor = list;
        while (ancestor && ancestor !== document.body) {
            for (const child of ancestor.children) {
                if (child.tagName === 'BUTTON') candidates.push(child);
            }
            if (ancestor === main) break;
            ancestor = ancestor.parentElement;
        }
        const loadMoreConversationRows = candidates.find(button => {
            const text = (
                (button.innerText || button.textContent || '') + ' ' +
                (button.getAttribute('aria-label') || '')
            ).replace(/\s+/g, ' ').trim();
            return /load more|show more|see more|weitere .*laden|mehr .*laden|mehr anzeigen/i.test(text) &&
                !button.disabled &&
                (button.getAttribute('aria-disabled') || '').toLowerCase() !== 'true';
        });
        if (loadMoreConversationRows) loadMoreConversationRows.click();
        return before;
    }"""

    async def _load_conversation_rows(
        self, target: int, *, pause_time: float = 0.8
    ) -> int:
        """Drive the conversation list until ``target`` rows are attached.

        Stops when the target is reached, when the row count has not grown for
        ``_LOAD_MORE_STAGNANT_ROUNDS`` consecutive rounds, or after
        ``_LOAD_MORE_MAX_ROUNDS``. Returns the last observed row count; an
        answer that is not a count ends the loop with the best count so far.
        """
        count, _ = await self._load_conversation_rows_reporting_end(
            target, pause_time=pause_time
        )
        return count

    async def _load_conversation_rows_reporting_end(
        self, target: int, *, pause_time: float = 0.8
    ) -> tuple[int, bool]:
        """Like ``_load_conversation_rows``, plus whether the list ended.

        ``ended`` is true only when the row count stayed below ``target`` and
        stopped growing for ``_LOAD_MORE_STAGNANT_ROUNDS`` rounds. Reaching
        the target, the round budget, or an unreadable count is not an end.
        """
        best = 0
        stagnant = 0
        for _ in range(self._LOAD_MORE_MAX_ROUNDS):
            count = await self._session.page.evaluate(
                self._LOAD_MORE_ROUND_JS, {"target": target, "act": True}
            )
            if not isinstance(count, int) or isinstance(count, bool):
                return best, False
            if count >= target:
                return count, False
            if count > best:
                best = count
                stagnant = 0
            else:
                stagnant += 1
                if stagnant >= self._LOAD_MORE_STAGNANT_ROUNDS:
                    return best, True
            await self._session.delay(pause_time)
        return best, False

    async def _extract_conversation_thread_refs(
        self,
        limit: int | None,
        context: str,
        *,
        name_filter: str | None = None,
        scroll_attempts: int = 0,
        load_until: int | None = None,
    ) -> _ThreadRefScan:
        """Click each visible conversation item and capture the thread URL.

        Works for both the compose-page sidebar and the URL-driven
        search-results sidebar (`/messaging/?searchTerm=…`), which share the
        same DOM shape: each conversation row is an ``<li>`` containing a
        ``<label>`` with an ``aria-label`` attribute carrying the participant
        name. The caller navigates first; the scan never chooses its page.

        LinkedIn renders the sidebar with no ``<a href>`` tags, no
        ``data-thread-id`` attributes, and no embedded URNs — clicking each
        row and reading the SPA URL is the only reliable extraction path.
        Pass ``limit=None`` to consider every visible row.

        A row is attributed a thread id only when, after its click, the
        pathname carries a thread id different from the one it carried
        immediately before that click. The first click that does not produce
        one stops the scan and no later row is clicked, because that click may
        still land and would then be credited to whichever row came next.

        When ``name_filter`` is provided, every row's aria-label is still read
        but only rows whose cleaned participant name equals it (case-insensitive)
        are clicked; non-matching rows are skipped without clicking. Clicking a
        row may mark it as read, so the filter keeps the read-marking side effect
        scoped to the requested participant when resolving by username.

        ``scroll_attempts`` bottom scrolls run after the rows attach and before
        they are read, with the same heuristic as the inbox text page.
        """
        # The conversation list mounts after main text settles, so wait
        # explicitly for at least one label rather than relying on
        # _wait_for_main_text alone (which only checks chrome text). LinkedIn
        # routinely takes several seconds to hydrate the messaging sidebar
        # after a navigation; an empty sidebar (zero matches) returns on
        # timeout.
        #
        # Selector is structural (`main li label[aria-label]`) rather than
        # text-prefix-based (`aria-label^="Select conversation"`) so it
        # survives any LinkedIn locale — the verb in the aria-label is
        # locale-dependent, the attribute's presence inside a list-item label
        # is not.
        #
        # Wait on `state="attached"` instead of the default `visible`:
        # Ember-managed labels are reliably attached but Playwright's
        # visibility heuristic doesn't always consider them visible.
        try:
            await self._session.page.wait_for_selector(
                "main li label[aria-label]",
                state="attached",
                timeout=10000,
            )
        except PlaywrightTimeoutError:
            logger.debug(
                "conversation labels did not appear within 10s (context=%s)",
                context,
            )
            return _ThreadRefScan(refs=[], rows_available=False)

        if scroll_attempts > 0:
            await self._scroll_main_scrollable_region(
                position="bottom", attempts=scroll_attempts, pause_time=0.5
            )
        if load_until is not None and load_until > 0:
            await self._load_conversation_rows(load_until)

        # The Ember click handler lives on an inner div; the <li> and <label>
        # don't trigger SPA navigation.  No role/aria attributes exist on the
        # clickable element, so class-name selectors are unavoidable here.
        # The aria-label value flows through unmodified — Python strips any
        # known locale prefix to derive a clean participant name for refs.
        outcome: dict[str, Any] = await self._session.run_on_linkedin(
            """async ({ limit, nameFilter, labelPatterns }) => {
                const labels = Array.from(document.querySelectorAll(
                    'main li label[aria-label]'
                ));
                const cap = (limit == null)
                    ? labels.length
                    : Math.min(labels.length, limit);
                // Normalize the optional participant filter by whitespace and
                // case only. The en-US verb is stripped from row labels below,
                // never from the filter, which is a display name. Only a
                // matching row is clicked; clicking marks a row read, so
                // unrelated threads must not be clicked.
                const norm = text => (text || '').normalize('NFC')
                    .replace(/\\s+/g, ' ').trim().toLowerCase();
                const wanted = norm(nameFilter);
                const patterns = (labelPatterns || []).map(
                    ([source, flags]) => new RegExp(source, flags)
                );
                // The participant inside a known selection verb, else null:
                // an unknown locale is counted, never matched by guesswork.
                const participantOf = ariaLabel => {
                    for (const pattern of patterns) {
                        const match = ariaLabel.trim().match(pattern);
                        if (match) return norm(match[1]);
                    }
                    return null;
                };
                // A near miss shares the wanted surname without being equal
                // (a title, a second surname, a nickname). It is not opened,
                // but it means the list did not prove the thread absent.
                const wantedTokens = wanted.split(' ').filter(Boolean);
                const surname = wantedTokens[wantedTokens.length - 1] || '';
                // Thread identity is the pathname's thread id and nothing
                // else: a query, hash or trailing-slash change on the same
                // thread is not a move, and a thread marker in a query is not
                // a thread.
                const idOf = () => {
                    const match = location.pathname.match(
                        /^\\/messaging\\/thread\\/([^/]+)\\/?$/
                    );
                    if (!match) return null;
                    try {
                        return decodeURIComponent(match[1]) === 'new' ? null : match[1];
                    } catch {
                        return null;
                    }
                };
                const outcome = {
                    rows: [],
                    stoppedAt: null,
                    firstIndexGap: null,
                    startThreadId: idOf(),
                    labelsSeen: 0,
                    unrecognizedLabels: 0,
                    nearMisses: 0,
                };
                for (let position = 0; position < cap; position++) {
                    const label = labels[position];
                    const ariaLabel = label.getAttribute('aria-label') || '';
                    outcome.labelsSeen += 1;
                    const participant = participantOf(ariaLabel);
                    if (participant === null) outcome.unrecognizedLabels += 1;
                    const rowName = participant === null ? norm(ariaLabel) : participant;
                    if (wanted && rowName !== wanted) {
                        if (surname && rowName.split(/[\\s,]+/).includes(surname)) {
                            outcome.nearMisses += 1;
                        }
                        continue;
                    }
                    const clickTarget = label.closest('li')
                        ?.querySelector('div[class*="listitem__link"]');
                    if (!clickTarget) {
                        // Skipped, not clicked. A listing loses only this
                        // row; a username index cannot count past it.
                        if (wanted && outcome.firstIndexGap === null) {
                            outcome.firstIndexGap = {
                                ariaLabel,
                                position,
                                precededBy: outcome.rows.length,
                            };
                        }
                        continue;
                    }
                    // Read fresh for every row: after an earlier row moved the
                    // page, the thread that was open at scan start is a real
                    // destination for its own row.
                    const before = idOf();
                    clickTarget.click();
                    // Poll for the SPA URL to settle on a different thread.
                    // The Ember click handler can take a moment to bind after
                    // the label mounts, and a fixed sleep races the click.
                    let after = null;
                    for (let waits = 0; waits < 12; waits++) {
                        await new Promise(r => setTimeout(r, 100));
                        const now = idOf();
                        if (now !== null && now !== before) {
                            after = now;
                            break;
                        }
                    }
                    // Stop, never continue: this click may still land, and a
                    // later row polled meanwhile would be handed its thread.
                    // Nor is the pre-click id credited to this row.
                    if (after === null) {
                        outcome.stoppedAt = { ariaLabel, position };
                        break;
                    }
                    outcome.rows.push({ ariaLabel, threadId: after });
                }
                return outcome;
            }""",
            {
                "limit": limit,
                "nameFilter": name_filter,
                "labelPatterns": _ROW_LABEL_PATTERNS_JS,
            },
        )
        refs: list[Reference] = []
        for conv in outcome["rows"]:
            ref: Reference = {
                "kind": "conversation",
                "url": f"/messaging/thread/{conv['threadId']}/",
                "context": context,
            }
            name = strip_select_conversation_prefix(conv.get("ariaLabel", ""))
            if name:
                ref["text"] = name
            refs.append(ref)
        stopped = outcome["stoppedAt"]
        gap = outcome["firstIndexGap"]
        return _ThreadRefScan(
            refs=refs,
            stopped_at=(
                None
                if stopped is None
                else _StoppedRow(stopped["ariaLabel"], stopped["position"])
            ),
            first_index_gap=(
                None
                if gap is None
                else _IndexGap(gap["ariaLabel"], gap["position"], gap["precededBy"])
            ),
            start_thread_id=outcome["startThreadId"],
            labels_seen=int(outcome.get("labelsSeen") or 0),
            unrecognized_labels=int(outcome.get("unrecognizedLabels") or 0),
            near_misses=int(outcome.get("nearMisses") or 0),
        )

    async def _resolve_conversation_thread_urls(
        self, display_name: str
    ) -> _ThreadResolution:
        """Resolve the thread URLs a username ``index`` may select from.

        Scans the compose page's conversation list with click-to-capture
        because LinkedIn renders the messaging sidebar with no anchor hrefs, no
        data-thread attributes, and no embedded URNs — clicking each row and
        reading the resulting SPA URL is the only available extraction path.
        The compose page is the scan destination because, in the dated
        observation, it listed the inbox rows without opening a thread, while
        bare `/messaging/` opened one. It is not guaranteed never to open a
        thread; each row is still judged by its own click. The inbox list is
        used before `?searchTerm=` because LinkedIn's messaging search
        frequently returns "We didn't find anything" for a participant whose
        thread is plainly present in the inbox (issue #434). ``name_filter`` is
        passed to the enumerator so only matching rows are clicked; clicking a
        row may mark it read, so unrelated threads stay untouched.

        Matches by case-insensitive equality on the cleaned participant name
        derived from the row's aria-label, which tolerates duplicate threads
        with the same participant. Browser locale is forced to en-US so the
        verb prefix strips reliably; in any other locale the comparison fails
        cleanly with "Could not find a conversation" rather than returning
        a wrong-thread match.

        The search runs only when the inbox scan observed no matching row and
        hit no barrier, for instance when the rows never attached or the
        thread sits below the scrolled window. It never runs to extend or
        replace an inbox scan that stopped or has a gap, because a search
        result would then take the place of a position the inbox could not
        verify.

        Positions are those of the observed scan, which is not proven to order
        rows exactly as bare `/messaging/` does. Open a buried duplicate thread
        directly via ``thread_id`` (enumerate IDs with
        ``search_conversations``).
        """
        # Never bare `/messaging/` here: see _COMPOSE_URL.
        await self._navigator._navigate_to_page(_COMPOSE_URL)
        await self._session.check_rate_limit()
        await self._session.dismiss_modal()
        inbox = _resolution_from_scan(
            display_name,
            await self._extract_conversation_thread_refs(
                limit=None,
                context="inbox",
                name_filter=display_name,
                scroll_attempts=2,
            ),
        )
        # An incomplete inbox answer is returned as it is. Searching after a
        # barrier could substitute a same-name thread for the position the
        # inbox could not verify.
        if inbox.eligible_urls or inbox.barrier is not None:
            return inbox

        # The first scan sees only the top of the list. Before anything may
        # be called absent, load the list to its end and scan it again: a
        # thread from months ago sits below that window (measured
        # 2026-12-11, nine threads from September and October).
        _, ended = await self._load_conversation_rows_reporting_end(
            self._ABSENCE_ROW_CAP
        )
        deep_scan = await self._extract_conversation_thread_refs(
            limit=None, context="inbox", name_filter=display_name
        )
        deep = _resolution_from_scan(display_name, deep_scan)
        if deep.eligible_urls or deep.barrier is not None:
            return deep
        inbox_proves_absence = (
            ended
            and deep_scan.rows_available
            and deep_scan.labels_seen > 0
            and deep_scan.unrecognized_labels == 0
            and deep_scan.near_misses == 0
        )

        # Fallback: LinkedIn's messaging search. Unreliable (often returns
        # "We didn't find anything" even for present threads, see #434), so it
        # runs only when the inbox scan came up empty — e.g. a thread buried
        # below the scrolled inbox window.
        await self._navigator._navigate_to_page(
            f"https://www.linkedin.com/messaging/?searchTerm={quote_plus(display_name)}"
        )
        await self._session.check_rate_limit()
        await self._session.dismiss_modal()
        await self._wait_for_main_text(log_context="Messaging search results")
        found = _resolution_from_scan(
            display_name,
            await self._extract_conversation_thread_refs(
                limit=None, context="search", name_filter=display_name
            ),
        )
        if found.eligible_urls or found.barrier is not None:
            return found
        # An empty search page proves nothing (#434); only the inbox can.
        return _ThreadResolution(
            [], None, found.start_thread_id, absence_proven=inbox_proves_absence
        )

    async def _open_conversation_by_username(
        self, linkedin_username: str, index: int = 0
    ) -> None:
        """Open the ``index``-th conversation thread for the named participant.

        ``index`` is 0-based over the verified prefix of matching rows from the
        compose-page scan, or from the search scan when the inbox scan found no
        matching row and no barrier. Positions follow the observed scan order.
        An index at or past an incomplete prefix is refused rather than served
        from a row that could not be verified.
        """
        if index < 0:
            raise LinkedInOperationError(f"index must be non-negative (got {index}).")

        linkedin_username = normalize_person_identifier(linkedin_username)
        profile_url = person_profile_url(linkedin_username, "/")
        await self._navigator._navigate_to_page(profile_url)
        await self._session.check_rate_limit()

        try:
            await self._session.page.wait_for_selector("main")
        except PlaywrightTimeoutError:
            logger.debug("Profile page did not load for %s", linkedin_username)

        await self._session.dismiss_modal()
        display_name = await self._profile_page._read_profile_display_name()
        if not display_name:
            raise LinkedInOperationError(
                f"Could not resolve a display name for {linkedin_username}."
            )

        try:
            resolution = await self._resolve_conversation_thread_urls(display_name)
            thread_urls = resolution.eligible_urls
            if index >= len(thread_urls):
                # Not InvalidReferenceError: the username is valid and the page
                # could not be verified, which is worth an issue report.
                if resolution.barrier is not None:
                    raise LinkedInOperationError(
                        _unverified_index_message(index, linkedin_username, resolution)
                    )
                if not thread_urls:
                    if resolution.absence_proven:
                        raise ConversationNotFoundError(
                            f"Could not find a conversation for {linkedin_username}."
                        )
                    # Fail closed: an unproven absence is not "no thread".
                    raise LinkedInOperationError(
                        f"Could not verify that no conversation exists for "
                        f"{linkedin_username}: the inbox list did not load to "
                        "its end, carried a row label in an unknown locale, or "
                        "held a row with the same surname under another name."
                        " Pass a known thread_id instead."
                    )
                raise LinkedInOperationError(
                    f"index {index} out of range: only {len(thread_urls)} "
                    f"thread(s) exist for {linkedin_username}."
                )

            await self._navigator._navigate_to_page(thread_urls[index])
        except PlaywrightTimeoutError as exc:
            raise LinkedInOperationError(
                "Messaging search results did not load in time."
            ) from exc

    async def get_inbox(self, limit: int = 20) -> dict[str, Any]:
        """List recent conversations from the messaging inbox."""
        url = "https://www.linkedin.com/messaging/"
        await self._navigator._navigate_to_page(url)
        await self._session.check_rate_limit()
        await self._wait_for_main_text(log_context="Messaging inbox")
        await self._session.dismiss_modal()

        scrolls = max(1, limit // 10)
        await self._scroll_main_scrollable_region(
            position="bottom", attempts=scrolls, pause_time=0.5
        )
        await self._load_conversation_rows(limit)

        raw_result = await self._content._extract_root_content(["main"])
        raw = raw_result["text"]
        cleaned = strip_linkedin_noise(raw) if raw else ""
        references: list[Reference] = (
            build_references(raw_result["references"], "inbox") if cleaned else []
        )

        # LinkedIn's conversation sidebar uses JS click handlers instead of
        # <a> tags, so anchor extraction cannot capture thread IDs.  Click each
        # conversation item and read the resulting SPA URL to build references.
        # The text above stays from bare `/messaging/`; the clicks run on the
        # compose page, never here, see _COMPOSE_URL.
        await self._navigator._navigate_to_page(_COMPOSE_URL)
        await self._session.check_rate_limit()
        await self._session.dismiss_modal()
        scan = await self._extract_conversation_thread_refs(
            limit=limit,
            context="inbox",
            scroll_attempts=scrolls,
            load_until=limit,
        )
        if scan.refs:
            references = dedupe_references(scan.refs + references)

        result = self._single_section_result(
            url,
            "inbox",
            cleaned,
            references=references,
        )
        section_errors = _listing_section_errors(
            "inbox", scan, report_unavailable_rows=True
        )
        if section_errors:
            result["section_errors"] = section_errors
        return result

    async def get_conversation(
        self,
        linkedin_username: str | None = None,
        thread_id: str | None = None,
        index: int = 0,
    ) -> dict[str, Any]:
        """Read a specific messaging conversation by thread ID or username.

        ``index`` (0-based) selects which thread to open when a participant has
        multiple conversation threads — e.g. an organic 1-on-1 plus a separate
        InMail. Ignored when ``thread_id`` is provided. Use
        ``search_conversations`` to enumerate thread IDs first if disambiguation
        by index is impractical.

        Side effect when looked up by username: resolution enumerates the
        compose page's conversation list and click-visits only the row(s)
        matching the participant's display name to capture the thread ID (no
        anchor hrefs or thread-id attributes exist in the sidebar). Each visit
        selects the row in the LinkedIn UI and may mark it as read. Pass
        ``thread_id`` directly to skip this enumeration.
        """
        if not linkedin_username and not thread_id:
            raise InvalidReferenceError(
                "Provide at least one of linkedin_username or thread_id"
            )

        # Fork extension: structured message fields from the JSON the page
        # loads itself (passive listener, no request of our own).
        page = self._session.page
        payloads: list[Any] = []
        pending_reads: list[asyncio.Task[None]] = []

        def _handle_response(resp: Any) -> None:
            if not structure.is_messaging_payload_response(str(resp.url)):
                return

            async def _read() -> None:
                try:
                    body = await resp.body()
                except Exception:
                    return
                payload = structure.decode_payload(body)
                if payload is not None:
                    payloads.append(payload)

            pending_reads.append(asyncio.create_task(_read()))

        page.on("response", _handle_response)
        try:
            if thread_id:
                thread_id = normalize_thread_id(thread_id)
                await self._navigator._navigate_to_page(
                    messaging_thread_url(thread_id, "/")
                )
            else:
                await self._open_conversation_by_username(
                    linkedin_username or "", index=index
                )

            await self._session.check_rate_limit()
            await self._wait_for_main_text(log_context="Conversation")
            await self._session.dismiss_modal()
            await self._scroll_main_scrollable_region(
                position="top", attempts=3, pause_time=0.5
            )
        finally:
            try:
                page.remove_listener("response", _handle_response)
            except Exception:
                logger.debug("Failed to remove conversation listener", exc_info=True)
            if pending_reads:
                await asyncio.wait(pending_reads, timeout=3.0)
                for task in pending_reads:
                    if not task.done():
                        task.cancel()
                    elif not task.cancelled():
                        task.exception()
        opened = structure.thread_id_from_url(page.url) or thread_id
        structured = structure.structured_conversation(payloads, opened)

        raw_result = await self._content._extract_root_content(["main"])
        raw = raw_result["text"]
        # Conversation chrome first: a sidebar preview containing a generic
        # noise marker would otherwise truncate the page before the thread
        # markers are ever seen.
        cleaned = strip_conversation_chrome(raw) if raw else ""
        cleaned = strip_linkedin_noise(cleaned) if cleaned else ""
        references = (
            build_references(raw_result["references"], "conversation")
            if cleaned
            else []
        )
        result = self._single_section_result(
            self._session.page.url,
            "conversation",
            cleaned,
            references=references,
        )
        result.update(structured)
        result["structured_source"] = {
            "responses": len(payloads),
            "messages": len(structured["messages"]),
            "types": structure.payload_types(payloads),
        }
        return result

    async def search_conversations(
        self, keywords: str, limit: int = 20
    ) -> dict[str, Any]:
        """Search messages by keyword.

        Uses LinkedIn's ``?searchTerm=`` URL parameter to drive the search
        rather than typing into the searchbox — the URL form is reliable
        regardless of how soon the messaging SPA mounts its searchbox role,
        and (critically) preserves the search filter across click-to-capture
        navigations so per-thread refs can be enumerated.

        ``limit`` caps how many search-result rows the click-to-capture loop
        visits. Each visit selects the row in LinkedIn's UI (and may mark it
        as read), so a low cap is preferable for noisy queries.
        """
        search_url = (
            f"https://www.linkedin.com/messaging/?searchTerm={quote_plus(keywords)}"
        )
        await self._navigator._navigate_to_page(search_url)
        await self._session.check_rate_limit()
        await self._session.dismiss_modal()
        await self._wait_for_main_text(log_context="Messaging search")

        raw_result = await self._content._extract_root_content(["main"])
        raw = raw_result["text"]
        cleaned = strip_linkedin_noise(raw) if raw else ""
        references: list[Reference] = (
            build_references(raw_result["references"], "search_results")
            if cleaned
            else []
        )

        # Same click-to-capture path as get_inbox: LinkedIn's search sidebar
        # has no anchor hrefs or thread-id attributes, so the only way to
        # surface per-result thread IDs is to click each row and read the SPA
        # URL. URL-driven search keeps the filter active across clicks.
        scan = await self._extract_conversation_thread_refs(
            limit=limit, context="search_results"
        )
        if scan.refs:
            references = dedupe_references(scan.refs + references)

        result = self._single_section_result(
            self._session.page.url,
            "search_results",
            cleaned,
            references=references,
        )
        # A search whose rows never attached is not reported: here the text
        # page is the scan page, and most such searches simply found nothing.
        section_errors = _listing_section_errors(
            "search_results", scan, report_unavailable_rows=False
        )
        if section_errors:
            result["section_errors"] = section_errors
        return result
