#!/usr/bin/env python3
"""
mine_review.py — propose the reviewing model from the archived calls.

Group B of the archive-mining work, one field family at a time:

    python3 tools/mine_review.py blind               # report
    python3 tools/mine_review.py rebuttal --format tsv
    python3 tools/mine_review.py artifact --write    # insert into data/
    python3 tools/mine_review.py award

Only editions that do not already carry the key are considered, and nothing
already written is changed. `--write` adds lines to `[review]` (creating the
table, in the house position, when the edition has none) and, for rebuttal
windows, to `[submission]`.

How a call is read
------------------
Every archived version of the call is read, not only the latest: a reviewing
model does not change between a first call and its extension, and the long
first call is usually the one that states it. Versions are skipped when the
file is named for one track (`…-journalfirst.txt`), when the entry has a
`kind`, and when pass 0 finds the call to belong to another edition.

The text is cut into sentences, line breaks and hyphenation repaired, and
each sentence is tagged *other track* when it, or the heading it sits under,
names another track (tool papers, posters, workshops, journal-first, artifact
evaluation…). A sentence about another track is never evidence for the main
one — "tool papers are single-blind" says nothing about the research papers
— and it also stops the call from counting as silent.

Silence
-------
SCHEMA § 1.2 and the trends page (`build.py`, `corpus_trends`) both need a
call read and found silent to be recorded, not left absent: otherwise a rate
over the recorded editions is selected by its answer. The maintainer's rule:
without information, assume `false`. So for `rebuttal`, `artifact` and
`award`, a call that never uses any word of the field is recorded `false`,
with a comment saying why:

    rebuttal = false  # NOTE: because absent from the call

Only a *complete* call can be silent: at least one version must run past
1500 characters and say how to submit (pages, a format, a submission
system). A one-paragraph "deadline extended" notice is no evidence of
anything. And existing data wins over the call: a key already present is
never touched, and a `false` the file's own notes contradict ("Rebuttal:
7-9 July 2025") is not written.

`blind` is never written `false` from silence: silence about anonymity is
not a statement that identities are visible.

The rules, field by field
-------------------------
blind     `lightweight-double` for "lightweight double-blind", "light double
          blind", "a light form of double-blind"; `double` for "double-blind",
          "double-anonymous", or a requirement that submissions be anonymised,
          and for "full double-blind" even beside the word lightweight
          ("different from the lightweight process of previous years"); a
          lightweight call that goes on to explain "the double-blind process"
          stays lightweight. `single` for "single-blind" or "single-anonymous",
          and, by the maintainer's ruling, for a call saying the submission is
          *not* anonymous ("non-anonymized papers"): reviewers who are not
          anonymous are all but unheard of.

rebuttal  `true` when a main-track sentence speaks of a rebuttal, an author
          response, or authors responding to reviews — not a response letter
          to a major revision; `false` when a sentence says there is none, or
          when the call is silent. A rebuttal for one track only goes to a
          human. A window goes to `[submission]` as `rebuttal_start` and
          `rebuttal_end` only from one line that gives both ends, in the
          latest version of the call that dates it, when the edition records
          neither and has no rounds; a window starting after the notification
          is left.

artifact  `"Optional artifact evaluation"` or `"Mandatory artifact
          evaluation"` when a main-track sentence says so in those terms;
          `true` when it says artifact evaluation exists and no more; `false`
          when no word of the field (artifact, artefact, reproducibility,
          replicability) occurs anywhere in a complete call. A rule for one
          category of paper ("tool papers must be accompanied by an
          artifact"), a topic list, or a mention not clearly about evaluating
          artifacts goes to a human.

award     the paper awards the call names, as printed, joined with " / ":
          an optional capitalised sponsor or series ("ACM SIGBED", "FMICS
          2022"), then best / distinguished / outstanding [student, tool…]
          paper award or prize. An umbrella's awards for which the papers are
          only nominated, test-of-time, dissertation and career awards, and
          prizes with no name go to a human or are ignored. `false` when no
          award, prize or distinguished paper is mentioned at all.

Two guards apply to every field. A sentence that names another series of
the corpus and not this one ("FASE will use double-blind reviewing", in an
ETAPS call read for TACAS) is another conference's. And a value the file's
own notes contradict (`extra`, `legacy`) is held back and reported: for a past
edition, what happened outranks what the call announced.

`--values stated|silent` writes only what a sentence states, or only the
`false` recorded from silence, so that the two can be reviewed separately.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_against_cfp import (  # noqa: E402
    MAIN_TRACK, MONTH_RE, MONTHS, ROUND_LINE, TRACK_FILE, YEAR, extract,
    is_bare_date, is_heading, misfiled, parse_dates, plausible, read_call,
    recorded, usable_calls)

FIELDS = ("blind", "rebuttal", "artifact", "award")

# Other tracks, for prose. Unlike the deadline reader, a field's own words are
# not in here: "artifact" is another track for the blind field and the
# subject itself for the artifact field.
TRACK_WORDS = {
    "tool": r"tool(\s+(papers?|demo\w*|track))?",
    "short": r"short\s+papers?",
    "poster": r"posters?",
    "demo": r"demo(s|nstrations?)?",
    "workshop": r"workshops?",
    "tutorial": r"tutorials?",
    "doctoral": r"doctoral|ph\.?d\.?\s+(symposium|forum|track)",
    "student": r"student\s+(research|forum|track|session)",
    "journal": r"journal[\s-]*first|journal\s+(track|version)|special\s+issue",
    "presentation": r"presentation[\s-]*only|talk[\s-]*only|abstract[\s-]*only",
    "industry": r"industr\w*\s+(track|papers?|reports?|session)",
    "casestudy": r"case\s+stud(y|ies)\s+(track|papers?)",
    "competition": r"competitions?|challenge\s+track",
    "wip": r"work[\s-]*in[\s-]*progress|\bwip\b|lightning",
    "position": r"position\s+papers?|vision\s+papers?|new\s+ideas|nier",
    "post": r"post[\s-]*proceedings|extended\s+versions?",
    "artifact": r"artifacts?|artefacts?",
    "rebuttal": r"rebuttal|author\s+response",
    # A response letter to a major revision is not a rebuttal.
    "revision": r"revis\w*|resubmi\w*",
}
SKIP_FOR = {"blind": {"rebuttal", "revision"}, "rebuttal": {"rebuttal"},
            "artifact": {"artifact", "tool", "revision"}, "award": set(TRACK_WORDS)}


def track_re(field_name: str) -> re.Pattern:
    words = [w for k, w in TRACK_WORDS.items() if k not in SKIP_FOR[field_name]]
    if not words:
        return re.compile(r"(?!x)x")          # matches nothing
    return re.compile(r"\b(" + "|".join(words) + r")\b", re.I)


def acronyms(data: Path) -> dict[str, str]:
    """Every series' acronym, by slug, for telling apart the conferences an
    umbrella call speaks of in one breath ("FASE will use double-blind")."""
    out = {}
    for path in data.glob("*/conference.toml"):
        with path.open("rb") as fh:
            acr = tomllib.load(fh).get("acronym")
        if isinstance(acr, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9/-]{1,14}", acr):
            out[path.parent.name] = acr
    return out


def names_someone_else(sentence: str, own: set[str], others: dict[str, str]) -> bool:
    """The sentence names another series and not this one (or its umbrella)."""
    def named(acr: str) -> bool:
        return re.search(rf"(?<![\w-]){re.escape(acr)}(?![\w-])", sentence) is not None
    if any(named(a) for a in own):
        return False
    return any(named(a) for slug, a in others.items() if a not in own)


@dataclass
class Sentence:
    lineno: int
    text: str
    heading: str


def sentences(text: str) -> list[Sentence]:
    """The call as sentences, each with its line number and its heading."""
    raw = text.splitlines()
    out: list[Sentence] = []
    heading = ""
    para: list[tuple[int, str]] = []

    def flush() -> None:
        nonlocal heading
        if not para:
            return
        # A line on its own, short and unpunctuated, opens a section:
        # "Acceptance Criteria" as much as "== POSTERS ==". Each heading
        # replaces the last, so a track's section ends where the next starts.
        line0 = para[0][1]
        if len(para) == 1 and (is_heading(line0, "", False) or (
                len(line0) <= 60 and line0[:1].isupper()
                and not line0.rstrip().endswith((".", ",", ";")))):
            heading = para[0][1]
            para.clear()
            return
        joined, starts = "", []
        for n, line in para:
            starts.append((len(joined), n))
            if joined.endswith("-") and line[:1].islower():
                joined += line
            else:
                joined += (" " if joined else "") + line
        for m in re.finditer(r"[^.!?]+(?:[.!?]+(?=\s|$)|$)", joined):
            s = m.group(0).strip()
            if len(s) < 3:
                continue
            at = max((n for off, n in starts if off <= m.start()), default=para[0][0])
            out.append(Sentence(at, s, heading))
        para.clear()

    for i, line in enumerate(raw):
        line = " ".join(line.split())
        bullet = bool(re.match(r"^([-*•+]|\d+[.)])\s", line))
        if not line or bullet:
            flush()
        if line:
            para.append((i + 1, line))
    flush()
    return out


# --------------------------------------------------------------------------
# Patterns

FULL = re.compile(r"\bfull\s+double[\s-]*(blind|anonym\w*)|"
                  r"\b(instead\s+of|different\s+from)\s+the\s+light[\s-]*weight", re.I)
LIGHT = re.compile(r"light(?:[\s-]*weight)?\s+(?:form\s+of\s+)?double[\s-]*(blind|anonym\w*)", re.I)
DOUBLE = re.compile(r"doubl[ey][\s-]*(blind\w*|anonym\w*)|"
                    r"\bsubmissions?\s+(must|should|shall|will|are\s+to)\s+be\s+"
                    r"(fully\s+|properly\s+)?anonymi[sz]ed|"
                    r"(?<![-\w])anonymi[sz]ed\s+(submissions?|papers?|manuscripts?)", re.I)
SINGLE = re.compile(r"single[\s-]*(blind\w*|anonym\w*)", re.I)
VISIBLE = re.compile(r"\b(not|need\s+not|should\s+not|must\s+not|do\s+not\s+need\s+to)\s+"
                     r"(be\s+)?(anonymi[sz]ed|anonymous|double[\s-]*blind)|"
                     r"non[\s-]*anonym\w*|no\s+anonymi[sz]ation", re.I)

REBUTTAL = re.compile(r"\brebuttals?\b|\bauthor\s+responses?\b|\bresponse\s+period\b|"
                      r"\bauthors?\b[^.]{0,60}\b(respond|reply)\s+to\s+(the\s+)?"
                      r"(initial\s+|preliminary\s+)?(reviews?|reviewers?|comments)", re.I)
NO_REBUTTAL = re.compile(r"\b(no|without\s+an?|(will\s+not|won't|does\s+not|do\s+not)\s+"
                         r"(have|be|include|use|offer)\s+an?)\s+(author\s+)?"
                         r"(rebuttal|author\s+response|response\s+period)", re.I)
# "for track B, there is a rebuttal": a fact about part of the edition.
PART = re.compile(r"\btrack\s+[A-C]\b|\bfor\s+(some|selected)\s+tracks?\b", re.I)

ARTIFACT_WORD = re.compile(r"\bartifacts?\b|\bartefacts?\b|\breproducib\w*|\breplicab\w*", re.I)
ARTIFACT_EVAL = re.compile(r"\bart[ie]facts?[\s-]+(evaluation|track|committee|submission|"
                           r"badges?|chairs?|review)|\bevaluation\s+of\s+(the\s+)?art[ie]facts|"
                           r"\bsubmit\s+an?\s+art[ie]fact|\bAEC\b|\bart[ie]fact[\s-]+evaluated",
                           re.I)
OPTIONAL = re.compile(r"\b(optional(ly)?|voluntary|voluntarily|encouraged|invited\s+to|may\s+submit)\b", re.I)
MANDATORY = re.compile(r"\b(mandatory|required|compulsory|must\s+(submit|provide|be\s+accompanied))\b", re.I)

# A paper award of this edition, as the call prints it: an optional
# capitalised sponsor or series ("ACM SIGBED", "ETAPS", "FMICS 2022"), then
# best / distinguished / outstanding [category] paper award or prize.
_KIND = (r"(?:best|distinguished|outstanding)\s+"
         r"(?:(?:student|tool|research|regular|short)\s+)?papers?")
AWARD_NAME = re.compile(r"((?:(?-i:[A-Z0-9][\w'’/-]*)\s+){0,3})"
                        rf"((?:{_KIND}\s+(?:and|&)\s+)?{_KIND}\s+(?:awards?|prizes?))", re.I)
# An umbrella's awards, for which this conference's papers are only put
# forward ("nominated for the ETAPS best paper awards").
UMBRELLA_AWARD = re.compile(r"nominat\w*|award\s+committees?\s+will\s+select|"
                            r"from\s+these\s+distinguished", re.I)
# Awards that are not given to this edition's papers, or not by it.
OTHER_AWARD = re.compile(r"test[\s-]+of[\s-]+time|dissertation|turing|lifetime|career|"
                         r"nominat\w*|poster|presentation|competition|\bSRC\b", re.I)
NOT_AWARD = re.compile(r"\b(travel|grants?|stipends?|scholarships?|ceremony|fund\w*|nsf|"
                       r"support|registration|fee)\b", re.I)

AWARD_WORD = re.compile(r"\b(awards?|prizes?|distinguished\s+papers?)\b", re.I)
URLISH = re.compile(r"https?://|www\.|\w/\w+/|#\w")
TOPICS = re.compile(r"topics?\s+of\s+interest|not\s+limited\s+to|include,?\s+but", re.I)
# For the artifact field: a track named beside the artifact rule makes the
# rule that track's ("Tool papers must be accompanied by an artifact").
ARTIFACT_TRACK = re.compile(r"\b(tool|short|case[\s-]+stud\w*|benchmark|"
                            r"replicability|reproducibility\s+stud\w*)\s+(papers?|submissions?|track)|"
                            r"\bpapers?\s+of\s+these\s+categories|\btool\s+artefact|\btool\s+artifact",
                            re.I)
COMPLETE = re.compile(r"\bpages?\b|\bformat\b|easychair|hotcrp|\bpdf\b|\bstyle\b", re.I)


@dataclass
class Evidence:
    kind: str
    file: str
    lineno: int
    text: str
    pdf: bool = False       # read from a PDF with no text twin


@dataclass
class Verdict:
    slug: str
    year: str
    field: str
    value: object = None
    reason: str = ""
    evidence: list[Evidence] = field(default_factory=list)
    window: tuple[date, date] | None = None
    window_evidence: Evidence | None = None
    windows: list = field(default_factory=list)
    own: set = field(default_factory=set)
    silent: bool = False        # `false` recorded because the call says nothing


def plain(value: object) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    return f'"{value}"'


# --------------------------------------------------------------------------

RANGE_DM = re.compile(rf"\b(\d{{1,2}}){'(?:st|nd|rd|th)?'}\s*(?:-|–|—|to|until)\s*"
                      rf"(\d{{1,2}})(?:st|nd|rd|th)?\s+{MONTH_RE}(?:,?\s+{YEAR})?", re.I)
RANGE_MD = re.compile(rf"\b{MONTH_RE}\s+(\d{{1,2}})(?:st|nd|rd|th)?\s*(?:-|–|—|to|until)\s*"
                      rf"(\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s+{YEAR})?", re.I)


def window_of(line: str, edition: dict) -> tuple[date, date] | None:
    """Both ends of a rebuttal window written on one line, or None."""
    def year_for(month: int, day: int, y: str | None) -> int | None:
        if y:
            return int(y)
        start = (edition.get("event") or {}).get("start")
        if not isinstance(start, date):
            return None
        for cand in (start.year, start.year - 1):
            try:
                if plausible(date(cand, month, day), "notification", edition):
                    return cand
            except ValueError:
                pass
        return None

    for rx, order in ((RANGE_DM, "dm"), (RANGE_MD, "md")):
        m = rx.search(line)
        if not m:
            continue
        g = m.groupdict()
        mon = MONTHS[g["mon"].lower().rstrip(".")]
        if order == "dm":
            d1, d2 = int(m.group(1)), int(m.group(2))
        else:
            d1 = int(m.group(m.re.groupindex["mon"] + 1))
            d2 = int(m.group(m.re.groupindex["mon"] + 2))
        y = year_for(mon, d1, g.get("year"))
        if y is None:
            return None
        try:
            a, b = date(y, mon, d1), date(y, mon, d2)
        except ValueError:
            return None
        return (a, b) if a < b else None
    dates = parse_dates(line)
    if len(dates) == 2:
        ends = []
        for d, mo, y, _ in dates:
            yy = year_for(mo, d, str(y) if y else None)
            if yy is None:
                return None
            try:
                ends.append(date(yy, mo, d))
            except ValueError:
                return None
        if ends[0] < ends[1] and (ends[1] - ends[0]).days <= 21:
            return ends[0], ends[1]
    return None


def judge(field_name: str, slug: str, year: str, edition: dict, conf_dir: Path,
          counters: Counter, acrs: dict[str, str]) -> Verdict | None:
    review = edition.get("review") if isinstance(edition.get("review"), dict) else {}
    if field_name in review:
        return None
    calls = [c for c in usable_calls(edition)
             if not TRACK_FILE.search(Path(c["file"]).name)]
    if not calls:
        return None
    sub = edition.get("submission") if isinstance(edition.get("submission"), dict) else {}
    rounds = bool(sub.get("round"))
    counters["editions considered"] += 1

    other = track_re(field_name)
    v = Verdict(slug, year, field_name)
    own = {acrs[slug]} if slug in acrs else set()
    v.own = set(own)
    parent = (edition.get("event") or {}).get("part_of")
    if isinstance(parent, str) and parent.split("/")[0] in acrs:
        own.add(acrs[parent.split("/")[0]])
    complete = False
    any_word = False
    read_any = False
    for call in reversed(calls):
        text = read_call(conf_dir / call["file"], counters)
        if text is None:
            continue
        found = [f for f in extract(text, rounds=rounds) if not f.other]
        if misfiled(slug, year, edition, call["file"], found):
            counters["calls set aside as another edition's"] += 1
            continue
        read_any = True
        pdf_only = (call["file"].endswith(".pdf")
                    and not (conf_dir / call["file"]).with_suffix(".txt").exists())
        if len(text) >= 1500 and re.search(r"\bsubmi", text, re.I) and COMPLETE.search(text):
            complete = True
        if field_name == "rebuttal":
            lines = [" ".join(raw.split()) for raw in text.splitlines()]
            for i, line in enumerate(lines):
                if not REBUTTAL.search(line) or NO_REBUTTAL.search(line):
                    continue
                if other.search(line) or names_someone_else(line, own, acrs) \
                        or (not rounds and ROUND_LINE.search(line)) or PART.search(line):
                    continue
                if len(line) > 160:
                    continue
                w = window_of(line, edition)
                shown = line
                if w is None and not parse_dates(line):
                    nxt = next((l for l in lines[i + 1:i + 3] if l), "")
                    if nxt and not REBUTTAL.search(nxt) and is_bare_date(nxt):
                        w = window_of(nxt, edition)
                        shown = f"{line} / {nxt}"
                if w is not None:
                    v.windows.append((w, Evidence("window", call["file"], i + 1, shown, pdf_only),
                                      calls.index(call)))
        for s in sentences(text):
            if URLISH.search(s.text) and len(s.text.split()) < 6:
                continue                  # a link cut at its dots is not a sentence
            is_other = bool(other.search(s.text) or (
                other.search(s.heading) and not MAIN_TRACK.search(s.heading))
                or names_someone_else(s.text, own, acrs))
            kind = classify(field_name, s.text)
            if field_name == "artifact" and ARTIFACT_WORD.search(s.text):
                any_word = True
            if field_name == "award" and AWARD_WORD.search(s.text):
                any_word = True
            if kind is None:
                continue
            if field_name != "artifact":
                any_word = True
            v.evidence.append(Evidence(("other:" if is_other else "") + kind,
                                       call["file"], s.lineno, s.text, pdf_only))
    if not read_any:
        return None
    if v.evidence or any_word:
        counters["editions shortlisted"] += 1
    counters["sentences read"] += len(v.evidence)
    decide(v, edition, complete, any_word, rounds, sub)
    against_notes(v, edition)
    if v.value is None and not v.reason:
        return None
    return v


def free_text(node: object) -> list[str]:
    """Every string under `extra` and `legacy`: the prose already in the file."""
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict):
        return [t for x in node.values() for t in free_text(x)]
    if isinstance(node, list):
        return [t for x in node for t in free_text(x)]
    return []


def against_notes(v: Verdict, edition: dict) -> None:
    """Hold back a proposal that the file's own prose contradicts.

    The notes were typed from somewhere — a later page, the proceedings, the
    maintainer's memory — and for a past edition what happened outranks what
    the call announced. A disagreement is reported, never resolved here.
    """
    if v.value is None:
        return
    if v.window:
        # A window in the notes that is not the call's: one of the two moved
        # or was mistyped. The rebuttal itself is not in doubt.
        for text in free_text({"extra": edition.get("extra"), "legacy": edition.get("legacy")}):
            for s in sentences(text):
                if not REBUTTAL.search(s.text):
                    continue
                theirs = window_of(s.text, edition)
                if theirs and theirs != v.window:
                    v.reason = (f"the call dates the rebuttal {v.window[0]} → {v.window[1]}, "
                                f"the file's notes {theirs[0]} → {theirs[1]}: “{s.text[:160]}”; "
                                "`rebuttal = true` written, dates left")
                    v.window = None
                    break
            if v.window is None:
                break
    said = []
    for text in free_text({"extra": edition.get("extra"), "legacy": edition.get("legacy")}):
        for s in sentences(text):
            kind = classify(v.field, s.text)
            if kind and kind not in ("mention", "unnamed"):
                said.append((kind, s.text))
            elif v.value is False and {
                    "rebuttal": REBUTTAL, "artifact": ARTIFACT_WORD,
                    "award": AWARD_WORD}.get(v.field, re.compile(r"(?!x)x")).search(s.text):
                said.append(("mention", s.text))
    if not said:
        return
    kinds = {k for k, _ in said}
    clash = False
    if v.field == "blind":
        clash = bool(kinds - {str(v.value), "full" if v.value == "double" else ""})
    elif v.value is False:
        clash = bool(kinds - {"none"})
    elif v.field in ("rebuttal", "artifact"):
        clash = "none" in kinds
    if clash:
        quote = "; ".join(f"“{t[:160]}”" for _, t in said[:2])
        v.reason = (f"the call gives {plain(v.value)}, but the file's notes say otherwise: "
                    f"{quote}")
        v.value = None
        v.window = None


def classify(field_name: str, s: str) -> str | None:
    if field_name == "blind":
        if FULL.search(s):
            return "full"
        if LIGHT.search(s):
            return "lightweight-double"
        if VISIBLE.search(s):
            return "visible"
        if SINGLE.search(s) and DOUBLE.search(s):
            return "both"
        if SINGLE.search(s):
            return "single"
        if DOUBLE.search(s):
            return "double"
    elif field_name == "rebuttal":
        if NO_REBUTTAL.search(s):
            return "none"
        if REBUTTAL.search(s):
            return "partial" if PART.search(s) else "yes"
    elif field_name == "artifact":
        if ARTIFACT_EVAL.search(s) and TOPICS.search(s):
            return "mention"
        if ARTIFACT_EVAL.search(s) and ARTIFACT_TRACK.search(s):
            return "partial"
        if ARTIFACT_EVAL.search(s):
            if MANDATORY.search(s) and not OPTIONAL.search(s):
                return "mandatory"
            if OPTIONAL.search(s) and not MANDATORY.search(s):
                return "optional"
            return "exists"
        if ARTIFACT_WORD.search(s):
            return "mention"
    elif field_name == "award":
        if NOT_AWARD.search(s):
            return None
        if AWARD_NAME.search(s) and UMBRELLA_AWARD.search(s):
            return "umbrella"
        if AWARD_NAME.search(s):
            return "award"
        if re.search(r"\b(awards?|prizes?)\b", s, re.I) and not OTHER_AWARD.search(s):
            return "unnamed"
    return None


def decide(v: Verdict, edition: dict, complete: bool, any_word: bool,
           rounds: bool, sub: dict) -> None:
    main = [e for e in v.evidence if not e.kind.startswith("other:")]
    others = [e for e in v.evidence if e.kind.startswith("other:")]
    kinds = {e.kind for e in main}
    if main and all(e.pdf for e in main):
        # Text pulled from a designed page loses its words' order; a value
        # resting on it alone is checked by eye against the page.
        v.reason = ("the only evidence is in a PDF with no text version: "
                    "check against the page")
        return

    if v.field == "blind":
        if not main:
            if others:
                v.reason = "anonymity is stated only for another track or another conference"
            return
        # "Authors are invited to submit non-anonymized papers": the
        # maintainer's ruling is `single`, since reviewers who are not
        # anonymous are all but unheard of.
        if "visible" in kinds and "full" not in kinds:
            if kinds - {"visible", "single"}:
                v.reason = ("the call says the submission is not anonymous, and also "
                            "names another model: " + ", ".join(sorted(kinds)))
                return
            v.value = "single"
            return
        # A call that employs a lightweight process goes on to explain "the
        # purpose of the double-blind process": the generic word does not
        # contradict the specific one. One that says *full* double-blind, or
        # contrasts itself with the lightweight process of earlier years, is
        # plain double.
        if "full" in kinds and not kinds & {"single", "both"}:
            v.value = "double"
            return
        if "lightweight-double" in kinds and not kinds & {"single", "both"}:
            v.value = "lightweight-double"
            return
        models = kinds - {"both"}
        if "both" in kinds or len(models) > 1:
            v.reason = "the call names more than one model: " + ", ".join(sorted(kinds))
            return
        v.value = models.pop()
        return

    if v.field == "rebuttal":
        if main:
            if "none" in kinds and kinds - {"none"}:
                v.reason = "the call both mentions a rebuttal and says there is none"
                return
            if kinds == {"none"}:
                v.value = False
                return
            if "partial" in kinds:
                v.reason = "a rebuttal for part of the edition only (one track)"
                return
            v.value = True
            if "rebuttal_start" in sub or "rebuttal_end" in sub:
                return
            if rounds:
                if v.windows:
                    v.reason = "a rebuttal window, but the edition has rounds; dates left"
                return
            # The latest version that dates the rebuttal wins: an extended
            # call moves the window with the deadlines. Two windows in one
            # version are two cycles, or a contradiction, and go to a human.
            newest = max((n for _, _, n in v.windows), default=None)
            found = {w for w, _, n in v.windows if n == newest}
            if len(found) == 1:
                w = found.pop()
                e = next(e for ww, e, n in v.windows if ww == w and n == newest)
                notif = recorded(edition).get("notification")
                if notif and w[0] > notif[-1]:
                    v.reason = f"the window {w[0]}–{w[1]} starts after the notification; dates left"
                else:
                    v.window, v.window_evidence = w, e
            elif len(found) > 1:
                v.reason = ("several rebuttal windows in the same call: "
                            + ", ".join(f"{a}–{b}" for a, b in sorted(found))
                            + "; `rebuttal = true` written, dates left")
            return
        if others:
            v.reason = "a rebuttal is mentioned only for another track or conference"
            return
        if complete:
            v.value, v.silent = False, True
        return

    if v.field == "artifact":
        if main:
            evals = kinds & {"mandatory", "optional", "exists"}
            if "partial" in kinds:
                v.reason = ("the call gives a rule for one category of paper "
                            "(tool, regular…); the edition-level value needs a reading")
                return
            if not evals:
                v.reason = "the word occurs, but not clearly about evaluating artifacts"
                return
            if {"mandatory", "optional"} <= evals:
                v.reason = "the call says both optional and mandatory"
                return
            if "mandatory" in evals:
                v.value = "Mandatory artifact evaluation"
            elif "optional" in evals:
                v.value = "Optional artifact evaluation"
            else:
                v.value = True
            return
        if others:
            v.reason = "artifacts are mentioned only in another track's sentences"
            return
        if complete and not any_word:
            v.value, v.silent = False, True
        return

    if v.field == "award":
        if not main:
            if complete and not any_word:
                v.value, v.silent = False, True
            return
        names: list[str] = []
        for e in main:
            if e.kind != "award":
                continue
            for m in AWARD_NAME.finditer(e.text):
                name = " ".join((m.group(1) + m.group(2)).split())
                name = re.sub(r"^(?:A|An|The|One)\s+", "", name)
                name = re.sub(r"^\d+\s+", "", name)       # "1-2 papers for the …"
                if name.lower() not in (n.lower() for n in names):
                    names.append(name)
        if not names:
            v.reason = ("an award or prize is mentioned, but not as a paper award "
                        "of this edition (unnamed, or an umbrella's)")
            return
        v.value = " / ".join(names)
        return


# --------------------------------------------------------------------------
# Writing

REVIEW_AFTER = re.compile(r"^\[(review\.|stats|extra|legacy)|^\[\[(cfp|special_issue)\]\]")


def write(data: Path, v: Verdict) -> None:
    path = data / v.slug / f"{v.year}.toml"
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    if v.value is not None:
        note = "  # NOTE: because absent from the call" if v.silent else ""
        insert_key(lines, "[review]", f"{v.field} = {plain(v.value)}{note}\n", REVIEW_AFTER)
    if v.window:
        a, b = v.window
        insert_key(lines, "[submission]",
                   f"rebuttal_start = {a.isoformat()}\nrebuttal_end = {b.isoformat()}\n",
                   None)
    path.write_text("".join(lines), encoding="utf-8")


def insert_key(lines: list[str], table: str, text: str,
               create_before: re.Pattern | None) -> None:
    """Append `text` at the end of `table`'s own keys, creating the table."""
    for i, line in enumerate(lines):
        if line.strip() == table:
            j = i + 1
            while j < len(lines) and lines[j].strip() and not lines[j].startswith("["):
                j += 1
            lines.insert(j, text)
            return
    if create_before is None:
        raise ValueError(f"no {table} to add to")
    for i, line in enumerate(lines):
        if create_before.match(line):
            lines.insert(i, f"{table}\n{text}\n")
            return
    if lines and lines[-1].strip():
        lines.append("\n")
    lines.append(f"{table}\n{text}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("field", choices=FIELDS)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--only", metavar="SLUG")
    parser.add_argument("--format", choices=("md", "tsv"), default="md")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--values", choices=("all", "stated", "silent"), default="all",
                        help="with --write: only what a sentence states, or only the "
                             "`false` recorded from a silent call (kept apart so that "
                             "either can be taken without the other)")
    args = parser.parse_args()

    counters: Counter[str] = Counter()
    verdicts: list[Verdict] = []
    acrs = acronyms(args.data)
    for conf_dir in sorted(p for p in args.data.iterdir() if p.is_dir()):
        if args.only and conf_dir.name != args.only:
            continue
        for path in sorted(conf_dir.glob("*.toml")):
            if path.name == "conference.toml":
                continue
            with path.open("rb") as fh:
                edition = tomllib.load(fh)
            v = judge(args.field, conf_dir.name, path.stem, edition, conf_dir,
                      counters, acrs)
            if v is not None:
                verdicts.append(v)

    proposals = [v for v in verdicts if v.value is not None]
    human = [v for v in verdicts if v.reason]

    if args.write:
        chosen = [v for v in proposals
                  if args.values == "all" or (args.values == "silent") == v.silent]
        for v in chosen:
            write(args.data, v)
        print(f"wrote {len(chosen)} files", file=sys.stderr)

    def first(v: Verdict, prefer: tuple[str, ...]) -> Evidence | None:
        main = [e for e in v.evidence if not e.kind.startswith("other:")]
        # In an umbrella call, the sentence that names this conference is the
        # one to quote.
        main.sort(key=lambda e: not any(
            re.search(rf"(?<![\w-]){re.escape(a)}(?![\w-])", e.text) for a in v.own))
        for k in prefer:
            for e in main:
                if e.kind == k:
                    return e
        return main[0] if main else None

    def prefer(v: Verdict) -> tuple[str, ...]:
        if v.field == "blind":
            return ("full", str(v.value)) if v.value == "double" else (str(v.value),)
        if v.field == "rebuttal":
            return ("none",) if v.value is False else ("yes",)
        if v.field == "artifact":
            return ("mandatory", "optional", "exists")
        return ("award",)

    if args.format == "tsv":
        print("edition\tfield\tvalue\tkind\tfile\tline\ttext\twindow\twindow_line\treason")
        for v in verdicts:
            e = first(v, prefer(v))
            w = f"{v.window[0]}..{v.window[1]}" if v.window else ""
            we = v.window_evidence.text if v.window_evidence else ""
            print(f"{v.slug}/{v.year}\t{v.field}\t{'' if v.value is None else plain(v.value)}"
                  f"\t{e.kind if e else 'silent'}\t{v.slug}/{e.file if e else ''}"
                  f"\t{e.lineno if e else ''}\t{e.text if e else ''}\t{w}\t{we}\t{v.reason}")
        return 0

    print(f"# `review.{args.field}` from the archived calls\n")
    for k, n in counters.items():
        print(f"- {k}: {n}")
    values = Counter(plain(v.value) if not isinstance(v.value, str) or v.field != "award"
                     else "(named awards)" for v in proposals)
    print(f"- values proposed: {len(proposals)} "
          f"({', '.join(f'{k} {n}' for k, n in values.most_common())})")
    print(f"- windows proposed: {sum(1 for v in proposals if v.window)}")
    print(f"- left to a human: {len(human)}\n")
    print("## Proposed\n")
    print("| Edition | Value | Source | Sentence |\n|---|---|---|---|")
    for v in proposals:
        e = first(v, prefer(v))
        src = f"`{v.slug}/{e.file}:{e.lineno}`" if e else "(whole call, silent)"
        sentence = e.text.replace("|", "¦") if e else "—"
        print(f"| {v.slug}/{v.year} | `{plain(v.value)}` | {src} | {sentence} |")
        if v.window:
            we = v.window_evidence
            print(f"| ↳ window | `{v.window[0]} → {v.window[1]}` | "
                  f"`{v.slug}/{we.file}:{we.lineno}` | {we.text.replace('|', '¦')} |")
    print("\n## Needs a human\n")
    for v in human:
        print(f"- **{v.slug}/{v.year}** — {v.reason}")
        for e in v.evidence[:6]:
            print(f"  - `{v.slug}/{e.file}:{e.lineno}` ({e.kind}) — “{e.text[:300]}”")
    return 0


if __name__ == "__main__":
    sys.exit(main())
