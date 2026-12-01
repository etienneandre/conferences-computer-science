#!/usr/bin/env python3
"""
check.py — validate the data tree against SCHEMA.md.

Run it before every build and after every hand edit. It is the safety net that
makes editing TOML by hand safe: a typo becomes a build failure instead of a
field that silently disappears from the site.

    ./check.py                  # validate data/
    ./check.py --data data/     # explicit path
    ./check.py --only icfem     # one conference
    ./check.py --strict         # warnings become errors
    ./check.py --network        # also check that edition URLs still resolve
    ./check.py --quiet          # only the summary and the errors

Exit status is 0 when no error was found, 1 otherwise, so it can gate a build:

    make check && make build

Errors are things that would corrupt the site: unknown keys, wrong types,
impossible dates, dangling references. Warnings are things worth knowing that
should not stop a deployment, such as a city not yet in the gazetteer.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

from slugs import slugify

# --------------------------------------------------------------------------
# Schema declaration
#
# Validation is driven by these tables rather than by hand-written checks, so
# that "unknown key" detection is automatic and adding a field to SCHEMA.md
# means adding one line here.
#
# A spec is either a type name, a tuple, or a list of alternatives:
#   "str" "int" "float" "bool" "date"
#   ("enum", <group>)        a key of that group in enums.toml
#   ("list", <spec>)         a TOML array
#   ("table", {...})         a sub-table
#   ("tables", {...})        an array of tables
#   ("literal", value)       exactly this value
#   [spec, spec, ...]        any one of these
# --------------------------------------------------------------------------

CONFERENCE_SPEC: dict = {
    "acronym": "str",
    "name": "str",
    "complete_since": "int",
    "aliases": ("list", "str"),
    "topics": ("list", "str"),
    "frequency": "str",
    # Marks the series as an umbrella, and says what its members are by
    # default: `constituent` for ETAPS, `hosted` for FLoC.
    "umbrella": ("enum", "membership"),
    # A workshop series rather than a conference. Decides how it is described
    # wherever it appears inside something else.
    "workshop": "bool",
    "scope": ("enum", "scope"),
    "languages": ("list", "str"),
    "homepage": "str",
    "defunct": ["int", ("literal", "seemingly")],
    "one_off": "bool",
    "predecessors": ("list", "str"),
    "core": ("table", {
        "id": "str",
        # CORE lists some venues as national: "National: China". The rank says
        # `national`, this says which country.
        "national_of": "str",
        "rank": ("enum", "core"),
        "history": ("tables", {
            "from": "int",
            "rank": ("enum", "core"),
            "round": "str",
        }),
    }),
    "links": ("table", {
        "dblp": "str",
        "wikipedia": "str",
        "mastodon": "str",
        "bluesky": "str",
        "twitter": "str",
    }),
    # Transitional: migration residue, tolerated and counted.
    "legacy": ("table", {
        "acceptance": "str",
        "extensions": "str",
        "notes": "str",
    }),
}

CONFERENCE_REQUIRED = ("acronym", "name")

DEADLINE_KEYS = ("abstract", "paper", "notification", "camera_ready", "registration")

# A rebuttal belongs to a submission cycle: with two rounds there are two
# rebuttals, at different dates. Hence here and not in [review].
_ROUND_SPEC = {"name": "str", "rebuttal_start": "date", "rebuttal_end": "date",
               **{k: ("list", "date") for k in DEADLINE_KEYS}}

EDITION_SPEC: dict = {
    "edition": "int",
    # Overrides the series acronym for this edition alone: CONFEST becomes
    # CONFESTA in the years SETTA joins it.
    "acronym": "str",
    "title": "str",
    "url": "str",
    "url_dead": "bool",
    "status": ("enum", "status"),
    "joint_with": "str",
    "event": ("table", {
        "start": "date",
        "end": "date",
        "city": "str",
        "venue": "str",
        "online": "bool",
        "hybrid": "bool",
        "colocated_with": ("list", "str"),
        # The edition this one took place inside: an umbrella event, or the
        # conference a workshop is affiliated to. Declared here only, never
        # on the container.
        "part_of": "str",
        "part_of_role": ("enum", "membership"),
        # Transitional: free-text dates the migration could not parse.
        "dates_text": "str",
    }),
    "submission": ("table", {
        "tz": "str",
        "format": "str",
        # `false` (never extended), `true` (extended, earlier date lost)
        # or the deadlines that moved. See SCHEMA § 4.4.1.
        "extensions": ["bool", ("list", "str")],
        # Generative AI, authors' side. Two objects, one vocabulary: whether
        # a machine may help *write* the paper, and whether it may produce
        # the *result* the paper claims. `false` means the call was read and
        # says nothing; absent means nobody has read it. See SCHEMA § 4.14.
        "ai": [("enum", "ai_use"), ("literal", False)],
        "ai_results": [("enum", "ai_use"), ("literal", False)],
        "ai_note": "str",
        "ai_policy": "str",
        "rebuttal_start": "date",
        "rebuttal_end": "date",
        "round": ("tables", _ROUND_SPEC),
        **{k: ("list", "date") for k in DEADLINE_KEYS},
    }),
    "proceedings": ("table", {
        "publisher": "str",
        # Post-proceedings: the volume is assembled after the event, so
        # notification and camera-ready legitimately fall after it.
        "post": "bool",
        "license": ("enum", "license"),
        "none": "bool",
        "doi": ["str", ("list", "str")],
        # Where the volume sits, for proceedings that carry no DOI. A list for
        # the same reason `doi` is one. § 4.7.
        "url": ["str", ("list", "str")],
        # Named because the volume names them, in its own order. § 4.7.
        "editors": ("list", "str"),
    }),
    "review": ("table", {
        # Generative AI, reviewers' side. Its own vocabulary: the question
        # put to a reviewer is mostly about confidentiality, not quality, so
        # `no-upload` is a state the authors' side has no use for.
        "ai": [("enum", "ai_review"), ("literal", False)],
        "ai_note": "str",
        "ai_policy": "str",
        "blind": [("enum", "blind"), "str", "bool"],
        "rebuttal": ["bool", "str"],
        "artifact": ["bool", "str"],
        "award": ["bool", "str"],
        "competition": ["bool", "str"],
        # Who chaired, and who was invited to speak, by name. The counts in
        # `gender` are a claim the site publishes; these are what let a
        # reader check it. One name per entry, as § 4.8 says.
        "chairs": ("list", "str"),
        "speakers": ("list", "str"),
        "gender_balance": ("enum", "diversity"),
        "gender": ("table", {
            "chairs": ("table", {"women": "int", "men": "int", "other": "int"}),
            "speakers": ("table", {"women": "int", "men": "int", "other": "int"}),
            "committee": ("table", {"women": "int", "men": "int", "other": "int"}),
        }),
        "environment": ["bool", "str"],
    }),
    "stats": ("table", {
        "submitted": "int",
        "accepted": "int",
        "rate": ["float", "int"],
        "note": "str",
        "track": ("tables", {
            "name": "str",
            "submitted": "int",
            "accepted": "int",
            "rate": ["float", "int"],
        }),
    }),
    "cfp": ("tables", {
        "file": "str",
        # Optional: the files collected before 2026 carry no date at all, and
        # inventing one would be worse than leaving it out. Order in the array
        # is what tells the versions apart.
        "retrieved": "date",
        "stage": ("enum", "cfp_stage"),
        "kind": ("enum", "cfp_kind"),
        "note": "str",
        "source": "str",
    }),
    # Either `false` — checked, nothing was published — or one table per
    # issue that appeared. `volume` and `issue` are strings because journals
    # write "3-4" and "S1" as often as "4". See § 4.11.
    "special_issue": [("literal", False), ("tables", {
        "journal": "str",
        "publisher": "str",
        "title": "str",
        "volume": "str",
        "issue": "str",
        "year": "int",
        "papers": "int",
        "doi": "str",
        "url": "str",
        "note": "str",
        "editors": ("list", "str"),
    })],
    "extra": ("table", {
        "journal": "str",
        "colocated": "str",
        "notes": "str",
    }),
}

# Keys that exist only until the migration residue is cleaned up. They are
# accepted, but counted, so the backlog stays visible without blocking a build.
TRANSITIONAL = {"legacy", "event.dates_text"}

RESERVED_SLUGS = {
    "about", "data", "ics", "schema", "changelog", "search", "api",
    "assets", "static", "cfp", "all", "index", "404", "robots", "sitemap",
}

RE_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,38}[a-z0-9]$")
RE_EDITION_FILE = re.compile(r"^((?:19|20)\d{2})([a-z])?\.toml$")
RE_YEARLIKE = re.compile(r"^(?:19|20)\d{2}$")
RE_REF = re.compile(r"^([a-z0-9-]+)/((?:19|20)\d{2}[a-z]?)$")

CHRONOLOGY = ("abstract", "paper", "notification", "camera_ready")


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------

# A BCP-47 language tag, loosely: a language subtag and any number of
# refinements. Loose on purpose — this is here to catch `japanese` and
# `zh_Hans`, not to adjudicate the registry.
RE_LANG_TAG = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*")


# How far outside its host's dates a satellite may sit before it looks like a
# mistake rather than a satellite. A workshop the day before or the day after
# is the norm; a fortnight is not, and a mistyped year is hundreds of days out.
SATELLITE_SLACK_DAYS = 7


def membership_role(event: dict, member: dict, host: dict) -> str:
    """What an edition is, inside the one that contains it.

    Mirrors `Edition.role` in build.py, which cannot be imported here: this
    file must run and report on a machine where Jinja2 was never installed.
    Change one and change the other — the order of the four cases is the
    schema's, and is documented in SCHEMA.md § 4.3.2.
    """
    declared = (event.get("part_of_role") or "").strip()
    if declared:
        return declared
    if member.get("workshop"):
        return "workshop"
    return (host.get("umbrella") or "").strip() or "workshop"


class Report:
    def __init__(self, quiet: bool = False) -> None:
        self.errors: list[tuple[str, str]] = []
        self.warnings: list[tuple[str, str]] = []
        self.counters: Counter[str] = Counter()
        self.quiet = quiet

    def error(self, where: str, message: str) -> None:
        self.errors.append((where, message))

    def warn(self, where: str, message: str) -> None:
        self.warnings.append((where, message))

    def count(self, key: str, n: int = 1) -> None:
        self.counters[key] += n


# --------------------------------------------------------------------------
# Type checking
# --------------------------------------------------------------------------

def type_name(value) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, date):
        return "date"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "table"
    return type(value).__name__


def describe(spec) -> str:
    if isinstance(spec, list):
        return " or ".join(describe(s) for s in spec)
    if isinstance(spec, tuple):
        kind = spec[0]
        if kind == "enum":
            return f"one of the {spec[1]} values in enums.toml"
        if kind == "list":
            return f"a list of {describe(spec[1])}"
        if kind == "literal":
            # TOML spelling, not Python's: the file says `false`, not `False`.
            return str(spec[1]).lower() if isinstance(spec[1], bool) else f'"{spec[1]}"'
        if kind == "table":
            return "a table"
        if kind == "tables":
            return "an array of tables"
    return {"str": "a string", "int": "an integer", "float": "a number",
            "bool": "true or false", "date": "a date"}.get(spec, str(spec))


class Validator:
    def __init__(self, enums: dict, report: Report) -> None:
        self.enums = enums
        self.report = report

    def enum_keys(self, group: str) -> set[str]:
        table = self.enums.get(group, {})
        keys = set(table)
        # A value may be spelled either as the table key (A-star) or as its
        # `key` field (A*); both are accepted, since enums.toml carries both.
        keys |= {v["key"] for v in table.values()
                 if isinstance(v, dict) and isinstance(v.get("key"), str)}
        return keys

    def matches(self, value, spec) -> bool:
        if isinstance(spec, list):
            return any(self.matches(value, s) for s in spec)
        if isinstance(spec, tuple):
            kind = spec[0]
            if kind == "literal":
                return value == spec[1]
            if kind == "enum":
                return isinstance(value, str) and value in self.enum_keys(spec[1])
            if kind == "list":
                return isinstance(value, list) and all(
                    self.matches(v, spec[1]) for v in value)
            if kind == "table":
                return isinstance(value, dict)
            if kind == "tables":
                return isinstance(value, list) and all(
                    isinstance(v, dict) for v in value)
            return False
        if spec == "float":
            return isinstance(value, (int, float)) and not isinstance(value, bool)
        if spec == "int":
            return isinstance(value, int) and not isinstance(value, bool)
        if spec == "date":
            return isinstance(value, date)
        return type_name(value) == spec

    def walk(self, data: dict, spec: dict, where: str, path: str = "") -> None:
        """Check every key against the spec, reporting unknown keys and bad types."""
        for key, value in data.items():
            full = f"{path}.{key}" if path else key

            if key not in spec:
                near = self.suggest(key, spec)
                hint = f" — did you mean `{near}`?" if near else ""
                self.report.error(where, f"unknown key `{full}`{hint}")
                continue

            if full in TRANSITIONAL or path in TRANSITIONAL:
                self.report.count(f"transitional:{full}")

            keyspec = spec[key]

            if not self.matches(value, keyspec):
                self.report.error(
                    where,
                    f"`{full}` should be {describe(keyspec)}, "
                    f"got {type_name(value)} ({value!r:.40})")
                continue

            if isinstance(keyspec, list):
                # An alternative spec: carry on into whichever branch matched,
                # so a key that may be either `false` or an array of tables
                # still gets its entries checked for unknown keys.
                keyspec = next((s for s in keyspec if self.matches(value, s)),
                               keyspec)

            if isinstance(keyspec, tuple):
                if keyspec[0] == "table":
                    self.walk(value, keyspec[1], where, full)
                elif keyspec[0] == "tables":
                    for i, item in enumerate(value):
                        self.walk(item, keyspec[1], where, f"{full}[{i}]")

    @staticmethod
    def suggest(key: str, spec: dict) -> str | None:
        """Cheap nearest-neighbour, to turn a typo report into a fix."""
        best, best_score = None, 0.0
        for candidate in spec:
            common = len(set(key) & set(candidate))
            score = common / max(len(set(key) | set(candidate)), 1)
            if key.startswith(candidate[:3]) or candidate.startswith(key[:3]):
                score += 0.3
            if score > best_score:
                best, best_score = candidate, score
        return best if best_score > 0.55 else None


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------

def load_toml(path: Path, report: Report) -> dict | None:
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        report.error(str(path), f"not valid TOML — {exc}")
    except OSError as exc:
        report.error(str(path), f"cannot read — {exc}")
    return None


def load_side_file(data_dir: Path, name: str, report: Report) -> dict:
    path = data_dir / name
    if not path.exists():
        report.warn(name, "file missing — related checks are skipped")
        return {}
    return load_toml(path, report) or {}


# --------------------------------------------------------------------------
# Checks
# --------------------------------------------------------------------------

def check_slug(slug: str, where: str, report: Report) -> None:
    if not RE_SLUG.match(slug):
        report.error(where, f"invalid slug `{slug}`: use a-z, 0-9 and hyphens, "
                            f"2 to 40 characters, no leading or trailing hyphen")
    elif RE_YEARLIKE.match(slug) or slug.isdigit():
        report.error(where, f"slug `{slug}` is purely numeric or looks like a year")
    elif slug in RESERVED_SLUGS:
        report.error(where, f"slug `{slug}` is reserved for a site URL")


def check_date_list(values: list, key: str, where: str, report: Report) -> None:
    for a, b in zip(values, values[1:]):
        if b <= a:
            report.error(where, f"`{key}` is not strictly increasing: "
                                f"{a} is followed by {b}")


def effective(container: dict, key: str) -> date | None:
    """The date that actually applied: the last of the list."""
    values = container.get(key)
    return values[-1] if isinstance(values, list) and values else None


def deadline_groups(edition: dict) -> list[tuple[str, dict]]:
    """Every container that may hold deadline keys, labelled for messages.

    The submission table is always included, even when rounds exist: having
    both is an error, but the lists must still be checked rather than silently
    skipped while that error is being reported.
    """
    submission = edition.get("submission")
    if not isinstance(submission, dict):
        return []
    groups: list[tuple[str, dict]] = [("", submission)]
    rounds = submission.get("round")
    if isinstance(rounds, list):
        for i, group in enumerate(rounds):
            if isinstance(group, dict):
                groups.append((str(group.get("name") or f"round {i + 1}"), group))
    return groups


def check_chronology(edition: dict, where: str, report: Report) -> None:
    start = edition.get("event", {}).get("start")
    # With post-proceedings, deadlines after the event are the normal case and
    # not a mistake. The check is not dropped, only widened: a deadline more
    # than a year after the event is still almost certainly a mistyped year.
    post = bool(edition.get("proceedings", {}).get("post"))

    for label, group in deadline_groups(edition):
        prefix = f"{label}: " if label else ""

        seen: list[tuple[str, date]] = []
        for key in CHRONOLOGY:
            value = effective(group, key)
            if value is not None:
                seen.append((key, value))

        for (ka, va), (kb, vb) in zip(seen, seen[1:]):
            if vb < va:
                report.error(where, f"{prefix}`{kb}` ({vb}) is before `{ka}` ({va})")

        if seen and isinstance(start, date):
            last_key, last_date = seen[-1]
            if last_date > start:
                if not post:
                    report.error(where, f"{prefix}`{last_key}` ({last_date}) is after "
                                        f"the event starts ({start}) — if the "
                                        f"proceedings are published afterwards, "
                                        f"set `proceedings.post = true`")
                elif last_date - start > timedelta(days=365):
                    report.warn(where, f"{prefix}`{last_key}` ({last_date}) is more "
                                       f"than a year after the event ({start}), "
                                       f"which is a lot even for post-proceedings")

        notification = effective(group, "notification")
        if isinstance(start, date) and isinstance(notification, date):
            if start - notification > timedelta(days=365):
                report.warn(where, f"{prefix}more than a year between notification "
                                   f"({notification}) and the event ({start}) — "
                                   f"check for a mistyped year")


def check_rounds(edition: dict, where: str, report: Report) -> None:
    submission = edition.get("submission")
    if not isinstance(submission, dict):
        return
    rounds = submission.get("round")
    if not isinstance(rounds, list) or not rounds:
        return
    clash = [k for k in DEADLINE_KEYS if k in submission]
    if clash:
        report.error(where, "deadline keys must be either at the `[submission]` "
                            "level or inside rounds, not both: "
                            + ", ".join(f"`{k}`" for k in clash))


def check_extensions(edition: dict, where: str, report: Report) -> None:
    """`extensions` as an array: which deadlines moved from an unknown date.

    `true` claims an extension happened somewhere in the edition; the array
    says which deadlines it was. What it never does is claim anything about
    the deadlines it leaves out — those stay unknown, as always.
    """
    submission = edition.get("submission")
    if not isinstance(submission, dict):
        return
    named = submission.get("extensions")
    if not isinstance(named, list):
        return
    if not named:
        report.warn(where, "`extensions = []` says nothing; write `false` for "
                           "an edition checked and never extended, or name the "
                           "deadlines that moved")
        return

    groups = [submission] + [r for r in (submission.get("round") or [])
                             if isinstance(r, dict)]
    for key in named:
        if not isinstance(key, str):
            continue
        if key not in DEADLINE_KEYS:
            report.error(where, f"`extensions` names {key!r}, which is not a "
                                f"deadline: expected one of "
                                + ", ".join(f"`{k}`" for k in DEADLINE_KEYS))
            continue
        dates = [g[key] for g in groups if isinstance(g.get(key), list) and g[key]]
        if not dates:
            report.error(where, f"`extensions` names `{key}`, but this edition "
                                f"records no `{key}` deadline to have extended")
        elif all(len(d) > 1 for d in dates):
            report.warn(where, f"`extensions` names `{key}`, but its dates "
                               f"already show the extension; the earlier date "
                               f"is not missing, so the name is redundant")


def check_stats(edition: dict, where: str, report: Report) -> None:
    stats = edition.get("stats")
    if not isinstance(stats, dict):
        return

    def pair(container: dict, label: str) -> tuple[int | None, int | None]:
        acc, sub = container.get("accepted"), container.get("submitted")
        if isinstance(acc, int) and isinstance(sub, int):
            if acc > sub:
                report.error(where, f"{label}accepted ({acc}) exceeds "
                                    f"submitted ({sub})")
            if sub == 0:
                report.error(where, f"{label}submitted is zero")
        return acc, sub

    total_acc, total_sub = pair(stats, "")

    tracks = stats.get("track")
    if isinstance(tracks, list) and tracks:
        sum_acc = sum_sub = 0
        complete = True
        for i, track in enumerate(tracks):
            label = f"track `{track.get('name', i)}`: "
            acc, sub = pair(track, label)
            if acc is None or sub is None:
                complete = False
            else:
                sum_acc += acc
                sum_sub += sub

        if complete and total_acc is not None and total_sub is not None:
            if (sum_acc, sum_sub) != (total_acc, total_sub) and "note" not in stats:
                report.warn(where,
                            f"tracks sum to {sum_acc}/{sum_sub} but the global "
                            f"figures are {total_acc}/{total_sub} — legitimate if "
                            f"papers moved between tracks; add `note` to silence this")

    rate = stats.get("rate")
    if isinstance(rate, (int, float)) and not isinstance(rate, bool):
        if not 0 <= rate <= 100:
            report.error(where, f"rate ({rate}) is not a percentage")
        if total_acc is not None and total_sub:
            computed = 100 * total_acc / total_sub
            if abs(computed - rate) > 1.0:
                report.warn(where, f"rate ({rate}%) disagrees with the counts "
                                   f"({computed:.1f}%) — the counts win")


def gender_totals(gender: dict, *groups: str) -> tuple[int, int, int]:
    women = men = other = 0
    for name in groups:
        counts = gender.get(name) or {}
        women += counts.get("women") or 0
        men += counts.get("men") or 0
        other += counts.get("other") or 0
    return women, men, other


def check_rebuttal(edition: dict, where: str, report: Report) -> None:
    for label, group in deadline_groups(edition):
        prefix = f"{label}: " if label else ""
        start, end = group.get("rebuttal_start"), group.get("rebuttal_end")
        if isinstance(start, date) and isinstance(end, date) and end < start:
            report.error(where, f"{prefix}rebuttal_end ({end}) is before "
                                f"rebuttal_start ({start})")
        if end is not None and start is None:
            report.error(where, f"{prefix}`rebuttal_end` without `rebuttal_start`")
        notification = effective(group, "notification")
        if isinstance(start, date) and isinstance(notification, date) and start > notification:
            report.warn(where, f"{prefix}rebuttal starts ({start}) after "
                               f"notification ({notification})")


def check_review(edition: dict, where: str, report: Report) -> None:
    review = edition.get("review")
    if not isinstance(review, dict):
        return

    # Names and counts describe the same people, so they are checkable
    # against each other. That is the whole reason for recording both: the
    # site states that an edition was led by men only, and a figure with no
    # names behind it cannot be verified by the reader it is addressed to.
    for group in ("chairs", "speakers"):
        names = review.get(group)
        check_editor_names(names, where, f"review.{group}", report)
        if not isinstance(names, list):
            continue
        listed = sum(1 for n in names if isinstance(n, str) and n.strip())
        counted = sum(gender_totals(review.get("gender") or {}, group))
        if listed and counted and listed != counted:
            report.warn(where, f"`review.{group}` lists {listed} name"
                               f"{'s' if listed != 1 else ''} but "
                               f"`review.gender.{group}` counts {counted} "
                               f"{'people' if counted != 1 else 'person'}; "
                               f"one of the two is incomplete")

    gender = review.get("gender")
    if isinstance(gender, dict):
        women, men, other = gender_totals(gender, "chairs", "speakers")
        declared = review.get("gender_balance")
        if women + men + other:
            derived = ("male-only" if women == 0 and other == 0 else
                       "women-only" if men == 0 and other == 0 else "mixed")
            if declared and declared != derived:
                report.warn(where,
                            f"`gender_balance` says {declared!r} but the counts give "
                            f"{derived!r} ({women} women, {men} men"
                            + (f", {other} other" if other else "") + "); "
                            f"the counts win — remove the redundant key")
        elif "chairs" in gender or "speakers" in gender:
            report.warn(where, "`review.gender` has chairs or speakers but every "
                               "count is zero or missing")


# A policy quoted at length belongs in the archived call, which is verbatim
# and dated; this field is for the one condition the value cannot carry.
AI_NOTE_LIMIT = 400

# Generative-AI clauses in calls for papers postdate the chatbots that
# prompted them. A 2019 call carrying one is a mis-entry far more often than
# a discovery, and the year is the cheapest thing to check it against.
AI_POLICY_FIRST_YEAR = 2023


def check_ai(edition: dict, where: str, year: int | None,
             enums: dict, report: Report) -> None:
    """The AI fields on both sides, and the contradictions worth catching.

    Tri-state like everything else: a value, `false` for a call that was read
    and says nothing, absent for one nobody has read. The `false` state is
    what will make the coverage figures honest — a rate among the calls that
    happen to mention AI would say more about which calls were typed up than
    about the field — so it has to be allowed to mean *silence*, and nothing
    may ride along beside it.
    """
    def side(table: dict | None, group: str, label: str) -> None:
        if not isinstance(table, dict):
            return
        stance = table.get("ai")
        note, policy = table.get("ai_note"), table.get("ai_policy")

        if "ai" not in table and (note or policy):
            report.warn(where, f"`{label}.ai_note` or `{label}.ai_policy` is "
                               f"recorded with no `{label}.ai`; the detail "
                               f"without the stance cannot be read or counted")
        if stance is False and (note or policy):
            report.warn(where, f"`{label}.ai = false` says the call was read "
                               f"and mentions nothing, yet a note or a policy "
                               f"link is recorded; one of the two is wrong")
        if isinstance(policy, str):
            clean = policy.strip()
            if not clean:
                report.error(where, f"`{label}.ai_policy` is empty")
            elif not clean.startswith(("http://", "https://")):
                report.error(where, f"`{label}.ai_policy` should be a full "
                                    f"URL: {policy!r}")
        if isinstance(note, str) and len(note) > AI_NOTE_LIMIT:
            report.warn(where, f"`{label}.ai_note` is {len(note)} characters; "
                               f"it is for the one condition the value cannot "
                               f"carry, not for the policy — the archived "
                               f"call already holds that, verbatim and dated")
        if "ai" in table and isinstance(year, int) and year < AI_POLICY_FIRST_YEAR:
            report.warn(where, f"`{label}.ai` is recorded for {year}; calls "
                               f"did not carry AI clauses that early, so "
                               f"check the year or the source")

    submission = edition.get("submission")
    side(submission, "submission", "submission")
    side(edition.get("review"), "review", "review")

    # A call that forbids a machine from writing the prose has forbidden it
    # the proof as well. The reverse — human prose required, machine results
    # welcome — is not impossible, only odd enough to be worth a look.
    if isinstance(submission, dict):
        def rank(value) -> int | None:
            if not isinstance(value, str):
                return None
            entry = (enums.get("ai_use") or {}).get(value) or {}
            got = entry.get("strictness")
            return got if isinstance(got, int) else None

        writing, results = rank(submission.get("ai")), rank(submission.get("ai_results"))
        if writing is not None and results is not None and results < writing:
            report.warn(where, f"`ai_results` ({submission['ai_results']!r}) is "
                               f"laxer than `ai` ({submission['ai']!r}): a call "
                               f"restricting AI-written prose restricts an "
                               f"AI-written result at least as much")


RGI_SUBDIVISIONS = {"GB-ENG", "GB-SCT", "GB-WLS"}
RE_DOI = re.compile(r"^10\.\d{4,9}/\S+$")


def check_one_doi(doi, where: str, label: str, report: Report) -> None:
    if not isinstance(doi, str):
        return
    clean = doi.strip()
    if clean.startswith(("http://", "https://", "doi:")):
        report.error(where, f"`{label}` must be the bare identifier, "
                            f"not a URL: {doi!r}")
    elif not RE_DOI.match(clean):
        report.warn(where, f"{doi!r} does not look like a DOI (expected 10.xxxx/...)")


def check_doi(edition: dict, where: str, report: Report) -> None:
    value = edition.get("proceedings", {}).get("doi")
    items = [value] if isinstance(value, str) else (value or [])
    for doi in items:
        check_one_doi(doi, where, "doi", report)


# Kept in step with build.py by hand, as the rest of check.py is: this file
# runs without Jinja2 and without importing the generator, on purpose.
PUBLISHER_NOT_A_NAME = (
    ("unknown", re.compile(r"^[\s?.\u2013\u2014-]*$|^(unknown|tbd|tba|n/?a)\b", re.I),
     "Delete the line: an absent `publisher` already means nobody has checked."),
    ("none", re.compile(r"^\(?\s*(no|none)\b", re.I),
     "Delete the line and write `none = true` in `[proceedings]` (\u00a7 4.7)."),
    ("informal", re.compile(r"^(informal|pdf|web[\s-]?(page|site)|website|booklet|given to)\b", re.I),
     "Papers on the conference\u2019s own site are a publishing arrangement, "
     "not a missing publisher: write `publisher = \"informal\"` and declare "
     "`informal` in `publishers.toml` (\u00a7 4.7)."),
)


def publisher_not_a_name(name: str) -> tuple[str, str] | None:
    for kind, pattern, advice in PUBLISHER_NOT_A_NAME:
        if pattern.search(name.strip()):
            return kind, advice
    return None


def check_proceedings_links(edition: dict, where: str, report: Report) -> None:
    """`url` on the proceedings: a full URL, and not a DOI in disguise.

    A doi.org link in `url` is the one mistake worth catching: it works, so
    nothing looks wrong, but the identifier then lives in the field that does
    not survive the publisher moving the page — which is the whole reason
    `doi` is a field of its own.
    """
    proceedings = edition.get("proceedings")
    if not isinstance(proceedings, dict):
        return
    value = proceedings.get("url")
    urls = [value] if isinstance(value, str) else (value or [])
    for url in urls:
        if not isinstance(url, str):
            continue
        clean = url.strip()
        if not clean:
            report.error(where, "`proceedings.url` has an empty entry")
        elif not clean.startswith(("http://", "https://")):
            report.error(where, f"`proceedings.url` should be a full URL: {url!r}")
        elif "doi.org/" in clean:
            report.warn(where, "`proceedings.url` points at doi.org; record the "
                               "bare identifier in `doi` instead, which outlives "
                               "the publisher's own links")
    if proceedings.get("none"):
        if urls:
            report.warn(where, "`proceedings.none` is set, but a `url` is "
                               "recorded; a volume nobody published has no page")
        for key in ("license", "publisher", "doi"):
            if proceedings.get(key):
                report.warn(where, f"`proceedings.none` is set, but `{key}` is "
                                   f"recorded; nothing was published, so there "
                                   f"is nothing for it to describe")


def check_proceedings_editors(edition: dict, where: str, report: Report) -> None:
    proceedings = edition.get("proceedings")
    if not isinstance(proceedings, dict):
        return
    editors = proceedings.get("editors")
    if editors is not None and proceedings.get("none"):
        report.warn(where, "`proceedings.none` is set, but editors are "
                           "recorded; a volume nobody published has none")
    check_editor_names(editors, where, "proceedings.editors", report)


RE_PASTED_LIST = re.compile(r"\bet al\b|\band\b|[;&]|,.*,", re.I)


def check_editor_names(names, where: str, label: str, report: Report) -> None:
    """One name per entry, as the volume prints them.

    The mistake this catches is a whole editor line pasted into a single
    string — "Doe, J., Smith, K. and Martin, A." — which looks fine in TOML
    and comes out as one person on the page. A comma is legitimate inside
    one name ("Doe, Jane"); two of them, or an "and", are not.
    """
    if not isinstance(names, list):
        return
    if not names:
        report.warn(where, f"`{label}` is empty; omit it rather than record "
                           f"that a volume has no editors")
    seen = set()
    for name in names:
        if not isinstance(name, str):
            continue
        clean = name.strip()
        if not clean:
            report.error(where, f"`{label}` has an empty name")
            continue
        if RE_PASTED_LIST.search(clean):
            report.warn(where, f"`{label}` entry {clean!r} looks like several "
                               f"names in one string; `editors` takes one name "
                               f"per entry")
        if clean.lower() in seen:
            report.warn(where, f"`{label}` repeats {clean!r}")
        seen.add(clean.lower())


def check_special_issues(edition: dict, where: str, year: int | None,
                         report: Report) -> None:
    """Published special issues: one entry per issue, or `false` for none.

    The expensive mistake here is a dead reference. A special issue is found
    again years later, by which time the publisher has reorganised its site,
    so the DOI is what has to be right and the URL is a convenience. Hence a
    hard error on a DOI written as a URL, the same rule the proceedings DOI
    has always had.
    """
    value = edition.get("special_issue")
    if value is None:
        return
    if not isinstance(value, list):
        if value is not False:
            report.error(where, "`special_issue` is either `false` — checked, "
                                "none published — or an array of `[[special_issue]]` "
                                "tables; `true` says nothing findable")
        return
    if not value:
        report.warn(where, "`special_issue` is an empty array; write "
                           "`special_issue = false` to mean none was published")

    accepted = (edition.get("stats") or {}).get("accepted")
    seen: set[tuple] = set()
    for i, issue in enumerate(value):
        if not isinstance(issue, dict):
            continue
        label = f"special_issue[{i}]"
        journal = issue.get("journal")
        if not isinstance(journal, str) or not journal.strip():
            report.error(where, f"`{label}` has no `journal`; the journal is the "
                                f"one thing an issue cannot be found without")
        check_one_doi(issue.get("doi"), where, f"{label}.doi", report)
        check_editor_names(issue.get("editors"), where,
                           f"{label}.editors", report)

        url = issue.get("url")
        if isinstance(url, str) and url and not url.startswith(("http://", "https://")):
            report.error(where, f"`{label}.url` should be a full URL: {url!r}")
        if not issue.get("doi") and not issue.get("url"):
            report.warn(where, f"`{label}` has neither `doi` nor `url`, so the "
                               f"issue cannot be reached from the page")

        published = issue.get("year")
        if isinstance(published, int) and year and published < year:
            report.warn(where, f"`{label}.year` is {published}, before the "
                               f"{year} edition it collects")

        papers = issue.get("papers")
        if isinstance(papers, int):
            if papers < 1:
                report.error(where, f"`{label}.papers` should be a positive count")
            elif isinstance(accepted, int) and papers > accepted:
                report.warn(where, f"`{label}.papers` ({papers}) exceeds the "
                                   f"{accepted} papers the edition accepted")

        fingerprint = (str(journal).strip().lower(),
                       str(issue.get("volume") or ""), str(issue.get("issue") or ""))
        if fingerprint in seen:
            report.warn(where, f"`{label}` repeats {journal} {fingerprint[1]}"
                               f"{fingerprint[2] and '/' + fingerprint[2]}")
        seen.add(fingerprint)


def check_event(edition: dict, where: str, report: Report,
                cities: dict, seen_cities: Counter) -> None:
    event = edition.get("event")
    if not isinstance(event, dict):
        return

    start, end = event.get("start"), event.get("end")
    if isinstance(start, date) and isinstance(end, date) and end < start:
        report.error(where, f"event ends ({end}) before it starts ({start})")
    if end is not None and start is None:
        report.error(where, "`event.end` without `event.start`")

    if event.get("online") and event.get("hybrid"):
        report.error(where, "`online` and `hybrid` contradict each other: "
                            "`online` is nobody in the room, `hybrid` is a city "
                            "and a stream; pick one")

    city = event.get("city")
    if isinstance(city, str):
        seen_cities[city] += 1
        if cities and city not in cities:
            report.warn(where, f"city {city!r} is not in cities.toml")
    elif not event.get("online") and start is not None:
        report.warn(where, "no city and not marked online"
                           + (" (`hybrid` needs the city people travelled to)"
                              if event.get("hybrid") else ""))


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------

class Checker:
    def __init__(self, data_dir: Path, report: Report, network: bool = False) -> None:
        self.dir = data_dir
        self.report = report
        self.network = network
        self.enums = load_side_file(data_dir, "enums.toml", report)
        self.cities = load_side_file(data_dir, "cities.toml", report)
        self.publishers = load_side_file(data_dir, "publishers.toml", report)
        self.validator = Validator(self.enums, report)

        self.slugs: dict[str, dict] = {}
        self.editions: dict[str, dict[str, dict]] = defaultdict(dict)
        self.aliases: dict[str, str] = {}
        self.seen_cities: Counter[str] = Counter()
        self.seen_publishers: Counter[str] = Counter()
        self.n_conf = self.n_ed = 0

    # -- pass 1: read and validate each file in isolation -----------------

    def read(self, only: str | None) -> None:
        for directory in sorted(p for p in self.dir.iterdir() if p.is_dir()):
            slug = directory.name
            if only and slug != only:
                continue

            conf_path = directory / "conference.toml"
            if not conf_path.exists():
                self.report.error(f"{slug}/", "no conference.toml")
                continue

            check_slug(slug, f"{slug}/", self.report)
            conf = load_toml(conf_path, self.report)
            if conf is None:
                continue

            where = f"{slug}/conference.toml"
            self.validator.walk(conf, CONFERENCE_SPEC, where)
            for key in CONFERENCE_REQUIRED:
                if key not in conf:
                    self.report.error(where, f"missing required key `{key}`")
            self.check_core(conf, where)

            for alias in conf.get("aliases", []) or []:
                if isinstance(alias, str):
                    check_slug(alias, f"{where} (alias)", self.report)
                    if alias in self.aliases:
                        self.report.error(where, f"alias `{alias}` already claimed "
                                                 f"by `{self.aliases[alias]}`")
                    self.aliases[alias] = slug

            self.slugs[slug] = conf
            self.n_conf += 1
            self.read_editions(directory, slug)

    def check_core(self, conf: dict, where: str) -> None:
        core = conf.get("core")
        if not isinstance(core, dict):
            return
        history = core.get("history")
        if "rank" in core and isinstance(history, list) and history:
            self.report.error(where, "`core.rank` and `core.history` are mutually "
                                     "exclusive: rank is the shorthand for a single "
                                     "known value")
        if isinstance(history, list):
            years = [h.get("from") for h in history if isinstance(h.get("from"), int)]
            for a, b in zip(years, years[1:]):
                if b <= a:
                    self.report.error(where, f"`core.history` must increase by "
                                             f"`from`: {a} is followed by {b}")
            for entry in history:
                if "from" not in entry or "rank" not in entry:
                    self.report.error(where, "each `core.history` entry needs both "
                                             "`from` and `rank`")

    def read_editions(self, directory: Path, slug: str) -> None:
        for path in sorted(directory.glob("*.toml")):
            if path.name == "conference.toml":
                continue

            match = RE_EDITION_FILE.match(path.name)
            if not match:
                self.report.error(f"{slug}/{path.name}",
                                  "edition files must be named YYYY.toml "
                                  "(or YYYYa.toml for a second edition in a year)")
                continue

            where = f"{slug}/{path.name}"
            edition = load_toml(path, self.report)
            if edition is None:
                continue

            self.validator.walk(edition, EDITION_SPEC, where)
            self.editions[slug][match.group(1) + (match.group(2) or "")] = edition
            self.n_ed += 1

            year = int(match.group(1))
            self.check_edition(edition, where, slug, year, directory)

    def check_edition(self, edition: dict, where: str, slug: str,
                      year: int, directory: Path) -> None:
        for label, group in deadline_groups(edition):
            prefix = f"{label}: " if label else ""
            for key in DEADLINE_KEYS:
                values = group.get(key)
                if isinstance(values, list):
                    check_date_list(values, prefix + key, where, self.report)

        check_rounds(edition, where, self.report)
        check_extensions(edition, where, self.report)
        check_chronology(edition, where, self.report)
        check_stats(edition, where, self.report)
        check_review(edition, where, self.report)
        check_ai(edition, where, year, self.enums, self.report)
        check_doi(edition, where, self.report)
        check_special_issues(edition, where, year, self.report)
        check_proceedings_editors(edition, where, self.report)
        check_proceedings_links(edition, where, self.report)
        check_rebuttal(edition, where, self.report)
        check_event(edition, where, self.report, self.cities, self.seen_cities)

        publisher = edition.get("proceedings", {}).get("publisher")
        if isinstance(publisher, str):
            self.seen_publishers[publisher] += 1
            # A name declared in publishers.toml is a publisher, whatever it
            # looks like from outside. `informal` is the case that matters:
            # it is the canonical name for a conference publishing its own
            # papers, and the shape test below would otherwise reject the one
            # answer this site asks for.
            declared = (publisher in self.publishers
                        or self.publisher_alias(publisher))
            if declared:
                pass
            elif publisher_not_a_name(publisher):
                # Not an unknown publisher: not a publisher at all. Counted
                # rather than warned per file, because a hundred and fifty
                # identical lines would bury everything else; the summary
                # prints one line per spelling, with the remedy.
                self.report.count(f"notapublisher:{publisher}")
            elif self.publishers:
                self.report.warn(where, f"publisher {publisher!r} is not in "
                                        f"publishers.toml")

        for i, cfp in enumerate(edition.get("cfp", []) or []):
            name = cfp.get("file")
            if isinstance(name, str) and not (directory / name).exists():
                self.report.error(where, f"cfp[{i}] refers to `{name}`, "
                                         f"which does not exist")

        # A future edition with nothing to show is usually an oversight —
        # except for an umbrella, which has no call of its own. You do not
        # submit to ETAPS, you submit to TACAS.
        if (year >= date.today().year and "status" not in edition
                and not self.slugs.get(slug, {}).get("umbrella")):
            has_deadline = any(effective(g, "paper")
                               for _, g in deadline_groups(edition))
            if not has_deadline:
                self.report.warn(where, "future edition with no paper deadline "
                                        "and no `status`")

    def publisher_alias(self, name: str) -> bool:
        for entry in self.publishers.values():
            if isinstance(entry, dict) and name in (entry.get("aliases") or []):
                return True
        return False

    # -- pass 2: cross-file references ------------------------------------

    def check_gazetteer(self) -> None:
        """Validate cities.toml itself, not just the editions that cite it.

        Two things matter here that nothing else catches. A misspelt key — a
        `nativ` or a `lng` — is silently ignored by the build, so the name
        never appears and nothing says why. And two entries whose names reduce
        to the same URL are, nine times out of ten, the same city entered
        twice; the build still gives both a page, but one of them is a
        duplicate that will slowly drift out of step with the other.
        """
        known = {"country", "subdivision", "display", "native", "native_lang",
                 "lat", "lon", "continent"}
        slugs: dict[str, str] = {}

        for key in sorted(self.cities):
            entry = self.cities[key]
            where = f"cities.toml [{key}]"
            if not isinstance(entry, dict):
                self.report.error(where, "should be a table")
                continue

            for field in sorted(set(entry) - known):
                self.report.error(where, f"unknown key `{field}`")

            country = entry.get("country")
            if country is not None and not (
                    isinstance(country, str) and len(country) == 2
                    and country.isalpha() and country.isupper()):
                self.report.error(where, f"`country` should be a two-letter "
                                         f"uppercase ISO code, not {country!r}")

            for field in ("display", "native", "native_lang"):
                if field in entry and not isinstance(entry[field], str):
                    self.report.error(where, f"`{field}` should be text")

            lang = entry.get("native_lang")
            if isinstance(lang, str) and lang and not RE_LANG_TAG.fullmatch(lang):
                self.report.error(where, f"`native_lang` should be a language "
                                         f"tag such as ja or zh-Hans, not {lang!r}")
            if lang and not entry.get("native"):
                self.report.warn(where, "`native_lang` with no `native` to label")

            for field in ("lat", "lon"):
                value = entry.get(field)
                if value is not None and not isinstance(value, (int, float)):
                    self.report.error(where, f"`{field}` should be a number")
            lat, lon = entry.get("lat"), entry.get("lon")
            if isinstance(lat, (int, float)) and not -90 <= lat <= 90:
                self.report.error(where, f"`lat` {lat} is outside -90..90")
            if isinstance(lon, (int, float)) and not -180 <= lon <= 180:
                self.report.error(where, f"`lon` {lon} is outside -180..180")
            if (lat is None) != (lon is None):
                self.report.error(where, "one coordinate without the other")

            if not country:
                continue
            slug = slugify(key)
            if not slug:
                self.report.warn(where, "no Latin letters to build a /city/ "
                                        "address from")
            elif slug in slugs:
                self.report.warn(where, f"shares the address /city/{slug}/ with "
                                        f"[{slugs[slug]}] — the same place twice?")
            else:
                slugs[slug] = key

    def check_references(self) -> None:
        for slug, conf in self.slugs.items():
            where = f"{slug}/conference.toml"

            for other in conf.get("predecessors", []) or []:
                if isinstance(other, str) and other not in self.slugs:
                    self.report.error(where, f"`predecessors` names `{other}`, "
                                             f"which has no directory")
                elif other == slug:
                    self.report.error(where, "`predecessors` names the conference itself")

            if conf.get("workshop") and conf.get("umbrella"):
                self.report.error(where, "`workshop` and `umbrella` are "
                                         "mutually exclusive")

            if slug in self.aliases:
                self.report.error(where, f"slug `{slug}` is also an alias of "
                                         f"`{self.aliases[slug]}`")

            complete = conf.get("complete_since")
            if isinstance(complete, int) and not 1960 <= complete <= date.today().year + 1:
                self.report.error(where, f"`complete_since` ({complete}) is implausible")

        for slug, editions in self.editions.items():
            for key, edition in editions.items():
                where = f"{slug}/{key}.toml"

                for other in edition.get("event", {}).get("colocated_with", []) or []:
                    match = RE_REF.match(other) if isinstance(other, str) else None
                    if not match:
                        self.report.error(where, f"`colocated_with` entries must look "
                                                 f"like `slug/year`, got {other!r}")
                    elif self.editions.get(match.group(1), {}).get(match.group(2)) is None:
                        self.report.error(where, f"`colocated_with` names `{other}`, "
                                                 f"which does not exist")
                    elif other == f"{slug}/{key}":
                        self.report.error(where, "`colocated_with` names this edition")

                ref = edition.get("joint_with")
                if not isinstance(ref, str):
                    if edition.get("status") == "joint":
                        self.report.error(where, "`status = \"joint\"` requires "
                                                 "`joint_with`")
                    continue

                match = RE_REF.match(ref)
                if not match:
                    self.report.error(where, f"`joint_with` must look like "
                                             f"`slug/year`, got {ref!r}")
                    continue

                target_slug, target_year = match.groups()
                target = self.editions.get(target_slug, {}).get(target_year)
                if target is None:
                    self.report.error(where, f"`joint_with` points at `{ref}`, "
                                             f"which does not exist")
                elif target.get("status") == "joint":
                    self.report.error(where, f"`joint_with` points at `{ref}`, "
                                             f"which is itself a redirect")
                elif edition.get("status") != "joint":
                    self.report.warn(where, "`joint_with` without "
                                            "`status = \"joint\"`")

    def check_umbrellas(self) -> None:
        """Validate `part_of`, and the facts that have to agree with it.

        The reference itself is checked like any other, but two of these are
        consistency warnings rather than errors: the point of repeating the
        city and the dates on every member — rather than inheriting them — is
        that each file says what it says, and the price of that is somebody
        has to notice when two files disagree. This is that somebody.
        """
        containers: dict[str, str] = {}   # "slug/key" -> its own part_of, if any
        members: dict[str, list[str]] = defaultdict(list)

        for slug, editions in self.editions.items():
            for key, edition in editions.items():
                where = f"{slug}/{key}.toml"
                event = edition.get("event", {}) or {}
                ref = event.get("part_of")
                if ref is None:
                    continue

                match = RE_REF.match(ref) if isinstance(ref, str) else None
                if not match:
                    self.report.error(where, f"`part_of` must look like "
                                             f"`slug/year`, got {ref!r}")
                    continue
                if ref == f"{slug}/{key}":
                    self.report.error(where, "`part_of` names this edition")
                    continue

                target_slug, target_key = match.groups()
                target = self.editions.get(target_slug, {}).get(target_key)
                if target is None:
                    self.report.error(where, f"`part_of` names `{ref}`, which "
                                             f"does not exist")
                    continue

                containers[f"{slug}/{key}"] = ref
                members[ref].append(f"{slug}/{key}")

                host = self.slugs.get(target_slug, {})
                member = self.slugs.get(slug, {})
                role = membership_role(event, member, host)

                # The role has to come from somewhere. It is stated outright by
                # `part_of_role`, or by `workshop = true` on the member's own
                # series — the usual way, since being a workshop is a property
                # of the series and is said once — or it is inferred from an
                # umbrella container. With none of the three, the inference
                # still lands on `workshop`, but nothing in the data says so,
                # and that is the only case worth a word.
                if not (host.get("umbrella") or member.get("workshop")
                        or event.get("part_of_role")):
                    self.report.warn(where, f"`part_of` names `{ref}`, which is "
                                            f"not an umbrella, and {slug} is not "
                                            f"marked `workshop = true`; the role "
                                            f"is inferred as a workshop")

                target_event = target.get("event", {}) or {}
                city, target_city = event.get("city"), target_event.get("city")
                if city and target_city and city != target_city:
                    self.report.warn(where, f"city {city!r} differs from "
                                            f"{ref}'s {target_city!r}")

                start, end = event.get("start"), event.get("end") or event.get("start")
                outer_start = target_event.get("start")
                outer_end = target_event.get("end") or outer_start
                if all(isinstance(d, date)
                       for d in (start, end, outer_start, outer_end)):
                    if role == "workshop":
                        # A satellite is adjacent, not contained. It routinely
                        # runs the day before its host opens or the day after
                        # it closes, and half the satellites in this corpus do.
                        # What is still worth catching is a mistyped year or
                        # month, which lands hundreds of days away, so the test
                        # is the distance rather than containment.
                        gap = max((outer_start - end).days, (start - outer_end).days, 0)
                        if gap > SATELLITE_SLACK_DAYS:
                            self.report.warn(
                                where, f"runs {start}–{end}, {gap} days from "
                                       f"{ref}'s {outer_start}–{outer_end}")
                    elif start < outer_start or end > outer_end:
                        # An umbrella covers its members: a constituent or a
                        # hosted conference falling outside the week is either
                        # a date mistake or an umbrella span that was never
                        # widened to fit.
                        self.report.warn(where, f"runs {start}–{end}, outside "
                                                f"{ref}'s {outer_start}–{outer_end}")

        # A loop would hang anything that walks the chain.
        for start_ref in containers:
            seen, current = {start_ref}, containers.get(start_ref)
            while current is not None:
                if current in seen:
                    self.report.error(f"{start_ref}.toml",
                                      f"`part_of` forms a loop through `{current}`")
                    break
                seen.add(current)
                current = containers.get(current)

        for slug, conf in self.slugs.items():
            if not conf.get("umbrella"):
                continue
            empty = [key for key in self.editions.get(slug, {})
                     if not members.get(f"{slug}/{key}")]
            for key in sorted(empty):
                self.report.warn(f"{slug}/{key}.toml",
                                 "umbrella edition with no member naming it")

    # -- pass 3: whole-corpus counters ------------------------------------

    def count_markers(self, only: str | None) -> None:
        for path in sorted(self.dir.rglob("*.toml")):
            if only and path.parent.name != only:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            for marker in ("TODO: verify", "TODO: extract"):
                if marker in text:
                    self.report.count(f"marker:{marker}")

    def check_urls(self) -> None:
        import urllib.error
        import urllib.request

        seen: dict[str, int] = {}
        for slug, editions in self.editions.items():
            for key, edition in editions.items():
                url = edition.get("url")
                if not isinstance(url, str) or edition.get("url_dead"):
                    continue
                where = f"{slug}/{key}.toml"
                if url in seen:
                    status = seen[url]
                else:
                    request = urllib.request.Request(
                        url, method="HEAD",
                        headers={"User-Agent": "conferences-computer.science link check"})
                    try:
                        with urllib.request.urlopen(request, timeout=10) as response:
                            status = response.status
                    except urllib.error.HTTPError as exc:
                        status = exc.code
                    except Exception:
                        status = 0
                    seen[url] = status
                if status == 0:
                    self.report.warn(where, f"{url} could not be reached")
                elif status >= 400:
                    self.report.warn(where, f"{url} returns HTTP {status} — "
                                            f"consider `url_dead = true`")


# --------------------------------------------------------------------------

def render(report: Report, checker: Checker, strict: bool) -> None:
    out = sys.stdout

    def section(title: str, items: list[tuple[str, str]]) -> None:
        print(f"\n{title} ({len(items)})", file=out)
        print("-" * 62, file=out)
        by_file: dict[str, list[str]] = defaultdict(list)
        for where, message in items:
            by_file[where].append(message)
        for where in sorted(by_file):
            print(f"  {where}", file=out)
            for message in by_file[where]:
                print(f"      {message}", file=out)

    if report.errors:
        section("ERRORS", report.errors)
    if report.warnings and not report.quiet:
        section("WARNINGS", report.warnings)

    print(f"\n{'=' * 62}", file=out)
    print(f"  {checker.n_conf} conferences, {checker.n_ed} editions", file=out)

    markers = {k[7:]: v for k, v in report.counters.items() if k.startswith("marker:")}
    if markers:
        detail = ", ".join(f"{v} files with {k!r}" for k, v in sorted(markers.items()))
        print(f"  cleanup backlog: {detail}", file=out)

    strays = {k[14:]: v for k, v in report.counters.items()
              if k.startswith("notapublisher:")}
    if strays:
        total = sum(strays.values())
        print(f"  {len(strays)} spellings of `publisher` on {total} editions are "
              f"not a publisher's name:", file=out)
        for name, count in sorted(strays.items(), key=lambda kv: -kv[1]):
            advice = (publisher_not_a_name(name) or (None, ""))[1]
            print(f"    {count:>4}  {name!r}  \u2014 {advice}", file=out)

    transitional = {k[13:]: v for k, v in report.counters.items()
                    if k.startswith("transitional:")}
    if transitional:
        detail = ", ".join(f"{k} ×{v}" for k, v in sorted(transitional.items()))
        print(f"  transitional fields still in use: {detail}", file=out)

    missing_cities = sum(1 for c in checker.seen_cities
                         if checker.cities and c not in checker.cities)
    if missing_cities:
        print(f"  {missing_cities}/{len(checker.seen_cities)} distinct cities "
              f"not yet in cities.toml", file=out)

    verdict = "FAILED" if report.errors or (strict and report.warnings) else "OK"
    print(f"  {len(report.errors)} errors, {len(report.warnings)} warnings  →  "
          f"{verdict}", file=out)
    print("=" * 62, file=out)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--only", metavar="SLUG")
    parser.add_argument("--strict", action="store_true",
                        help="treat warnings as errors")
    parser.add_argument("--network", action="store_true",
                        help="also check that edition URLs resolve (slow)")
    parser.add_argument("--quiet", action="store_true",
                        help="hide warnings")
    args = parser.parse_args()

    if not args.data.is_dir():
        print(f"error: {args.data} is not a directory", file=sys.stderr)
        return 2

    report = Report(quiet=args.quiet)
    checker = Checker(args.data, report, network=args.network)
    checker.read(args.only)
    checker.check_gazetteer()
    checker.check_references()
    checker.check_umbrellas()
    checker.count_markers(args.only)
    if args.network:
        checker.check_urls()

    render(report, checker, args.strict)
    return 1 if report.errors or (args.strict and report.warnings) else 0


if __name__ == "__main__":
    sys.exit(main())
