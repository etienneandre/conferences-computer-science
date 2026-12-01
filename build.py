#!/usr/bin/env python3
"""
build.py — turn the TOML data tree into the static site.

    ./build.py                    # build everything into public/
    ./build.py --only icfem       # one conference, for a quick look
    ./build.py --serve            # build, then serve public/ on :8000
    ./build.py --clean            # remove public/ first

Run `check.py` before this: the generator assumes the data is valid and will
happily render nonsense that the validator would have caught.

The model is built in three passes, because pages need facts that live in other
files: an edition's CORE rank comes from the series, its previous edition comes
from a sibling file, and a joint edition points at another conference entirely.
Passes are:

    1. read      every TOML file into plain dicts
    2. resolve   cross-references, derived values, ordering
    3. render    one page per edition, one per conference
"""

from __future__ import annotations

import argparse
import hashlib
import math
import json
import re
import shutil
import statistics
import sys
import tomllib
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import calendars
import countries
from slugs import slugify, sort_key

try:
    from jinja2 import Environment, FileSystemLoader, StrictUndefined
    from markupsafe import Markup
except ImportError:
    sys.exit("error: Jinja2 is required — pip install jinja2")

HERE = Path(__file__).resolve().parent

# Anywhere on Earth: the last place on the planet where a given date is still
# running. A deadline of the 22nd expires at 12:00 UTC on the 23rd.
AOE = timezone(timedelta(hours=-12))

DEADLINE_KEYS = ("abstract", "paper", "notification", "camera_ready", "registration")

DEADLINE_LABELS = {
    "abstract": "Abstract registration",
    "paper": "Full paper",
    "notification": "Notification",
    "camera_ready": "Camera ready",
    "registration": "Registration",
}

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

# The first CORE round. Before it there were no ranks to know, so saying
# "unknown before <year>" would invent an absence.
CORE_FIRST_ROUND = 2008


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def load_toml(path: Path) -> dict:
    with path.open("rb") as fh:
        return tomllib.load(fh)


# The only subdivision flags Unicode recommends for general interchange, and so
# the only ones fonts actually draw. A tag sequence for Québec or Catalonia is
# well-formed and renders as nothing at all, which is worse than the national
# flag it would replace.
RGI_SUBDIVISIONS = {"GB-ENG", "GB-SCT", "GB-WLS"}

# What stands in the flag's place when an edition was held online. A globe
# rather than a laptop or a camera: the slot holds a country, and the honest
# answer for an online meeting is "no country", not "a computer". Defined once
# so it can be changed once; it is always rendered next to the word "Online",
# never on its own, like every other symbol on this site.
ONLINE_EMOJI = "\N{GLOBE WITH MERIDIANS}"


def flag_emoji(country: str | None, subdivision: str | None = None) -> str:
    """Derive a flag from an ISO code. Never store the emoji itself.

    Regional-indicator pairs cover countries (GB -> the Union flag). The
    constituent nations of the UK need a tag sequence instead, which is why
    `subdivision` exists — England, Scotland and Wales all sit under GB.

    Windows renders these as two boxed letters rather than a flag. That is a
    degradation, not a loss: the reader still sees the country.
    """
    if subdivision and subdivision.upper() not in RGI_SUBDIVISIONS:
        subdivision = None
    if subdivision:
        parts = subdivision.lower().replace("-", "")
        if len(parts) >= 4:
            return ("\U0001F3F4"
                    + "".join(chr(0xE0000 + ord(c)) for c in parts)
                    + "\U000E007F")
    if country and len(country) == 2 and country.isalpha():
        return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in country.upper())
    return ""


SUBDIVISION_NAMES = {"GB-ENG": "England", "GB-SCT": "Scotland", "GB-WLS": "Wales"}


def flag_label(country: str | None, subdivision: str | None = None) -> str:
    """The name behind a flag: "Sweden", or "Scotland" where the flag is one.

    Read from the same ISO code the emoji is derived from, so the two cannot
    drift apart — the point of not storing the emoji in the first place.
    """
    if subdivision and subdivision.upper() in RGI_SUBDIVISIONS:
        named = SUBDIVISION_NAMES.get(subdivision.upper())
        if named:
            return named
    return countries.name(country) or ""


def flag_mark(place) -> Markup:
    """A flag that says which country it is when the reader hovers it.

    One filter rather than the same markup copied into every template that
    draws a flag: an emoji nobody can read is a small puzzle, and 🇸🇪 only
    answers itself for people who already knew. `title` carries it for a
    mouse, `aria-label` for a screen reader, and `role="img"` stops the
    reader from spelling out the two regional-indicator letters.

    Takes a `Place`, a `Country` or the dict `Site.city()` returns, since all
    three reach templates and all three are asked for a flag.
    """
    if place is None:
        return Markup("")
    get = place.get if isinstance(place, dict) else lambda k: getattr(place, k, None)
    emoji = get("flag") or ""
    if not emoji:
        return Markup("")
    label = flag_label(get("country") or get("country_code") or get("code"),
                       get("subdivision"))
    if not label:
        # A flag we cannot name is still worth drawing; a tooltip repeating
        # the code would only say the same thing twice.
        return Markup(f'<span class="flag">{emoji}</span>')
    label = Markup.escape(label)
    return Markup(f'<span class="flag" title="{label}" role="img" '
                  f'aria-label="{label}">{emoji}</span>')


def fmt_date(value: date | None, with_year: bool = True) -> str:
    if not isinstance(value, date):
        return ""
    day = f"{value.day} {MONTHS[value.month - 1]}"
    return f"{day} {value.year}" if with_year else day


def fmt_range(start: date | None, end: date | None) -> str:
    """'17-20 Nov 2026', collapsing whatever the two dates share."""
    if not isinstance(start, date):
        return ""
    if not isinstance(end, date) or end == start:
        return fmt_date(start)
    if start.year == end.year and start.month == end.month:
        return f"{start.day}\u2013{end.day} {MONTHS[start.month - 1]} {start.year}"
    if start.year == end.year:
        return (f"{start.day} {MONTHS[start.month - 1]} \u2013 "
                f"{end.day} {MONTHS[end.month - 1]} {start.year}")
    return f"{fmt_date(start)} \u2013 {fmt_date(end)}"


def deadline_instant(value: date, tz_name: str | None) -> datetime:
    """The moment a deadline actually expires, as an instant in UTC.

    Deadlines are inclusive: the 22nd runs until the end of the 22nd. Without a
    declared zone we assume AoE, which is the latest reading and so never tells
    a reader a deadline has passed when it might not have.
    """
    end_of_day = datetime(value.year, value.month, value.day, 23, 59, 59)
    if tz_name and tz_name.upper() != "AOE":
        match = re.fullmatch(r"UTC([+-]\d{1,2})", tz_name.upper())
        if match:
            return end_of_day.replace(
                tzinfo=timezone(timedelta(hours=int(match.group(1))))).astimezone(timezone.utc)
        return end_of_day.replace(tzinfo=timezone.utc)
    return end_of_day.replace(tzinfo=AOE).astimezone(timezone.utc)


def relative_days(target: datetime, now: datetime) -> int:
    """Whole days from now until the deadline expires; negative once passed.

    Truncates towards zero, matching PHP's intdiv() in the front page. Using
    timedelta.days instead would floor towards minus infinity and report a
    deadline that closed 50 and a half days ago as 51 — and, worse, the static
    fallback and the live page would disagree by a day.
    """
    return int((target - now).total_seconds() / 86400)


def humanise(days: int) -> str:
    """Wording must match humanise() in the front page PHP, exactly.

    Past deadlines switch to years after twelve months: "closed 4251 days ago"
    is a number nobody can read, and the precision is meaningless once the
    conference is a decade gone.
    """
    if days < 0:
        n = abs(days)
        if n == 0:
            return "closed today"
        if n <= 365:
            return f"closed {n} day{'s' * (n != 1)} ago"
        years = round(n / 365.25)
        return "closed about a year ago" if years <= 1 else f"closed about {years} years ago"
    if days == 0:
        return "closes today"
    if days == 1:
        return "tomorrow"
    return f"in {days} days"


def step_for(days: int | None) -> str:
    """Five discrete urgency steps, deliberately not a continuous gradient."""
    if days is None or days < 0:
        return "past"
    if days <= 3:
        return "d0"
    if days <= 7:
        return "d1"
    if days <= 14:
        return "d2"
    if days <= 30:
        return "d3"
    return "d4"


def gauge_width(days: int | None) -> int:
    """Length of the 30-day gauge, as a percentage."""
    if days is None or days < 0:
        return 0
    return max(4, min(100, round(100 * days / 30)))


# --------------------------------------------------------------------------
# Model
# --------------------------------------------------------------------------

@dataclass
class Deadline:
    key: str
    label: str
    dates: list[date]
    tz: str | None
    round_name: str | None = None
    # `extensions` named this deadline: it moved, and the date it moved from
    # was never recorded. Kept apart from `extended`, which has both ends and
    # can therefore be measured.
    undated_extension: bool = False

    @property
    def effective(self) -> date:
        return self.dates[-1]

    @property
    def announced(self) -> date:
        return self.dates[0]

    @property
    def extended(self) -> bool:
        return len(self.dates) > 1

    @property
    def extension_days(self) -> int:
        return (self.dates[-1] - self.dates[0]).days if self.extended else 0

    @property
    def extended_unknown(self) -> bool:
        """Known to have moved, with nothing to measure the move against.

        A list of two or more dates already tells the story, so this is only
        ever true of a single-date deadline that `extensions` has named.
        """
        return self.undated_extension and not self.extended

    @property
    def steps(self) -> list[dict]:
        """Each extension as its own move, rather than one aggregate jump.

        A deadline pushed twice went 25 May → 1 June → 15 June; saying
        "extended by 21 days" throws away the two dates that were actually
        announced, which is what a reader recognises.
        """
        return [{"was": a, "now": b, "days": (b - a).days}
                for a, b in zip(self.dates, self.dates[1:])]

    # A time zone matters for what an author must upload by a cut-off, not for
    # when a committee happens to reply.
    TZ_RELEVANT = ("abstract", "paper", "camera_ready", "registration")

    @property
    def tz_shown(self) -> str:
        """Only ever shows a declared zone; the assumed one stays internal."""
        return self.tz or "" if self.key in self.TZ_RELEVANT else ""


@dataclass
class Edition:
    slug: str
    key: str
    year: int
    raw: dict
    conference: "Conference" = field(repr=False, default=None)
    deadlines: list[Deadline] = field(default_factory=list)
    previous: "Edition | None" = None
    following: "Edition | None" = None
    colocated: list["Edition"] = field(default_factory=list)
    # The edition this one took place inside — an umbrella event, or the
    # conference a workshop is affiliated to — and the editions inside this
    # one. Both are resolved in pass 2 from `event.part_of`, which is declared
    # on the inner edition only.
    inside: "Edition | None" = None
    members: list["Edition"] = field(default_factory=list)
    # When the file this came from was last edited. Used as DTSTAMP, so a
    # calendar entry only changes when its data does — not on every build.
    source_mtime: datetime | None = None

    @property
    def rebuttal_windows(self) -> list[tuple[str, date, date | None]]:
        """Rebuttal periods, one per round when there are rounds.

        A rebuttal belongs to a submission cycle, not to the reviewing model:
        with two rounds there are two rebuttals, at different dates. The fact
        that a conference *has* a rebuttal stays in [review]; when it happens
        lives here, beside the deadlines it follows.
        """
        submission = self.submission
        groups: list[tuple[str, dict]] = [("", submission)]
        for index, group in enumerate(submission.get("round", []) or []):
            groups.append((group.get("name") or f"Round {index + 1}", group))

        windows = []
        for name, group in groups:
            start = group.get("rebuttal_start")
            if isinstance(start, date):
                windows.append((name, start, group.get("rebuttal_end")))
        return windows

    @property
    def has_rebuttal(self) -> bool:
        return bool(self.review.get("rebuttal")) or bool(self.rebuttal_windows)

    @property
    def deadline_groups(self) -> list[tuple[str, list[Deadline]]]:
        """Deadlines grouped by round, in chronological order within each.

        Grouped here rather than in the template because Jinja's groupby sorts
        by the key, and an unnamed round has None for a name.
        """
        buckets: dict[str, list[Deadline]] = {}
        for d in self.deadlines:
            buckets.setdefault(d.round_name or "", []).append(d)
        ordered = sorted(buckets.items(),
                         key=lambda kv: min(d.effective for d in kv[1]))
        return [(name, sorted(items, key=lambda d: d.effective))
                for name, items in ordered]

    # -- identity --------------------------------------------------------
    @property
    def acronym(self) -> str:
        """Usually the series acronym and the year, but not always.

        CONFEST becomes CONFESTA in the years SETTA joins it. The name is a
        fact about that edition, not something derivable from its membership:
        deriving it would be wrong the first year they keep the roster and
        change the name, or the reverse.
        """
        own = (self.raw.get("acronym") or "").strip()
        return f"{own or self.conference.acronym} {self.key}"

    @property
    def url(self) -> str:
        return f"/{self.slug}/{self.key}/"

    @property
    def title(self) -> str:
        explicit = self.raw.get("title")
        if explicit:
            return explicit
        number = self.raw.get("edition")
        return f"{ordinal(number)} {self.conference.name}" if number else self.conference.name

    @property
    def website(self) -> str | None:
        return self.raw.get("url")

    @property
    def website_dead(self) -> bool:
        return bool(self.raw.get("url_dead"))

    @property
    def status(self) -> str | None:
        return self.raw.get("status")

    @property
    def listed(self) -> bool:
        return self.status is None or self.status == "announced"

    # -- event -----------------------------------------------------------
    @property
    def event(self) -> dict:
        return self.raw.get("event", {}) or {}

    @property
    def starts(self) -> date | None:
        return self.event.get("start")

    @property
    def held(self) -> str:
        span = fmt_range(self.starts, self.event.get("end"))
        return span or self.event.get("dates_text", "")

    @property
    def online(self) -> bool:
        return bool(self.event.get("online"))

    @property
    def hybrid(self) -> bool:
        """Held in a city *and* online, so both belong on the page.

        Mutually exclusive with `online`, which is the fully remote case: an
        edition nobody could attend in person has no flag to show.
        """
        return bool(self.event.get("hybrid")) and not self.online

    # -- submission ------------------------------------------------------
    @property
    def submission(self) -> dict:
        return self.raw.get("submission", {}) or {}

    @property
    def tz(self) -> str | None:
        return self.submission.get("tz")

    @property
    def paper(self) -> Deadline | None:
        """The deadline the list sorts on: the next upcoming, else the last past."""
        papers = [d for d in self.deadlines if d.key == "paper"]
        if not papers:
            return None
        today = date.today()
        upcoming = [d for d in papers if d.effective >= today]
        return min(upcoming, key=lambda d: d.effective) if upcoming else \
            max(papers, key=lambda d: d.effective)

    @property
    def current_round(self) -> str | None:
        """The round the sorting deadline belongs to, or None without rounds."""
        paper = self.paper
        return paper.round_name if paper else None

    def deadline(self, key: str) -> Deadline | None:
        """The relevant date for `key`, in the round that is actually open.

        With two rounds, round 1 having closed, the notification a reader wants
        is round 2's — not the earliest on file, which belongs to a cycle that
        has already ended.
        """
        found = [d for d in self.deadlines if d.key == key]
        if not found:
            return None

        current = self.current_round
        if current is not None:
            same_round = [d for d in found if d.round_name == current]
            if same_round:
                found = same_round

        today = date.today()
        upcoming = [d for d in found if d.effective >= today]
        if upcoming:
            return min(upcoming, key=lambda d: d.effective)
        return max(found, key=lambda d: d.effective)

    @property
    def has_rounds(self) -> bool:
        return bool(self.submission.get("round"))

    @property
    def extensions_known_undated(self) -> bool:
        """An extension happened and the date it moved from was never recorded.

        True for the bare `extensions = true` — something moved, nobody knows
        what — and for the array form, which names the deadlines it applies to.
        """
        value = self.submission.get("extensions")
        return value is True or bool(isinstance(value, list) and value)

    @property
    def extensions_named(self) -> set[str]:
        """Which deadlines `extensions = ["abstract", …]` is talking about.

        Empty when the edition says only `extensions = true`, which is a claim
        about the edition and not about any one deadline. Naming them says
        nothing about the deadlines left out: as everywhere else, silence is
        silence (§ 1.2).
        """
        value = self.submission.get("extensions")
        if not isinstance(value, list):
            return set()
        return {v for v in value if isinstance(v, str)}

    def extension_undated_for(self, key: str) -> bool:
        """Does the undated-extension claim cover *this* deadline?

        `extensions = true` is a claim about the edition and stands wherever
        the page shows a deadline, which is how it has always been read. The
        array form names its deadlines, and a claim about the abstract must
        not be repainted onto the paper line — which is the whole reason for
        naming them.
        """
        named = self.extensions_named
        return self.extensions_known_undated and (not named or key in named)

    @property
    def extensions_ruled_out(self) -> bool:
        return self.submission.get("extensions") is False

    # -- proceedings -----------------------------------------------------
    @property
    def proceedings(self) -> dict:
        return self.raw.get("proceedings", {}) or {}

    @property
    def dois(self) -> list[str]:
        """Proceedings DOIs. A list, because a volume can be split in two."""
        value = self.proceedings.get("doi")
        if isinstance(value, str):
            return [value]
        return [d for d in (value or []) if isinstance(d, str)]

    @property
    def proceedings_urls(self) -> list[str]:
        """Where the volume sits, for the many editions that have no DOI.

        A list for the same reason `doi` is one: a volume split in two has two
        landing pages. The DOI is still the better reference where there is
        one, because it survives a publisher reorganising its site — but
        plenty of proceedings have no DOI at all, and a working link is worth
        more than a field left blank out of tidiness.
        """
        value = self.proceedings.get("url")
        if isinstance(value, str):
            return [value] if value.strip() else []
        return [u for u in (value or []) if isinstance(u, str) and u.strip()]

    @property
    def post_proceedings(self) -> bool:
        return bool(self.proceedings.get("post"))

    # -- other -----------------------------------------------------------
    @property
    def review(self) -> dict:
        return self.raw.get("review", {}) or {}

    @property
    def ai(self) -> dict:
        """What the call says about generative AI, on both sides of the process.

        A fixed shape, because the templates run with StrictUndefined and
        these fields are absent on almost every edition: a bare `.get` chain
        would raise on every page rather than on the few that say something.

        Three stances, each tri-state. `stated` is a value the call gave,
        `silent` is `false` — the call was read and mentions nothing — and
        neither means nobody has read it. The distinction is the whole point:
        a share counted only over the calls that happen to discuss AI would
        measure which calls got typed up, not what the field does.
        """
        submission, review = self.submission, self.review

        def stance(table: dict, key: str) -> dict:
            value = table.get(key)
            return {"value": value if isinstance(value, str) else None,
                    "stated": isinstance(value, str),
                    "silent": value is False,
                    "recorded": key in table}

        writing = stance(submission, "ai")
        results = stance(submission, "ai_results")
        reviewing = stance(review, "ai")
        sides = (writing, results, reviewing)
        return {
            "writing": writing, "results": results, "reviewing": reviewing,
            "author_note": submission.get("ai_note") or "",
            "author_policy": submission.get("ai_policy") or "",
            "review_note": review.get("ai_note") or "",
            "review_policy": review.get("ai_policy") or "",
            "recorded": any(s["recorded"] for s in sides),
            "stated": any(s["stated"] for s in sides),
        }

    @property
    def stats(self) -> dict:
        return self.raw.get("stats", {}) or {}

    @property
    def rate(self) -> float | None:
        counts = self.counts
        if counts and counts[1]:
            return 100 * counts[0] / counts[1]
        explicit = self.stats.get("rate")
        return float(explicit) if isinstance(explicit, (int, float)) else None

    @property
    def tracks(self) -> list[dict]:
        """Per-category figures, each with its own rate."""
        result = []
        for track in self.stats.get("track", []) or []:
            accepted, submitted = track.get("accepted"), track.get("submitted")
            if not (isinstance(accepted, int) and isinstance(submitted, int) and submitted):
                continue
            result.append({
                "name": track.get("name") or "unnamed",
                "accepted": accepted,
                "submitted": submitted,
                "rate": 100 * accepted / submitted,
            })
        return result

    @property
    def cfps(self) -> list[dict]:
        """Calls for this edition, newest first.

        Order in the file is the publication order — the collected files carry
        no dates, so nothing else can tell an extension from the call it
        replaced. Dated entries sort by date; undated ones keep their position.
        """
        items = list(self.raw.get("cfp", []) or [])
        dated = [c for c in items if isinstance(c.get("retrieved"), date)]
        if len(dated) == len(items) and items:
            return sorted(items, key=lambda c: c["retrieved"], reverse=True)
        return list(reversed(items))

    @property
    def cfp_readable(self) -> list[dict]:
        """The ones worth showing as text: calls for papers in a text format."""
        return [c for c in self.cfps
                if not c.get("kind")
                and str(c.get("file", "")).rsplit(".", 1)[-1].lower() in ("txt", "md", "text")]

    @property
    def cfp_attachments(self) -> list[dict]:
        readable = {id(c) for c in self.cfp_readable}
        return [c for c in self.cfps if id(c) not in readable]

    @property
    def extra(self) -> dict:
        return self.raw.get("extra", {}) or {}

    # -- gender balance --------------------------------------------------
    @property
    def gender(self) -> dict:
        return self.review.get("gender", {}) or {}

    @staticmethod
    def _heads(counts: dict | None) -> tuple[int, int, int]:
        counts = counts or {}
        return (int(counts.get("women") or 0),
                int(counts.get("men") or 0),
                int(counts.get("other") or 0))

    @staticmethod
    def _phrase(women: int, men: int, other: int) -> str:
        """"1 man, 2 women" — alphabetical, and singular when it should be.

        Alphabetical order rather than any other: any deliberate ordering of
        the categories would be read as a ranking, and there is no reason to
        invite that reading.
        """
        parts = []
        for count, one, many in ((men, "man", "men"),
                                 (other, "other", "others"),
                                 (women, "woman", "women")):
            if count or (count == 0 and one != "other"):
                parts.append(f"{count} {one if count == 1 else many}")
        return ", ".join(parts)

    @property
    def people(self) -> dict:
        """Who chaired, and who was invited to speak, by name.

        A fixed shape, because the templates run with StrictUndefined and
        these are absent on most editions.

        The names are not decoration beside the counts. This site publishes
        a claim about who was chosen to lead an edition — it will say an
        edition was led by men only, prominently — and a figure with nobody
        behind it cannot be checked by the reader it is addressed to. The
        counts remain the claim; these are its evidence, and `make check`
        holds the two to the same number.
        """
        def named(key: str) -> list[str]:
            value = self.review.get(key)
            if not isinstance(value, list):
                return []
            return [name.strip() for name in value
                    if isinstance(name, str) and name.strip()]

        chairs, speakers = named("chairs"), named("speakers")
        return {"chairs": chairs, "speakers": speakers,
                "any": bool(chairs or speakers)}

    @property
    def gender_counts(self) -> dict | None:
        """Chairs and invited speakers, counted. None when nothing is recorded.

        The programme committee is deliberately excluded: the claim the site
        makes is about who was *chosen to lead* an edition, and a large mixed
        committee should not offset an all-male set of chairs and speakers.
        Committee figures are recorded and shown, but never enter the verdict.
        """
        gender = self.gender
        if not any(k in gender for k in ("chairs", "speakers")):
            return None

        cw, cm, co = self._heads(gender.get("chairs"))
        sw, sm, so = self._heads(gender.get("speakers"))
        women, men, other = cw + sw, cm + sm, co + so
        if women + men + other == 0:
            return None

        return {
            "chairs": {"women": cw, "men": cm, "other": co, "total": cw + cm + co,
                       "phrase": self._phrase(cw, cm, co)},
            "speakers": {"women": sw, "men": sm, "other": so, "total": sw + sm + so,
                         "phrase": self._phrase(sw, sm, so)},
            "women": women, "men": men, "other": other,
            "total": women + men + other,
        }

    @property
    def committee_counts(self) -> dict | None:
        women, men, other = self._heads(self.gender.get("committee"))
        total = women + men + other
        if total == 0:
            return None
        return {"women": women, "men": men, "other": other, "total": total,
                "share": round(100 * women / total),
                "phrase": self._phrase(women, men, other)}

    @property
    def gender_balance(self) -> str | None:
        """Derived from the counts when they exist, else the recorded value.

        The rule, stated so it can be checked: an edition counts as male-only
        when at least one chair or invited speaker is recorded, and none of
        them is a woman or a person of another gender.
        """
        counts = self.gender_counts
        if counts is None:
            return self.review.get("gender_balance")
        if counts["women"] == 0 and counts["other"] == 0:
            return "male-only"
        if counts["men"] == 0 and counts["other"] == 0:
            return "women-only"
        return "mixed"

    @property
    def core_rank(self) -> str | None:
        return self.conference.rank_for(self.year)

    # -- flattened accessors, so templates never reach into raw dicts ----
    @property
    def is_latest(self) -> bool:
        """The most recent edition of its series that we know about."""
        return self.following is None

    @property
    def city_name(self) -> str | None:
        return self.event.get("city")

    @property
    def venue(self) -> str | None:
        """The building, when it is recorded: a university, a congress centre.

        Finer grained than the city and not always known, so it is shown only
        where there is room for it — the Where panel on an edition page — and
        never in a list.
        """
        return (self.event.get("venue") or "").strip() or None

    @property
    def format(self) -> str | None:
        return self.submission.get("format")

    @property
    def counts(self) -> tuple[int, int] | None:
        """Accepted and submitted overall.

        Falls back to the sum of the tracks when no global figure is recorded:
        a conference that publishes only per-track numbers still has an overall
        rate, and leaving it out made those editions vanish from every chart.
        """
        accepted, submitted = self.stats.get("accepted"), self.stats.get("submitted")
        if isinstance(accepted, int) and isinstance(submitted, int):
            return accepted, submitted

        tracks = self.tracks
        if tracks:
            return (sum(t["accepted"] for t in tracks),
                    sum(t["submitted"] for t in tracks))
        return None

    @property
    def counts_are_summed(self) -> bool:
        """True when the overall figure was added up rather than published."""
        return ("accepted" not in self.stats or "submitted" not in self.stats) \
               and bool(self.tracks)

    @property
    def editors(self) -> list[str]:
        """Who edited the proceedings volume, in the order it prints them.

        A bibliographic field, not a roster: these names are on the cover of a
        published book and are how the volume is cited. That is what keeps it
        clear of § 9, which rules out naming committees — and it is also why
        nothing here feeds the gender statistics, which count chairs and
        invited speakers only, by a criterion the About page states.
        """
        return editor_names(self.proceedings)

    @property
    def special_issues(self) -> list[dict]:
        """Special issues that actually came out, one entry each.

        `extra.journal` announces one in prose; this records what appeared.
        The two are kept apart on purpose: an edition can announce two issues
        and publish one, and an announcement that never materialised is itself
        worth being able to see.

        An array because several is normal — a joint edition often produces
        one issue per constituent — and because an edition's issues can land
        in different journals years apart.
        """
        raw = self.raw.get("special_issue")
        if not isinstance(raw, list):
            return []
        issues = []
        for entry in raw:
            if not isinstance(entry, dict) or not entry.get("journal"):
                continue
            # A fixed shape, so the template asks `si.doi` rather than
            # `si.get('doi')` under StrictUndefined. Every optional field is
            # present and falsy when the data does not have it.
            issues.append({
                "journal": entry["journal"],
                "publisher": entry.get("publisher"),
                "title": entry.get("title"),
                "year": entry.get("year"),
                "papers": entry.get("papers"),
                "doi": entry.get("doi"),
                "url": entry.get("url"),
                "note": entry.get("note"),
                "editors": editor_names(entry),
                "where": special_issue_where(entry),
            })
        return issues

    @property
    def special_issue_none(self) -> bool:
        """`special_issue = false`: somebody checked, and there was none.

        Distinct from no key at all, which is the usual "nobody has looked".
        """
        return self.raw.get("special_issue") is False

    @property
    def colocated_refs(self) -> list[str]:
        refs = self.event.get("colocated_with") or []
        return [r for r in refs if isinstance(r, str)]

    @property
    def part_of_ref(self) -> str | None:
        """`slug/key` of the edition this one took place inside, if any.

        One target, not a list: a workshop belongs to one conference, and an
        edition sits under one umbrella. Nesting is what covers the rest —
        CAV 2014 inside FLoC 2014 inside the Summer of Logic — and it is
        resolved by following this one step at a time.
        """
        ref = self.event.get("part_of")
        return ref if isinstance(ref, str) and ref.strip() else None

    @property
    def declared_role(self) -> str | None:
        role = (self.event.get("part_of_role") or "").strip()
        return role or None

    @property
    def role(self) -> str:
        """What this edition is, inside the one that contains it.

        Declared if it says so; otherwise inferred from the container. A
        series marked as an umbrella says what its members are — ETAPS has
        constituents, FLoC hosts independent conferences. Anything inside an
        ordinary conference is a workshop, which is what it almost always is.
        """
        if self.declared_role:
            return self.declared_role
        # Being a workshop is a property of the series, not of one year of it:
        # VORTEX is a workshop at ETAPS and a workshop anywhere else. Declared
        # once on the series, it needs saying in no edition file.
        if self.conference.is_workshop:
            return "workshop"
        if self.inside is not None:
            return self.inside.conference.umbrella or "workshop"
        return "workshop"

    @property
    def chain(self) -> list["Edition"]:
        """The containers above this edition, innermost first.

        Bounded rather than recursive: a cycle is reported by check.py, but
        the generator must not hang on data that reaches it anyway.
        """
        out: list[Edition] = []
        current, seen = self.inside, {id(self)}
        while current is not None and id(current) not in seen and len(out) < 8:
            out.append(current)
            seen.add(id(current))
            current = current.inside
        return out

    @property
    def siblings(self) -> list["Edition"]:
        """The other editions under the same container, if any."""
        if self.inside is None:
            return []
        return [e for e in self.inside.members if e is not self]

    @property
    def members_by_role(self) -> list[tuple[str, list["Edition"]]]:
        """Members grouped for display, in a deliberate order.

        Constituents first — they are what the umbrella is — then conferences
        merely hosted this year, then workshops, which are the long tail.
        """
        order = ("constituent", "hosted", "workshop")
        groups: dict[str, list[Edition]] = {}
        for member in self.members:
            groups.setdefault(member.role, []).append(member)
        for bucket in groups.values():
            bucket.sort(key=lambda e: sort_key(e.conference.acronym))
        known = [(role, groups.pop(role)) for role in order if role in groups]
        return known + sorted(groups.items())

    @property
    def joint_target(self) -> tuple[str, str] | None:
        ref = self.raw.get("joint_with")
        if isinstance(ref, str) and "/" in ref:
            slug, _, key = ref.partition("/")
            return slug, key
        return None


