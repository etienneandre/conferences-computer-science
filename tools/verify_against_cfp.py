#!/usr/bin/env python3
"""
verify_against_cfp.py — compare recorded deadlines with the archived calls.

Pass 0 of the archive-mining work. Writes nothing to data/: it reads every
edition that has both an archived call (`[[cfp]]`) and recorded deadlines,
pulls the dated deadline lines out of the call, and reports every place where
the two disagree, with both values and the line as written.

    python3 tools/verify_against_cfp.py                # report on data/
    python3 tools/verify_against_cfp.py --only rp      # one conference
    python3 tools/verify_against_cfp.py --format tsv   # one finding per line

Which call is used
------------------
The comparison is made against the **most recent** version of the call: the
`[[cfp]]` entry with the latest `retrieved` date, or, since almost no entry
carries one, the last in the array (SCHEMA § 4.10: order is what tells the
versions apart). `--calls` lists the file used for every edition. Passed over:
entries with a `kind` (not a call for papers), images, and files named for one
track (`ICST-2021-journalfirst.txt`). A PDF with a `.txt` twin is read through
the twin; one without is used only when nothing else exists, read with
`pdftotext`, and its findings are listed apart, because text pulled from a
designed page follows its boxes and pairs labels with the wrong dates.

Two checks look at *every* archived version, not only the latest:

  misfiled   most of the call's dated deadlines (at least two, a strict
             majority) fall outside the twelve months before the event:
             another year's call filed under this one, or a call that
             misprints its year throughout
  year       a date with the same day and month as a recorded one but another
             year: a call never moves a deadline by exactly a year, so one of
             the two has a mistyped year. A hint says which side the event
             dates favour

What counts as a disagreement
-----------------------------
For each deadline key, the latest call's dates are compared with the record:

  later      the call gives a date later than anything recorded — an
             extension the data does not know about, or a wrong date
  unlisted   the call gives an earlier date and the record shows no
             extension — the original date was never recorded, or one of
             the two is wrong

A key is in disagreement only when **no** date the call gives for it is a
recorded one: a call prints "Notification:" once per track, and the record
holds one of them. Nor when the record holds a date the call gives for another
track: the record chose that track. The one exception is a line that announces
an extension ("extended to 27 July") beside a recorded date.

Not reported, per the brief: a call date earlier than the recorded effective
date when the record already shows an extension (`len > 1`, or `extensions`
naming the key or `true`). That is a superseded call, not a disagreement.

A date the call writes without a year takes the year of the next date on the
same line, or the one that puts it in the twelve months before the event; it
can never produce a `year` finding.

Which lines are read
--------------------
Lines carrying both a deadline label and a date, or a label line followed by a
line holding a date and nothing else. Skipped, because their dates
legitimately differ from the main deadline: lines and sections naming another
track (tool, short, poster, workshop, artifact, doctoral, journal-first,
presentation-only, early, revised, rounds unless the edition records rounds…),
and any later deadline block whose heading names a track other than the
first. Lines with two labels are cut where the subject changes and each piece
read alone; pieces still ambiguous are dropped. This trades recall for
precision on purpose: a verifier that cries wolf is not read.

Exit status is 0 whatever is found: this is a report, not a gate.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tomllib
from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path

KEYS = ("abstract", "paper", "notification", "camera_ready")

MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}
MONTH_RE = (r"(?P<mon>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
            r"june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|"
            r"nov(?:ember)?|dec(?:ember)?)\.?")
ORD = r"(?:st|nd|rd|th)?"
YEAR = r"(?P<year>(?:19|20)\d{2})"

# Each pattern yields day, month, and optionally year. Order matters: the
# numeric ISO form first, then month-first before day-first, so that a
# struck-through pair flattened to "February 20th March 5th, 2019" reads as
# two dates rather than as "20th March".
DATE_PATTERNS = [
    re.compile(r"\b(?P<y2>(?:19|20)\d{2})[-/.](?P<m2>\d{1,2})[-/.](?P<d2>\d{1,2})\b"),
    # The day may not be the hour of a time: "10 December 23:59".
    re.compile(rf"\b{MONTH_RE}[\s-]+(?P<day>\d{{1,2}}){ORD}\b(?![:.h]\d)(?:,?\s+{YEAR})?", re.I),
    re.compile(rf"\b(?P<day>\d{{1,2}}){ORD}(?:\s+of)?[\s-]+{MONTH_RE}(?:,?[\s-]+{YEAR})?\b", re.I),
    # 19.06.2023 — dotted day-first, the European convention; slashes are
    # left alone because 06/07/2023 is ambiguous.
    re.compile(r"\b(?P<d3>\d{1,2})\.(?P<m3>\d{1,2})\.(?P<y3>(?:19|20)\d{2})\b"),
]

LABELS = {
    "abstract": re.compile(r"\babstracts?\b", re.I),
    # No closing \b: "Submission:" ends on a colon, and a word boundary
    # after a colon needs a letter to follow it.
    "paper": re.compile(r"\b(full[\s-]+papers?|papers?\s+(submission|deadline|due)|"
                        r"submission\s+(deadline|of\s+(full\s+)?papers?)|"
                        r"paper\s+registration\s+and\s+submission|"
                        r"submission\s*(due|:)|submissions?\s+due|"
                        r"deadline\s+for\s+(paper\s+)?submissions?|"
                        r"papers?\s*:)(?![a-z])", re.I),
    "notification": re.compile(r"\b(notifications?|acceptance\s+notification|"
                               r"author\s+notification)\b", re.I),
    "camera_ready": re.compile(r"\b(camera[\s-]*ready|final\s+(versions?|papers?|"
                               r"manuscripts?|submissions?))\b", re.I),
}

# Another track, or a thing that is not the main deadline. Their dates differ
# from the main ones as a matter of course.
OTHER_TRACK = re.compile(
    r"\b(tool|short|poster|posters|demo|demos|demonstration|workshops?|tutorials?|"
    r"artifacts?|artefacts?|doctoral|phd|students?|journal[\s-]*first|"
    r"presentation[\s-]*only|extended\s+abstract|industr\w*|case\s+stud\w*|"
    r"competition|challenge|rebuttal|author\s+response|registration\s+(fee|open)|"
    r"early\s+registration|conference\s+registration|visa|"
    r"travel|grant|scholarship|special\s+issue|journal\s+version|"
    r"second\s+round|round\s*2|lncs\s+volume|post[\s-]*proceedings|"
    r"talk|talks|abstracts?\s+for\s+presentation|work[\s-]*in[\s-]*progress|"
    r"\bwip\b|lightning|sister|satellite|co-?located|fast[\s-]*abstract|"
    r"position\s+papers?|vision\s+papers?|new\s+ideas|negative\s+results|"
    r"early|proposals?|revis\w*|resubmission|repeatability|re\s+package|"
    r"major|minor|invitation|pre-?conference|esop|(?-i:AE))\b", re.I)

# A line about a numbered round or cycle. Skipped unless the edition itself
# records rounds, in which case it is exactly what should be compared.
ROUND_LINE = re.compile(r"\b(round|cycle|first\s+deadline|second\s+deadline|"
                        r"spring|summer|autumn|fall|winter)\b", re.I)

# Words that announce the event itself rather than a deadline.
EVENT_LINE = re.compile(r"\b(conference\s+dates?|conference:|symposium:|"
                        r"workshop:|event\s+dates?|will\s+(take\s+place|be\s+held))\b", re.I)


@dataclass
class Found:
    key: str
    day: int
    month: int
    year: int | None
    line: str
    lineno: int
    other: bool = False      # read from another track's line or section


@dataclass
class Finding:
    slug: str
    year: str
    key: str
    kind: str            # misfiled | year | later | unlisted
    recorded: list
    call_value: str
    file: str
    lineno: int
    line: str
    hint: str = ""
    pdf: bool = False


def parse_dates(text: str) -> list[tuple[int, int, int | None, int]]:
    """Every (day, month, year-or-None, position) found in a line."""
    out: list[tuple[int, int, int | None, int]] = []
    taken: list[tuple[int, int]] = []
    for pattern in DATE_PATTERNS:
        for m in pattern.finditer(text):
            span = m.span()
            if any(not (span[1] <= a or span[0] >= b) for a, b in taken):
                continue
            g = m.groupdict()
            try:
                if g.get("y2"):
                    y, mo, d = int(g["y2"]), int(g["m2"]), int(g["d2"])
                elif g.get("y3"):
                    y, mo, d = int(g["y3"]), int(g["m3"]), int(g["d3"])
                else:
                    mo = MONTHS[g["mon"].lower().rstrip(".")]
                    d = int(g["day"])
                    y = int(g["year"]) if g.get("year") else None
                date(y or 2000, mo, d)        # validates day/month
            except (ValueError, KeyError, TypeError):
                continue
            taken.append(span)
            out.append((d, mo, y, span[0]))
    out.sort(key=lambda t: t[3])
    # "February 20th March 5th, 2019", "June 19 – June 26, 2023": a date with
    # no year takes the year of the next date on the line that states one.
    for i, (d, mo, y, pos) in enumerate(out):
        if y is None:
            later = next((t[2] for t in out[i + 1:] if t[2] is not None), None)
            if later is not None:
                try:
                    date(later, mo, d)
                    out[i] = (d, mo, later, pos)
                except ValueError:
                    pass
    return out


def label_hits(text: str) -> list[tuple[int, str]]:
    """Every (position, key) a deadline label occurs at, most specific first.

    Two overlaps are resolved here rather than declared ambiguous, because
    they are how deadlines are ordinarily written: "abstract submission"
    mentions a submission but is the abstract deadline, and "final
    submission" is the camera-ready one.
    """
    hits: list[tuple[int, str]] = []
    ends: dict[int, int] = {}
    for key, rx in LABELS.items():
        for m in rx.finditer(text):
            hits.append((m.start(), key))
            ends[m.start()] = m.end()
    # A "submission:" that only completes another label's phrase is not a
    # paper label: "Abstract submission:", "Final paper submission:",
    # "Camera-ready papers:", "Notification paper:". After an abstract label
    # a phrase that names the paper still counts ("abstract and full paper").
    kept = []
    for pos, key in hits:
        if key == "paper":
            names_paper = re.match(r"(full[\s-]+)?papers?", text[pos:], re.I)
            owned = any(
                (0 < pos - p and pos - ends[p] <= 25
                 and (k != "abstract" or not names_paper))
                or (0 < p - pos <= 30 and k != "abstract")
                for p, k in hits if k != "paper")
            # "Submission deadline (abstracts):", "Abstracts of full papers:"
            owned = owned or bool(
                re.match(r"[^()\n]{0,30}\(abstracts?\)", text[pos:], re.I)
                or re.search(r"abstracts?\s+(of|for)\s+(the\s+)?(original\s+)?"
                             r"(full[\s-]+)?$", text[:pos], re.I))
            if owned:
                continue
        kept.append((pos, key))
    hits = kept
    return sorted(hits)


# Day names, zone markers and filler that may sit beside a date on a line of
# its own. A line that is a date and nothing else may be attached to the
# label on the line above; a line with prose in it may not.
FILLER = re.compile(r"\b(mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?|\baoe\b|\butc\b|"
                    r"\banywhere\s+on\s+earth\b|\bfirm\b|\bextended\b|\bnew\b|"
                    r"\bby\b|\bon\b|\bat\b|\bthe\b|\bh?\d{1,2}[:h]\d{2}\b|"
                    r"[^a-z]+", re.I)


def is_bare_date(line: str) -> bool:
    rest = line
    for pattern in DATE_PATTERNS:
        rest = pattern.sub(" ", rest)
    return len(FILLER.sub("", rest)) <= 3


def is_heading(line: str, nxt: str, nxt_dated: bool) -> bool:
    """A short undated line that opens a section: formatted as a heading, or
    immediately followed by a dated deadline line."""
    bare = line.strip("*#_=-~ ").strip()
    if not bare or len(bare) > 70:
        return False
    letters = [c for c in bare if c.isalpha()]
    return bool(letters) and (
        line.startswith(("#", "**", "__")) or bare.endswith(":")
        or all(c.isupper() for c in letters)
        or bool(re.fullmatch(r"[=\-~*_]{3,}", nxt.strip()))
        or nxt_dated)


# A heading naming the main track keeps it, even if it names another beside
# it: "Research and Industry track" is the research track's deadline list.
MAIN_TRACK = re.compile(r"\b(research|regular|main|technical|full)\b", re.I)

# A heading that names no track at all.
GENERIC = re.compile(r"\b(important|key)\s+dates\b|\bdeadlines?\b|^\W*dates\W*$|"
                     r"\btimeline\b|\bschedule\b", re.I)


def extract(text: str, rounds: bool = False) -> list[Found]:
    """Dated deadline lines, each attributed to one key.

    `rounds` says whether the edition records submission rounds: when it does
    not, lines about a round or cycle are another call's business.
    """
    lines = [" ".join(raw.split()) for raw in text.splitlines()]
    found: list[Found] = []
    pending: tuple[str, int] | None = None     # a label line awaiting its date
    skipping = False                            # inside another track's section
    named_blocks = 0                            # track-named deadline blocks seen

    def excluded(line: str) -> bool:
        return bool(OTHER_TRACK.search(line) or EVENT_LINE.search(line)
                    or (not rounds and ROUND_LINE.search(line)))

    for i, line in enumerate(lines):
        if not line:
            continue
        nxt = next((l for l in lines[i + 1:i + 3] if l), "")
        dates = parse_dates(line)
        hits = label_hits(line)

        # Section headings decide whether what follows is the main track.
        # A call lists its main track first; a later block under a heading
        # that names some other track is that track's, whatever it is called
        # ("Software Engineering Education (EDU) papers").
        opens_block = bool(parse_dates(nxt) and label_hits(nxt))
        if not dates and not hits and is_heading(line, nxt, opens_block):
            if MAIN_TRACK.search(line) and not excluded(
                    re.sub(r"\bindustr\w*", "", line, flags=re.I)):
                skipping = False
            elif excluded(line):
                skipping = True
            elif GENERIC.search(line):
                skipping = False
            elif opens_block:
                skipping = named_blocks > 0
            if opens_block and not GENERIC.search(line):
                named_blocks += 1
            pending = None
            continue
        if skipping or len(line) > 220 or excluded(line):
            # Kept aside, never compared: if the record holds one of these
            # dates, it chose that track, and the main one is no evidence
            # against it.
            if len({k for _, k in hits}) == 1 and len(line) <= 220:
                for d, mo, y, _ in dates:
                    found.append(Found(hits[0][1], d, mo, y, line, i + 1, other=True))
            pending = None
            continue

        keys = {k for _, k in hits}
        if hits and dates:
            if len(keys) == 1:
                key = hits[0][1]
                for d, mo, y, _ in dates:
                    found.append(Found(key, d, mo, y, line, i + 1))
            else:
                # "abstracts: 5 July; papers: 12 July", "June 30 for abstract
                # submission and July 5 for paper submission": cut the line
                # where it changes subject, and keep the pieces that carry
                # exactly one label. Pieces with none or several are dropped.
                for piece in re.split(r";|\|| and |\),", line):
                    keys_here = {k for _, k in label_hits(piece)}
                    if len(keys_here) != 1:
                        continue
                    key = keys_here.pop()
                    for d, mo, y, _ in parse_dates(piece):
                        found.append(Found(key, d, mo, y, line, i + 1))
            pending = None
        elif hits and not dates and len(keys) == 1 and len(line) <= 80:
            pending = (hits[0][1], i)
        elif dates and pending and not hits and i - pending[1] <= 2 \
                and is_bare_date(line):
            key, at = pending
            joined = lines[at] + " / " + line
            for d, mo, y, _ in dates:
                found.append(Found(key, d, mo, y, joined, at + 1))
            pending = None
        elif dates:
            pending = None
    return found


# --------------------------------------------------------------------------

def read_call(path: Path, counters: Counter) -> str | None:
    if path.suffix in (".txt", ".md", ".html"):
        return path.read_text(encoding="utf-8", errors="replace")
    if path.suffix == ".pdf":
        twin = path.with_suffix(".txt")
        if twin.exists():
            return twin.read_text(encoding="utf-8", errors="replace")
        if shutil.which("pdftotext") is None:
            counters["pdf skipped (no pdftotext)"] += 1
            return None
        try:
            done = subprocess.run(["pdftotext", str(path), "-"],
                                  capture_output=True, timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired):
            counters["pdf unreadable"] += 1
            return None
        text = done.stdout.decode("utf-8", errors="replace")
        if not text.strip():
            counters["pdf with no text layer"] += 1
            return None
        return text
    counters[f"skipped {path.suffix}"] += 1
    return None


# A file named for one track is not the edition's call for papers, even when
# it is the last one archived: ICST-2021-journalfirst.txt is a good example.
TRACK_FILE = re.compile(r"journal[-_ ]?first|workshop|tool|poster|artifact|"
                        r"doctoral|industry|tutorial|demo|participation|"
                        r"flyer|authors|program", re.I)


def usable_calls(edition: dict) -> list[dict]:
    return [c for c in edition.get("cfp", []) or []
            if isinstance(c, dict) and isinstance(c.get("file"), str)
            and not c.get("kind")
            and Path(c["file"]).suffix in (".txt", ".md", ".html", ".pdf")]


def latest(calls: list[dict], conf_dir: Path) -> tuple[dict | None, bool]:
    """The most recent call for papers, and whether it is a PDF-only one.

    Most recent means the latest `retrieved`, else the last in the array.
    Track-specific files are passed over. A PDF with no text twin is used
    only when nothing else exists, because its reading order follows the
    page's boxes rather than its lines, and labels get paired with the wrong
    dates; findings from one are reported apart.
    """
    main = [c for c in calls if not TRACK_FILE.search(Path(c["file"]).name)]
    if not main:
        return None, False

    def readable(c: dict) -> bool:
        p = conf_dir / c["file"]
        return p.suffix != ".pdf" or p.with_suffix(".txt").exists()

    for pool in ([c for c in main if readable(c)], main):
        if not pool:
            continue
        dated = [c for c in pool if isinstance(c.get("retrieved"), date)]
        pick = max(dated, key=lambda c: c["retrieved"]) if dated else pool[-1]
        return pick, not readable(pick)
    return None, False


def recorded(edition: dict) -> dict[str, list[date]]:
    sub = edition.get("submission") or {}
    groups = [sub] + [r for r in sub.get("round", []) or [] if isinstance(r, dict)]
    out: dict[str, list[date]] = {}
    for key in KEYS:
        for g in groups:
            values = g.get(key)
            if isinstance(values, list):
                out.setdefault(key, []).extend(v for v in values if isinstance(v, date))
    return {k: sorted(set(v)) for k, v in out.items() if v}


def extended_known(edition: dict, key: str, values: list[date]) -> bool:
    sub = edition.get("submission") or {}
    ext = sub.get("extensions")
    if len(values) > 1 or ext is True:
        return True
    return isinstance(ext, list) and key in ext


def fmt(f: Found) -> str:
    return f"{f.year or '????'}-{f.month:02d}-{f.day:02d}"


def as_dated(f: Found, values: list[date], edition: dict) -> date | None:
    """The call's date as a date. With no year in the call, the year that
    puts it in the twelve months before the event, or failing that the one
    nearest the recorded dates, so that it can be ordered against them."""
    if f.year is not None:
        try:
            return date(f.year, f.month, f.day)
        except ValueError:
            return None
    anchor = values[-1]
    options = []
    for y in (anchor.year - 1, anchor.year, anchor.year + 1):
        try:
            options.append(date(y, f.month, f.day))
        except ValueError:
            pass
    fitting = [d for d in options if plausible(d, f.key, edition)]
    if len(fitting) == 1:
        return fitting[0]
    return min(options, key=lambda d: abs((d - anchor).days)) if options else None


def agrees(f: Found, values: list[date]) -> bool:
    if f.year is None:
        return (f.month, f.day) in {(v.month, v.day) for v in values}
    try:
        return date(f.year, f.month, f.day) in values
    except ValueError:
        return False


EXTENSION_WORDS = re.compile(r"\b(extend\w*|postpone\w*|new\s+deadline|moved)\b", re.I)
# "extended to 27 July", "postponed to …", "→ 27 July": the word that makes a
# later date on the same line an extension, close before that date.
EXTENDED_TO = re.compile(r"(extend\w*|postpone\w*|moved|new\s+deadline)\W{0,3}"
                         r"(\w+\W{1,3}){0,2}$|(->|→|⇒)\s*$", re.I)


def compare(slug: str, year: str, edition: dict, rec: dict[str, list[date]],
            call_file: str, found: list[Found]) -> list[Finding]:
    """Disagreements between one call and the record, key by key.

    A key is in disagreement only when **no** date the call gives for it is a
    recorded one. A call routinely prints the same label for several tracks
    or cycles, and the record holds one of them; once one of the call's dates
    matches, the others are presumed to be the other tracks. The exception is
    a line that itself announces an extension and carries a recorded date
    beside one that is not: that is an extension the record does not show.
    """
    out: list[Finding] = []
    seen: set[tuple] = set()

    def emit(f: Found, values: list[date], kind: str, when: date) -> None:
        sig = (f.key, when, kind)
        if sig not in seen:
            seen.add(sig)
            out.append(Finding(slug, year, f.key, kind, values, fmt(f),
                               call_file, f.lineno, f.line))

    for key in KEYS:
        values = rec.get(key)
        everything = [f for f in found if f.key == key]
        mine = [f for f in everything if not f.other]
        if not values or not mine:
            continue
        if any(agrees(f, values) for f in everything if f.other):
            continue          # the record follows another track of this call
        # Same day and month in another year is year_scan()'s business.
        mds = {(v.month, v.day) for v in values}
        mine = [f for f in mine if (f.month, f.day) not in mds or agrees(f, values)]
        if not mine:
            continue

        if any(agrees(f, values) for f in mine):
            # Only the extension-on-one-line case survives.
            for f in mine:
                if agrees(f, values) or not EXTENSION_WORDS.search(f.line):
                    continue
                same_line = [g for g in mine if g.lineno == f.lineno]
                when = as_dated(f, values, edition)
                at = next((p for d, mo, y, p in parse_dates(f.line)
                           if (d, mo) == (f.day, f.month)), None)
                announced = at is not None and EXTENDED_TO.search(f.line[max(0, at - 30):at])
                if when and when > values[-1] and announced \
                        and any(agrees(g, values) for g in same_line):
                    emit(f, values, "later", when)
            continue

        for f in mine:
            when = as_dated(f, values, edition)
            if when is None:
                continue
            if when > values[-1]:
                emit(f, values, "later", when)
            elif not extended_known(edition, key, values):
                emit(f, values, "unlisted", when)
    return out


def year_scan(slug: str, year: str, rec: dict[str, list[date]],
              call_file: str, found: list[Found]) -> list[Finding]:
    out: list[Finding] = []
    for f in found:
        if f.year is None:
            continue
        values = rec.get(f.key) or []
        for v in values:
            if (v.month, v.day) == (f.month, f.day) and v.year != f.year:
                # Only when the call's own year is not recorded too: a call
                # that names the same day in two years is not a typo here.
                if date(f.year, f.month, f.day) in values:
                    continue
                out.append(Finding(slug, year, f.key, "year", values, fmt(f),
                                   call_file, f.lineno, f.line))
    return out


def plausible(when: date, key: str, edition: dict) -> bool | None:
    """Could this be a deadline of this edition, judged by the event dates?

    A deadline falls before the event and within a year of it; with
    post-proceedings the notification and camera-ready may come up to a year
    after. None when the edition records no start date.
    """
    start = (edition.get("event") or {}).get("start")
    if not isinstance(start, date):
        return None
    post = bool((edition.get("proceedings") or {}).get("post"))
    late_ok = post and key in ("notification", "camera_ready")
    upper = start.toordinal() + (365 if late_ok else 0)
    return start.toordinal() - 365 <= when.toordinal() <= upper


def misfiled(slug: str, year: str, edition: dict, call_file: str,
             found: list[Found]) -> Finding | None:
    """A call most of whose dated deadlines cannot belong to this edition.

    The usual cause is last year's call filed under this year, or next
    year's. Only dates that state their year are counted, and at least two
    are needed: one stray line is a misprint, not a misfiling, and a strict majority is
    needed because post-proceedings put half a call after the event.
    """
    dated = []
    for f in found:
        if f.year is None:
            continue
        try:
            dated.append((f, date(f.year, f.month, f.day)))
        except ValueError:
            continue
    wrong = [(f, d) for f, d in dated if plausible(d, f.key, edition) is False]
    if len(wrong) < 2 or 2 * len(wrong) <= len(dated):
        return None
    f, _ = wrong[0]
    start = (edition.get("event") or {}).get("start")
    return Finding(slug, year, "*", "misfiled", [start] if start else [],
                   f"{len(wrong)} of {len(dated)} dated deadlines outside the "
                   f"year before the event, e.g. {fmt(f)}",
                   call_file, f.lineno, f.line)


def add_hint(f: Finding, edition: dict) -> None:
    def parse(v: str) -> date | None:
        try:
            return date.fromisoformat(v)
        except ValueError:
            return None

    if f.kind == "misfiled":
        return
    called = parse(f.call_value)
    if f.kind == "year":
        rec = next(v for v in f.recorded if (v.month, v.day) ==
                   (called.month, called.day))
        ok_rec, ok_call = plausible(rec, f.key, edition), plausible(called, f.key, edition)
        if ok_rec and ok_call is False:
            f.hint = "the call's year cannot be right for this event; the record is consistent"
        elif ok_call and ok_rec is False:
            f.hint = f"the recorded {rec} is more than a year before the event; the call's year fits"
        else:
            f.hint = "the event dates do not decide which year is right"
    elif called is not None and plausible(called, f.key, edition) is False:
        f.hint = ("the call's date is not within the year before this edition's "
                  "event: another edition's call filed here, a misprint, or "
                  "post-proceedings not marked `post`")


STAT_ORDER = [
    "editions with an archived call",
    "  of which no recorded deadline",
    "  of which only images or flyers",
    "editions compared",
    "  of which only track-specific calls",
    "  compared against a PDF with no text twin",
    "dated deadline lines read in the compared calls",
    "compared calls yielding no dated deadline line",
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--only", metavar="SLUG")
    parser.add_argument("--format", choices=("md", "tsv"), default="md")
    parser.add_argument("--calls", action="store_true",
                        help="also list, per edition, which call was compared")
    args = parser.parse_args()

    counters: Counter[str] = Counter()
    findings: list[Finding] = []
    used: list[tuple[str, str, str, int]] = []

    for conf_dir in sorted(p for p in args.data.iterdir() if p.is_dir()):
        slug = conf_dir.name
        if args.only and slug != args.only:
            continue
        for path in sorted(conf_dir.glob("*.toml")):
            if path.name == "conference.toml":
                continue
            with path.open("rb") as fh:
                edition = tomllib.load(fh)
            if not edition.get("cfp"):
                continue
            year = path.stem
            rec = recorded(edition)
            calls = usable_calls(edition)
            counters["editions with an archived call"] += 1
            if not rec:
                counters["  of which no recorded deadline"] += 1
                continue
            if not calls:
                counters["  of which only images or flyers"] += 1
                continue
            counters["editions compared"] += 1
            rounds = bool((edition.get("submission") or {}).get("round"))

            # Every version, for the year check; the latest, for the rest.
            year_hits: dict[tuple, Finding] = {}
            pick, pdf_only = latest(calls, conf_dir)
            if pick is None:
                counters["  of which only track-specific calls"] += 1
            elif pdf_only:
                counters["  compared against a PDF with no text twin"] += 1
            for call in calls:
                text = read_call(conf_dir / call["file"], counters)
                if text is None:
                    continue
                found_all = extract(text, rounds=rounds)
                found = [f for f in found_all if not f.other]
                wrong = misfiled(slug, year, edition, call["file"], found)
                if wrong:
                    findings.append(wrong)
                for f in year_scan(slug, year, rec, call["file"], found):
                    year_hits.setdefault((f.key, f.call_value), f)
                if call is pick:
                    counters["dated deadline lines read in the compared calls"] += len(found)
                    used.append((slug, year, call["file"], len(found)))
                    if not found:
                        counters["compared calls yielding no dated deadline line"] += 1
                    for f in compare(slug, year, edition, rec, call["file"], found_all):
                        f.pdf = pdf_only
                        findings.append(f)
            findings.extend(year_hits.values())
            for f in findings:
                if f.slug == slug and f.year == year and not f.hint:
                    add_hint(f, edition)

    order = {"misfiled": 0, "year": 1, "later": 2, "unlisted": 3}
    findings.sort(key=lambda f: (f.pdf, order[f.kind], f.slug, f.year,
                                 KEYS.index(f.key) if f.key in KEYS else -1))

    if args.format == "tsv":
        print("kind\tpdf\tedition\tkey\trecorded\tcall\tfile\tline\ttext\thint")
        for f in findings:
            rec_s = ", ".join(str(d) for d in f.recorded)
            print(f"{f.kind}\t{'pdf' if f.pdf else ''}\t{f.slug}/{f.year}\t{f.key}"
                  f"\t[{rec_s}]\t{f.call_value}\t{f.slug}/{f.file}\t{f.lineno}"
                  f"\t{f.line}\t{f.hint}")
        return 0

    print("# Recorded deadlines against the archived calls\n")
    print("Generated by `tools/verify_against_cfp.py`. Writes nothing. "
          "Every line below is a lead for a human, not a correction.\n")
    for k, v in sorted(counters.items(), key=lambda kv: STAT_ORDER.index(kv[0])
                       if kv[0] in STAT_ORDER else 99):
        print(f"- {k}: {v}")
    by_kind = Counter(f.kind for f in findings if not f.pdf)
    print(f"- findings from text calls: {sum(by_kind.values())} "
          f"({', '.join(f'{k} {by_kind[k]}' for k in order if by_kind[k])})")
    print(f"- findings from PDF-only calls (layout unreliable): "
          f"{sum(1 for f in findings if f.pdf)}\n")
    titles = {
        "misfiled": "A call whose dates mostly cannot belong to this edition",
        "year": "Same day and month, different year (any version of the call)",
        "later": "The latest call gives a date later than anything recorded",
        "unlisted": "The latest call gives an earlier date, and no extension is recorded",
    }

    def show(group: list[Finding]) -> None:
        for f in group:
            rec_s = ", ".join(str(d) for d in f.recorded)
            if f.kind == "misfiled":
                print(f"- **{f.slug}/{f.year}** — event starts {rec_s or '(no date)'}; "
                      f"{f.call_value}  ")
            else:
                print(f"- **{f.slug}/{f.year}** `{f.key}` — recorded [{rec_s}], "
                      f"call says {f.call_value}  ")
            print(f"  `{f.slug}/{f.file}:{f.lineno}` — “{f.line}”"
                  + (f"  \n  *{f.hint}*" if f.hint else ""))
        print()

    for kind in order:
        group = [f for f in findings if f.kind == kind and not f.pdf]
        if group:
            print(f"## {titles[kind]} ({len(group)})\n")
            show(group)
    group = [f for f in findings if f.pdf]
    if group:
        print(f"## From PDF-only calls — check against the rendered page ({len(group)})\n")
        print("Text extracted from a PDF follows its layout boxes, so a label "
              "may have been paired with the date of the box beside it.\n")
        show(group)

    if args.calls:
        print("## Calls compared\n")
        print("| Edition | File | Dated lines |\n|---|---|---|")
        for slug, year, name, n in used:
            print(f"| {slug}/{year} | `{name}` | {n} |")
    return 0


if __name__ == "__main__":
    sys.exit(main())
