"""Fork extension: daily collector for the LinkedIn report (runs without an MCP session).

    uv run --project <fork> python -m linkedin_mcp_server.ext_daily --config cfg.json --out out.json

Reads, never writes to LinkedIn. Collects, per config:

* own posts (``/in/me/recent-activity/shares/``) and posts of administered
  company pages: engagers new since the last run, and post analytics;
* the fair radar: recent posts of the listed companies whose text carries one
  of the hashtags, with their commenters and reaction count; further radar
  groups (``radars``) run beside it, each with its own name and source label,
  reading company pages and person profiles (recent posts and commenters);
* the event: attendee count every day, a full attendee scan only when the count
  grew by ``full_scan_growth`` or ``full_scan_days`` passed -- 31 search pages
  every day would spend the whole search budget;
* profile viewers new since the last run.

Each part runs on its own: a failure is recorded under ``errors`` and the rest
still runs. Exit codes follow the house rule: 0 ok, 3 ok with findings (errors
in some parts), 4 browser busy (another session holds the profile -- the caller
retries later), 5 login required, 1 failure.

Every page read asks the pacer first; a spent budget stops that part.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import random
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from linkedin_mcp_server.state_home import state_home
from typing import Any

from linkedin_mcp_server import ext_outreach as outreach
from linkedin_mcp_server.linkedin.ext_engagement import (
    ExtEngagementReader,
    SeenStore,
    engager_key,
)
from linkedin_mcp_server.linkedin.ext_actions import ExtActions
from linkedin_mcp_server.linkedin.ext_events import ExtEventFinder
from linkedin_mcp_server.linkedin.ext_network import (
    read_event_count,
    SearchLimitReached,
)

logger = logging.getLogger("ext_daily")

EXIT_OK, EXIT_FAIL, EXIT_FINDINGS, EXIT_BUSY, EXIT_LOGIN = 0, 1, 3, 4, 5

_URNS_JS = r"""(max) => {
  const out = [];
  for (const el of document.querySelectorAll('[data-urn^="urn:li:activity:"]')) {
    const urn = el.getAttribute('data-urn');
    if (out.some(o => o.urn === urn)) continue;
    // The post's own text sits in .update-components-text; the card's
    // innerText starts with labels and the author's headline (measured
    // 2026-09-29). Fall back to the card text only when that is missing.
    const body = el.querySelector('.update-components-text');
    const actor = el.querySelector('.update-components-actor__title, .update-components-actor__name');
    out.push({
      urn,
      text: ((body && body.innerText) || el.innerText || '').slice(0, 1500),
      actor: ((actor && actor.innerText) || '').split('\n')[0].trim(),
      has_body: !!body,
    });
    if (out.length >= max) break;
  }
  return out;
}"""


class Busy(Exception):
    pass


class LoginRequired(Exception):
    pass


def activity_id(urn: str) -> str:
    return urn.rsplit(":", 1)[-1]


# Lines a post card renders before its text (accessibility labels, author,
# relative time, "promoted" markers), measured 2026-09-29.
_BOILERPLATE = re.compile(
    r"^(Nummer des Feedbeitrags|Feed-Beitrag|Feed post|Beitrag von|Gefällt|Follower|"
    r"Mehr anzeigen|Folgen|Follow|Übersetzung|Show translation|Boosten|Promoted|Gesponsert)"
    r"|hat das geteilt|reposted this|hat dies veröffentlicht"
    r"|^\d+\s*(Std\.|Tag|Woche|Monat|Jahr|h|d|w|mo|yr)\b",
    re.IGNORECASE,
)


def post_head(text: str) -> str:
    """First line of the post's own text, not of the card's labels."""
    if not isinstance(text, str):
        text = ""
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    for ln in lines:
        if len(ln) >= 25 and not _BOILERPLATE.search(ln):
            return ln[:80]
    return (lines[0] if lines else "")[:80]


def company_posts_url(slug: str) -> str:
    """The page's own posts as a member sees them. Without viewAsMember an admin
    is redirected to the admin dashboard, whose feed shows *other* pages' posts
    (measured 2026-09-29: Helmut Fischer, Georg Fischer instead of the own page)."""
    return f"https://www.linkedin.com/company/{slug}/posts/?viewAsMember=true"


_PROFILE_SLUG_RE = re.compile(r"[A-Za-z0-9%_.-]{2,120}")


def person_posts_url(slug: str) -> str:
    """A member's own recent posts, the person-side twin of the page feed."""
    if not _PROFILE_SLUG_RE.fullmatch(slug or "") or ".." in slug:
        raise ValueError(f"bad profile slug: {str(slug)[:40]!r}")
    return f"https://www.linkedin.com/in/{slug}/recent-activity/shares/"