@dataclass
class Conference:
    slug: str
    raw: dict
    editions: list[Edition] = field(default_factory=list)
    successors: list["Conference"] = field(default_factory=list)
    predecessors: list["Conference"] = field(default_factory=list)

    @property
    def acronym(self) -> str:
        return self.raw["acronym"]

    @property
    def name(self) -> str:
        return self.raw["name"]

    @property
    def is_workshop(self) -> bool:
        """A workshop series rather than a conference.

        Absent means a conference, in the usual tri-state way. It decides how
        the series is described wherever it appears inside something else —
        and it is a fact about the series, so it is recorded once rather than
        on every edition.
        """
        return bool(self.raw.get("workshop"))

    @property
    def umbrella(self) -> str | None:
        """What this series' members are, when it is an umbrella at all.

        `constituent` for ETAPS, whose conferences have no life outside it;
        `hosted` for FLoC, where independent annual conferences meet together
        every few years. Absent for an ordinary conference — which can still
        contain things, but those are workshops.
        """
        return (self.raw.get("umbrella") or "").strip() or None

    @property
    def url(self) -> str:
        return f"/{self.slug}/"

    @property
    def homepage(self) -> str | None:
        """The series portal, as distinct from any one edition's site.

        In the schema since the first version and read by nothing until now.
        It matters most for an umbrella: a member's site answers questions
        about the member, and nothing at all about ETAPS.
        """
        return (self.raw.get("homepage") or "").strip() or None

    @property
    def links(self) -> dict:
        return self.raw.get("links", {}) or {}

    @property
    def core_id(self) -> str | None:
        return (self.raw.get("core", {}) or {}).get("id")

    @property
    def core_history(self) -> list[dict]:
        core = self.raw.get("core", {}) or {}
        history = core.get("history")
        if history:
            return sorted(history, key=lambda h: h["from"])
        if "rank" in core:
            return [{"from": min((e.year for e in self.editions), default=0),
                     "rank": core["rank"], "assumed": True}]
        return []

    def rank_for(self, year: int) -> str | None:
        """Unknown before the first recorded entry — not 'absent'."""
        applicable = [h for h in self.core_history if h["from"] <= year]
        return applicable[-1]["rank"] if applicable else None

    @property
    def rank_predates_core(self) -> bool:
        """True when our earliest recorded rank goes back to the first round."""
        history = self.core_history
        return bool(history) and history[0]["from"] <= CORE_FIRST_ROUND

    @property
    def current_rank(self) -> str | None:
        history = self.core_history
        return history[-1]["rank"] if history else None

    @property
    def frequency(self) -> str | None:
        return self.raw.get("frequency")

    @property
    def scope(self) -> str | None:
        return self.raw.get("scope")

    @property
    def languages(self) -> list:
        return self.raw.get("languages", []) or []

    @property
    def core_national_of(self) -> str | None:
        return (self.raw.get("core", {}) or {}).get("national_of")

    @property
    def aliases(self) -> list:
        return self.raw.get("aliases", []) or []

    @property
    def first_year(self) -> int | None:
        return min((e.year for e in self.editions), default=None)

    @property
    def last_year(self) -> int | None:
        return max((e.year for e in self.editions), default=None)

    @property
    def defunct(self):
        return self.raw.get("defunct")

    @property
    def one_off(self) -> bool:
        return bool(self.raw.get("one_off"))

    @property
    def complete_since(self) -> int | None:
        return self.raw.get("complete_since")

    @property
    def legacy(self) -> dict:
        return self.raw.get("legacy", {}) or {}

    @property
    def listed_editions(self) -> list[Edition]:
        return sorted(self.editions, key=lambda e: e.year, reverse=True)

    @property
    def lead_times(self) -> dict | None:
        """How long the wait is, measured rather than promised.

        Two gaps: deadline to notification, and notification to the event.
        Both are facts an author needs before choosing where to send a paper,
        and neither is published anywhere as a number — you are expected to
        work it out from four dates on a website that will be gone next year.

        The median, not the mean: one edition that slipped by two months
        would otherwise move the figure more than it should, and the range is
        given beside it so the spread is visible rather than smoothed away.

        None below two editions. A single year is on its own page already.
        """
        def summarise(gaps: list[int]) -> dict | None:
            if len(gaps) < 2:
                return None
            return {"median": int(statistics.median(gaps)),
                    "low": min(gaps), "high": max(gaps), "editions": len(gaps)}

        decide, wait = [], []
        for edition in self.editions:
            paper = edition.deadline("paper")
            notice = edition.deadline("notification")
            if paper and notice and notice.effective >= paper.effective:
                decide.append((notice.effective - paper.effective).days)
            if notice and edition.starts and edition.starts >= notice.effective:
                wait.append((edition.starts - notice.effective).days)

        verdict, event = summarise(decide), summarise(wait)
        if verdict is None and event is None:
            return None
        return {"decision": verdict, "event": event}

    @property
    def deadline_season(self) -> dict | None:
        """When in the year this conference closes, from its recent record.

        Only the last six editions with a paper deadline: a series that has
        drifted from June to September over twenty years is not well
        described by "between June and September", and the recent window is
        the one worth acting on.

        Dates are compared on the circle of the year, not on the number of
        days since January: a conference closing on 28 December one year and
        3 January the next spans six days, and naive arithmetic calls it 360.

        `settled` is false when the window is wider than two months, which is
        the honest answer for a conference whose deadline really does move —
        better than a range so wide it predicts nothing.
        """
        REFERENCE = 2001          # a non-leap year, so 29 February cannot appear
        recent = []
        for edition in sorted(self.editions, key=lambda e: e.year, reverse=True):
            paper = edition.deadline("paper")
            if paper:
                recent.append((edition.year, paper.effective))
            if len(recent) == 6:
                break
        if len(recent) < 3:
            return None

        days = [d.timetuple().tm_yday for _, d in recent]
        # Unwrap across New Year: anything in the first half of the year, when
        # the set also reaches into the last quarter, belongs to the next lap.
        if max(days) - min(days) > 182:
            days = [d + 365 if d < 182 else d for d in days]
        low, high = min(days), max(days)

        def label(day: int) -> str:
            return fmt_date(date(REFERENCE, 1, 1) + timedelta(days=(day - 1) % 365),
                            with_year=False)

        return {
            "from": label(low), "to": label(high),
            "spread": high - low,
            # The raw day numbers too, for the front-page timeline, which has
            # to place this window on an axis rather than print it. Kept on
            # the circle of the year: `high` may exceed 365 after unwrapping.
            "low": low, "high": high,
            "settled": high - low <= 62,
            "editions": len(recent),
            "first_year": min(y for y, _ in recent),
            "last_year": max(y for y, _ in recent),
            # True when no deadline on file is still ahead — the case where
            # this window is all a reader has to go on.
            "nothing_announced": not any(
                paper.effective >= date.today()
                for paper in (e.deadline("paper") for e in self.editions)
                if paper is not None),
        }

    @property
    def volume_editions(self) -> list[Edition]:
        """Editions with a submission count, most recent first."""
        return [e for e in sorted(self.editions, key=lambda e: e.year, reverse=True)
                if isinstance(e.stats.get("submitted"), int)
                or (e.counts and e.counts[1])]

    @property
    def gender_history(self) -> dict | None:
        """Who led each edition, counted, and pooled across the series.

        Only counts. `gender_balance = "mixed"` on its own is a verdict with
        no arithmetic behind it, and averaging verdicts would invent a
        precision the data does not have — so an edition that records only
        the word is left out of both the chart and the total.

        Chairs and invited speakers are pooled, as they are on an edition
        page: the claim is about who was chosen to lead. The programme
        committee is a different population — tens of people rather than a
        handful — and is reported beside, never added in, because a large
        mixed committee must not be able to offset an all-male platform.

        The total is people-weighted: every chair and speaker counts once,
        so a year with eight of them weighs more than a year with two. The
        alternative, averaging each year's share, would let a single edition
        with two chairs move the figure as much as one with ten. The caption
        says which of the two the reader is looking at.

        None below two editions: a single year is already on its own page,
        and a trend drawn through one point is not a trend.
        """
        def pooled(rows: list[dict]) -> dict:
            women = sum(r["women"] for r in rows)
            men = sum(r["men"] for r in rows)
            other = sum(r["other"] for r in rows)
            total = women + men + other
            return {"women": women, "men": men, "other": other, "total": total,
                    "share": round(100 * (women + other) / total) if total else 0,
                    "editions": len(rows)}

        leaders, committee = [], []
        # Most recent first, as the acceptance rates are: the question a
        # reader brings to this chart is "where is it now", and the answer
        # should not be at the bottom.
        for edition in sorted(self.editions, key=lambda e: e.year, reverse=True):
            counts = edition.gender_counts
            if counts:
                leaders.append({"year": edition.year, "url": edition.url,
                                "women": counts["women"], "men": counts["men"],
                                "other": counts["other"], "total": counts["total"],
                                "chairs": counts["chairs"], "speakers": counts["speakers"]})
            seats = edition.committee_counts
            if seats:
                committee.append({"year": edition.year, "url": edition.url,
                                  "women": seats["women"], "men": seats["men"],
                                  "other": seats["other"], "total": seats["total"]})

        if len(leaders) < 2 and len(committee) < 2:
            return None
        return {
            "years": leaders if len(leaders) >= 2 else [],
            "total": pooled(leaders) if len(leaders) >= 2 else None,
            "committee_years": committee if len(committee) >= 2 else [],
            "committee_total": pooled(committee) if len(committee) >= 2 else None,
            # Editions that say "mixed" and nothing more: counted, so the
            # caption can say how much of the series the figures cover.
            "unquantified": sum(1 for e in self.editions
                                if e.gender_counts is None
                                and e.review.get("gender_balance")),
            # Whether anyone in this series is recorded as of another gender.
            # When nobody is, the key says so by saying nothing: a legend
            # entry for a category with no members is noise, not inclusion.
            "has_other": any(r["other"] for r in leaders + committee),
        }

    @property
    def membership_grid(self) -> dict:
        """Who was in this umbrella, year by year.

        The question somebody actually has about ETAPS is not "who is in it"
        but "when did FoSSaCS join, and when did CC leave". A roster for the
        current year cannot answer that; a grid can, and it is derived
        entirely from the `part_of` lines on the member editions, so it cannot
        disagree with them.

        Years run oldest first, which is how a timeline reads.
        """
        years = sorted({e.year for e in self.editions if e.members})
        if not years:
            return {"years": [], "rows": []}

        seen: dict[str, dict] = {}
        for edition in self.editions:
            for member in edition.members:
                row = seen.setdefault(member.slug, {
                    "conference": member.conference,
                    "role": member.role,
                    "years": {},
                })
                row["years"][edition.year] = member

        rows = sorted(
            seen.values(),
            key=lambda r: (("constituent", "hosted", "workshop").index(r["role"])
                           if r["role"] in ("constituent", "hosted", "workshop") else 9,
                           min(r["years"]), sort_key(r["conference"].acronym)))
        for row in rows:
            row["first"] = min(row["years"])
            row["last"] = max(row["years"])
            # An empty year is one of two quite different things, and the grid
            # used to draw them alike. Either the member met that year and not
            # here — a real absence, and the member's own edition file says so
            # and where it was — or no edition of it is recorded at all, which
            # asserts nothing: coverage of the member series may simply not go
            # back that far. § 1.2, applied to a hole in a table.
            row["elsewhere"] = elsewhere = {}
            for year in years:
                if year in row["years"]:
                    continue
                for other in row["conference"].editions:
                    if other.year != year:
                        continue
                    container = other.inside
                    if container is not None and container.conference is self:
                        continue
                    note = f"{other.acronym} met"
                    if container is not None:
                        note += f" inside {container.acronym}"
                    if other.city_name:
                        note += f" in {other.city_name}"
                    elsewhere[year] = {"edition": other, "note": note + ", not here"}
                    break
        return {"years": years, "rows": rows}

    @property
    def homes(self) -> list[dict]:
        """The umbrellas this series has met under, with the span.

        For TACAS this is the whole story of the series; for CAV it is an
        occasional episode. Either way it belongs on the conference page, and
        it is derived rather than declared.
        """
        found: dict[str, dict] = {}
        for edition in self.editions:
            container = edition.inside
            if container is None:
                continue
            entry = found.setdefault(container.slug, {
                "conference": container.conference,
                "role": edition.role,
                "years": [],
            })
            entry["years"].append(edition.year)
        for entry in found.values():
            entry["first"], entry["last"] = min(entry["years"]), max(entry["years"])
            entry["count"] = len(entry["years"])
        return sorted(found.values(), key=lambda e: (-e["count"], e["first"]))

    @property
    def rated_editions(self) -> list[Edition]:
        return [e for e in sorted(self.editions, key=lambda e: e.year, reverse=True)
                if e.rate is not None]

    @property
    def cadence(self) -> int | None:
        """Years between editions, when the recent record is unanimous.

        Derived rather than declared. `frequency` is prose for a reader —
        "Every two years." — and parsing English to decide where a marker
        goes would be fragile, besides putting the same fact in two places
        that can disagree. The years are already here and cannot drift.

        Unanimous or nothing: a series whose recent gaps run 1, 1, 2, 1 has
        either skipped a year or changed its mind, and either way its next
        year is not something to assert. Years recorded as `no-edition` or
        `cancelled` are not editions and do not count as a gap of their own.
        """
        years = sorted({e.year for e in self.editions if e.year
                        and e.status not in ("no-edition", "cancelled")})
        if len(years) < 3:
            return None
        recent = years[-6:]
        gaps = {later - earlier for earlier, later in zip(recent, recent[1:])}
        if len(gaps) != 1:
            return None
        gap = gaps.pop()
        # Beyond five years the next edition is too far off to be worth
        # asserting from a handful of past ones.
        return gap if 1 <= gap <= 5 else None

    @property
    def next_edition_year(self) -> int | None:
        """The year the next edition would fall in, if the habit holds."""
        cadence = self.cadence
        if not cadence:
            return None
        years = [e.year for e in self.editions if e.year
                 and e.status not in ("no-edition", "cancelled")]
        return max(years) + cadence if years else None

    @property
    def missing_years(self) -> list[int]:
        """Years with no file, inside the range we claim to cover."""
        if not self.complete_since or not self.editions:
            return []
        present = {e.year for e in self.editions}
        latest = max(present)
        return [y for y in range(self.complete_since, latest + 1) if y not in present]

    @property
    def extension_summary(self) -> dict:
        """What an author actually wants to know: does this one extend?

        Three buckets, not two. A single-date deadline list means no earlier
        date was recorded — which is not the same as knowing there was no
        extension. Counting those as firm would inflate the denominator and
        make the conference look more reliable than the data supports; only
        `extensions = false` says so.
        """
        extended = firm = unknown = 0
        spans: list[int] = []

        for edition in self.editions:
            paper = edition.deadline("paper")
            if paper and paper.extended:
                extended += 1
                spans.append(paper.extension_days)
            elif edition.extension_undated_for("paper"):
                extended += 1
            elif edition.extensions_ruled_out:
                firm += 1
            elif paper:
                unknown += 1

        known = extended + firm
        if spans:
            low, high = min(spans), max(spans)
            typical = f"{low} days" if low == high else f"{low}\u2013{high} days"
        else:
            typical = None

        return {
            "extended": extended,
            "firm": firm,
            "unknown": unknown,
            "known": known,
            "typical": typical,
            # Only worth a separate line when the extensions were not all the
            # same length; otherwise it just repeats `typical`.
            "varied": bool(spans) and min(spans) != max(spans),
            "longest": max(spans) if spans else None,
        }


