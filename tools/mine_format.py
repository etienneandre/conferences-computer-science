#!/usr/bin/env python3
"""
mine_format.py — shortlist sentences for `submission.format`.

Group A of the archive-mining work. Lists every edition that has an archived
call but no `submission.format`, with the sentences of its calls that state a
length or a style, for a human to turn into one short line.

    python3 tools/mine_format.py

It writes nothing. Nearly every edition with a call already carries a format
from the legacy data, so this is a short list, and the value is written by
hand from the quoted sentence rather than generated: "14 pages excluding
references, LIPIcs style" is a summary, and a summary is a judgement.

A sentence is shortlisted if it gives a page count ("14 pages", "12-page")
or names a style or template (LNCS, LIPIcs, EPTCS, ACM, IEEE, "style",
"template", "format"), on a line that names no other track.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_against_cfp import OTHER_TRACK, TRACK_FILE, read_call, usable_calls  # noqa: E402

PAGES = re.compile(r"\b\d{1,2}[\s-]+pages?\b|\bpage\s+limit\b", re.I)
STYLE = re.compile(r"\b(LNCS|LIPIcs|EPTCS|OASIcs|ACM|IEEE|llncs|acmart|"
                   r"style|template|format(ted)?)\b")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", type=Path, default=Path("data"))
    args = parser.parse_args()

    counters: Counter[str] = Counter()
    for conf_dir in sorted(p for p in args.data.iterdir() if p.is_dir()):
        for path in sorted(conf_dir.glob("*.toml")):
            if path.name == "conference.toml":
                continue
            with path.open("rb") as fh:
                edition = tomllib.load(fh)
            if not edition.get("cfp"):
                continue
            if "format" in (edition.get("submission") or {}):
                continue
            calls = [c for c in usable_calls(edition)
                     if not TRACK_FILE.search(Path(c["file"]).name)]
            print(f"## {conf_dir.name}/{path.stem}\n")
            hits = 0
            for call in reversed(calls):
                text = read_call(conf_dir / call["file"], counters)
                if text is None:
                    continue
                lines = [" ".join(raw.split()) for raw in text.splitlines()]
                for i, line in enumerate(lines):
                    if not (PAGES.search(line) or STYLE.search(line)):
                        continue
                    if OTHER_TRACK.search(line) or len(line) > 220:
                        continue
                    if not PAGES.search(line) and not PAGES.search(
                            " ".join(lines[max(0, i - 1):i + 2])):
                        continue
                    hits += 1
                    print(f"- `{conf_dir.name}/{call['file']}:{i + 1}` — “{line}”")
            if not hits:
                print("- (no sentence found)")
            print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