_EVENT_ID_RE = re.compile(r"\d{10,25}")


def age_days(stamp: str | None) -> int | None:
    """Whole days since an ISO stamp; None when missing or unreadable.

    A naive stamp (older state files, hand edits) is read as local time --
    subtracting it from an aware ``now`` raised TypeError and killed the part
    every day until someone edited the file.
    """
    if not stamp:
        return None
    try:
        then = datetime.fromisoformat(str(stamp))
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.astimezone()
    return (datetime.now().astimezone() - then).days


def has_hashtag(text: str, hashtags: list[str]) -> bool:
    low = (text or "").lower()
    return any(("#" + h.lower().lstrip("#")) in low for h in hashtags)


class Collector:
    def __init__(self, extractor: Any, config: dict[str, Any], state_dir: Path):
        self.cfg = config
        self.session = extractor.ext_session
        self.navigator = extractor.ext_navigator
        self.engagement = ExtEngagementReader(self.session, self.navigator)
        self.actions = ExtActions(self.session, self.navigator)
        self.events = ExtEventFinder(self.session, self.navigator)
        self.pacer = outreach.Pacer(outreach.Ledger.default())
        self.seen = SeenStore()
        self.state_path = outreach.state_file("daily-state.json", state_dir)
        self.errors: list[dict[str, str]] = []

    # -- helpers ---------------------------------------------------------------

    def _state(self) -> dict[str, Any]:
        """Read the state; a broken file is set aside, not fatal.

        Before, a truncated or hand-broken file raised on every run and the
        event and scout parts never ran again. The broken copy is kept as
        ``.corrupt`` for inspection; starting empty is safe because an event
        without known attendees runs as a baseline (nothing reported as new).
        """
        if not self.state_path.exists():
            return {}
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            state, reason = None, f"{type(exc).__name__}: {exc}"[:200]
        else:
            reason = "not a JSON object"
        if isinstance(state, dict):
            return state
        aside = self.state_path.with_suffix(".corrupt")
        self.state_path.replace(aside)
        self.errors.append(
            {"part": "state", "error": "state_file_corrupt", "detail": reason}
        )
        return {}

    def _save_state(self, state: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        tmp.replace(self.state_path)

    def _take(self, action: str, n: int = 1) -> None:
        self.pacer.take(action, n, tool="ext_daily")

    async def _goto(self, url: str) -> None:
        self._take("page_read")
        await self.navigator._navigate_to_page(url)
        await self.session.check_rate_limit()
        await self.session.delay(random.uniform(3.0, 5.0))

    async def _urns(self, url: str, max_posts: int) -> list[dict[str, str]]:
        await self._goto(url)
        landed = str(getattr(self.session.page, "url", ""))
        if "/company/" in url and "/admin/" in landed:
            raise RuntimeError(
                f"redirected to the admin view ({landed}); refusing to read another feed"
            )
        for _ in range(3):
            items = await self.session.page.evaluate(_URNS_JS, max_posts)
            if len(items) >= max_posts:
                break
            await self.session.page.evaluate(
                "() => window.scrollTo(0, document.body.scrollHeight)"
            )
            await self.session.delay(random.uniform(1.8, 3.0))
        return await self.session.page.evaluate(_URNS_JS, max_posts)

    async def _part(self, name: str, coro: Any) -> Any:
        try:
            return await coro
        except outreach.PaceExceeded as spent:
            self.errors.append(
                {
                    "part": name,
                    "error": "pace_budget_spent",
                    "detail": json.dumps(spent.state),
                }
            )
        except (Busy, LoginRequired):
            raise
        except SearchLimitReached as exc:
            # Any part (radar attendees, ...) that runs into LinkedIn's monthly
            # limit sets the pacer lock, not only the harvest.
            self.pacer.record_limit_hit("search", tool=f"ext_daily:{name}")
            self.errors.append(
                {
                    "part": name,
                    "error": "monthly_search_limit",
                    "detail": str(exc)[:200],
                }
            )
        except Exception as exc:  # one part must not stop the others
            name_ = type(exc).__name__
            if name_ in {"AuthenticationError"}:
                raise LoginRequired(str(exc)) from exc
            logger.exception("part %s failed", name)
            self.errors.append({"part": name, "error": name_, "detail": str(exc)[:300]})
        return None

    # -- parts -------------------------------------------------------------------

    async def _engagers(
        self, aid: str, *, reactors: bool, source: str
    ) -> dict[str, Any]:
        known = self.seen.keys(aid)
        out: dict[str, Any] = {
            "activity_id": aid,
            "source": source,
            "url": f"https://www.linkedin.com/feed/update/urn:li:activity:{aid}/",
        }
        found_r: list[dict[str, Any]] = []
        if reactors:
            self._take("page_read")
            r = await self.engagement.read_reactors(aid, 300)
            out["reactors_available"] = r.get("available")
            found_r = r.get("reactors") or []
            await self.session.delay(random.uniform(2.0, 4.0))
        self._take("page_read")
        page = await self.engagement.read_post_page(aid)
        out["reaction_count"] = page.get("reaction_count")
        comments = page.get("comments")
        # Page data may carry non-dict entries; they are counted, not raised,
        # so one broken entry does not drop the whole post.
        found_r = found_r if isinstance(found_r, list) else []
        comments = comments if isinstance(comments, list) else []
        broken = sum(1 for x in found_r + comments if not isinstance(x, dict))
        found_r = [x for x in found_r if isinstance(x, dict)]
        comments = [x for x in comments if isinstance(x, dict)]

        def txt(v):
            return v if isinstance(v, str) else None

        def anonymous(x):
            # Neither id nor name: every such engager would share one key
            # ("name=?"), so the first one remembered would hide all later
            # ones. They are always reported as new and never remembered.
            return not txt(x.get("id")) and not (txt(x.get("name")) or "").strip()

        def rk(x):
            return engager_key(
                "reaction",
                txt(x.get("id")),
                txt(x.get("reaction")) or "",
                name=txt(x.get("name")),
            )

        def ck(x):
            # Without a comment id the text stands in; otherwise every later
            # comment of the same person would count as already seen.
            extra = txt(x.get("comment_id")) or "text=" + outreach.text_sha(
                txt(x.get("text")) or ""
            )
            return engager_key(
                "comment", txt(x.get("id")), extra, name=txt(x.get("name"))
            )

        out["new_reactors"] = [x for x in found_r if anonymous(x) or rk(x) not in known]

        def legacy_known(x):
            # Until 2026-10-01 an id-less comment was stored as
            # 'comment:<who>:' (empty extra). That key still marks an already
            # reported comment, but only while the person has no text= key in
            # memory yet: after the first run with the new key it would hide
            # every later comment of the same person again.
            if txt(x.get("comment_id")):
                return False
            old = engager_key("comment", txt(x.get("id")), "", name=txt(x.get("name")))
            return old in known and not any(k.startswith(old + "text=") for k in known)

        out["new_comments"] = [
            x
            for x in comments
            if anonymous(x) or (ck(x) not in known and not legacy_known(x))
        ]
        out["reactor_total"] = len(found_r)
        out["comment_total"] = len(comments)
        anon = sum(1 for x in found_r + comments if anonymous(x))
        if broken or anon:
            out["unidentified"] = {"broken": broken, "without_id_or_name": anon}
        out["first_run"] = not known
        self.seen.remember(
            aid,
            {rk(x) for x in found_r if not anonymous(x)}
            | {ck(x) for x in comments if not anonymous(x)},
        )
        return out

    async def own_posts(self) -> list[dict[str, Any]]:
        spec = self.cfg.get("own_posts") or {}
        if not spec.get("enabled", True):
            return []
        posts = []
        items = await self._part(
            "own_urns",
            self._urns(
                "https://www.linkedin.com/in/me/recent-activity/shares/",
                int(spec.get("max_posts", 5)),
            ),
        )
        for item in items or []:
            aid = activity_id(item["urn"])
            entry = await self._part(
                f"own_post:{aid}", self._engagers(aid, reactors=True, source="own")
            )
            if entry is not None:
                entry["text_head"] = post_head(item["text"])
                if spec.get("analytics", True):
                    self._take("page_read")
                    summary = await self._part(
                        f"analytics:{aid}", self.engagement.read_post_summary(aid)
                    )
                    entry["metrics"] = (summary or {}).get("metrics")
                posts.append(entry)
        for slug in spec.get("company_pages") or []:
            items = await self._part(
                f"page_urns:{slug}",
                self._urns(
                    company_posts_url(slug),
                    int(spec.get("max_posts", 5)),
                ),
            )
            for item in items or []:
                aid = activity_id(item["urn"])
                entry = await self._part(
                    f"page_post:{aid}",
                    self._engagers(aid, reactors=True, source=f"page:{slug}"),
                )
                if entry is not None:
                    entry["text_head"] = post_head(item["text"])
                    posts.append(entry)
        return posts

    async def radar(self) -> dict[str, Any]:
        return await self._radar_group(self.cfg.get("radar") or {}, "radar")

    async def radars(self) -> list[dict[str, Any]]:
        """Further radar groups side by side (``radars``: a list of specs).

        Each group carries its own ``name`` and ``quelle`` (the source label the
        caller books its hits under), so a partner radar runs next to the fair
        radar instead of replacing it. A failing group is recorded and the
        others still run.
        """
        groups: list[dict[str, Any]] = []
        for i, spec in enumerate(self.cfg.get("radars") or []):
            if not isinstance(spec, dict):
                continue
            name = str(spec.get("name") or f"radar{i + 1}")
            got: dict[str, Any] | None = await self._part(
                f"radar_group:{name}", self._radar_group(spec, name)
            )
            if got is None:
                got = {"enabled": True, "failed": True, "posts": []}
            got["name"] = name
            got["quelle"] = spec.get("quelle")
            groups.append(got)
        return groups

    async def _radar_group(self, spec: dict[str, Any], name: str) -> dict[str, Any]:
        if not spec.get("enabled", False):
            return {"enabled": False}
        hashtags = spec.get("hashtags") or []
        prefix = "radar" if name == "radar" else f"radar:{name}"
        out: dict[str, Any] = {
            "enabled": True,
            "posts": [],
            "companies_read": 0,
            "people_read": 0,
        }
        targets = [
            (
                "company",
                slug,
                company_posts_url(slug),
                int(spec.get("max_posts_per_company", 5)),
            )
            for slug in spec.get("companies") or []
        ] + [
            (
                "person",
                slug,
                person_posts_url(slug),
                int(spec.get("max_posts_per_person", 3)),
            )
            for slug in spec.get("people") or []
        ]
        for kind, slug, url, max_posts in targets:
            items = await self._part(
                f"{prefix}_{kind}:{slug}", self._urns(url, max_posts)
            )
            if items is None:
                continue
            out["companies_read" if kind == "company" else "people_read"] += 1
            for item in items:
                if hashtags and not has_hashtag(item["text"], hashtags):
                    continue
                aid = activity_id(item["urn"])
                source = (
                    f"{prefix}:{slug}"
                    if kind == "company"
                    else f"{prefix}:person:{slug}"
                )
                entry = await self._part(
                    f"{prefix}_post:{aid}",
                    self._engagers(aid, reactors=False, source=source),
                )
                if entry is not None:
                    entry["text_head"] = post_head(item["text"])
                    out["posts"].append(entry)
        event_id = spec.get("event_id")
        if event_id:
            out["event"] = await self._part("event", self.event(str(event_id), spec))
        return out

    async def event(self, event_id: str, spec: dict[str, Any]) -> dict[str, Any]:
        if not _EVENT_ID_RE.fullmatch(event_id):
            raise ValueError(f"bad event_id: {event_id[:40]!r}")
        state = self._state()
        ev = (state.get("events") or {}).get(event_id) or {}
        await self._goto(f"https://www.linkedin.com/events/{event_id}/")
        count = await read_event_count(self.session.page, self.session)
        result: dict[str, Any] = {
            "event_id": event_id,
            "attendee_count": count,
            "previous_count": ev.get("count"),
            "full_scan": False,
        }
        last_scan = ev.get("last_full_scan")
        days = age_days(last_scan)
        grew = (
            count is not None
            and ev.get("scanned_count") is not None
            and count - ev["scanned_count"] >= int(spec.get("full_scan_growth", 10))
        )
        due = days is None or grew or days >= int(spec.get("full_scan_days", 7))
        resume = int(ev.get("resume_page") or 0)
        failure: BaseException | None = None
        if (due or resume) and count:
            total_pages = (count + 9) // 10
            start = resume or 1
            # Never more than the search budget leaves today, minus a reserve
            # for manual searches; the rest continues tomorrow from resume_page.
            left = self.pacer.state("search")["left"] - int(
                spec.get("search_reserve", 5)
            )
            pages = max(0, min(total_pages - start + 1, left))
            known = set(ev.get("attendees") or [])
            attendees: list[dict[str, Any]] = []
            page_no, last_read, finished = start, start - 1, False
            empty_page: int | None = None
            if pages:
                end = start + pages - 1
                # One page per call, booked when read (as in harvest): booking
                # all pages up front charged pages a stop or failure never read,
                # and a failure lost the pages already read with the state.
                while page_no <= end:
                    if page_no > start:
                        await self.session.delay(random.uniform(3.0, 6.0))
                    try:
                        self._take("search", 1)
                        chunk = await self.actions.get_event_attendees(
                            event_id, page_no, 1
                        )
                    except outreach.PaceExceeded:
                        break
                    except Exception as exc:  # keep what was read, then report
                        failure = exc
                        break
                    attendees += chunk["attendees"]
                    last_read = page_no
                    if chunk["complete"] or not chunk["next_page"]:
                        # list_end: the list ended, only slug-less entries made
                        # it "incomplete" -- they are unusable on every rescan,
                        # so waiting for them would resume past the end daily.
                        finished = bool(chunk["complete"]) or (
                            chunk.get("list_end") is True
                        )
                        # R7: an empty page before the counted last page is a
                        # glitch as often as the end (page not loaded, list
                        # shrunk): finishing on it would leave the rest unread
                        # until the next full scan. Only a second empty read of
                        # the same page in a row closes the event.
                        if (
                            finished
                            and not chunk.get("attendees")
                            and page_no < total_pages
                        ):
                            if ev.get("empty_page") != page_no:
                                finished = False
                                empty_page = page_no
                        break
                    if chunk["next_page"] <= page_no:
                        break  # no progress: never read the same page twice
                    page_no = chunk["next_page"]
                finished = finished or (failure is None and last_read >= total_pages)
            if empty_page is not None:
                ev["empty_page"] = empty_page
            else:
                ev.pop("empty_page", None)
            new = [
                a
                for a in attendees
                if a.get("slug")
                and a["slug"] not in known
                and a.get("action") != "self"
            ]
            # Baseline only while nothing is known yet (a state from before this
            # field existed already holds its attendee list).
            baseline = not known and not ev.get("baseline_done")
            result.update(
                full_scan=True,
                scanned=len(attendees),
                pages=f"{start}-{last_read}/{total_pages}",
                new_attendees=[] if baseline else new,
                first_scan=baseline,
                scan_finished=finished,
            )
            ev["attendees"] = sorted(
                known | {a["slug"] for a in attendees if a.get("slug")}
            )
            if finished:
                ev.update(
                    resume_page=None,
                    baseline_done=True,
                    scanned_count=count,
                    last_full_scan=datetime.now()
                    .astimezone()
                    .isoformat(timespec="seconds"),
                )
            else:
                ev["resume_page"] = (
                    empty_page
                    if empty_page is not None
                    else last_read + 1
                    if last_read >= start
                    else start
                )
        ev["count"] = count
        state.setdefault("events", {})[event_id] = ev
        self._save_state(state)
        if failure is not None:
            raise failure
        return result

    async def viewers(self) -> dict[str, Any]:
        spec = self.cfg.get("profile_viewers") or {}
        if not spec.get("enabled", True):
            return {"enabled": False}
        self._take("page_read")
        res = await self.actions.profile_viewers(int(spec.get("limit", 50)))
        known = self.seen.keys("profile_viewers")
        viewers = [v for v in res.get("viewers") or [] if isinstance(v, dict)]

        def vk(v):
            slug, name = v.get("slug"), v.get("name")
            return engager_key(
                "viewer",
                slug if isinstance(slug, str) else None,
                "",
                name=name if isinstance(name, str) else None,
            )

        # Without slug and name the key is a fresh anon=<uuid>: remembering it
        # would grow the memory file by one entry per run and viewer forever.
        anon = [v for v in viewers if vk(v).startswith("viewer:anon=")]
        named = [v for v in viewers if v not in anon]
        keys = {vk(v) for v in named}
        new = [v for v in named if vk(v) not in known]
        # Anonymous viewers get a fresh key each run; never remember them.
        self.seen.remember("profile_viewers", {k for k in keys if ":anon=" not in k})
        return {
            "enabled": True,
            "total_viewers": res.get("total_viewers"),
            "unidentified_viewers": len(anon),
            "new_viewers": new if known else [],
            "first_run": not known,
        }

    async def followers(self) -> dict[str, Any]:
        """New followers of the administered page (strongest inbound signal)."""
        spec = self.cfg.get("page_followers") or {}
        if not spec.get("enabled", False) or not spec.get("page_id"):
            return {"enabled": False}
        store_key = f"followers:{spec['page_id']}"
        known_keys = self.seen.keys(store_key)
        # Keys are 'follower:<href>:'. An absolute href carries colons itself
        # ('https://...'), so splitting on ':' yielded 'https' and every
        # follower was reported as new on every run.
        known_hrefs = {
            k[len("follower:") : -1]
            for k in known_keys
            if k.startswith("follower:") and k.endswith(":")
        }
        self._take("page_read")
        res = await self.events.page_followers(
            str(spec["page_id"]), known=known_hrefs, limit=int(spec.get("limit", 60))
        )
        if not res["available"]:
            return {"enabled": True, "available": False, "reason": res.get("reason")}
        new = [f for f in res["followers"] if f["href"] not in known_hrefs]
        if not known_keys:
            # First run: only recent follows count as new, not the whole history.
            cutoff = (
                datetime.now().astimezone()
                - timedelta(days=int(spec.get("first_run_days", 60)))
            ).strftime("%Y-%m")
            new = [f for f in new if (f.get("followed_month") or "") >= cutoff]
        self.seen.remember(
            store_key, {f"follower:{f['href']}:" for f in res["followers"]}
        )
        return {
            "enabled": True,
            "available": True,
            "read": len(res["followers"]),
            "new_followers": new,
            "first_run": not known_keys,
        }

    async def event_scout(self) -> dict[str, Any]:
        """Weekly: events by keyword and organiser page; new ones since last cycle.

        Budget-aware: takes only as many queries as today's search budget
        leaves (minus a reserve) and continues the next day where it stopped;
        the cycle closes after the last query. Measured 2026-09-29: an
        all-or-nothing request of 15 failed after the fair scan had used 31 of
        40 searches.
        """
        spec = self.cfg.get("events") or {}
        if not spec.get("enabled", False):
            return {"enabled": False}
        state = self._state()
        scout = state.get("event_scout") or {}
        queries = [["k", k] for k in spec.get("keywords") or []] + [
            ["o", o] for o in spec.get("organisers") or []
        ]
        cursor = int(scout.get("cursor") or 0)
        last = scout.get("last_run")
        every = int(spec.get("every_days", 7))
        age = age_days(last)
        if cursor == 0 and age is not None and age < every:
            return {"enabled": True, "due": False, "last_run": last}
        if not 0 <= cursor < len(queries):
            cursor = 0
        left = self.pacer.state("search")["left"] - int(spec.get("search_reserve", 5))
        take = max(0, min(len(queries) - cursor, left))
        if take == 0:
            return {
                "enabled": True,
                "due": True,
                "deferred": True,
                "progress": f"{cursor}/{len(queries)}",
            }
        self._take("search", take)
        found: dict[str, dict[str, Any]] = dict(scout.get("pending") or {})
        for kind, value in queries[cursor : cursor + take]:
            events = await self._part(
                f"events:{value}",
                self.events.by_keyword(value)
                if kind == "k"
                else self.events.by_organiser(
                    value, include_past=bool(spec.get("include_past", False))
                ),
            )
            for ev in events or []:
                prev = found.get(ev["event_id"])
                if prev:
                    prev["found_by"] = sorted(set(prev["found_by"]) | {ev["found_by"]})
                else:
                    found[ev["event_id"]] = {**ev, "found_by": [ev["found_by"]]}
            await self.session.delay(random.uniform(3.0, 6.0))
        cursor += take
        if cursor < len(queries):
            scout.update(cursor=cursor, pending=found)
            state["event_scout"] = scout
            self._save_state(state)
            return {
                "enabled": True,
                "due": True,
                "deferred": True,
                "progress": f"{cursor}/{len(queries)}",
            }
        known = set(scout.get("known") or [])
        new = [ev for ev in found.values() if ev["event_id"] not in known]
        scout.update(
            known=sorted(known | set(found)),
            cursor=0,
            pending={},
            last_run=datetime.now().astimezone().isoformat(timespec="seconds"),
        )
        state["event_scout"] = scout
        self._save_state(state)
        return {
            "enabled": True,
            "due": True,
            "found": len(found),
            "new_events": new if known else [],
            "first_run": not known,
            "upcoming": [ev for ev in found.values() if not ev.get("past")],
            # Past events stay harvestable (attendee lists remain visible,
            # measured 2026-09-29); the hq planner takes them as sources.
            "past": [ev for ev in found.values() if ev.get("past")],
        }

    async def harvest(self) -> list[dict[str, Any]]:
        """Read attendee pages of the events the source planner chose.

        The external source planner decides WHICH event and
        WHICH pages; this part only reads them, within the search budget minus a
        reserve, and reports what it read. It keeps no per-event state of its
        own: the next start page is the planner's business, so a lost report
        re-reads a page instead of silently skipping one.
        """
        spec = self.cfg.get("harvest") or {}
        if not spec.get("enabled"):
            return []
        orders = list(spec.get("orders") or [])
        search = self.pacer.state("search")
        left = search["left"] - int(spec.get("search_reserve", 8))
        cap = min(int(spec.get("max_pages", 15)), max(0, left))
        why = (
            "monthly_search_limit"
            if search.get("month_limit_hit")
            else "search_budget_spent"
        )
        results: list[dict[str, Any]] = []
        # R9: the one piece of state harvest keeps -- which page of an event
        # was read empty last time. Like the event path (R7), an empty page is
        # a glitch as often as the end; only a second empty read of the same
        # page in a row closes the event. The planner owns everything else.
        state = self._state()
        empties: dict[str, int] = dict(state.get("harvest_empty") or {})
        empties_before = dict(empties)
        for order in orders:
            if cap <= 0:
                # Said, not swallowed: the report shows the budget as the reason.
                results.append(
                    {
                        "event_id": str(order.get("event_id") or ""),
                        "register_id": order.get("register_id"),
                        "deferred": why,
                    }
                )
                continue
            event_id = str(order.get("event_id") or "")
            if not re.fullmatch(r"\d{19}", event_id):
                results.append({"event_id": event_id, "error": "bad_event_id"})
                continue
            try:
                start = max(1, int(order.get("start_page") or 1))
                want = max(1, min(int(order.get("pages") or 1), cap))
            except (TypeError, ValueError):
                # One malformed order must not drop every other order of the run.
                results.append({"event_id": event_id, "error": "bad_order"})
                continue
            attendees: list[dict[str, Any]] = []
            page_no, last_read, complete = start, start - 1, False
            error: str | None = None
            stop_all = False
            empty_page: int | None = None
            try:
                total_pages = int(order.get("total_pages") or 0)
            except (TypeError, ValueError):
                total_pages = 0
            # One page per call, booked when it is read: a failure on page 3
            # keeps pages 1-2 (read and paid) instead of losing them.
            while page_no < start + want:
                try:
                    self._take("search", 1)
                except outreach.PaceExceeded:
                    # A limit the "left" figure did not show (burst, week):
                    # keep what was read, defer the rest of the run.
                    error, stop_all = "search_budget_spent", True
                    break
                cap -= 1
                try:
                    chunk = await self.actions.get_event_attendees(event_id, page_no, 1)
                except (Busy, LoginRequired):
                    raise
                except SearchLimitReached:
                    # Monthly limit: nothing more this month -- no event may be
                    # marked as harvested because of it, and the pacer now
                    # refuses searches for every tool until the reset.
                    self.pacer.record_limit_hit("search", tool="ext_daily")
                    error, stop_all = "monthly_search_limit", True
                    break
                except Exception as exc:  # one event must not stop the others
                    error = f"{type(exc).__name__}: {exc}"[:200]
                    break
                attendees += chunk["attendees"]
                last_read = page_no
                if chunk["complete"] or not chunk["next_page"]:
                    # No next page without complete is a stop, not the end
                    # (a repeated page): that event stays open for the next run.
                    complete = bool(chunk["complete"])
                    # R9: an empty page is not trusted as the end on the first
                    # read (unless the planner's count says it is the last
                    # page). The report then resumes at exactly this page.
                    if (
                        complete
                        and not chunk.get("attendees")
                        and not (total_pages and page_no >= total_pages)
                        and empties.get(event_id) != page_no
                    ):
                        complete = False
                        empty_page = page_no
                        last_read = page_no - 1
                    break
                if chunk["next_page"] <= page_no:
                    break  # no progress: never read and book the same page twice
                page_no = chunk["next_page"]
            row: dict[str, Any] = {
                "event_id": event_id,
                "register_id": order.get("register_id"),
                "mode": order.get("mode"),
                "start_page": start,
                "last_page": last_read,
                "complete": complete and not error,
                "attendees": [a for a in attendees if a.get("action") != "self"],
            }
            if empty_page is not None:
                row["empty_page"] = empty_page
                empties[event_id] = empty_page
            elif last_read >= start:
                empties.pop(event_id, None)
            limits = ("search_budget_spent", "monthly_search_limit")
            if error in limits and last_read < start and empty_page is None:
                row = {k: row[k] for k in ("event_id", "register_id")} | {
                    "deferred": error
                }
            elif error in limits:
                row["partial"] = error
            elif error:
                row["error"] = error
            results.append(row)
            if stop_all:
                cap = 0
        if empties != empties_before:
            state = self._state()
            if empties:
                state["harvest_empty"] = empties
            else:
                state.pop("harvest_empty", None)
            self._save_state(state)
        return results

    async def employer_lookup(self) -> list[dict[str, Any]]:
        """Work the lookup queue written by the report (AGENTS.md exception of
        2026-09-29). The report decided who may be looked up; this part only
        reads current employer and role, nothing else leaves the page."""
        spec = self.cfg.get("employer_lookup") or {}
        if not spec.get("enabled") or not spec.get("queue"):
            return []
        path = Path(spec["queue"])
        if not path.exists():
            return []
        queue = json.loads(path.read_text(encoding="utf-8")) or []
        # Defence in depth: the report already filters; the collector refuses
        # anything but the single permitted trigger all the same.
        queue = [
            e
            for e in queue
            if e.get("anlass") == "eigener Beitrag"
            and str(e.get("art") or "").startswith(("Reaktion", "Kommentar"))
        ]
        results = []
        for entry in queue[: int(spec.get("max_per_run", 30))]:
            try:
                self._take("profile_view")
            except outreach.PaceExceeded:
                break
            res = await self._part(
                f"lookup:{entry.get('profil_url')}",
                self.events.current_employer(entry.get("profil_url", "")),
            )
            if res is None:
                continue
            results.append(
                {
                    k: entry.get(k)
                    for k in ("name", "profil_url", "anlass", "art", "beitrag")
                }
                | {
                    "status": res.get("status"),
                    "employer": res.get("employer"),
                    "role": res.get("role"),
                }
            )
            await self.session.delay(random.uniform(6.0, 14.0))
        return results

    async def run(self) -> dict[str, Any]:
        started = datetime.now().astimezone().isoformat(timespec="seconds")
        report: dict[str, Any] = {"started_at": started}
        report["posts"] = await self._part("own_posts", self.own_posts()) or []
        report["radar"] = await self._part("radar", self.radar()) or {}
        report["radars"] = await self._part("radars", self.radars()) or []
        report["viewers"] = await self._part("viewers", self.viewers()) or {}
        report["followers"] = await self._part("followers", self.followers()) or {}
        report["events"] = await self._part("event_scout", self.event_scout()) or {}
        report["harvest"] = await self._part("harvest", self.harvest()) or []
        report["lookups"] = (
            await self._part("employer_lookup", self.employer_lookup()) or []
        )
        report["pace"] = self.pacer.summary()
        report["errors"] = self.errors
        report["finished_at"] = (
            datetime.now().astimezone().isoformat(timespec="seconds")
        )
        return report


async def _main(args: argparse.Namespace) -> int:
    from linkedin_mcp_server.drivers.browser import (
        close_browser,
        get_or_create_browser,
        set_headless,
    )
    from linkedin_mcp_server.linkedin import LinkedInExtractor

    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    out_path = Path(args.out)
    state_dir = Path(args.state_dir) if args.state_dir else state_home()
    status, code = "ok", EXIT_OK
    report: dict[str, Any] = {}
    set_headless(True)
    try:
        try:
            browser = await get_or_create_browser()
        except Exception as exc:
            if type(exc).__name__ == "BrowserBusyError":
                raise Busy(str(exc)) from exc
            if type(exc).__name__ == "AuthenticationError":
                raise LoginRequired(str(exc)) from exc
            raise
        try:
            collector = Collector(LinkedInExtractor(browser.page), config, state_dir)
            report = await collector.run()
        finally:
            await close_browser()
        if report.get("errors"):
            status, code = "partial", EXIT_FINDINGS
    except Busy as exc:
        status, code, report = "browser_busy", EXIT_BUSY, {"detail": str(exc)[:300]}
    except LoginRequired as exc:
        status, code, report = "login_required", EXIT_LOGIN, {"detail": str(exc)[:300]}
    except Exception as exc:
        logger.exception("collector failed")
        status, code, report = (
            "failed",
            EXIT_FAIL,
            {"detail": f"{type(exc).__name__}: {exc}"[:500]},
        )
    report = {"schema": "ext_daily.v1", "status": status, **report}
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(out_path)
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--config", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--state-dir")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