def ordinal(n: int | None) -> str:
    if not isinstance(n, int):
        return ""
    if 10 <= n % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


@dataclass
class Place:
    """A city in the gazetteer, with the editions that met there.

    Built from cities.toml and never stored: the file is a gazetteer, not a
    model, and nothing here is written back to it.
    """
    key: str
    slug: str
    raw: dict
    editions: list[Edition] = field(default_factory=list)

    @property
    def url(self) -> str:
        return f"/city/{self.slug}/"

    @property
    def display(self) -> str:
        return self.raw.get("display") or self.key.split(",")[0].strip()

    @property
    def native(self) -> str | None:
        """The name in the language of the place, when it is worth saying.

        Worth saying means different from the English name: recording
        `native = "Paris"` under "Paris, France" would print the same word
        twice, so it is dropped here rather than having to be left out of the
        data.
        """
        value = (self.raw.get("native") or "").strip()
        return value if value and value != self.display else None

    @property
    def native_lang(self) -> str | None:
        return (self.raw.get("native_lang") or "").strip() or None

    @property
    def country_code(self) -> str | None:
        return self.raw.get("country")

    @property
    def subdivision(self) -> str | None:
        return self.raw.get("subdivision")

    @property
    def flag(self) -> str:
        return flag_emoji(self.country_code, self.subdivision)

    @property
    def lat(self):
        return self.raw.get("lat")

    @property
    def lon(self):
        return self.raw.get("lon")

    @property
    def located(self) -> bool:
        return self.lat is not None and self.lon is not None

    @property
    def listed_editions(self) -> list[Edition]:
        return sorted(self.editions, key=lambda e: (e.year, e.key), reverse=True)

    @property
    def conferences(self) -> list["Conference"]:
        """Distinct series that have met here, most visits first."""
        counts = Counter(e.slug for e in self.editions)
        by_slug = {e.slug: e.conference for e in self.editions}
        return [by_slug[slug] for slug, _ in
                sorted(counts.items(), key=lambda p: (-p[1], sort_key(by_slug[p[0]].acronym)))]

    def visits(self, conference: "Conference") -> int:
        return sum(1 for e in self.editions if e.slug == conference.slug)

    @property
    def first_year(self) -> int | None:
        return min((e.year for e in self.editions), default=None)

    @property
    def last_year(self) -> int | None:
        return max((e.year for e in self.editions), default=None)


@dataclass
class Country:
    """Cities grouped by ISO code, not by what the gazetteer key happens to say.

    Grouping on the code is what keeps "Oxford, England", "Oxford, UK" and
    "Egham, United Kingdom" on one page.
    """
    code: str
    name: str
    slug: str
    cities: list[Place] = field(default_factory=list)

    @property
    def url(self) -> str:
        return f"/country/{self.slug}/"

    @property
    def flag(self) -> str:
        return flag_emoji(self.code)

    @property
    def editions(self) -> list[Edition]:
        return [e for city in self.cities for e in city.editions]

    @property
    def listed_cities(self) -> list[Place]:
        return sorted(self.cities,
                      key=lambda c: (-len(c.editions), sort_key(c.display)))

    @property
    def conferences(self) -> list["Conference"]:
        editions = self.editions
        counts = Counter(e.slug for e in editions)
        by_slug = {e.slug: e.conference for e in editions}
        return [by_slug[slug] for slug, _ in
                sorted(counts.items(), key=lambda p: (-p[1], sort_key(by_slug[p[0]].acronym)))]

    @property
    def first_year(self) -> int | None:
        return min((e.year for e in self.editions), default=None)

    @property
    def last_year(self) -> int | None:
        return max((e.year for e in self.editions), default=None)


# --------------------------------------------------------------------------
# Site
# --------------------------------------------------------------------------

class Site:
    def __init__(self, config: dict, root: Path) -> None:
        self.config = config
        self.root = root
        self.data_dir = root / config["build"]["data"]
        self.out_dir = root / config["build"]["output"]

        self.enums = self._side("enums.toml")
        self.cities = self._side("cities.toml")
        self.publishers = self._side("publishers.toml")

        self.conferences: dict[str, Conference] = {}
        self.editions: list[Edition] = []
        self.places: dict[str, Place] = {}        # gazetteer key -> Place
        self.countries: dict[str, Country] = {}   # ISO code -> Country
        self.now = datetime.now(timezone.utc)
        self.warnings: list[str] = []
        self._baseline: dict | None = None

    def _side(self, name: str) -> dict:
        path = self.data_dir / name
        return load_toml(path) if path.exists() else {}

    def warn(self, message: str) -> None:
        self.warnings.append(message)

    # -- pass 1 ---------------------------------------------------------
    def read(self, only: str | None = None) -> None:
        for directory in sorted(p for p in self.data_dir.iterdir() if p.is_dir()):
            slug = directory.name
            if only and slug != only:
                continue
            conf_file = directory / "conference.toml"
            if not conf_file.exists():
                continue

            conference = Conference(slug=slug, raw=load_toml(conf_file))
            self.conferences[slug] = conference

            for path in sorted(directory.glob("*.toml")):
                if path.name == "conference.toml":
                    continue
                match = re.fullmatch(r"((?:19|20)\d{2})([a-z]?)\.toml", path.name)
                if not match:
                    continue
                key = match.group(1) + match.group(2)
                edition = Edition(slug=slug, key=key, year=int(match.group(1)),
                                  raw=load_toml(path), conference=conference)
                edition.source_mtime = datetime.fromtimestamp(
                    path.stat().st_mtime, tz=timezone.utc)
                conference.editions.append(edition)
                self.editions.append(edition)

    # -- pass 2 ---------------------------------------------------------
    def resolve(self) -> None:
        for conference in self.conferences.values():
            for other in conference.raw.get("predecessors", []) or []:
                parent = self.conferences.get(other)
                if parent:
                    conference.predecessors.append(parent)
                    parent.successors.append(conference)

            ordered = sorted(conference.editions, key=lambda e: e.year)
            for previous, following in zip(ordered, ordered[1:]):
                previous.following = following
                following.previous = previous

        for edition in self.editions:
            edition.deadlines = self._deadlines(edition)

        self._link_colocated()
        self._link_umbrellas()
        self._resolve_places()

    def _resolve_places(self) -> None:
        """Turn the gazetteer into pages, and group those pages by country.

        Only entries with an ISO country code become pages. The gazetteer also
        holds a few placeholders — "Virtual", "?", "none" — which record that a
        venue was asked about and found not to be a place; they have no
        country, and a page about them would say nothing.

        Slugs are derived, never stored, so renaming a key in cities.toml moves
        its page. Two keys that reduce to the same slug are almost always the
        same city spelled twice, which is worth saying out loud: the warning
        below has been the quickest way to find spelling variants in the
        gazetteer. The later key still gets a page, at a suffixed address, so a
        duplicate never silently swallows another city's editions.
        """
        taken: dict[str, str] = {}
        for key in sorted(self.cities):
            entry = self.cities[key] or {}
            if not entry.get("country"):
                continue
            slug = slugify(key)
            if not slug:
                self.warn(f"city {key!r} has no Latin letters to build an "
                          f"address from; give it a `display` that does")
                continue
            if slug in taken:
                self.warn(f"cities {taken[slug]!r} and {key!r} both reduce to "
                          f"/city/{slug}/ — the same place under two spellings?")
                suffix = 2
                while f"{slug}-{suffix}" in taken:
                    suffix += 1
                slug = f"{slug}-{suffix}"
            taken[slug] = key
            self.places[key] = Place(key=key, slug=slug, raw=entry)

        for edition in self.editions:
            place = self.places.get(edition.city_name)
            if place is not None:
                place.editions.append(edition)

        for place in self.places.values():
            code = place.country_code
            country = self.countries.get(code)
            if country is None:
                name = countries.name(code)
                if name is None:
                    self.warn(f"country code {code!r} (from {place.key!r}) is "
                              f"not in countries.py; no country page for it")
                    continue
                country = Country(code=code, name=name, slug=slugify(name))
                self.countries[code] = country
            country.cities.append(place)

    def _link_umbrellas(self) -> None:
        """Resolve `event.part_of`, and derive everything that follows.

        Declared on the inner edition only, for the same reason co-location is
        declared once: a roster kept on the umbrella has to be pruned in a
        file you are not editing, and membership changes — a conference
        leaving ETAPS, a new one joining — are precisely what goes stale that
        way. Here, leaving is the absence of a line.

        Siblinghood falls out for free: everything under one umbrella edition
        sits beside everything else under it, so four members need four
        declarations rather than six pairwise ones, and five need five rather
        than ten. It is kept separate from `colocated` all the same — under
        the same banner and merely next door are different facts, and a page
        that conflates them tells the reader less, not more.
        """
        by_key = {f"{e.slug}/{e.key}": e for e in self.editions}

        for edition in self.editions:
            ref = edition.part_of_ref
            if ref is None:
                continue
            target = by_key.get(ref)
            if target is None:
                self.warn(f"{edition.slug}/{edition.key}: part_of names "
                          f"{ref!r}, which does not exist")
                continue
            if target is edition:
                self.warn(f"{edition.slug}/{edition.key}: part of itself")
                continue
            edition.inside = target
            target.members.append(edition)

        # A cycle would make `chain` and every page that walks it meaningless.
        # Break it here, after reporting, so the rest of the build is sane.
        for edition in self.editions:
            seen, current = {id(edition)}, edition.inside
            while current is not None:
                if id(current) in seen:
                    self.warn(f"{edition.slug}/{edition.key}: part_of forms a "
                              f"loop through {current.slug}/{current.key}; "
                              f"the link has been dropped")
                    if edition.inside is not None:
                        edition.inside.members.remove(edition)
                        edition.inside = None
                    break
                seen.add(id(current))
                current = current.inside

    def _link_colocated(self) -> None:
        """Resolve `event.colocated_with`, and make the relation symmetric.

        Co-location is mutual, but declaring it twice invites the two halves to
        disagree. Declare it once, on either edition, and the other side is
        derived — so a page can never claim a partnership the partner denies.
        """
        by_key: dict[str, Edition] = {}
        for edition in self.editions:
            by_key[f"{edition.slug}/{edition.key}"] = edition

        for edition in self.editions:
            for ref in edition.colocated_refs:
                other = by_key.get(ref)
                if other is None:
                    self.warn(f"{edition.slug}/{edition.key}: colocated_with "
                              f"names {ref!r}, which does not exist")
                    continue
                if other is edition:
                    self.warn(f"{edition.slug}/{edition.key}: colocated with itself")
                    continue
                if other not in edition.colocated:
                    edition.colocated.append(other)
                if edition not in other.colocated:
                    other.colocated.append(edition)

        for edition in self.editions:
            edition.colocated.sort(key=lambda e: sort_key(e.acronym))

    @staticmethod
    def _deadlines(edition: Edition) -> list[Deadline]:
        submission = edition.submission
        tz = submission.get("tz")
        groups: list[tuple[str | None, dict]] = [(None, submission)]
        for index, group in enumerate(submission.get("round", []) or []):
            groups.append((group.get("name") or f"Round {index + 1}", group))

        # `extensions` sits at the [submission] level and is shared by every
        # round, like `tz` and `format`.
        named = edition.extensions_named

        found: list[Deadline] = []
        for name, group in groups:
            for key in DEADLINE_KEYS:
                dates = group.get(key)
                if isinstance(dates, list) and dates:
                    found.append(Deadline(key=key, label=DEADLINE_LABELS[key],
                                          dates=list(dates), tz=tz, round_name=name,
                                          undated_extension=key in named))
        return found

    # -- lookups used by templates --------------------------------------
    def city(self, name: str | None) -> dict:
        """Always returns the same shape, so templates can test one key."""
        if not name:
            return {"name": None, "display": "", "flag": ""}
        # Test membership, not truthiness: an entry that exists but holds no
        # keys yet is a city awaiting its coordinates, not a missing one.
        if name not in self.cities:
            self.warn(f"city not in cities.toml: {name}")
        entry = dict(self.cities.get(name) or {})
        entry.setdefault("display", name.split(",")[0].strip())
        entry["flag"] = flag_emoji(entry.get("country"), entry.get("subdivision"))
        entry["name"] = name

        # The place page, when this city has one. Added here rather than
        # through a second lookup so that every template already holding a
        # `place` dict can link to it without being changed.
        place = self.places.get(name)
        entry["url"] = place.url if place else None
        entry["native"] = place.native if place else None
        entry["native_lang"] = place.native_lang if place else None
        country = self.countries.get(entry.get("country")) if place else None
        entry["country_name"] = country.name if country else None
        entry["country_url"] = country.url if country else None
        return entry

    @property
    def gender_baseline(self) -> dict:
        """What the corpus actually does, pooled over every counted edition.

        The yardstick the conference pages compare against. Derived rather
        than quoted: a number from a paper would be about a different
        population and would age, whereas this one is an observation about
        the records on this site and moves as they grow.

        Returned empty below a floor — a rate drawn from four editions is
        not a rate, and a page comparing itself to it would be comparing
        itself to noise. The pages then simply say nothing.
        """
        if self._baseline is None:
            leaders = {"women": 0, "men": 0, "other": 0, "editions": 0}
            committee = dict(leaders)
            for edition in self.editions:
                counts = edition.gender_counts
                if counts:
                    for key in ("women", "men", "other"):
                        leaders[key] += counts[key]
                    leaders["editions"] += 1
                seats = edition.committee_counts
                if seats:
                    for key in ("women", "men", "other"):
                        committee[key] += seats[key]
                    committee["editions"] += 1

            def rate(block: dict) -> float | None:
                total = block["women"] + block["men"] + block["other"]
                if block["editions"] < 8 or total < 60:
                    return None
                return (block["women"] + block["other"]) / total

            self._baseline = {
                "leaders": rate(leaders), "committee": rate(committee),
                "leaders_people": leaders["women"] + leaders["men"] + leaders["other"],
                "leaders_editions": leaders["editions"],
                "committee_people": committee["women"] + committee["men"] + committee["other"],
                "committee_editions": committee["editions"],
            }
        return self._baseline

    def licence(self, key: str | None) -> dict:
        """Always the same shape, so templates can test one key.

        Including the unknown-key case. This used to return a dict without
        `openness`, and the template that reads it then died on an
        UndefinedError naming neither the licence nor the edition — a cryptic
        failure for a one-character typo. check.py catches an unknown key
        first, but the generator should not be the thing that punishes you for
        skipping it.
        """
        if not key:
            return {"label": None, "openness": "no"}
        found = (self.enums.get("license", {}) or {}).get(key)
        if not found:
            self.warn(f"licence {key!r} is not in enums.toml; shown as-is")
            return {"key": key, "label": key, "css": "", "openness": "no"}
        entry = dict(found)
        entry["key"] = key
        entry["openness"] = ("yes" if entry.get("open_license")
                             else "free" if entry.get("free_to_read") else "no")
        return entry

    def publisher(self, name: str | None) -> dict:
        """Always the same shape, so templates can test one key."""
        if not name:
            return {"name": None, "page": None}
        entry = dict(self.publishers.get(name, {}))
        if not entry:
            # Matched on letters and digits alone, so one alias covers every
            # way a name gets typed: "IEEE Xplore", "IEEE-Xplore" and
            # "IEEE eXplore" all find the same entry without three lines in
            # publishers.toml. Spacing, case and punctuation carry no meaning
            # in a publisher's name, and treating them as if they did is what
            # produced four rows for one publisher.
            wanted = publisher_key(name)
            for canonical, value in self.publishers.items():
                if wanted == publisher_key(canonical) or wanted in {
                        publisher_key(a) for a in (value.get("aliases") or [])}:
                    entry = dict(value)
                    entry["canonical"] = canonical
                    break
        entry["name"] = name
        # Where this publisher's own page lives, computed here so the edition
        # page and the publisher page cannot disagree about the slug.
        entry["page"] = f"/publisher/{slugify(entry.get('canonical') or name)}/"
        return entry

    def enum(self, group: str, key) -> dict:
        if not isinstance(key, str):
            return {}
        return dict((self.enums.get(group, {}) or {}).get(key, {}))

    # -- countdown helpers ----------------------------------------------
    def countdown(self, deadline: Deadline | None) -> dict:
        if deadline is None:
            return {"step": "past", "width": 0, "text": "", "days": None,
                    "expires": None}
        instant = deadline_instant(deadline.effective, deadline.tz or None)
        days = relative_days(instant, self.now)
        return {"step": step_for(days), "width": gauge_width(days),
                "text": humanise(days), "days": days,
                # The exact moment, in UTC, so a browser can say "in 7 hours"
                # on a page the server only rebuilds once a day.
                "expires": instant.strftime("%Y-%m-%dT%H:%M:%SZ")}


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

