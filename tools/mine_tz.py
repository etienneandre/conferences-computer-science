#!/usr/bin/env python3
"""
mine_tz.py — propose `submission.tz` from the archived calls.

Group A of the archive-mining work. Reads the calls of every edition that has
recorded deadlines but no `tz`, finds the sentences that state the time zone
of the deadlines, and proposes a value only when the evidence is unambiguous.
Everything else goes to the human list, with the sentences found.

    python3 tools/mine_tz.py                 # report: proposals and the rest
    python3 tools/mine_tz.py --format tsv    # one row per edition
    python3 tools/mine_tz.py --write         # insert the proposals into data/

`--write` only ever adds a `tz = "…"` line as the first key of an existing
`[submission]` table. It never creates a table, never touches a file that
already has `tz`, and changes nothing else in the file.

What counts as evidence
-----------------------
A zone is any of: `AoE` / Anywhere on Earth, `UTC` or `GMT` with or without
an offset, and a short list of named
abbreviations (CET, CEST, PST, PDT, EST, EDT, BST, JST, KST, AEST, AEDT, EET,
EEST) — the latter only beside a time or a date, because "IST" in these calls
is far more often IST Austria than a clock.

A sentence counts if it is one of:

  paper     the main-track paper deadline line itself carries the zone,
            as read by verify_against_cfp.py's extractor (same track rules)
  submission  a dated line whose only label is the act of submitting
            ("Submissions: 23 October 2025 (AoE)"), naming no other track
  abstract  the main-track abstract deadline line carries the zone: the
            maintainer's rule is that the paper deadline shares it
  global    a line that speaks of deadlines or dates in general and states
            a zone ("All deadlines are AoE", "IMPORTANT DATES (AoE)"), and
            names no other track

Calls that verify_against_cfp.py would flag as another edition's are set
aside. A zone found only on the notification or the camera-ready is **not**
enough: it goes to the human list. So does any
edition whose evidence names two zones that are not the same clock, and any
zone written in words ("Pacific Time"), which would need interpreting.

Value written
-------------
`AoE` when the call says AoE or Anywhere on Earth, also when it adds
"(UTC-12)". An offset without the word is written as an offset, `UTC-12`,
even though AoE is what such a call almost certainly meant: the record holds
what the call says. GMT is written UTC (`GMT-12` → `UTC-12`). Named zones are
written as the call writes them: `CET`, `PST`.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_against_cfp import (  # noqa: E402
    LABELS, OTHER_TRACK, ROUND_LINE, TRACK_FILE, extract, latest, misfiled,
    parse_dates, read_call, recorded, usable_calls)

AOE = re.compile(r"\b(?:AoE|A\.o\.E\.?)(?![a-z])|anywhere[\s-]+on[\s-]+(?:the[\s-]+)?earth", re.I)
OFFSET = re.compile(r"\b(UTC|GMT)\s*([+\-−–])\s*(\d{1,2})(?::?00)?\b")
BARE = re.compile(r"\b(UTC|GMT)\b(?!\s*[+\-−–]\s*\d)")
NAMED = re.compile(r"\b(CET|CEST|PST|PDT|EST|EDT|BST|JST|KST|AEST|AEDT|EET|EEST)\b")
TIME = re.compile(r"\b\d{1,2}[:.h]\d{2}\b|\b\d{1,2}\s*(?:am|pm)\b|\bmidnight\b|\bnoon\b", re.I)
WORDY = re.compile(r"\b(pacific|eastern|central|mountain|central\s+european|"
                   r"british|japan|korea|china|beijing|india)\s+"
                   r"(standard\s+|daylight\s+|summer\s+)?time\b", re.I)
GLOBAL = re.compile(r"\b(deadlines?|dates|times?|due)\b", re.I)
# "Submissions: 23 October 2025 (AoE)", "*** Deadline: Oct. 3, 2022 (AOE) ***":
# a dated line about submitting that names no other deadline.
SUBMITTING = re.compile(r"\bsubmissions?\b|^\W*deadline\s*:", re.I)


def zones(line: str) -> set[str]:
    """Every clock a line names, normalised.

    GMT is written UTC. An offset is kept as an offset: a call that says
    "23:59 UTC-12" is recorded `UTC-12`, not `AoE`, even if that is what it
    meant. Only a call that says AoE itself is recorded `AoE`; when it also
    gives the offset ("AoE (UTC-12)"), the offset is its gloss and AoE stays.
    """
    found: set[str] = set()
    if AOE.search(line):
        found.add("AoE")
    for m in OFFSET.finditer(line):
        sign = "+" if m.group(2) == "+" else "-"
        found.add(f"UTC{sign}{int(m.group(3))}")
    for m in BARE.finditer(line):
        found.add("UTC")
    if TIME.search(line) or parse_dates(line):
        found |= set(NAMED.findall(line))
    if "AoE" in found:
        found.discard("UTC-12")
    return found


def same_clock(values: set[str]) -> str | None:
    """One value for a set of spellings of one clock, or None.

    AoE and UTC-12 are one clock; a call that writes both, on different
    lines, is recorded `AoE`, since it does say so.
    """
    if not values:
        return None
    if values <= {"AoE", "UTC-12"}:
        return "AoE" if "AoE" in values else "UTC-12"
    if values <= {"UTC", "UTC+0"}:
        return "UTC"
    return next(iter(values)) if len(values) == 1 else None


@dataclass
class Evidence:
    kind: str       # paper | global | other-deadline | wordy
    zone: str
    file: str
    lineno: int
    line: str


@dataclass
class Verdict:
    slug: str
    year: str
    value: str | None = None
    reason: str = ""
    evidence: list[Evidence] = field(default_factory=list)


def scan(text: str, call_file: str, rounds: bool) -> list[Evidence]:
    out: list[Evidence] = []
    for f in extract(text, rounds=rounds):
        if f.other:
            continue
        for z in zones(f.line):
            kind = f.key if f.key in ("paper", "abstract") else "other-deadline"
            out.append(Evidence(kind, z, call_file, f.lineno, f.line))
    for i, raw in enumerate(text.splitlines()):
        line = " ".join(raw.split())
        if not line or len(line) > 220:
            continue
        if OTHER_TRACK.search(line) or ROUND_LINE.search(line) and not rounds:
            continue
        if WORDY.search(line) and GLOBAL.search(line):
            out.append(Evidence("wordy", WORDY.search(line).group(0), call_file, i + 1, line))
        if parse_dates(line):
            # A dated line is a deadline line, judged by its label above,
            # unless its only label is the bare act of submitting.
            if SUBMITTING.search(line) and not any(
                    LABELS[k].search(line) for k in LABELS):
                for z in zones(line):
                    out.append(Evidence("submission", z, call_file, i + 1, line))
            continue
        if not GLOBAL.search(line):
            continue
        for z in zones(line):
            out.append(Evidence("global", z, call_file, i + 1, line))
    return out


def judge(slug: str, year: str, edition: dict, conf_dir: Path,
          counters: Counter) -> Verdict | None:
    sub = edition.get("submission")
    if not isinstance(sub, dict) or "tz" in sub or not recorded(edition):
        return None
    calls = [c for c in usable_calls(edition)
             if not TRACK_FILE.search(Path(c["file"]).name)]
    if not calls:
        return None
    counters["editions considered"] += 1
    rounds = bool(sub.get("round"))
    verdict = Verdict(slug, year)
    pick, _ = latest(calls, conf_dir)
    # Latest first, so the quoted sentence comes from the call in force.
    ordered = sorted(calls, key=lambda c: c is not pick)
    for call in ordered:
        text = read_call(conf_dir / call["file"], counters)
        if text is None:
            continue
        # A call whose dates cannot belong to this edition says nothing
        # about it (see verify_against_cfp.py, `misfiled`).
        found = [f for f in extract(text, rounds=rounds) if not f.other]
        if misfiled(slug, year, edition, call["file"], found):
            counters["calls set aside as another edition's"] += 1
            continue
        verdict.evidence += scan(text, call["file"], rounds)
    if verdict.evidence:
        counters["editions shortlisted (a zone is mentioned)"] += 1
    counters["sentences read"] += len({(e.file, e.lineno) for e in verdict.evidence})

    strong = [e for e in verdict.evidence
              if e.kind in ("paper", "abstract", "submission", "global")]
    wordy = [e for e in verdict.evidence if e.kind == "wordy"]
    weak = [e for e in verdict.evidence if e.kind == "other-deadline"]
    if not verdict.evidence:
        return None
    if wordy:
        verdict.reason = "a zone written in words, which would need interpreting"
        return verdict
    if not strong:
        verdict.reason = ("a zone appears only on the notification or the "
                          "camera-ready: " + ", ".join(sorted({e.zone for e in weak})))
        return verdict
    value = same_clock({e.zone for e in strong})
    every = same_clock({e.zone for e in strong + weak})
    if value is None or every is None:
        verdict.reason = ("the call names more than one clock: "
                          + ", ".join(sorted({e.zone for e in strong + weak})))
        return verdict
    verdict.value = value
    return verdict


def best(verdict: Verdict) -> Evidence:
    order = {"paper": 0, "submission": 1, "global": 2, "abstract": 3,
             "other-deadline": 4, "wordy": 5}
    return min(verdict.evidence, key=lambda e: order[e.kind])


def write(data: Path, verdict: Verdict) -> bool:
    path = data / verdict.slug / f"{verdict.year}.toml"
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    for i, line in enumerate(lines):
        if line.strip() == "[submission]":
            lines.insert(i + 1, f'tz = "{verdict.value}"\n')
            path.write_text("".join(lines), encoding="utf-8")
            return True
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--only", metavar="SLUG")
    parser.add_argument("--format", choices=("md", "tsv"), default="md")
    parser.add_argument("--write", action="store_true",
                        help="insert the proposals into data/")
    args = parser.parse_args()

    counters: Counter[str] = Counter()
    verdicts: list[Verdict] = []
    for conf_dir in sorted(p for p in args.data.iterdir() if p.is_dir()):
        if args.only and conf_dir.name != args.only:
            continue
        for path in sorted(conf_dir.glob("*.toml")):
            if path.name == "conference.toml":
                continue
            with path.open("rb") as fh:
                edition = tomllib.load(fh)
            v = judge(conf_dir.name, path.stem, edition, conf_dir, counters)
            if v is not None:
                verdicts.append(v)

    proposals = [v for v in verdicts if v.value]
    human = [v for v in verdicts if not v.value]

    if args.write:
        n = sum(write(args.data, v) for v in proposals)
        print(f"wrote tz into {n} files", file=sys.stderr)

    if args.format == "tsv":
        print("edition\tvalue\tkind\tfile\tline\ttext\treason")
        for v in verdicts:
            e = best(v)
            print(f"{v.slug}/{v.year}\t{v.value or ''}\t{e.kind}\t{v.slug}/{e.file}"
                  f"\t{e.lineno}\t{e.line}\t{v.reason}")
        return 0

    print("# `submission.tz` from the archived calls\n")
    for k, n in counters.items():
        print(f"- {k}: {n}")
    print(f"- values proposed: {len(proposals)} "
          f"({', '.join(f'{z} {n}' for z, n in Counter(v.value for v in proposals).most_common())})")
    print(f"- left to a human: {len(human)}\n")
    print("## Proposed\n")
    print("| Edition | tz | Source | Sentence |\n|---|---|---|---|")
    for v in proposals:
        e = best(v)
        print(f"| {v.slug}/{v.year} | `{v.value}` | `{v.slug}/{e.file}:{e.lineno}` "
              f"| {e.line.replace('|', '¦')} |")
    print("\n## Needs a human\n")
    for v in human:
        print(f"- **{v.slug}/{v.year}** — {v.reason}")
        seen = set()
        for e in v.evidence:
            if (e.file, e.lineno) in seen:
                continue
            seen.add((e.file, e.lineno))
            print(f"  - `{v.slug}/{e.file}:{e.lineno}` ({e.kind}) — “{e.line}”")
    return 0


if __name__ == "__main__":
    sys.exit(main())