def oneline(text: str) -> str:
    """Collapse the whitespace a multi-line template expression leaves behind.

    Page descriptions are written across several lines for the sake of whoever
    reads the template; a social card shows them as a single sentence.

    Markup in, Markup out. A `{% set %}…{% endset %}` capture arrives already
    escaped, so returning a plain string would have Jinja escape it a second
    time and put `&amp;amp;` in front of every conference with an ampersand in
    its name.
    """
    joined = " ".join(str(text).split())
    return Markup(joined) if hasattr(text, "__html__") else joined


def correction_link(site: Site, thing) -> str | None:
    """A pre-filled issue for the page a reader is looking at.

    Readers find mistakes we never will, and the cheapest way to hear about
    one is to hand them a form already filled in: which page, which file, and
    a prompt for the source they checked against. Without the source a
    correction is one person's word against another's, which is no basis for
    changing a record.

    Returns None when [contact].issues is unset or still the placeholder, so a
    fresh checkout cannot advertise somebody else's tracker.
    """
    base = str((site.config.get("contact", {}) or {}).get("issues") or "").strip()
    if not base or "YOURNAME" in base:
        return None

    if isinstance(thing, Edition):
        label, page = thing.acronym, thing.url
        source = f"data/{thing.slug}/{thing.key}.toml"
    else:
        label, page = thing.acronym, thing.url
        source = f"data/{thing.slug}/conference.toml"

    # GitHub and GitLab both open a new issue at <tracker>/new with the title
    # and body as query parameters. Anything else is linked to as given.
    target = base.rstrip("/")
    if target.endswith("/issues"):
        target += "/new"

    body = (f"Page: {site.config['site']['base_url']}{page}\n"
            f"Data file: {source}\n\n"
            "What is wrong:\n\n\n"
            "Where the right answer can be checked "
            "(a link to the call for papers or the conference site, if you have one):\n")
    return f"{target}?{urlencode({'title': f'{label}: ', 'body': body})}"


def asset_version(site: Site) -> str:
    """A short hash of the CSS and JavaScript, appended to their URLs.

    The server is told to cache assets for a year, which is only safe if the
    URL changes when the file does. Without this, a visitor who saw the site
    last month keeps last month's stylesheet against this month's markup.
    """
    digest = hashlib.sha256()
    folder = site.root / site.config["build"]["assets"]
    for name in sorted(("site.css", "filters.js", "maps.js", "countdown.js",
                        "places.js")):
        path = folder / name
        if path.exists():
            digest.update(path.read_bytes())
    return digest.hexdigest()[:8]


def load_fragment(site: Site, name: str) -> Markup:
    """Read pages/<name>.html verbatim.

    These are the paragraphs you have rewritten in your own voice. Keeping them
    in pages/ rather than in a template means a new version of the site chrome
    cannot quietly replace them.
    """
    path = site.root / "pages" / f"{name}.html"
    if not path.exists():
        return Markup("")
    text = path.read_text(encoding="utf-8")
    return Markup(RE_MD_COMMENT.sub("", text).strip())


def build_environment(site: Site) -> Environment:
    env = Environment(
        loader=FileSystemLoader(HERE / "templates"),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["date"] = fmt_date
    env.filters["daterange"] = lambda pair: fmt_range(pair[0], pair[1])
    env.filters["ordinal"] = ordinal
    env.filters["oneline"] = oneline
    env.filters["namelist"] = name_list
    env.filters["flagmark"] = flag_mark
    env.globals.update(
        correction=lambda thing: correction_link(site, thing),
        jsonld=lambda edition: event_jsonld(site, edition),
        fragment=lambda name: load_fragment(site, name),
        cfp_text=lambda edition, cfp: read_cfp_text(site, edition, cfp),
        asset_version=asset_version(site),
        online_emoji=ONLINE_EMOJI,
        site=site,
        config=site.config,
        now=site.now,
        today=date.today(),
        city=site.city,
        licence=site.licence,
        publisher=site.publisher,
        enum=site.enum,
        countdown=site.countdown,
        flag=flag_emoji,
    )
    return env


# Counters, so a build can say how much actually moved.
WRITTEN = Counter()


def write(path: Path, text: str) -> None:
    """Write only when the content differs.

    Rewriting an identical file changes its modification time, and lftp mirror
    compares size and time — so a build that touches everything makes every
    deploy upload everything. Skipping unchanged files means a deploy transfers
    exactly what changed, which on this site is usually a handful of pages out
    of fifteen hundred.
    """
    data = text.encode("utf-8")
    if path.exists():
        try:
            if path.read_bytes() == data:
                WRITTEN["unchanged"] += 1
                return
        except OSError:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    WRITTEN["written"] += 1


# --------------------------------------------------------------------------
# Map points
#
# Every map on the site is drawn by assets/maps.js from the same point shape:
#
#   {lat, lon, title, note, tip, rank, links: [{label, url, note, ts}]}
#
# `rank` is the number the mode colours by, and `links` is what a popup
# offers. Keeping one shape means the modes differ only in what they mean,
# never in how they are read.
# --------------------------------------------------------------------------

def _point(place: dict | Place, **extra) -> dict:
    """The common half of a point: where it is and what it is called."""
    if isinstance(place, Place):
        lat, lon, title, flag = place.lat, place.lon, place.display, place.flag
    else:
        lat, lon = place.get("lat"), place.get("lon")
        title, flag = place.get("display") or place.get("name"), place.get("flag", "")
    point = {"lat": float(lat), "lon": float(lon), "title": title, "note": flag}
    point.update(extra)
    return point


def venue_point(site: Site, name: str | None) -> list[dict]:
    """The single pin on an edition page or a city page."""
    if not name:
        return []
    place = site.city(name)
    if place.get("lat") is None or place.get("lon") is None:
        return []
    native = place.get("native")
    return [_point(place, rank=0, links=[],
                   tip=f"{place['display']} \u2014 {native}" if native else place["display"])]


def binomial_at_most(observed: int, trials: int, rate: float) -> float:
    """P(X <= observed) for X ~ Binomial(trials, rate).

    Written out rather than pulled from a library: it is six lines, the
    numbers here are small, and a dependency that exists only to answer one
    question on one panel is a dependency to install on every machine that
    builds the site.
    """
    if trials <= 0 or not 0 < rate < 1:
        return 1.0
    return min(1.0, sum(math.comb(trials, k) * rate ** k * (1 - rate) ** (trials - k)
                        for k in range(0, min(observed, trials) + 1)))


def odds_in_words(tail: float) -> str | None:
    """"40", "2,000", "3 million": how rarely chance alone would do this.

    The band is drawn at one in twenty, and the page used to say "less than
    once in twenty times" for every gap that crossed it — the same words for
    one chance in 21 and one chance in fifty thousand. That was the one place
    this panel was vaguer than its own arithmetic.

    Rounded *down* to one significant figure, which is what keeps "less than
    once in N times" true: N is at most 1/tail, so the probability really is
    below 1/N. Rounding down also keeps the figure honest about its own
    precision, since the baseline underneath it is an observation about this
    corpus rather than a constant, and a second digit would be false
    confidence about the third.
    """
    if not 0 < tail < 1:
        return None
    # Integer arithmetic for the rounding, not log10: 1/1e-5 is 99999.99…,
    # whose log10 floats up to exactly 5, and the magnitude then overshoots
    # the number it is meant to round.
    floor = int(1 / tail)
    if floor < 20:
        return None          # inside the band: the page claims nothing here
    magnitude = 10 ** (len(str(floor)) - 1)
    n = (floor // magnitude) * magnitude
    # Rounding down normally leaves `tail < 1/n`, which is what the sentence
    # claims; on an exact boundary such as p = 0.05 it leaves equality, and
    # "less than" would then be false by a hair. Step down once if so.
    step = magnitude if n > magnitude else magnitude // 10
    if step and 1 / n <= tail:
        n -= step
    if n < 20:
        return None          # inside the band: the page claims nothing here
    # Past a million the figure stops telling a reader anything they cannot
    # already see, and the tail itself is down among the rounding errors of a
    # float. "Once in a million" is both true and the end of the argument.
    return "a million" if n >= 1_000_000 else f"{n:,}"


def gender_report(site: Site, conference: Conference) -> dict | None:
    """The series' own figures, set against what the corpus actually does.

    Fifty-fifty is the wrong yardstick and would make every conference look
    the same shade of bad, which tells a reader nothing. The comparison here
    is against this site's own pooled rate across every edition that has
    counted people — not a figure from the literature that would age, and not
    a target, but an observation about the field as this corpus records it.
    It is stated on the page, so a reader can disagree with it.

    Chairs and speakers are compared against the chairs-and-speakers rate,
    committees against the committee rate: they are different populations
    with different numbers, and crossing them would be arithmetic theatre.

    Small numbers are where this kind of comparison goes wrong, so the band
    is set by a binomial tail rather than by the share alone. Two women of
    four is above the corpus rate and means almost nothing; none of fifteen
    is a result. The wording follows the same line — the page says how many
    the corpus rate would have predicted, and only calls a gap unlikely when
    the arithmetic says it is.
    """
    history = conference.gender_history
    if history is None:
        return None

    def band(block: dict | None, rate: float | None) -> dict | None:
        if not block or not rate:
            return None
        seen = block["women"] + block["other"]
        expected = rate * block["total"]
        tail = binomial_at_most(seen, block["total"], rate)
        return {
            "rate": round(100 * rate),
            "expected": round(expected),
            "tail": tail,
            # The odds in the page's own words, and the probability itself for
            # the reader who wants to check the arithmetic rather than take it.
            "odds": odds_in_words(tail),
            "exact": f"{tail:.2g}",
            # `unlikely` is the claim the page is allowed to make out loud.
            "unlikely": seen < expected and tail < 0.05,
            "below": seen < expected,
            "none": seen == 0,
            "band": ("none" if seen == 0 and tail < 0.05 else
                     "far-below" if seen < expected and tail < 0.05 else
                     "below" if seen < expected else "at"),
        }

    baseline = site.gender_baseline
    report = dict(history)
    report["baseline"] = baseline
    report["leaders_band"] = band(history.get("total"), baseline.get("leaders"))
    report["committee_band"] = band(history.get("committee_total"),
                                    baseline.get("committee"))
    return report


def series_licence(site: Site, conference: Conference) -> dict | None:
    """How this series publishes, as of its most recent recorded licence.

    The most recent, not the most frequent: somebody deciding where to send a
    paper wants to know what will happen to it now, and a conference that
    went open access last year is an open-access conference whatever the
    twenty volumes behind it say. The grid lower down carries the history,
    which is where a reader goes to see that the change is recent.

    `since` is the first year of the current run — the year it last changed
    to this — so the page can say "open access since 2021" rather than
    implying it always was.
    """
    recorded = [e for e in sorted(conference.editions, key=lambda e: e.year, reverse=True)
                if isinstance(e.proceedings.get("license"), str)
                and e.proceedings["license"]]
    if not recorded:
        return None

    newest = recorded[0]
    entry = site.licence(newest.proceedings["license"])
    openness = entry.get("openness")

    since = newest.year
    for edition in recorded[1:]:
        if site.licence(edition.proceedings["license"]).get("openness") != openness:
            break
        since = edition.year

    return {
        "openness": openness,
        "label": {"yes": "Open access", "free": "Free to read",
                  "no": "Paywalled"}.get(openness, entry.get("label") or "Unknown"),
        "licence": entry.get("label"),
        "year": newest.year,
        "since": since,
        # Only worth saying when it is not simply how it has always been.
        "changed": since > min(e.year for e in recorded),
    }


def name_list(names) -> str:
    """"A", "A and B", "A, B and C": the form a citation prints.

    No serial comma, in keeping with the rest of the site's prose. The order
    is the one the volume gives, never alphabetised — on a proceedings volume
    that order is itself information.
    """
    clean = [str(n).strip() for n in (names or []) if str(n).strip()]
    if len(clean) < 2:
        return clean[0] if clean else ""
    return f"{', '.join(clean[:-1])} and {clean[-1]}"


def editor_names(container: dict) -> list[str]:
    """`editors` as a list of names, from proceedings or a special issue."""
    value = container.get("editors")
    if not isinstance(value, list):
        return []
    return [n.strip() for n in value if isinstance(n, str) and n.strip()]


def special_issue_where(entry: dict) -> str:
    """"vol. 36, no. 4 (2024)", from whichever parts are recorded.

    Volume and issue are strings in the schema rather than integers, which is
    deliberate: journals number them "3-4", "S1" and "36(4)", and an integer
    would quietly drop the half of those that carry information. Nothing here
    does arithmetic on them, so there is nothing to gain in exchange.
    """
    bits = []
    if entry.get("volume"):
        bits.append(f"vol. {entry['volume']}")
    if entry.get("issue"):
        bits.append(f"no. {entry['issue']}")
    text = ", ".join(bits)
    if entry.get("year"):
        return f"{text} ({entry['year']})" if text else str(entry["year"])
    return text


def practice_timeline(site: Site, conference: Conference) -> dict | None:
    """How the series has reviewed and published, edition by edition.

    A grid rather than a set of adoption dates, because adoption is not
    one-way: conferences have gone double-anonymous and come back, and a
    rebuttal phase comes and goes with the programme chairs. A date would
    assert a permanence the record does not support; a row of cells shows
    what actually happened, reversals included.

    Three states per cell, as § 1.2 requires: known true, known false,
    and nothing recorded. Collapsing the last two would turn every year
    nobody has checked into a year the conference did not do it, which is
    the one reading the schema exists to prevent.

    Licences are read as written. `publishers.toml` documents a
    `default_license` that the generator does not in fact apply anywhere,
    so inheriting it here alone would make this grid disagree with the
    edition pages.
    """
    def openness(edition: Edition) -> str | None:
        key = edition.proceedings.get("license")
        if edition.proceedings.get("none"):
            return "none"
        if not isinstance(key, str) or not key:
            return None
        return site.licence(key).get("openness")

    def flag(value) -> str | None:
        if value is None:
            return None
        return "no" if value is False else "yes"

    rows = [
        {"key": "access", "label": "Proceedings", "kind": "licence",
         "cells": {e.year: openness(e) for e in conference.editions}},
        # The data key stays `blind` — it names a field in every edition file
        # and an enum family — but nothing a reader sees says it.
        {"key": "blind", "label": "Anonymity", "kind": "blind",
         "cells": {e.year: e.review.get("blind") for e in conference.editions}},
        {"key": "rebuttal", "label": "Rebuttal", "kind": "flag",
         "cells": {e.year: flag(e.review.get("rebuttal")) for e in conference.editions}},
        {"key": "artifact", "label": "Artifact evaluation", "kind": "flag",
         "cells": {e.year: flag(e.review.get("artifact")) for e in conference.editions}},
        # Published, not announced. An edition whose call promised a special
        # issue and whose outcome nobody has checked belongs in the blank
        # column with everything else unknown.
        {"key": "special", "label": "Special issue", "kind": "flag",
         "cells": {e.year: "yes" if e.special_issues
                   else "no" if e.special_issue_none else None
                   for e in conference.editions}},
    ]
    rows = [r for r in rows if any(v is not None for v in r["cells"].values())]
    years = sorted({e.year for e in conference.editions
                    if any(r["cells"].get(e.year) is not None for r in rows)})
    if len(years) < 2 or not rows:
        return None
    return {"years": years, "rows": rows}


CORPUS_TREND_FLOOR = 5      # below this many records, a rate is noise, not a rate


def corpus_trends(site: Site) -> dict | None:
    """The field year by year, as far as this corpus can honestly say.

    Every series here is a **rate among the editions that record the fact**,
    never a count. That is not fussiness, it is the only thing that makes the
    page mean anything: coverage varies enormously by year, so a count of
    editions doing artifact evaluation would rise through the 2010s whatever
    the field did, purely because recent years are better covered. A rate
    among records moves only when the records move.

    It still is not a sample of the field. It is what one person had time to
    enter, weighted towards formal methods and towards conferences that
    publish their numbers — the page says so itself rather than leaving the
    reader to work it out.

    The predicates come from the same reading of an edition as the
    per-conference practices grid: `review.get(k) is None` means nobody
    looked, `False` means somebody looked and the answer was no. Collapsing
    the two would turn every unexamined year into a year the field did not
    do it, which is the one reading the schema exists to prevent.
    """
    def openness(edition: Edition) -> str | None:
        if edition.proceedings.get("none"):
            return None          # no proceedings is not a licence
        key = edition.proceedings.get("license")
        if not isinstance(key, str) or not key:
            return None
        return site.licence(key).get("openness")

    years: dict[int, dict] = {}
    for edition in site.editions:
        if not edition.year:
            continue
        bucket = years.setdefault(edition.year, {
            "year": edition.year, "editions": 0, "series": set(),
            "submitted": [], "rates": [],
            "women": 0, "people": 0, "gender_editions": 0,
            "free": [0, 0], "open": [0, 0], "double": [0, 0],
            "rebuttal": [0, 0], "artifact": [0, 0],
            "ai_authors": [0, 0], "ai_reviews": [0, 0],
        })
        bucket["editions"] += 1
        bucket["series"].add(edition.slug)

        stats = edition.stats
        if isinstance(stats.get("submitted"), int) and stats["submitted"] > 0:
            bucket["submitted"].append(stats["submitted"])
        if edition.rate is not None:
            bucket["rates"].append(edition.rate)

        counts = edition.gender_counts
        if counts:
            total = counts["women"] + counts["men"] + counts["other"]
            if total:
                bucket["women"] += counts["women"] + counts["other"]
                bucket["people"] += total
                bucket["gender_editions"] += 1

        access = openness(edition)
        if access is not None:
            # Two axes, kept apart here as everywhere else on the site: a
            # publisher handing out free PDFs it owns outright is not running
            # an open-access venue, and merging them would say it was.
            bucket["free"][1] += 1
            bucket["free"][0] += access in ("yes", "free")
            bucket["open"][1] += 1
            bucket["open"][0] += access == "yes"

        blind = edition.review.get("blind")
        if blind is not None:
            bucket["double"][1] += 1
            bucket["double"][0] += isinstance(blind, str) and "double" in blind
        for key in ("rebuttal", "artifact"):
            value = edition.review.get(key)
            if value is not None:
                bucket[key][1] += 1
                bucket[key][0] += bool(value)

        # Generative AI. The solid share is a call that says something; the
        # second part is a call read and found silent. Both are answers, and
        # keeping them apart is what lets the early years read as the zeros
        # they honestly are rather than as missing data: these clauses did
        # not exist before 2023, so a flat line there is the finding.
        ai = edition.ai
        if ai["writing"]["recorded"]:
            bucket["ai_authors"][1] += 1
            bucket["ai_authors"][0] += ai["writing"]["stated"]
        if ai["reviewing"]["recorded"]:
            bucket["ai_reviews"][1] += 1
            # Only an outright prohibition counts. A call asking reviewers not
            # to upload the manuscript closes one route and says nothing about
            # the rest, and counting it here would make a prohibitionist of a
            # venue that only protects its authors' unpublished work.
            bucket["ai_reviews"][0] += (
                site.enum("ai_review", ai["reviewing"]["value"])
                    .get("permitted") is False)

    if not years:
        return None

    def share(pair: list[int], total: int) -> dict:
        """Yes, no and nobody-checked, as three parts of every edition.

        Not a rate among the editions that record the field, which was the
        first thing this page did and was wrong: whether a field is recorded
        is not independent of its answer. `artifact = true` gets written down
        because there was an artifact track; an edition without one usually
        gets no key at all. The recorded set is therefore selected by the
        answer, and a rate over it came out near 100% — a number that says
        more about how the corpus is typed than about the field.

        So the denominator is every edition of that year, and the solid share
        is a **floor**: at least this many did it. The editions that say
        nothing are kept visible as their own part rather than dropped, since
        how much is unknown is the thing that decides how much the floor is
        worth.
        """
        hits, seen = pair
        return {"yes": hits, "no": seen - hits, "unknown": total - seen,
                "n": seen, "total": total,
                "floor": round(100 * hits / total) if total >= CORPUS_TREND_FLOOR
                else None}

    rows = []
    for year in sorted(years):
        b = years[year]
        rows.append({
            "year": year,
            "editions": b["editions"],
            "series": len(b["series"]),
            "submitted": {
                "n": len(b["submitted"]),
                "value": (round(statistics.median(b["submitted"]))
                          if len(b["submitted"]) >= CORPUS_TREND_FLOOR else None)},
            "rate": {
                "n": len(b["rates"]),
                "value": (round(statistics.median(b["rates"]))
                          if len(b["rates"]) >= CORPUS_TREND_FLOOR else None)},
            "women": {
                "n": b["gender_editions"], "people": b["people"],
                "pct": (round(100 * b["women"] / b["people"])
                        if b["gender_editions"] >= CORPUS_TREND_FLOOR and b["people"]
                        else None)},
            "free": share(b["free"], b["editions"]),
            "open": share(b["open"], b["editions"]),
            "double": share(b["double"], b["editions"]),
            "rebuttal": share(b["rebuttal"], b["editions"]),
            "artifact": share(b["artifact"], b["editions"]),
            "ai_authors": share(b["ai_authors"], b["editions"]),
            "ai_reviews": share(b["ai_reviews"], b["editions"]),
        })

    # Trim the long tail of years holding one or two editions: a chart that
    # starts in 1974 because somebody entered a single edition that year says
    # more about the gazetteer than about the field.
    while rows and rows[0]["editions"] < CORPUS_TREND_FLOOR:
        rows.pop(0)
    if len(rows) < 3:
        return None

    metrics = [
        {"key": "submitted", "label": "Submissions per conference", "unit": "",
         "kind": "value",
         "note": "Median across the editions publishing a figure. The set of "
                 "conferences that publish one changes from year to year, so "
                 "read the shape rather than any single step."},
        {"key": "rate", "label": "Acceptance rate", "unit": "%", "kind": "value",
         "note": "Median across the editions publishing both numbers."},
        {"key": "women", "label": "Women among chairs and invited speakers",
         "unit": "%", "kind": "rate",
         "note": "Counted per person, not per edition, so a large committee "
                 "weighs more than a small one, and taken over the editions "
                 "that record a committee at all \u2014 unlike the bars below, "
                 "because whether somebody looked up a committee does not "
                 "depend on who was on it. Programme committees are counted "
                 "separately and are not in this line."},
        {"key": "free", "label": "Free to read", "unit": "%", "kind": "pct",
         "note": "The reader can obtain the paper without paying, whoever "
                 "owns it."},
        {"key": "open", "label": "Published under an open licence", "unit": "%",
         "kind": "pct",
         "note": "Stricter, and the gap between this line and the one above "
                 "is the point: free to read is not the same as open."},
        {"key": "double", "label": "Double-anonymous reviewing", "unit": "%",
         "kind": "pct",
         "note": "Counting the lightweight variant as double."},
        {"key": "rebuttal", "label": "Rebuttal phase", "unit": "%", "kind": "pct"},
        {"key": "artifact", "label": "Artifact evaluation", "unit": "%",
         "kind": "pct"},
        {"key": "ai_authors", "label": "The call addresses generative AI",
         "unit": "%", "kind": "pct",
         "note": "Authors' side, and only whether the question is addressed "
                 "— not what the answer was, which the edition pages "
                 "carry. Clauses like these postdate 2023, so the flat years "
                 "before it are the finding and not a gap."},
        {"key": "ai_reviews", "label": "Reviewers forbidden to use AI",
         "unit": "%", "kind": "pct",
         "note": "An outright prohibition. A call that asks reviewers not to "
                 "upload the manuscript is not counted here: it closes one "
                 "route and leaves the rest unsaid, which is a different "
                 "claim and usually a confidentiality one."},
    ]
    for metric in metrics:
        metric.setdefault("note", "")
        field = {"pct": "floor", "rate": "pct"}.get(metric["kind"], "value")
        values = [r[metric["key"]][field] for r in rows]
        drawn = [v for v in values if v is not None]
        metric["peak"] = max(drawn) if drawn else 0
        metric["thin"] = sum(1 for v in values if v is None)
        # A field nobody has ever recorded has no floor worth drawing: every
        # column would be entirely unknown, which the coverage table already
        # says in one line.
        metric["ever"] = (sum(r[metric["key"]]["yes"] for r in rows)
                          if metric["kind"] == "pct" else len(drawn))
        metric["drawn"] = len(drawn)
    metrics = [m for m in metrics if m["drawn"] >= 3 and m["ever"]]

    return {"rows": rows, "metrics": metrics,
            "first": rows[0]["year"], "last": rows[-1]["year"],
            "editions": sum(r["editions"] for r in rows),
            "floor": CORPUS_TREND_FLOOR}


# The three questions, the vocabulary each is answered in, and the order they
# are asked on the page: what a machine may do to the paper, what it may do
# to the result, and what it may do inside the review.
AI_SIDES = (
    ("writing", "Writing the submission", "ai_use"),
    ("results", "Producing the results", "ai_use"),
    ("reviewing", "Reviewing", "ai_review"),
)

AI_FORBIDDEN_CAP = 20            # how many prohibiting series to name


def ai_report(site: Site) -> dict | None:
    """What the corpus can say about generative-AI rules, while it is still little.

    The bars above need years of data to mean anything, and these fields have
    months. What is worth printing at this coverage is not a share but a
    list: which venues have taken a position, and which forbid AI inside the
    review outright. That last one is a commitment a programme chair can be
    held to, and as far as I know nobody collects it.

    Facts, not grades. There is no settled view on whether a machine belongs
    in peer review — the confidentiality argument is strong, the quality
    argument is contested — so this ranks nothing and colours nothing. It
    says who said what.
    """
    sides = []
    for key, label, group in AI_SIDES:
        counts: Counter[str] = Counter()
        silent = 0
        for edition in site.editions:
            stance = edition.ai[key]
            if stance["stated"]:
                counts[stance["value"]] += 1
            elif stance["silent"]:
                silent += 1
        # `stances`, not `values`: Jinja resolves an attribute before a key,
        # so `side.values` would hand the template `dict.values` itself.
        stances = []
        for value, count in counts.items():
            entry = site.enum(group, value)
            order = entry.get("order")
            stances.append({
                "value": value,
                "label": entry.get("label") or value,
                "description": entry.get("description") or "",
                "count": count,
                "order": order if isinstance(order, int) else 99,
            })
        stances.sort(key=lambda s: (s["order"], s["value"]))
        sides.append({"key": key, "label": label, "stances": stances,
                      "silent": silent, "stated": sum(counts.values())})

    # Series whose calls forbid AI in the review, with the editions that say
    # so. Grouped by series because that is how a reader thinks of it, and
    # because one series saying it four years running is one commitment, not
    # four.
    forbidden: dict[str, dict] = {}
    for edition in site.editions:
        stance = edition.ai["reviewing"]
        if not stance["stated"]:
            continue
        if site.enum("ai_review", stance["value"]).get("permitted") is not False:
            continue
        bucket = forbidden.setdefault(edition.slug, {
            "conference": edition.conference, "editions": []})
        bucket["editions"].append(edition)
    rows = sorted(forbidden.values(),
                  key=lambda b: (-len(b["editions"]),
                                 sort_key(b["conference"].acronym)))

    stated = sum(s["stated"] for s in sides)
    if not stated and not any(s["silent"] for s in sides):
        return None

    years = [e.year for e in site.editions if e.ai["recorded"] and e.year]
    return {
        "sides": sides,
        "forbidden": rows[:AI_FORBIDDEN_CAP],
        "forbidden_total": len(rows),
        "forbidden_more": max(0, len(rows) - AI_FORBIDDEN_CAP),
        "stated": stated,
        "editions": sum(1 for e in site.editions if e.ai["recorded"]),
        "total": len(site.editions),
        "first": min(years) if years else None,
        "last": max(years) if years else None,
    }


COVERAGE_RECENT_FROM = 2020      # "recent" for the purpose of what is worth chasing
COVERAGE_NEARLY_SLACK = 2        # a series missing this many values or fewer
COVERAGE_NEARLY_CAP = 15         # how many of those to list per field
COVERAGE_ABSURD_EDITION = 150    # above this, `edition` is a typo, not a count


def coverage_report(site: Site) -> dict:
    """Where the record stops, in the two forms that are actually useful.

    Listing every edition missing every field would be a thousand rows of
    nothing: most editions will never have an acceptance rate, because most
    conferences never published one, and a list that cannot be finished is
    not a task but a reproach.

    So this page answers two narrower questions instead. How much of each
    field is here at all, which is a fact about the corpus a reader deserves
    before trusting any chart built on it. And which specific gaps are worth
    somebody's evening: an edition that is *known to exist* because its
    neighbours are numbered around it, and a field that a series records
    everywhere but once or twice, where filling the hole completes a chart.
    """
    editions = [e for e in site.editions if e.year]
    total = len(editions)
    recent = [e for e in editions if e.year >= COVERAGE_RECENT_FROM]

    def has_gender(e: Edition) -> bool:
        return e.gender_counts is not None

    def has_licence(e: Edition) -> bool:
        return isinstance(e.proceedings.get("license"), str) \
            and bool(e.proceedings.get("license"))

    def recorded(key: str):
        return lambda e: e.review.get(key) is not None

    fields = [
        {"key": "rate", "label": "Acceptance figures",
         "test": lambda e: e.rate is not None,
         "note": "Submitted and accepted, or a published rate."},
        {"key": "publisher", "label": "Proceedings publisher",
         "test": lambda e: bool(e.proceedings.get("publisher")
                                or e.proceedings.get("none"))},
        {"key": "licence", "label": "Proceedings licence", "test": has_licence,
         "note": "The one field that lets the open-access lines be drawn."},
        {"key": "doi", "label": "A way to reach the proceedings",
         "test": lambda e: bool(e.dois or e.proceedings_urls),
         "note": "A DOI, which outlives the publisher's own links, or failing "
                 "that a URL."},
        {"key": "gender", "label": "Gender of chairs or speakers",
         "test": has_gender,
         "note": "Counts only; no names are recorded, by design."},
        {"key": "blind", "label": "Reviewing model", "test": recorded("blind")},
        {"key": "rebuttal", "label": "Rebuttal phase", "test": recorded("rebuttal")},
        {"key": "artifact", "label": "Artifact evaluation", "test": recorded("artifact")},
        {"key": "ai", "label": "AI rules for authors",
         "test": lambda e: e.ai["writing"]["recorded"],
         "note": "Counted when the call was read either way, so `ai = false` "
                 "— read, mentions nothing — counts here as an "
                 "answer. Thin by construction for now: the clauses are "
                 "newer than most of this corpus."},
        {"key": "ai_reviewers", "label": "AI rules for reviewers",
         "test": lambda e: e.ai["reviewing"]["recorded"]},
        {"key": "chairs", "label": "Programme chairs named",
         "test": lambda e: bool(e.people["chairs"]),
         "note": "The names behind the balance figures. Most calls print "
                 "them, so this is one of the few thin fields that the "
                 "archived calls can fill on their own."},
        {"key": "tz", "label": "Deadline time zone",
         "test": lambda e: bool(e.submission.get("tz")),
         "note": "Absent means the page assumes Anywhere on Earth for sorting, "
                 "without claiming the organisers meant it."},
        {"key": "format", "label": "Page limit",
         "test": lambda e: bool(e.submission.get("format"))},
        {"key": "extensions", "label": "Extension status settled",
         "test": lambda e: (e.extensions_ruled_out or e.extensions_known_undated
                            or any(d.extended for d in e.deadlines)),
         "note": "Either an extension is on record, or `extensions = false` "
                 "says somebody checked. Anything else is unexamined."},
        {"key": "venue", "label": "Venue", "test": lambda e: bool(e.venue)},
    ]
    for field in fields:
        test = field.pop("test")
        field["all"] = sum(1 for e in editions if test(e))
        field["recent"] = sum(1 for e in recent if test(e))
        field["all_pct"] = round(100 * field["all"] / total) if total else 0
        field["recent_pct"] = (round(100 * field["recent"] / len(recent))
                               if recent else 0)
        field.setdefault("note", "")

    # Editions known to exist and not here, because their neighbours are
    # numbered around them. A gap in the numbering is far better evidence
    # than a gap in the years: a series can skip a year without skipping a
    # number, and biennial conferences do it on purpose.
    gaps = []
    missing_total = 0
    for conference in site.conferences.values():
        numbered = sorted(
            (e.raw["edition"], e.year) for e in conference.editions
            if isinstance(e.raw.get("edition"), int) and e.year)
        if len(numbered) < 2 or numbered[-1][0] > COVERAGE_ABSURD_EDITION:
            continue
        present = {n for n, _ in numbered}
        absent = [n for n in range(numbered[0][0], numbered[-1][0] + 1)
                  if n not in present]
        if not absent:
            continue
        runs = []
        for number in absent:
            if runs and number == runs[-1]["to"] + 1:
                runs[-1]["to"] = number
                continue
            # The years of the editions on either side bound the gap. That is
            # a fact, unlike "it was probably 2007", which assumes the series
            # has always been annual.
            before = max((y for n, y in numbered if n < number), default=None)
            after = min((y for n, y in numbered if n > number), default=None)
            runs.append({"from": number, "to": number,
                         "after": before, "before": after})
        missing_total += len(absent)
        gaps.append({"conference": conference, "missing": len(absent),
                     "recorded": len(numbered), "runs": runs})
    gaps.sort(key=lambda g: (-g["missing"], sort_key(g["conference"].acronym)))

    # A series that claims to be complete from a given year, with years
    # inside that claim holding no file. Either the record is missing or the
    # conference did not meet — the schema has no way to say the second, so
    # the page does not pretend to know which.
    claimed = []
    for conference in site.conferences.values():
        holes = conference.missing_years
        if holes:
            claimed.append({"conference": conference, "years": holes,
                            "since": conference.complete_since})
    claimed.sort(key=lambda c: (-len(c["years"]), sort_key(c["conference"].acronym)))

    # Where one evening's work finishes something: a series that records a
    # field everywhere but once or twice. Filling those completes a chart,
    # which is worth more than the same effort spread over strangers.
    nearly = []
    for field, test in (("Acceptance figures", lambda e: e.rate is not None),
                        ("Gender of chairs or speakers", has_gender),
                        ("Proceedings licence", has_licence)):
        rows = []
        for conference in site.conferences.values():
            held = [e for e in conference.editions if e.year]
            if len(held) < 4:
                continue        # too short for a hole to be conspicuous
            have = [e for e in held if test(e)]
            holes = [e for e in held if not test(e)]
            # A series has to be in the habit of recording this before a hole
            # in it means anything. Three editions and half the run is the
            # line: below that, the field is simply not collected there.
            if len(have) < 3 or len(have) < len(held) / 2 or not holes:
                continue
            newest = max(e.year for e in held)
            recent = [e for e in holes if e.year >= newest - 1]
            # The newest edition is where the work pays: the figures are still
            # on the conference's own site, and it is the end of the chart
            # everybody looks at. Failing that, a series one or two short.
            if not recent and len(holes) > COVERAGE_NEARLY_SLACK:
                continue
            rows.append({"conference": conference, "have": len(have),
                         "of": len(held), "fresh": bool(recent),
                         "holes": sorted(recent or holes,
                                         key=lambda e: e.year, reverse=True)})
        rows.sort(key=lambda r: (not r["fresh"], -r["have"],
                                 sort_key(r["conference"].acronym)))
        if rows:
            nearly.append({"label": field, "rows": rows[:COVERAGE_NEARLY_CAP],
                           "more": max(0, len(rows) - COVERAGE_NEARLY_CAP)})

    # The same projection the front page uses, read backwards: a window that
    # has gone by with nothing recorded against it. Either the call went out
    # and nobody entered it — the case worth an evening — or the series has
    # stopped, which is worth knowing too and is not something this can tell
    # apart. A couple of months ahead as well, so a call due any week now is
    # in view before it is late.
    today = site.now.date()
    back = today - timedelta(days=OVERDUE_BACK_DAYS)
    ahead = today + timedelta(days=OVERDUE_AHEAD_DAYS)
    overdue = []
    for conference in site.conferences.values():
        windows = expected_windows(conference, ahead)
        if not windows:
            continue
        inside = [w for w in windows if back <= w["closes"] <= ahead]
        if not inside:
            continue
        window = inside[-1]
        last_held = max((e.year for e in conference.editions if e.year
                         and e.status not in ("no-edition", "cancelled")), default=None)
        overdue.append({
            "label": conference.acronym,
            "name": conference.name,
            "url": conference.url,
            "from": window["opens"].isoformat(),
            "to": window["closes"].isoformat(),
            "year": window["year"],
            # How many expected editions have gone by with no file at all:
            # one is a call that may just not have been entered yet, four is
            # a series that has probably ended.
            "skipped": len([w for w in windows if w["closes"] < today]),
            "last_held": last_held,
            "cadence": conference.cadence,
            "editions": season["editions"] if (season := conference.deadline_season) else 0,
        })
    overdue.sort(key=lambda o: o["to"])

    return {
        "total": total, "recent": len(recent), "recent_from": COVERAGE_RECENT_FROM,
        "fields": fields,
        "gaps": gaps, "missing_total": missing_total,
        "claimed": claimed, "nearly": nearly,
        "conferences": len(site.conferences),
        "overdue": {"rows": overdue, "back": OVERDUE_BACK_DAYS,
                    "ahead": OVERDUE_AHEAD_DAYS},
    }


def publisher_key(name: str) -> str:
    """A name reduced to its letters and digits, for matching aliases.

    Spacing, case and punctuation carry no meaning in a publisher's name, so
    one alias covers "IEEE Xplore", "IEEE-Xplore" and "IEEE eXplore". The data
    itself holds the canonical name; this is the net under anything
    contributed later.
    """
    return re.sub(r"[^a-z0-9]+", "", (name or "").casefold())


def openness_band(pct: int | None) -> str | None:
    """Five steps from "almost none" to "all of it", for a bar's colour.

    The thresholds are stated on the page rather than left to the eye, and
    they reuse the deadline palette, which is already this site's scale for
    how bad a number is. Colour is never the only signal: the figure sits
    beside every bar.
    """
    if pct is None:
        return None
    for floor, band in ((95, "full"), (70, "most"), (40, "half"), (10, "some")):
        if pct >= floor:
            return band
    return "almost-none"


def publisher_report(site: Site) -> list[dict]:
    """Who publishes what here, and on what terms.

    The corpus already answers a question no single conference page can: a
    reader choosing where to submit is also choosing a publisher, and the
    three axes this site keeps apart — free to read, open licence, authors
    keep their rights — only become legible when several hundred volumes are
    counted together.

    `for_profit` has been in `publishers.toml` and in the schema since the
    beginning and was read by nothing. This is where it earns its place.
    """
    buckets: dict[str, dict] = {}
    for edition in site.editions:
        name = edition.proceedings.get("publisher")
        if not isinstance(name, str) or not name.strip():
            continue
        entry = site.publisher(name)
        # Aliases fold into their canonical name, or one publisher would be
        # three pages with a third of the evidence each.
        key = entry.get("canonical") or name
        bucket = buckets.setdefault(key, {
            "name": key, "entry": site.publisher(key), "editions": [],
            "conferences": {}, "licences": {},
        })
        bucket["editions"].append(edition)
        bucket["conferences"].setdefault(edition.slug, edition.conference)
        licence = edition.proceedings.get("license") or (
            bucket["entry"].get("default_license"))
        if isinstance(licence, str) and licence:
            bucket["licences"][licence] = bucket["licences"].get(licence, 0) + 1

    rows = []
    for bucket in buckets.values():
        editions = bucket["editions"]
        years = sorted(e.year for e in editions if e.year)
        free = openish = 0
        rated = 0
        for edition in editions:
            if edition.proceedings.get("none"):
                continue
            key = edition.proceedings.get("license")
            if not isinstance(key, str) or not key:
                continue
            rated += 1
            openness = site.licence(key).get("openness")
            free += openness in ("yes", "free")
            openish += openness == "yes"
        entry = bucket["entry"]
        licences = sorted(
            ({"key": key, "count": count, "label": site.licence(key).get("label") or key,
              "openness": site.licence(key).get("openness")}
             for key, count in bucket["licences"].items()),
            key=lambda item: (-item["count"], item["key"]))
        rows.append({
            "name": bucket["name"],
            "slug": slugify(bucket["name"]),
            "url": f"/publisher/{slugify(bucket['name'])}/",
            # Three states, not two. A publisher described in publishers.toml
            # without a `for_profit` line has not been judged either way, and
            # rendering that as "no" asserted something nobody wrote — which
            # put Springer and Elsevier in the non-commercial column.
            "commercial": (bool(entry["for_profit"])
                           if entry.get("for_profit") is not None else None),
            "for_profit": entry.get("for_profit") is True,
            # The bucket's own canonical name, not `name`, which at this point
            # is whatever the last edition of the previous loop happened to
            # say and marked every publisher as undescribed.
            "known": bucket["name"] in site.publishers,
            "note": entry.get("note"),
            "site": entry.get("url"),
            "default_license": entry.get("default_license"),
            "editions": sorted(editions, key=lambda e: (-(e.year or 0), e.acronym)),
            "conferences": sorted(bucket["conferences"].values(),
                                  key=lambda c: sort_key(c.acronym)),
            "licences": licences,
            "rated": rated, "free": free, "open": openish,
            "free_pct": round(100 * free / rated) if rated else None,
            "open_pct": round(100 * openish / rated) if rated else None,
            "free_band": openness_band(round(100 * free / rated) if rated else None),
            "open_band": openness_band(round(100 * openish / rated) if rated else None),
            "first": years[0] if years else None,
            "last": years[-1] if years else None,
        })
        # Charges neither the reader nor the author, as far as this records.
        # Both halves have to be *stated*: an unset `for_profit` is not a
        # denial, so it cannot earn the mark.
        rows[-1]["diamond"] = (rows[-1]["commercial"] is False
                               and (rows[-1]["open_pct"] or 0) >= 95
                               and rows[-1]["rated"] >= 3)
    rows.sort(key=lambda r: (-len(r["editions"]), sort_key(r["name"])))
    # Two names that slugify alike would overwrite each other's page. Rare,
    # but a silent collision loses a whole publisher.
    seen: dict[str, int] = {}
    for row in rows:
        base = row["slug"]
        seen[base] = seen.get(base, 0) + 1
        if seen[base] > 1:
            row["slug"] = f"{base}-{seen[base]}"
            row["url"] = f"/publisher/{row['slug']}/"
    return rows


def series_reach(site: Site, conference: Conference) -> dict | None:
    """How far a series roams, in three numbers.

    A module function rather than a property because it needs the gazetteer,
    which a Conference has no handle on — the same reason the map points are
    built out here.

    Online editions have no place in a count of places, and are reported
    separately rather than silently dropped: "met online twice" is itself a
    fact about a series.
    """
    cities, countries, continents, online = set(), set(), set(), 0
    for edition in conference.editions:
        if edition.online:
            online += 1
            continue
        name = edition.city_name
        if not name:
            continue
        cities.add(name)
        entry = site.cities.get(name) or {}
        if entry.get("country"):
            countries.add(entry["country"])
        if entry.get("continent"):
            continents.add(entry["continent"])
    if not cities and not online:
        return None
    return {"cities": len(cities), "countries": len(countries),
            "continents": len(continents), "online": online}


def series_map_points(site: Site, conference: Conference) -> list[dict]:
    """One pin per city for the map on a conference page.

    Editions grouped by city, not listed one by one: a series that met three
    times in Paris is one place on a map, and three markers on the same spot
    would simply hide each other. Each group carries the year of its most
    recent visit, which is what colours the pin.

    Left out: editions held online, editions that were cancelled or never took
    place, and cities the gazetteer has no coordinates for.
    """
    groups: dict[str, dict] = {}
    for edition in sorted(conference.editions, key=lambda e: e.year):
        if edition.online or edition.status in ("cancelled", "no-edition"):
            continue
        name = edition.city_name
        if not name:
            continue
        place = site.city(name)
        if place.get("lat") is None or place.get("lon") is None:
            continue
        point = groups.setdefault(name, _point(place, links=[], rank=edition.year))
        point["links"].append({"label": edition.key, "url": edition.url})
        point["rank"] = max(point["rank"], edition.year)

    points = sorted(groups.values(), key=lambda p: p["rank"])
    for point in points:
        years = ", ".join(link["label"] for link in point["links"])
        point["tip"] = f"{conference.acronym} {years} \u00b7 {point['title']}"
    return points


def front_map_points(site: "Site") -> list[dict]:
    """One pin per city for the map above the front-page list.

    The same set as the rows tagged `upcoming` — every call still open at
    build time — grouped by city and carrying each call's expiry, so the
    browser can drop the ones that have closed since. Nothing has to be added
    later: a call that has closed cannot reopen without a rebuild, so the set
    only ever shrinks between deploys.

    Left out: calls held online, and venues the gazetteer has no coordinates
    for. The caption under the map says so rather than quietly omitting them.
    """
    now_ts = int(site.now.timestamp())
    groups: dict[str, dict] = {}
    for edition in site.editions:
        if not edition.listed or edition.online:
            continue
        paper = edition.paper
        if paper is None:
            continue
        ts = int(deadline_instant(paper.effective, paper.tz).timestamp())
        if ts < now_ts:
            continue
        name = edition.city_name
        if not name:
            continue
        place = site.city(name)
        if place.get("lat") is None or place.get("lon") is None:
            continue
        point = groups.setdefault(name, _point(place, links=[], rank=ts))
        # The date is formatted here, not in the browser: wording lives in one
        # place, and this one cannot drift from the list beside it.
        point["links"].append({"label": edition.acronym, "url": edition.url,
                               "ts": ts, "note": fmt_date(paper.effective)})
        point["rank"] = min(point["rank"], ts)

    return sorted(groups.values(), key=lambda p: p["rank"])


def place_map_points(places: list[Place]) -> list[dict]:
    """One pin per city, linked to its own page, shaded by how busy it is.

    Used for the map of every city, and for a country's own map. Darker means
    more editions held there, which is the same reading as the conference map
    where darker means more recent: more of whatever the page is about.
    """
    points = []
    for place in places:
        if not place.located or not place.editions:
            continue
        native = place.native
        points.append(_point(
            place,
            rank=len(place.editions),
            tip=(f"{place.display} \u2014 {native}" if native else place.display)
                + f" \u00b7 {len(place.editions)}",
            links=[{"label": f"{len(place.editions)} edition"
                             f"{'s' if len(place.editions) != 1 else ''}"
                             f", {len(place.conferences)} series",
                    "url": place.url}]))
    return sorted(points, key=lambda p: p["rank"])


def render(site: Site, env: Environment) -> int:
    pages = 0
    edition_tpl = env.get_template("edition.html.j2")
    conference_tpl = env.get_template("conference.html.j2")

    for conference in site.conferences.values():
        out = site.out_dir / conference.slug / "index.html"
        write(out, conference_tpl.render(
            conference=conference,
            map_points=series_map_points(site, conference),
            reach=series_reach(site, conference),
            practices=practice_timeline(site, conference),
            licensing=series_licence(site, conference),
            gender=gender_report(site, conference)))
        pages += 1

        # Renamed conferences keep their old URLs alive.
        for alias in conference.raw.get("aliases", []) or []:
            write(site.out_dir / alias / "index.html",
                  redirect_page(conference.url, conference.acronym))
            pages += 1

        for edition in conference.editions:
            out = site.out_dir / conference.slug / edition.key / "index.html"
            write(out, edition_tpl.render(
                edition=edition, conference=conference,
                map_points=venue_point(site, edition.city_name)))
            pages += 1

    return pages


def render_places(site: Site, env: Environment) -> int:
    """A page per city, a page per country, and an index of each.

    These answer a question the rest of the site cannot: not "when is this
    conference" but "what comes to this town". For somebody who would rather
    not fly, that is the more useful question, and the data to answer it has
    been sitting in the gazetteer all along.

    Cities with no editions still get a page — the gazetteer sometimes runs
    ahead of the records — but they are kept out of the indexes, where a row
    reading "0 editions" is noise.
    """
    city_tpl = env.get_template("city.html.j2")
    country_tpl = env.get_template("country.html.j2")
    pages = 0

    for place in site.places.values():
        write(site.out_dir / "city" / place.slug / "index.html",
              city_tpl.render(place=place,
                              country=site.countries.get(place.country_code),
                              map_points=venue_point(site, place.key)))
        pages += 1

    for country in site.countries.values():
        write(site.out_dir / "country" / country.slug / "index.html",
              country_tpl.render(country=country,
                                 map_points=place_map_points(country.cities)))
        pages += 1

    visited = [p for p in site.places.values() if p.editions]
    write(site.out_dir / "city" / "index.html",
          env.get_template("cities.html.j2").render(
              places=sorted(visited, key=lambda p: (-len(p.editions), sort_key(p.display))),
              map_points=place_map_points(visited)))
    write(site.out_dir / "country" / "index.html",
          env.get_template("countries.html.j2").render(
              countries=sorted((c for c in site.countries.values() if c.editions),
                               key=lambda c: (-len(c.editions), sort_key(c.name)))))
    pages += 2

    # The corpus read sideways: not one conference over time, but the whole
    # record year by year. It lives here because it is the same kind of page
    # as the city and country indexes — a question the per-conference pages
    # cannot answer, out of data that was already sitting there.
    trends = corpus_trends(site)
    if trends:
        write(site.out_dir / "trends" / "index.html",
              env.get_template("trends.html.j2").render(
                  trends=trends, ai=ai_report(site)))
        pages += 1

    # Where the record stops, which is the other half of the same question.
    write(site.out_dir / "gaps" / "index.html",
          env.get_template("gaps.html.j2").render(coverage=coverage_report(site)))
    pages += 1

    # A page per publisher. Choosing where to submit is also choosing one of
    # these, and the terms only become legible once several hundred volumes
    # are counted together.
    publishers = publisher_report(site)
    if publishers:
        # Named from the data rather than from a list of mine: who charges
        # neither the reader nor the author is a fact about this corpus, and
        # it should change when the corpus does.
        alternatives = [p for p in publishers if p["diamond"]]
        template = env.get_template("publisher.html.j2")
        for pub in publishers:
            write(site.out_dir / "publisher" / pub["slug"] / "index.html",
                  template.render(pub=pub,
                                  alternatives=[a for a in alternatives
                                                if a["name"] != pub["name"]][:4]))
        # Publishers carrying volumes with no `for_profit` answer, biggest
        # first. The column is only as useful as this list is short.
        unanswered = [p for p in publishers if p["commercial"] is None]
        unanswered.sort(key=lambda p: -len(p["editions"]))
        total = sum(len(p["editions"]) for p in publishers)
        write(site.out_dir / "publisher" / "index.html",
              env.get_template("publishers.html.j2").render(
                  publishers=publishers, total=total,
                  unanswered=unanswered[:12],
                  unanswered_count=len(unanswered),
                  unanswered_volumes=sum(len(p["editions"]) for p in unanswered),
                  described=sum(len(p["editions"]) for p in publishers if p["known"])))
        pages += len(publishers) + 1
    return pages


# --------------------------------------------------------------------------
# Front page
#
# The list depends on today's date, so it cannot be fully static. Rather than
# teaching PHP about the data, the build pre-renders every row with four
# markers standing in for the parts that move, and PHP substitutes them. PHP
# therefore never parses TOML, never knows what a licence is, and cannot drift
# from the generator.
# --------------------------------------------------------------------------

def tags_for(site: "Site", edition: Edition) -> str:
    """Filter tags, baked into the row so filtering is a class toggle.

    `latest` and `defunct` are what keep the default view usable: without them
    the unfiltered list is every edition ever recorded, which is thousands of
    rows and no help to anybody.
    """
    tags = []
    paper = edition.paper
    if paper and deadline_instant(paper.effective, paper.tz) > site.now:
        tags.append("upcoming")
    if edition.is_latest:
        tags.append("latest")
    if edition.conference.defunct or edition.conference.one_off:
        tags.append("defunct")
    if edition.core_rank in ("A*", "A"):
        tags.append("rank-a")
    lic = site.licence(edition.proceedings.get("license"))
    if lic.get("open_license") or lic.get("free_to_read"):
        tags.append("open-access")
    continent = site.city(edition.city_name).get("continent")
    if continent == "EU":
        tags.append("europe")
    elif continent == "AS":
        tags.append("asia")
    return " ".join(tags)


CONTINENT_NAMES = {"EU": "Europe", "AS": "Asia", "NA": "North America",
                   "SA": "South America", "AF": "Africa", "OC": "Oceania"}


def search_text(site: "Site", edition: Edition) -> str:
    """Everything a reader might type, gathered into one attribute.

    Flags replaced country names in the visible row, which silently broke
    searching for "France". Rather than putting the country back and undoing
    the space we gained, the row carries a hidden index: the full place string
    as written in cities.toml (which contains the country), its ISO code, the
    continent in words, and the conference's full title, which never appeared
    in the row at all.
    """
    place = site.city(edition.city_name)
    parts = [
        edition.acronym, edition.conference.acronym, edition.conference.name,
        edition.title, place.get("name") or "", place.get("display") or "",
        place.get("country") or "", CONTINENT_NAMES.get(place.get("continent"), ""),
        edition.proceedings.get("publisher") or "",
        site.licence(edition.proceedings.get("license")).get("label") or "",
        "online" if edition.online else "",
    ]
    for alias in edition.conference.aliases:
        parts.append(alias)
    seen, words = set(), []
    for part in " ".join(str(p) for p in parts if p).lower().split():
        word = part.strip(",.()")
        if word and word not in seen:
            seen.add(word)
            words.append(word)
    return " ".join(words)


TIMELINE_HORIZON_DAYS = 182       # six months, the reader-facing promise
TIMELINE_EMIT_DAYS = 300          # what is embedded, so the set self-corrects
# Eighteen months behind rather than six. Six turned up almost nothing on the
# real corpus, because a call that closed last spring is just as unentered as
# one that closed in September and there is no reason to hide it. The far end
# of the strip holds more series that have quietly ended than series anyone
# forgot to type in, but they sit at the left where they are easy to skim past,
# and each row says how overdue it is.
OVERDUE_BACK_DAYS = 548
OVERDUE_AHEAD_DAYS = 62           # and how far ahead, for calls due any week


def expected_windows(conference: Conference, through: date) -> list[dict]:
    """Where this series' next deadlines fall, if its habits hold.

    One projection, used by both timelines, so the front page and the missing
    page cannot come to disagree about when a call is due. Each entry is the
    window for one expected edition: a band rather than a date, because a band
    is what a handful of past editions supports.

    Nothing is projected without a cadence (§ `Conference.cadence`) and a
    settled window. A series that has already announced something is left
    alone — its real dates are better than any guess about them.
    """
    season = conference.deadline_season
    cadence = conference.cadence
    first = conference.next_edition_year
    if not season or not cadence or not first or not season["settled"] \
            or not season["nothing_announced"]:
        return []
    if conference.defunct or conference.one_off:
        return []               # no edition is coming, so none is expected

    # The deadline's year is offset from its edition's: a call closing in
    # January of the conference year and one closing the previous autumn are
    # both ordinary, and the difference is read off the most recent edition
    # that records both.
    anchor = max((e for e in conference.editions if e.year and e.deadline("paper")),
                 key=lambda e: e.year, default=None)
    if anchor is None:
        return []
    offset = anchor.deadline("paper").effective.year - anchor.year

    windows = []
    year = first
    while len(windows) < 12:
        # `high` can exceed 365 where the window wraps New Year; adding it as
        # a day offset rolls into the following year without a special case.
        opens = date(year + offset, 1, 1) + timedelta(days=season["low"] - 1)
        closes = date(year + offset, 1, 1) + timedelta(days=season["high"] - 1)
        if opens > through:
            break
        windows.append({"year": year, "opens": opens, "closes": closes})
        year += cadence
    return windows


def front_timeline(site: "Site") -> dict:
    """Every open call as a row on one axis, plus what is likely to open next.

    Two kinds of row, and the difference is the whole design problem. A call
    that exists has dates somebody published: abstract, paper, notification,
    and the conference itself. A call that does not exist yet has only a
    habit — the window this series has closed in over its recent editions —
    and that is drawn as a band rather than a point, because a band is what
    the evidence supports. Marking a guess as a date would cost more trust
    than the guess is worth.

    Dates go out as plain ISO strings and the browser does the geometry, for
    one reason: the axis starts at *today*. Pre-rendering it would freeze the
    origin at build time, and the front page is served from a day-old cache.
    The browser also re-filters the set, so a call that closed or a window
    that opened since the last deploy still lands in the right place.
    """
    now = site.now
    today = now.date()
    horizon = today + timedelta(days=TIMELINE_EMIT_DAYS)

    def iso(value: date | None) -> str | None:
        return value.isoformat() if value else None

    calls = []
    for edition in site.editions:
        if not edition.listed:
            continue
        paper = edition.paper
        if paper is None or deadline_instant(paper.effective, paper.tz) < now:
            continue
        if paper.effective > horizon:
            continue
        abstract = edition.deadline("abstract")
        notification = edition.deadline("notification")
        calls.append({
            "label": f"{edition.conference.acronym} {edition.key}",
            "url": edition.url,
            "where": edition.city_name or ("Online" if edition.online else ""),
            "abstract": iso(abstract.effective if abstract else None),
            "paper": iso(paper.effective),
            "tz": paper.tz or "AoE",
            "notification": iso(notification.effective if notification else None),
            "start": iso(edition.starts), "end": iso(edition.event.get("end")),
            # Closing time, so the browser can drop a call that has expired
            # since the deploy without having to know the time-zone rules.
            "closes": int(deadline_instant(paper.effective, paper.tz).timestamp()),
        })
    calls.sort(key=lambda c: (c["paper"], sort_key(c["label"])))

    predicted = []
    for conference in site.conferences.values():
        season = conference.deadline_season
        # The first window still ahead of us. One that has already gone by
        # unrecorded is not this page's business; it belongs on the missing
        # page, which reads the same projection backwards.
        upcoming = [w for w in expected_windows(conference, horizon)
                    if w["closes"] >= today]
        if not season or not upcoming:
            continue
        window = upcoming[0]
        opens, closes, target = window["opens"], window["closes"], window["year"]
        if opens > horizon:
            continue
        predicted.append({
            # The acronym alone, with no year: which edition this will be is
            # not something a window can know, and inventing one would be the
            # part of the guess that reads as a fact. The band says when; the
            # conference page says what.
            "label": conference.acronym,
            "url": conference.url,
            "from": iso(opens), "to": iso(closes),
            "editions": season["editions"],
            "cadence": conference.cadence, "year": target,
            "first_year": season["first_year"], "last_year": season["last_year"],
        })
    predicted.sort(key=lambda p: (p["to"], sort_key(p["label"])))

    return {"calls": calls, "predicted": predicted,
            "horizon": TIMELINE_HORIZON_DAYS, "built": today.isoformat()}


def front_rows(site: "Site", env: Environment) -> list[dict]:
    """Every listed edition, pre-rendered, with its expiry as a UTC timestamp."""
    template = env.get_template("_row.html.j2")
    rows = []
    for edition in site.editions:
        if not edition.listed:
            continue
        paper = edition.paper
        if paper is None:
            continue
        expires = deadline_instant(paper.effective, paper.tz)
        tags = tags_for(site, edition)
        rows.append({
            "ts": int(expires.timestamp()),
            "tags": tags,
            "html": template.render(edition=edition,
                                    conference=edition.conference,
                                    tags=tags,
                                    search=search_text(site, edition),
                                    # Details are carried inline only for the
                                    # current edition of a live series: those
                                    # are the rows a reader actually opens.
                                    with_detail=("latest" in tags.split()
                                                 and "defunct" not in tags.split())),
        })
    return rows


def order_rows(rows: list[dict], now_ts: int) -> list[dict]:
    """Soonest deadline first; once past, most recently closed first.

    Sorting lives here as well as in PHP so the static fallback and the live
    page cannot disagree about the order.
    """
    upcoming = sorted((r for r in rows if r["ts"] >= now_ts), key=lambda r: r["ts"])
    past = sorted((r for r in rows if r["ts"] < now_ts), key=lambda r: -r["ts"])
    return upcoming + past


def fill_row(html: str, ts: int, now_ts: int) -> str:
    """Substitute the parts of a pre-rendered row that depend on today."""
    # Truncate towards zero, as PHP's intdiv() does. Floor division ( // )
    # would make the static fallback disagree with the live page by one day on
    # every past deadline.
    days = int((ts - now_ts) / 86400)
    expires = datetime.fromtimestamp(ts, tz=timezone.utc)
    return (html.replace("@@STEP@@", step_for(days))
                .replace("@@WIDTH@@", f"{gauge_width(days)}%")
                .replace("@@COUNT@@", humanise(days))
                .replace("@@EXPIRES@@", expires.strftime("%Y-%m-%dT%H:%M:%SZ"))
                .replace("@@PAST@@", "" if days >= 0 else " is-past"))


def render_front(site: "Site", env: Environment) -> int:
    """Build the front page: shell, row data, static fallback, and the PHP.

    Everything is keyed by a fingerprint of the generated content. Dating the
    cache alone is not enough: a rebuild on the same day — or a deploy — would
    leave yesterday's HTML in place until midnight, and the browser would pair
    it with the new JavaScript. That failure is silent and total, so the cache
    key has to move whenever the content does.
    """
    rows = front_rows(site, env)
    now_ts = int(site.now.timestamp())
    ordered = order_rows(rows, now_ts)

    counts = Counter()
    for row in ordered:
        counts["total"] += 1
        for tag in row["tags"].split():
            counts[tag] += 1
    # A plain dict, not the Counter: Counter.total is a method in Python 3.10+,
    # so `counts.total` in a template renders the bound method rather than the
    # number. `total` counts what is visible by default — the latest edition of
    # each live series — not every row in the table.
    visible = sum(1 for r in ordered
                  if "latest" in r["tags"].split() and "defunct" not in r["tags"].split())
    counts = {key: counts.get(key, 0)
              for key in ("upcoming", "open-access", "rank-a", "europe", "asia", "defunct")}
    counts["total"] = visible
    counts["earlier"] = len(ordered) - sum(
        1 for r in ordered if "latest" in r["tags"].split())

    shell = env.get_template("front.html.j2").render(
        counts=counts, map_points=front_map_points(site),
        timeline=front_timeline(site))
    name = site.config["site"]["front_page"]

    payload = shell + "".join(r["html"] for r in ordered)
    fingerprint = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
    site.fingerprint = fingerprint

    # 1. The shell, with a marker where the rows go.
    write(site.out_dir / "_data" / "shell.html", shell)

    # 2. The rows, as a PHP array. A .php file is never served as source, so
    #    the data cannot be fetched directly whatever the server config.
    # No build timestamp here: it would change on every run and make this file
    # the one thing a deploy always re-uploads. The stamp that matters is in
    # the page itself, where a reader can see it.
    lines = ["<?php", "// Generated by build.py — do not edit.", "return ["]
    for row in ordered:
        lines.append("  [%d, %s]," % (row["ts"], php_string(row["html"])))
    lines.append("];")
    write(site.out_dir / "_data" / "rows.php", "\n".join(lines) + "\n")
    write(site.out_dir / "_data" / "version.txt", fingerprint + "\n")

    # A shared secret that lets you force a rebuild from a browser. Without it
    # the only way to test the cache on the live server is to wait for midnight
    # UTC or delete a file over FTP. Leave `debug_token` empty in site.toml to
    # switch the feature off entirely.
    token = str(site.config.get("build", {}).get("debug_token") or "").strip()
    write(site.out_dir / "_data" / "token.txt", token + "\n")

    # Any cache from an earlier build is now wrong: its HTML predates the
    # assets sitting beside it. Remove it here as well as keying by
    # fingerprint, so a local rebuild is clean even before the first request.
    for stale in (site.out_dir / "cache").glob("front-*.html"):
        stale.unlink()

    # 3. The static fallback, correct as of the build.
    filled = "\n".join(fill_row(r["html"], r["ts"], now_ts) for r in ordered)
    fallback = (shell.replace("<!--ROWS-->", filled)
                     .replace("<!--ORDERED-->", site.now.strftime("%-d %b %Y, %H:%M") + " UTC")
                     .replace("<!--ORDERED-ISO-->", site.now.strftime("%Y-%m-%d")))
    write(site.out_dir / f"{name}.fallback.html", fallback)

    # 4. The live page.
    write(site.out_dir / f"{name}.php", front_php(name))

    return len(ordered)


FRONT_PHP = r"""<?php
/**
 * @@NAME@@.php — the front page.
 *
 * The list is ordered by what closes next, so it changes every day and cannot
 * be a static file. It is also the same for every visitor on a given day, so
 * it is built once and then served from a cache: as fast as static, always
 * correct.
 *
 * This file knows nothing about the data. The generator pre-renders each row
 * and leaves four markers for the parts that depend on today's date; all this
 * does is sort, substitute and concatenate. Nothing here can drift out of step
 * with the generator, because there is nothing here to drift.
 *
 * Any failure at all falls through to the static fallback, which the build
 * writes with the ordering as of the last deploy. The worst case is an order a
 * few days stale, never a blank page.
 */

declare(strict_types=1);

const CACHE_DIR = __DIR__ . '/cache';
const FALLBACK  = __DIR__ . '/@@NAME@@.fallback.html';
const DATA_DIR  = __DIR__ . '/_data';
const KEEP_DAYS = 7;

function serve_fallback(): void
{
    if (is_readable(FALLBACK)) {
        readfile(FALLBACK);
    } else {
        http_response_code(500);
        echo '<!DOCTYPE html><meta charset="utf-8"><title>Temporarily unavailable</title>'
           . '<p>The list is temporarily unavailable. Please try again shortly.</p>';
    }
    exit;
}

/** Days until a deadline expires; negative once it has passed. */
function days_until(int $expires, int $now): int
{
    return intdiv($expires - $now, 86400);
}

/** Five discrete urgency steps, matching step_for() in build.py. */
function step_for(int $days): string
{
    if ($days < 0)  return 'past';
    if ($days <= 3) return 'd0';
    if ($days <= 7) return 'd1';
    if ($days <= 14) return 'd2';
    if ($days <= 30) return 'd3';
    return 'd4';
}

function gauge_width(int $days): int
{
    if ($days < 0) return 0;
    return max(4, min(100, (int) round(100 * $days / 30)));
}

/** Must match humanise() in build.py, word for word. */
function humanise(int $days): string
{
    if ($days < 0) {
        $n = abs($days);
        if ($n === 0) return 'closed today';
        if ($n <= 365) return sprintf('closed %d day%s ago', $n, $n === 1 ? '' : 's');
        $years = (int) round($n / 365.25);
        return $years <= 1 ? 'closed about a year ago'
                           : sprintf('closed about %d years ago', $years);
    }
    if ($days === 0) return 'closes today';
    if ($days === 1) return 'tomorrow';
    return sprintf('in %d days', $days);
}

/** Remove yesterday's caches. Cheap, and stops the directory growing forever. */
function sweep_cache(string $keepFile): void
{
    // Anything from a previous build is dead the moment a new one lands, so
    // sweep by name as well as by age.
    $cutoff = time() - KEEP_DAYS * 86400;
    foreach (glob(CACHE_DIR . '/front-*.html') ?: [] as $old) {
        if ($old === $keepFile) continue;
        if (@filemtime($old) < $cutoff || basename($old) !== basename($keepFile)) {
            @unlink($old);
        }
    }
}

/**
 * Write atomically: a temporary file in the same directory, then rename.
 * rename() is atomic on one filesystem, so a second request arriving mid-write
 * never sees a truncated page.
 */
function cache_write(string $target, string $html): void
{
    $tmp = @tempnam(CACHE_DIR, 'front');
    if ($tmp === false) return;
    if (@file_put_contents($tmp, $html) === false) { @unlink($tmp); return; }
    @chmod($tmp, 0644);
    if (!@rename($tmp, $target)) { @unlink($tmp); }
}

// The cache key carries both the day and a fingerprint of the generated
// content. The day makes the countdowns refresh; the fingerprint makes a
// rebuild or a deploy take effect at once, instead of serving yesterday's HTML
// next to today's JavaScript until midnight.
$version = @file_get_contents(DATA_DIR . '/version.txt');
$version = is_string($version) ? trim($version) : 'x';
$cacheFile = CACHE_DIR . '/front-' . gmdate('Y-m-d') . '-' . $version . '.html';

// ?refresh=<token> rebuilds now and reports what happened, so the cache can be
// exercised on the live server without waiting for midnight UTC. The token is
// set in site.toml; an empty token disables this entirely.
$token = @file_get_contents(DATA_DIR . '/token.txt');
$token = is_string($token) ? trim($token) : '';
$forced = $token !== ''
       && isset($_GET['refresh'])
       && hash_equals($token, (string) $_GET['refresh']);
if ($forced) {
    @unlink($cacheFile);
}

if (!$forced && is_readable($cacheFile)) {
    header('Content-Type: text/html; charset=utf-8');
    header('X-Front-Cache: hit');
    readfile($cacheFile);
    exit;
}

try {
    $shell = @file_get_contents(DATA_DIR . '/shell.html');
    if ($shell === false) serve_fallback();

    /** @var array<int, array{0:int,1:string}> $rows */
    $rows = @include DATA_DIR . '/rows.php';
    if (!is_array($rows)) serve_fallback();

    $now = time();

    // Soonest first while open; once closed, most recently closed first.
    $upcoming = $past = [];
    foreach ($rows as $row) {
        if ($row[0] >= $now) { $upcoming[] = $row; } else { $past[] = $row; }
    }
    usort($upcoming, static fn(array $a, array $b): int => $a[0] <=> $b[0]);
    usort($past, static fn(array $a, array $b): int => $b[0] <=> $a[0]);

    $out = [];
    foreach (array_merge($upcoming, $past) as [$expires, $html]) {
        $days = days_until($expires, $now);
        $out[] = strtr($html, [
            '@@STEP@@'    => step_for($days),
            '@@WIDTH@@'   => gauge_width($days) . '%',
            '@@COUNT@@'   => humanise($days),
            '@@EXPIRES@@' => gmdate('Y-m-d\\TH:i:s\\Z', $expires),
            '@@PAST@@'    => $days < 0 ? ' is-past' : '',
        ]);
    }

    $page = str_replace('<!--ROWS-->', implode("\n", $out), $shell);
    // Stamp when the ordering was computed. A visitor's browser compares this
    // to today and shows a banner if it has not moved — which is the only
    // outward sign that PHP has failed and the static fallback is being served.
    $page = str_replace(
        ['<!--ORDERED-->', '<!--ORDERED-ISO-->'],
        [gmdate('j M Y, H:i') . ' UTC', gmdate('Y-m-d')],
        $page);

    if (is_dir(CACHE_DIR) && is_writable(CACHE_DIR)) {
        cache_write($cacheFile, $page);
        sweep_cache($cacheFile);
    }

    header('Content-Type: text/html; charset=utf-8');
    header('X-Front-Cache: miss');
    echo $page;

    if ($forced) {
        printf("\n<!-- refresh report\n"
             . "  php            %s (%s)\n"
             . "  utc date       %s\n"
             . "  version        %s\n"
             . "  rows           %d\n"
             . "  cache dir      %s\n"
             . "  cache writable %s\n"
             . "  cache file     %s\n"
             . "  written        %s\n"
             . "-->\n",
            PHP_VERSION, PHP_SAPI, gmdate('c'), $version, count($rows),
            CACHE_DIR,
            is_writable(CACHE_DIR) ? 'yes' : 'NO',
            basename($cacheFile),
            is_readable($cacheFile) ? 'yes, ' . filesize($cacheFile) . ' bytes' : 'NO');
    }
} catch (Throwable $e) {
    serve_fallback();
}
"""


def php_string(text: str) -> str:
    """A single-quoted PHP literal: only two characters need escaping."""
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def front_php(name: str) -> str:
    return FRONT_PHP.replace("@@NAME@@", name)


# --------------------------------------------------------------------------
# Hand-written pages
#
# Files in pages/ are yours. The build renders them into the site chrome and
# never writes to them, so nothing here can overwrite your prose.
#
# A deliberately small Markdown subset, so there is no dependency to install
# and no parser to debug. Anything it does not cover, write as HTML: a line
# starting with "<" is passed through untouched.
# --------------------------------------------------------------------------

RE_MD_LINK = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
RE_MD_CODE = re.compile(r"`([^`]+)`")
RE_MD_BOLD = re.compile(r"\*\*([^*]+)\*\*")
RE_MD_ITALIC = re.compile(r"(?<![*\w])\*([^*]+)\*(?!\*)")


def inline_markdown(text: str, escape: bool = True) -> str:
    if escape:
        text = (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
    text = RE_MD_CODE.sub(r"<code>\1</code>", text)
    text = RE_MD_BOLD.sub(r"<strong>\1</strong>", text)
    text = RE_MD_ITALIC.sub(r"<em>\1</em>", text)
    text = RE_MD_LINK.sub(r'<a href="\2">\1</a>', text)
    return text


RE_MD_COMMENT = re.compile(r"<!--.*?-->", re.S)


def escape_html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_markdown(source: str) -> tuple[str, str]:
    """Return (title, html). The title is the first level-one heading."""
    # Comments are notes to the editor, not content. Strip them whole: they
    # span several lines, so a line-by-line pass would emit the middle of one
    # as if it were text.
    source = RE_MD_COMMENT.sub("", source)
    html: list[str] = []
    title = ""
    paragraph: list[str] = []
    list_kind: str | None = None
    verbatim: str | None = None   # "fence" or the tag we are waiting to close

    def flush_paragraph() -> None:
        nonlocal paragraph
        if paragraph:
            html.append("<p>" + inline_markdown(" ".join(paragraph)) + "</p>")
            paragraph = []

    def flush_list() -> None:
        nonlocal list_kind
        if list_kind:
            html.append(f"</{list_kind}>")
            list_kind = None

    for raw in source.splitlines():
        line = raw.rstrip()
        stripped = line.strip()

        # Inside a code block, nothing is interpreted and nothing is joined:
        # blank lines, indentation and line breaks are the content.
        if verbatim == "fence":
            if stripped.startswith("```"):
                html.append("</code></pre>")
                verbatim = None
            else:
                html.append(escape_html(line))
            continue
        if verbatim:
            html.append(line)
            if f"</{verbatim}>" in stripped:
                verbatim = None
            continue

        if stripped.startswith("```"):
            flush_paragraph()
            flush_list()
            html.append("<pre><code>")
            verbatim = "fence"
            continue

        if not stripped:
            flush_paragraph()
            flush_list()
            continue

        # Escape hatch: raw HTML, passed through as written. When it opens a
        # block that must keep its own line breaks, stay verbatim until it
        # closes — otherwise the lines inside get folded into a paragraph.
        if stripped.startswith("<"):
            flush_paragraph()
            flush_list()
            html.append(line)
            opening = re.match(r"^<(pre|table|ul|ol|blockquote|figure|div)\b", stripped)
            if opening and f"</{opening.group(1)}>" not in stripped:
                verbatim = opening.group(1)
            continue

        heading = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if heading:
            flush_paragraph()
            flush_list()
            level = len(heading.group(1))
            text = inline_markdown(heading.group(2))
            if level == 1 and not title:
                title = re.sub(r"<[^>]+>", "", text)
            anchor = re.sub(r"[^a-z0-9]+", "-", heading.group(2).lower()).strip("-")
            html.append(f'<h{level} id="{anchor}">{text}</h{level}>')
            continue

        if stripped in ("---", "***"):
            flush_paragraph()
            flush_list()
            html.append("<hr>")
            continue

        bullet = re.match(r"^[-*]\s+(.*)$", stripped)
        numbered = re.match(r"^\d+\.\s+(.*)$", stripped)
        if bullet or numbered:
            flush_paragraph()
            wanted = "ul" if bullet else "ol"
            if list_kind != wanted:
                flush_list()
                html.append(f"<{wanted}>")
                list_kind = wanted
            item = (bullet or numbered).group(1)
            html.append("<li>" + inline_markdown(item) + "</li>")
            continue

        if stripped.startswith("> "):
            flush_paragraph()
            flush_list()
            html.append("<blockquote>" + inline_markdown(stripped[2:]) + "</blockquote>")
            continue

        paragraph.append(stripped)

    flush_paragraph()
    flush_list()
    return title, "\n".join(html)


def render_pages(site: Site, env: Environment) -> int:
    """Render pages/*.md and pages/*.html into the site chrome.

    Reads only. Nothing in this function writes to pages/, so your prose
    survives every rebuild, every schema change and every future edit of mine.
    """
    folder = site.root / "pages"
    if not folder.is_dir():
        return 0

    template = env.get_template("page.html.j2")
    count = 0
    for path in sorted(folder.iterdir()):
        if path.suffix.lower() not in (".md", ".html"):
            continue
        # Files starting with _ are fragments pulled into the chrome, not pages.
        if path.name.startswith("_"):
            continue
        source = path.read_text(encoding="utf-8")
        if path.suffix.lower() == ".md":
            title, body = render_markdown(source)
        else:
            match = re.search(r"<h1[^>]*>(.*?)</h1>", source, re.S)
            title = re.sub(r"<[^>]+>", "", match.group(1)) if match else path.stem.title()
            body = source
        # Marked safe because this HTML is what we just produced from your
        # file, not anything a visitor supplied.
        write(site.out_dir / path.stem / "index.html",
              template.render(page_title=title, page_body=Markup(body), slug=path.stem))
        count += 1
    return count


def redirect_page(target: str, label: str) -> str:
    """A static redirect that also works if mod_rewrite is unavailable."""
    return (
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        f'<meta http-equiv="refresh" content="0; url={target}">\n'
        f'<link rel="canonical" href="{target}">\n'
        '<meta name="robots" content="noindex">\n'
        f'<title>Moved to {label}</title>\n</head>\n<body>\n'
        f'<p>This conference is now at <a href="{target}">{label}</a>.</p>\n'
        '</body>\n</html>\n'
    )


# Files that belong in the repository but not on the web server.
ASSET_EXCLUDES = shutil.ignore_patterns("*.md", "*.sh", ".*", "__pycache__")


def copy_cfps(site: Site) -> int:
    """Publish the collected calls beside the edition pages that cite them."""
    copied = 0
    for conference in site.conferences.values():
        source = site.data_dir / conference.slug / "cfp"
        if not source.is_dir():
            continue
        for edition in conference.editions:
            for cfp in edition.cfps:
                name = str(cfp.get("file", "")).split("/")[-1]
                origin = source / name
                if not origin.exists():
                    site.warn(f"{conference.slug}/{edition.key}: {name} is referenced "
                              f"but not in {source}")
                    continue
                target = site.out_dir / conference.slug / edition.key / "cfp" / name
                copy_if_changed(origin, target)
                copied += 1
    return copied


def read_cfp_text(site: Site, edition: Edition, cfp: dict) -> str | None:
    name = str(cfp.get("file", "")).split("/")[-1]
    path = site.data_dir / edition.slug / "cfp" / name
    if not path.exists():
        return None
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def same_file(source: Path, target: Path) -> bool:
    if not target.exists():
        return False
    a, b = source.stat(), target.stat()
    return a.st_size == b.st_size and int(a.st_mtime) == int(b.st_mtime)


def copy_if_changed(source: Path, target: Path) -> bool:
    """Copy preserving the modification time, and only when needed."""
    if same_file(source, target):
        WRITTEN["unchanged"] += 1
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    WRITTEN["written"] += 1
    return True


def export_data(site: Site) -> dict:
    """Publish the whole corpus as JSON and CSV.

    Written flat and complete: someone taking the data should not have to know
    how this site models rounds or extensions. Dates are ISO, one row per
    edition, and the announced-versus-effective distinction survives as two
    separate columns rather than being flattened away.
    """
    rows = []
    for edition in sorted(site.editions, key=lambda e: (e.slug, e.key)):
        conference = edition.conference
        place = site.city(edition.city_name)
        paper = edition.deadline("paper")
        abstract = edition.deadline("abstract")
        notification = edition.deadline("notification")
        counts = edition.counts

        rows.append({
            "slug": edition.slug,
            "acronym": conference.acronym,
            "year": edition.key,
            "edition": edition.raw.get("edition"),
            "title": edition.title,
            "url": edition.website,
            "page": f"{site.config['site']['base_url']}{edition.url}",
            "status": edition.status,
            "abstract_deadline": abstract.effective.isoformat() if abstract else None,
            "paper_deadline": paper.effective.isoformat() if paper else None,
            "paper_deadline_announced": paper.announced.isoformat() if paper else None,
            "paper_extended_days": paper.extension_days if paper else None,
            "notification": notification.effective.isoformat() if notification else None,
            "timezone": edition.tz,
            "event_start": edition.starts.isoformat() if edition.starts else None,
            "event_end": (edition.event.get("end").isoformat()
                          if isinstance(edition.event.get("end"), date) else None),
            "city": edition.city_name,
            "country": place.get("country"),
            "continent": place.get("continent"),
            "lat": place.get("lat"),
            "lon": place.get("lon"),
            "online": bool(edition.online),
            "publisher": edition.proceedings.get("publisher"),
            "license": edition.proceedings.get("license"),
            "doi": "; ".join(edition.dois) or None,
            "core_rank": edition.core_rank,
            "submitted": counts[1] if counts else None,
            "accepted": counts[0] if counts else None,
            "acceptance_rate": round(edition.rate, 1) if edition.rate else None,
            "format": edition.format,
            "dblp": conference.links.get("dblp"),
        })

    # The date the data was last edited, not the build clock: a rebuild that
    # changes nothing should produce a byte-identical file, so a deploy has
    # nothing to send.
    latest = max((e.source_mtime for e in site.editions if e.source_mtime),
                 default=site.now)

    payload = {
        "generated": latest.isoformat(),
        "source": site.config["site"]["base_url"],
        "licence": site.config["site"].get("data_licence", ""),
        "licence_url": site.config["site"].get("data_licence_url", ""),
        "count": len(rows),
        "editions": rows,
    }
    write(site.out_dir / "data" / "conferences.json",
          json.dumps(payload, indent=1, ensure_ascii=False, default=str) + "\n")

    import csv as csv_module
    import io
    buffer = io.StringIO()
    if rows:
        writer = csv_module.DictWriter(buffer, fieldnames=list(rows[0]),
                                       lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    write(site.out_dir / "data" / "conferences.csv", buffer.getvalue())

    # One file per series as well: the conference pages link to it, and it is
    # the natural unit for anyone interested in a single venue's history.
    by_slug: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_slug[row["slug"]].append(row)

    for slug, editions in by_slug.items():
        conference = site.conferences[slug]
        write(site.out_dir / "data" / f"{slug}.json",
              json.dumps({
                  "generated": max((e.source_mtime for e in conference.editions
                                    if e.source_mtime), default=latest).isoformat(),
                  "source": f"{site.config['site']['base_url']}{conference.url}",
                  "licence": site.config["site"].get("data_licence", ""),
                  "acronym": conference.acronym,
                  "name": conference.name,
                  "count": len(editions),
                  "editions": editions,
              }, indent=1, ensure_ascii=False, default=str) + "\n")

    return {"rows": len(rows), "files": len(by_slug) + 2,
            "json_kb": len(json.dumps(payload, default=str)) // 1024}


# The calendars that mirror the front-page chips: slug, tag, name, blurb. The
# region feeds follow the edition, not the series — a conference that meets in
# Lisbon one year and Kyoto the next belongs in both, which is what somebody
# subscribing to "deadlines for conferences in Europe" is asking for.
FILTERED_FEEDS = (
    ("core-a", "rank-a", "CS deadlines — CORE A* and A",
     "Submission deadlines for conferences ranked CORE A* or A in the year they met."),
    ("open-access", "open-access", "CS deadlines — open access",
     "Submission deadlines for conferences whose proceedings are free to read."),
    ("europe", "europe", "CS deadlines — Europe",
     "Submission deadlines for conferences meeting in Europe."),
    ("asia", "asia", "CS deadlines — Asia",
     "Submission deadlines for conferences meeting in Asia."),
)


def render_calendars(site: Site) -> int:
    """Write the .ics feeds. Paths are permanent so they can be subscribed to."""
    base = site.config["site"]["base_url"]
    written = 0
    problems: list[str] = []

    def emit(path: Path, calendar) -> None:
        nonlocal written
        text = calendar.render()
        for problem in calendars.check(text):
            problems.append(f"{path.name}: {problem}")
        write(path, text)
        written += 1

    deadlines = calendars.Calendar(
        "CS conference deadlines",
        "Submission deadlines in theoretical computer science. " + base,
        site.now)
    calendars.deadline_events(site, deadlines, site.editions)
    emit(site.out_dir / "ics" / "deadlines.ics", deadlines)

    events = calendars.Calendar(
        "CS conferences",
        "When theoretical computer science conferences actually meet. " + base,
        site.now)
    calendars.event_events(site, events, site.editions)
    emit(site.out_dir / "ics" / "events.ics", events)

    both = calendars.Calendar(
        "CS conferences and deadlines",
        "Deadlines and conference dates together. " + base,
        site.now)
    calendars.deadline_events(site, both, site.editions)
    calendars.event_events(site, both, site.editions)
    emit(site.out_dir / "ics" / "all.ics", both)

    # One feed per filter on the front page. "Every deadline in theoretical
    # computer science" is more than anyone wants in their calendar; "the A*
    # ones" is the real request, and doing it by hand means subscribing to
    # forty per-conference feeds. The selection comes from tags_for(), the
    # same function that writes the chips, so a feed cannot come to disagree
    # with the chip that describes it.
    tagged = {id(e): tags_for(site, e).split() for e in site.editions}
    for slug, tag, name, blurb in FILTERED_FEEDS:
        chosen = [e for e in site.editions if tag in tagged[id(e)]]
        if not chosen:
            continue
        feed = calendars.Calendar(name, blurb + " " + base, site.now)
        calendars.deadline_events(site, feed, chosen)
        emit(site.out_dir / "ics" / f"{slug}.ics", feed)

    # One per conference, with no window: subscribing to a series is a way of
    # keeping its whole history to hand.
    for conference in site.conferences.values():
        feed = calendars.Calendar(
            f"{conference.acronym} — deadlines and dates",
            f"Every recorded edition of {conference.acronym}. {base}{conference.url}",
            site.now)
        calendars.deadline_events(site, feed, conference.editions, window_days=36500)
        calendars.event_events(site, feed, conference.editions, window_days=36500)
        if len(feed):
            emit(site.out_dir / conference.slug / f"{conference.slug}.ics", feed)

    for problem in problems:
        site.warn(f"calendar: {problem}")
    return written


def event_jsonld(site: Site, edition: Edition) -> str | None:
    """schema.org markup for an edition.

    This is the one piece of SEO worth real effort here: a search engine can
    read a page and guess it is about a conference, but it cannot reliably tell
    the submission deadline from the notification date from the dates it meets.
    Stating them removes the guess.

    Written only where the dates are actually known — marking up an edition
    whose dates we do not have would be asserting something we have avoided
    asserting everywhere else.
    """
    if not edition.starts or edition.status in ("cancelled", "no-edition"):
        return None

    base = site.config["site"]["base_url"]
    place = site.city(edition.city_name)

    data: dict = {
        "@context": "https://schema.org",
        "@type": "Event",
        "name": edition.acronym,
        "startDate": edition.starts.isoformat(),
        "eventStatus": "https://schema.org/EventScheduled",
        "url": f"{base}{edition.url}",
        "isAccessibleForFree": False,
    }
    if edition.title and edition.title != edition.acronym:
        data["description"] = edition.title

    end = edition.event.get("end")
    if isinstance(end, date):
        data["endDate"] = end.isoformat()

    if edition.online:
        data["eventAttendanceMode"] = "https://schema.org/OnlineEventAttendanceMode"
        data["location"] = {"@type": "VirtualLocation", "url": edition.website or f"{base}{edition.url}"}
    elif place.get("name"):
        data["eventAttendanceMode"] = (
            "https://schema.org/MixedEventAttendanceMode" if edition.event.get("hybrid")
            else "https://schema.org/OfflineEventAttendanceMode")
        # The venue names the Place when we have it; the city stays in the
        # address, where a search engine expects to find it. Without a venue
        # the city has to do both jobs.
        location: dict = {"@type": "Place",
                          "name": edition.venue or place["name"],
                          "address": {"@type": "PostalAddress",
                                      "addressLocality": place.get("display") or place["name"]}}
        if place.get("country"):
            location["address"]["addressCountry"] = place["country"]
        if place.get("lat") is not None and place.get("lon") is not None:
            location["geo"] = {"@type": "GeoCoordinates",
                               "latitude": place["lat"], "longitude": place["lon"]}
        data["location"] = location

    organizer = edition.website
    if organizer:
        data["sameAs"] = organizer

    # The whole point: naming which date is which.
    paper = edition.deadline("paper")
    if paper:
        data["subEvent"] = [{
            "@type": "Event",
            "name": f"{edition.acronym} — paper submission deadline",
            "startDate": paper.effective.isoformat(),
            "url": f"{base}{edition.url}",
            "eventAttendanceMode": "https://schema.org/OnlineEventAttendanceMode",
            "location": {"@type": "VirtualLocation",
                         "url": edition.website or f"{base}{edition.url}"},
        }]

    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def render_sitemap(site: Site) -> int:
    """A sitemap, and a robots.txt that agrees with it.

    Crawlers reach almost everything here by following links — the front page
    lists every live series, each series lists its editions. What a sitemap
    adds is `lastmod`: a crawler that knows a page has not changed since March
    can spend its budget elsewhere, which matters at fifteen hundred pages.

    While `draft` is set, the sitemap is still written but robots.txt refuses
    everything. Belt and braces alongside the noindex on each page: a stray
    link into a half-built site should not get it indexed.
    """
    base = site.config["site"]["base_url"].rstrip("/")
    draft = bool(site.config["site"].get("draft"))

    entries: list[tuple[str, str | None, str]] = [("/", None, "daily")]
    for name in ("about", "submit", "data", "ics"):
        folder = site.root / "pages"
        if (folder / f"{name}.md").exists() or (folder / f"{name}.html").exists():
            entries.append((f"/{name}/", None, "monthly"))

    # Place pages change only when an edition moves, so they get the newest
    # mtime of the editions they list, and "yearly" for a city nothing is
    # scheduled in. A crawler that spends its budget on 475 static city pages
    # has none left for the deadlines.
    entries.append(("/city/", None, "weekly"))
    entries.append(("/country/", None, "weekly"))
    for place in site.places.values():
        if not place.editions:
            continue
        newest = max((e.source_mtime for e in place.editions if e.source_mtime),
                     default=None)
        entries.append((place.url,
                        newest.date().isoformat() if newest else None, "monthly"))
    for country in site.countries.values():
        if not country.editions:
            continue
        newest = max((e.source_mtime for e in country.editions if e.source_mtime),
                     default=None)
        entries.append((country.url,
                        newest.date().isoformat() if newest else None, "monthly"))

    for conference in site.conferences.values():
        newest = max((e.source_mtime for e in conference.editions if e.source_mtime),
                     default=None)
        entries.append((conference.url,
                        newest.date().isoformat() if newest else None, "weekly"))
        for edition in conference.editions:
            stamp = (edition.source_mtime.date().isoformat()
                     if edition.source_mtime else None)
            # A closed edition will not change again; a live one might.
            paper = edition.paper
            changes = "weekly" if (paper and paper.effective >= date.today()) else "yearly"
            entries.append((edition.url, stamp, changes))

    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for path, modified, frequency in entries:
        lines.append("  <url>")
        lines.append(f"    <loc>{base}{path}</loc>")
        if modified:
            lines.append(f"    <lastmod>{modified}</lastmod>")
        lines.append(f"    <changefreq>{frequency}</changefreq>")
        lines.append("  </url>")
    lines.append("</urlset>")
    write(site.out_dir / "sitemap.xml", "\n".join(lines) + "\n")

    if draft:
        robots = ("# The site is still being assembled: nothing here is ready to be\n"
                  "# indexed. Set draft = false in site.toml to open it up.\n"
                  "User-agent: *\n"
                  "Disallow: /\n")
    else:
        robots = ("User-agent: *\n"
                  "Allow: /\n"
                  "\n"
                  "# Build artefacts and the previous version of the site.\n"
                  "Disallow: /cache/\n"
                  "Disallow: /_data/\n"
                  "Disallow: /old/\n"
                  "\n"
                  f"Sitemap: {base}/sitemap.xml\n")
    write(site.out_dir / "robots.txt", robots)

    return len(entries)


def render_server_files(site: Site, env: Environment) -> None:
    """The 404 page and the .htaccess, generated so they are deployed.

    Both were previously left for hand-installation, which is why a mistyped
    URL fell through to the host's own error page: nothing on the server told
    Apache otherwise.
    """
    template = env.get_template("page.html.j2")
    body = (
        '<h1 id="not-found">Not found</h1>'
        '<p>There is no page at that address. It may never have existed, or a '
        'conference may have been renamed since you followed the link.</p>'
        '<p><a href="/">Back to the list of deadlines</a>, or try the search box '
        'there &mdash; it matches acronyms, full titles, cities and countries.</p>'
        '<p>If a link on this site brought you here, that is a bug worth '
        f'<a href="{site.config["contact"]["form"]}">reporting</a>.</p>'
    )
    write(site.out_dir / "404.html",
          template.render(page_title="Not found", page_body=Markup(body), slug="404"))

    front = site.config["site"]["front_page"]
    rules = HTACCESS.replace("@@FRONT@@", front)

    # Your own directives — redirects for pages kept from the old site, and
    # anything else Apache needs to know that the generator cannot infer.
    # Appended last so they can override what precedes them.
    extra = site.root / "pages" / "_htaccess.conf"
    if extra.exists():
        rules += ("\n# ---- from pages/_htaccess.conf ----\n"
                  + RE_MD_COMMENT.sub("", extra.read_text(encoding="utf-8")).strip()
                  + "\n")

    write(site.out_dir / ".htaccess", rules)


HTACCESS = """# Generated by build.py — edit the template in build.py, not this file.

# Every page is a directory holding index.html, so no URL shows a file
# extension. Apache appends the missing trailing slash by itself.
DirectoryIndex @@FRONT@@.php index.php index.html
DirectorySlash On
Options -Indexes

# A mistyped URL should land on our own page, not the host's.
ErrorDocument 404 /404.html

# If PHP fails, fall back to the static snapshot of the front page: a slightly
# stale ordering beats a blank page.
ErrorDocument 500 /@@FRONT@@.fallback.html

# Sources and build artefacts are not for serving.
<IfModule mod_authz_core.c>
    <FilesMatch "\\.(toml|tsv)$">
        Require all denied
    </FilesMatch>
</IfModule>
<IfModule !mod_authz_core.c>
    <FilesMatch "\\.(toml|tsv)$">
        Order allow,deny
        Deny from all
    </FilesMatch>
</IfModule>

AddDefaultCharset UTF-8
AddType text/calendar .ics
AddType application/json .json

<IfModule mod_deflate.c>
    AddOutputFilterByType DEFLATE text/html text/css text/plain \\
        application/javascript application/json text/calendar
</IfModule>

<IfModule mod_expires.c>
    ExpiresActive On
    # Assets carry a ?v= fingerprint, so they can be cached hard.
    ExpiresByType text/css "access plus 1 year"
    ExpiresByType application/javascript "access plus 1 year"
    ExpiresByType image/svg+xml "access plus 1 month"
    ExpiresByType font/woff2 "access plus 1 year"
    # Calendars are polled by subscribers: an extension must reach them soon.
    ExpiresByType text/calendar "access plus 1 hour"
    ExpiresByType text/html "access plus 1 hour"
</IfModule>
"""


def copy_assets(site: Site) -> None:
    """Mirror assets/ into the output, file by file.

    Deleting the directory and copying it back would reset every modification
    time, which is exactly what makes a deploy re-upload the fonts every time.
    """
    source = site.root / site.config["build"]["assets"]
    if not source.is_dir():
        return
    target = site.out_dir / "assets"

    wanted: set[Path] = set()
    for path in source.rglob("*"):
        if path.is_dir():
            continue
        relative = path.relative_to(source)
        if any(part.startswith(".") for part in relative.parts):
            continue
        if path.suffix.lower() in (".md", ".sh"):
            continue
        destination = target / relative
        wanted.add(destination)
        copy_if_changed(path, destination)

    # Anything left behind from an earlier build no longer belongs here.
    if target.exists():
        for path in sorted(target.rglob("*"), reverse=True):
            if path.is_file() and path not in wanted:
                path.unlink()
            elif path.is_dir() and not any(path.iterdir()):
                path.rmdir()


# --------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, default=HERE / "site.toml")
    parser.add_argument("--only", metavar="SLUG")
    parser.add_argument("--clean", action="store_true")
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()

    config = load_toml(args.config)
    site = Site(config, args.config.parent)

    if not site.data_dir.is_dir():
        return fail(f"no data directory at {site.data_dir}")

    if args.clean and site.out_dir.exists():
        shutil.rmtree(site.out_dir)

    started = datetime.now()
    site.read(args.only)
    if not site.conferences:
        return fail("no conferences found" + (f" for --only {args.only}" if args.only else ""))
    site.resolve()

    env = build_environment(site)
    pages = render(site, env)
    # --only is for looking at one conference quickly. The place pages cover
    # the whole gazetteer whatever is selected, so building them would mean
    # four hundred near-empty pages between you and the one you asked for.
    places = 0 if args.only else render_places(site, env)
    listed = render_front(site, env)
    calls = copy_cfps(site)
    feeds = render_calendars(site)
    exported = export_data(site)
    render_server_files(site, env)
    urls = render_sitemap(site)
    handwritten = render_pages(site, env)
    copy_assets(site)

    # The cache directory must exist and be writable before the first request,
    # and must never serve its contents directly.
    cache = site.out_dir / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    write(cache / ".htaccess",
          "# Generated pages: internal build artefacts, never served directly.\n"
          "<IfModule mod_authz_core.c>\n    Require all denied\n</IfModule>\n"
          "<IfModule !mod_authz_core.c>\n    Order allow,deny\n    Deny from all\n</IfModule>\n")
    write(site.out_dir / "_data" / ".htaccess",
          "# Pre-rendered fragments, read by PHP only.\n"
          "<IfModule mod_authz_core.c>\n    Require all denied\n</IfModule>\n"
          "<IfModule !mod_authz_core.c>\n    Order allow,deny\n    Deny from all\n</IfModule>\n")

    elapsed = (datetime.now() - started).total_seconds()

    if not args.quiet:
        print(f"  conferences : {len(site.conferences)}", file=sys.stderr)
        print(f"  editions    : {len(site.editions)}", file=sys.stderr)
        print(f"  pages       : {pages}", file=sys.stderr)
        print(f"  places      : {places} "
              f"({len(site.places)} cities, {len(site.countries)} countries)",
              file=sys.stderr)
        print(f"  calls filed : {calls}", file=sys.stderr)
        print(f"  pages/      : {handwritten}", file=sys.stderr)
        print(f"  calendars   : {feeds}", file=sys.stderr)
        print(f"  sitemap     : {urls} URLs", file=sys.stderr)
        print(f"  open data   : {exported['rows']} rows in "
              f"{exported['files']} files", file=sys.stderr)
        print(f"  front page  : {listed} editions listed "
              f"({config['site']['front_page']}.php)", file=sys.stderr)
        print(f"  changed     : {WRITTEN['written']} file(s), "
              f"{WRITTEN['unchanged']} left alone", file=sys.stderr)
        print(f"  output      : {site.out_dir}", file=sys.stderr)
        print(f"  took        : {elapsed:.2f}s", file=sys.stderr)
        if config["site"].get("draft"):
            print("  NOTE: draft mode — every page carries noindex", file=sys.stderr)
        unique = sorted(set(site.warnings))
        if unique:
            print(f"  warnings    : {len(unique)}", file=sys.stderr)
            for message in unique[:10]:
                print(f"      {message}", file=sys.stderr)
            if len(unique) > 10:
                print(f"      … and {len(unique) - 10} more", file=sys.stderr)

    if args.serve:
        serve(site, args.port)
    return 0


def serve(site: "Site", port: int) -> None:
    """Preview locally.

    PHP's own development server, not Python's: the front page is a .php file,
    and Python would serve it as source text. It also resolves index.html for
    directory URLs, which is how every page on this site is addressed.
    """
    import shutil as _shutil
    import subprocess

    php = _shutil.which("php")
    front = site.config["site"]["front_page"]

    if php is None:
        print("\n  error: php not found on PATH.\n"
              "  Every page except the front one is plain HTML, so you can still\n"
              "  preview those with:  python3 -m http.server -d public 8000\n"
              "  but the front page needs PHP.", file=sys.stderr)
        return

    print(f"\n  http://localhost:{port}/{front}.php   the front page", file=sys.stderr)
    print(f"  http://localhost:{port}/icfem/2026/    an edition, for example",
          file=sys.stderr)
    print("  ctrl-c to stop\n", file=sys.stderr)

    try:
        subprocess.run([php, "-S", f"localhost:{port}", "-t", str(site.out_dir)],
                       check=False)
    except KeyboardInterrupt:
        pass


def fail(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
