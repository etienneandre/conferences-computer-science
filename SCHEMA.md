# SCHEMA.md — Data format for conferences-computer.science

Reference document for the site's data format. Any discrepancy between this file
and the generator's behaviour is a bug — in one or the other.

- **Schema version**: 1.11
- **Format**: [TOML 1.0](https://toml.io/) (read with `tomllib`, standard library since Python 3.11)
- **Encoding**: UTF-8, no BOM, LF line endings
- **Indentation**: 2 spaces inside multi-line tables

---

## 1. Core principles

Five rules govern everything else. When facing a case this document does not
cover, come back to them.

### 1.1 One file per edition

No file describes two editions. Adding an edition means creating a file.

A direct consequence: **no field aggregates several years**. Acceptance rates and
deadline extensions are recorded per edition and recombined by the generator when
rendering a conference page. Nothing is ever copied by hand from one year to the
next.

### 1.2 A missing key is not `false`

| Written | Meaning |
|---|---|
| key absent | **Unknown.** The site displays nothing. |
| `field = false` | **Known to be absent.** The site may state so. |
| `field = true` or a value | Known to be present. |

This distinction is the backbone of the whole schema. Most fields are unknown for
most editions, and that is expected: the site's credibility rests on never
implying knowledge it does not have.

### 1.3 Dates that move are lists

Any deadline that may be pushed back is a **chronological list**, oldest first.
The first element is the originally announced date, the last one is the effective
date.

```toml
paper = [2026-06-08, 2026-06-22]   # extended once, by 14 days
paper = [2026-06-22]               # no known extension
```

The number of extensions is `len(list) - 1`. This applies to every deadline,
including notifications, which are extended more often than one would hope.

### 1.4 A missing file means no edition — conditionally

`conference.toml` may carry `complete_since = YYYY`. For years at or after that
value, a missing edition file means "no edition took place". Before it — and
everywhere when the key is absent — a missing file means "not covered by this
site". Explicit cases use `status` (§ 4.2).

The key is optional precisely because it is an assertion: claiming coverage you
do not have would turn silence into a false statement.

### 1.5 Free text is an acceptable state

`extra.notes` holds anything not yet modelled. A `# TODO: extract` comment marks
what remains to be structured, and `grep -rl "TODO: extract" data/` reports the
backlog at any time. **Data kept as prose is better than data lost, or than a
redesign that never ships.**

---

## 2. Directory layout

```
data/
  enums.toml                  # closed vocabularies with their attributes
  publishers.toml             # publishers, their default licence and notes
  cities.toml                 # place gazetteer
  reserved.toml               # forbidden slugs (URL collisions)
  icfem/
    conference.toml           # series metadata
    2026.toml                 # one edition
    2025.toml
    2012.toml                 # may hold three lines and nothing more
    cfp/
      2026-04-12.txt          # CFP, named after its collection date
      2026-06-02.txt          # version issued after the extension
      2025-05-03.pdf
  qest-formats/
    conference.toml
    ...
```

### 2.1 Slugs

The directory name is the conference **slug** and appears verbatim in the URL
(`/icfem/`).

- allowed characters: `a-z`, `0-9`, `-`
- must not be purely numeric, nor look like a year (`2026`) — otherwise a
  leading digit is fine, since the year is the *second* path segment and
  `30-years-of-uppaal` is unambiguous
- accents are transliterated, `&` becomes `and` (`S&P` → `s-and-p`)
- length 2 to 40
- must not appear in `data/reserved.toml`, which contains at least: `about`,
  `data`, `ics`, `schema`, `changelog`, `search`, `api`, `assets`, `static`,
  `cfp`, `all`, `index`

A slug is **permanent**. A conference that changes its name keeps its slug and
declares the former one in `aliases` (§ 3).

### 2.2 Edition file names

`YYYY.toml`, where `YYYY` is the year the conference **takes place** — not the
year of its submission deadline. This is the year people search for, and the one
that appears in the usual acronym ("ICFEM 2026").

**Reserved, not implemented**: two editions in the same year → `2026a.toml`,
`2026b.toml`. The validator accepts these names and the generator produces the
matching URLs, but no dedicated rendering exists.

---

## 3. `conference.toml` — the series

```toml
# data/icfem/conference.toml
acronym = "ICFEM"
name = "International Conference on Formal Engineering Methods"
complete_since = 2015

# Optional
aliases = ["icfem-old"]
topics = ["formal methods", "verification"]
frequency = "Biennial until 2005, annual since"
homepage = "https://icfem.github.io/"
defunct = 2024                    # or: defunct = "seemingly"

[core]
id = "1031"

[[core.history]]
from = 2020
rank = "B"

[[core.history]]
from = 2023
rank = "C"

[links]
dblp = "icfem"
wikipedia = "International_Conference_on_Formal_Engineering_Methods"
mastodon = "https://fosstodon.org/@icfem"
bluesky = "icfem.bsky.social"
twitter = "icfem"

# Lineage (§ 3.3)
predecessors = ["qest", "formats"]
```

| Key | Type | Required | Notes |
|---|---|---|---|
| `acronym` | string | ✅ | No year. Used for display. |
| `name` | string | ✅ | Generic name, no edition number. |
| `complete_since` | int | | See § 1.4. **Omit when unknown** — an invented value silently turns "not recorded" into "no edition took place". |
| `aliases` | array(string) | | Former slugs. Must satisfy § 2.1 and be globally unique. |
| `topics` | array(string) | | Free vocabulary for now. |
| `frequency` | string | | Free text: real-world frequencies rarely fit an enum. |
| `homepage` | string | | Series portal, distinct from an edition's URL. |
| `defunct` | int or `"seemingly"` | | See § 3.2. |
| `one_off` | bool | | `true` for a single event with no further editions planned (§ 3.2). |
| `scope` | enum | | `international` (the default, and omitted), `regional`, `national`. |
| `languages` | array(string) | | Languages the conference accepts. Shown only when `scope` is not `international`. |
| `umbrella` | enum | | Marks the series as an umbrella and says what its members are: `constituent` or `hosted` (§ 4.3.2). |
| `workshop` | bool | | `true` for a workshop series rather than a conference (§ 4.3.2). Mutually exclusive with `umbrella`. |
| `core.id` | string | | CORE portal identifier. Stable across rounds. |
| `core.national_of` | string | | For `rank = "national"`, which country. CORE writes these as "National: China". |
| `core.rank` | enum | | Shorthand: current rank, no history known (§ 3.1). |
| `core.history` | array of tables | | See § 3.1. |
| `links.dblp` | string | | DBLP series key, not a URL. |
| `links.wikipedia` | string | | Page title, not a URL. |
| `links.bluesky` | string | | Handle, not a URL. |
| `links.twitter` | string | | Handle, not a URL. Historical; kept for old editions. |
| `links.mastodon` | string | | Full URL (the instance is part of the identity). |
| `predecessors` | array(slug) | | See § 3.3. |

### 3.1 CORE ranks over time

CORE re-ranks conferences every few years, and a single current value erases that
history. Ranks are therefore recorded as a list of **open-ended intervals**: each
entry states the year its rank came into force, and ends implicitly where the
next one begins.

```toml
[[core.history]]
from = 2020
rank = "B"
round = "CORE2020"    # optional: which CORE exercise this comes from

[[core.history]]
from = 2023
rank = "C"
```

Rules:

- entries are sorted by `from`, which must be strictly increasing;
- the rank shown for an edition of year *Y* is the last entry with `from ≤ Y`;
- for a year **before the first entry**, the rank is **unknown** — not `absent`.
  Nothing is displayed (§ 1.2);
- the current rank is the last entry;
- editions never carry a CORE field of their own. The history is authoritative.

For the common case of a single known rank with no history, use the shorthand:

```toml
[core]
rank = "C"
id = "1031"
```

Setting both `core.rank` and `core.history` is a validation error.

> **On data quality.** The migration derives an initial history by collapsing
> consecutive identical per-edition values from the legacy file. Those values
> record the rank known *at data entry time*, not the rank historically in
> force, so derived entries are marked `# TODO: verify` and only the most recent
> one should be trusted without checking.

### 3.2 `defunct`

| Value | Rendering |
|---|---|
| `defunct = 2019` | "Discontinued in 2019" |
| `defunct = "seemingly"` | "Seemingly discontinued" |

This is a property of the **series**, never of an edition. A single cancelled
year uses `status = "cancelled"` on that edition instead (§ 4.2). Defunct series
are sorted into their own group, after past editions.

`one_off = true` marks an event that was never meant to recur — a celebration or
a one-time symposium. It renders as "single event" rather than "discontinued",
which would wrongly suggest a series that failed.

### 3.3 Lineage: mergers, splits, renamings

Three distinct mechanisms, not to be confused:

- **Renaming** (same conference, new name) → `aliases`. One directory only.
- **Merger** (`QEST` + `FORMATS` → `QEST+FORMATS`) → a new slug `qest-formats`
  carrying `predecessors = ["qest", "formats"]`. The original series stay intact
  and each receives `defunct`.
- **Split** → same mechanism, `predecessors` on every resulting series.

The generator derives the reciprocal links, so `qest/` and `formats/` display
"Continues as: QEST+FORMATS" automatically. Never write a `successors` field by
hand.

---

## 4. `YYYY.toml` — one edition

A complete, representative example:

```toml
# data/icfem/2026.toml
edition = 27
title = "27th International Conference on Formal Engineering Methods"
url = "https://icfem2026.github.io/"

[event]
start = 2026-11-17
end = 2026-11-20
city = "Southampton, England"

[submission]
tz = "AoE"
format = "16 pages LNCS + bibliography (regular paper)"
abstract = [2026-06-01, 2026-06-22]
paper = [2026-06-08, 2026-06-22]
notification = [2026-08-08]
camera_ready = [2026-09-14]

[proceedings]
publisher = "Springer LNCS"
# licence omitted: inherited from publishers.toml

[review]
blind = false
rebuttal = false

[stats]
submitted = 50
accepted = 22

[[cfp]]
file = "cfp/2026-04-12.txt"
retrieved = 2026-04-12

[[cfp]]
file = "cfp/2026-06-02.txt"
retrieved = 2026-06-02
note = "after extension"

[extra]
journal = "Invited extended versions of selected papers will be recommended to a special issue of Formal Aspects of Computing."
notes = "Also journal-first presentations. Doctoral symposium."
```

And a minimal, perfectly valid edition — typically an old year for which only the
acceptance rate is known:

```toml
# data/icfem/2012.toml
edition = 14

[stats]
rate = 36.0
```

### 4.1 Top level

| Key | Type | Notes |
|---|---|---|
| `edition` | int | Edition number (27 for the 27th). Drives the "age" styling. |
| `acronym` | string | Overrides the series acronym **for this edition alone**: CONFEST becomes CONFESTA in the years SETTA joins it. |
| `title` | string | Full title **of this edition**, including its ordinal. Falls back to `edition` + `conference.name`. |
| `url` | string | Edition website. May die: see `url_dead`. |
| `url_dead` | bool | `true` → link shown struck through, with an archive.org fallback. |
| `status` | enum | See § 4.2. |

### 4.2 `status`

Absent means a normal edition. Values are defined in `enums.toml`, each carrying
a `listed` attribute that decides whether the edition appears in the front-page
list and in `.ics` feeds:

| Value | Meaning | Listed |
|---|---|---|
| `announced` | Announced, dates not yet published. | yes |
| `cancelled` | Cancelled after announcement. | no |
| `postponed` | Postponed; the actual edition lives elsewhere. | no |
| `joint` | Held jointly with another series; the data lives there (§ 4.2.1). | no |
| `no-edition` | Explicitly: no edition took place that year. | no |

Unlisted editions still appear on the conference page — recording a cancellation
is useful precisely because it is not visible anywhere else.

#### 4.2.1 Joint editions

Two series sometimes run a single joint event for a year or two, then separate
again — FMICS and AVOCS did so in 2016 and 2017. The joint event gets its own
slug and holds all the data; each parent series gets a four-line redirect, so
that its edition numbering stays continuous and its history remains navigable:

```toml
# data/avocs/2016.toml
edition = 16
status = "joint"
joint_with = "fmics-avocs/2016"
```

`joint_with` is a `slug/year` reference. Nothing is duplicated: dates, venue,
proceedings and statistics exist once, in the joint edition. The generator
derives the reciprocal links, so the joint page lists its parent series without
any further declaration.

Do not confuse this with a **merger**, where the parent series end for good
(`predecessors`, § 3.3): after a joint edition, both parents carry on.

### 4.3 `[event]`

| Key | Type | Notes |
|---|---|---|
| `start`, `end` | date | `end` may be omitted for single-day events. |
| `city` | string | **A key in `cities.toml`**, though it looks like free text (§ 7). |
| `venue` | string | Building, campus. Optional. |
| `online` | bool | `true` = fully online (`city` then optional). |
| `hybrid` | bool | `true` = held in `city` **and** online. Mutually exclusive with `online`, which is the fully remote case; setting both is an error. The city is then required, since it is the one people travelled to. |
| `colocated_with` | array(ref) | `slug/year` references, made symmetric at build time (§ 4.3.1). |
| `part_of` | ref | The edition this one took place **inside** (§ 4.3.2). |
| `part_of_role` | enum | Overrides the inferred role: `constituent`, `hosted`, `workshop` (§ 4.3.2). |
| `dates_text` | string | Transitional: free-text dates the migration could not parse ("Early July 2021"). Displayed verbatim when `start` is absent. |

#### 4.3.1 Co-location

```toml
[event]
colocated_with = ["fmas/2026", "fmes/2026"]
```

Each entry is a `slug/year` reference, and an edition may name several.

**Declare the relation once, on either side.** Co-location is mutual, so the
generator adds the reverse link itself; writing it twice only creates the
opportunity for the two halves to disagree, and a page must never claim a
partnership the partner denies.

`extra.colocated` remains available for events that have no page here — a
workshop attached to a conference the site does not track. Both may be
present: the references render as links, the prose follows as a note.

#### 4.3.2 Umbrella events and affiliation

ETAPS, FLoC, DisCoTec and CONFEST are not co-location between equals: they are
named events with their own identity, their own years and a membership that
changes. An umbrella is an **ordinary series** carrying one extra key, which
says what its members are by default:

```toml
# data/etaps/conference.toml
umbrella = "constituent"   # ETAPS: its conferences do not meet separately
# data/floc/conference.toml
umbrella = "hosted"        # FLoC: independent conferences, meeting together
```

Membership is declared on the **inner** edition, never as a roster on the
container:

```toml
# data/tacas/2026.toml
[event]
part_of = "etaps/2026"
```

**Declare it once, on the member.** A roster kept on the umbrella has to be
pruned in a file you are not editing, and membership changes — a conference
leaving ETAPS, a new one joining — are exactly what goes stale that way. Here,
leaving is the absence of a line. It is also linear rather than quadratic:
four members need four declarations, where pairwise co-location between them
would need six, and five would need ten.

The target may be **any** edition, not only an umbrella's. A workshop
affiliated to an ordinary conference uses the same key; only the role differs,
and the role is inferred in this order:

1. `part_of_role`, if stated;
2. `workshop`, if the member's series carries `workshop = true`;
3. the container's declared `umbrella` kind;
4. `workshop`.

So in the ordinary case neither key is written: a workshop series says so
once, in its own `conference.toml`, and every edition of it is understood.

**Nesting is allowed.** An edition inside a conference inside an umbrella
resolves one step at a time and renders as a path. A loop is a validation
error, and the generator drops the offending link rather than hanging.

**City and dates are repeated**, not inherited. A file says what it says, and
the dates genuinely differ — at a federated conference the member conferences
run on different days inside the same fortnight. The validator warns when a
member disagrees with its container, which is the price of that choice.

`part_of` is not `colocated_with`. The test: **is it announced in the
container's own programme?** Then `part_of`. Is it merely at the same place in
the same week, under its own banner? Then `colocated_with` — which is how SPIN
sits beside ETAPS rather than inside it.

An umbrella normally has no `[submission]` of its own, and then it never
appears in the front-page list: you do not submit to ETAPS, you submit to
TACAS. Give it a `paper` deadline and it is listed like anything else.

### 4.4 `[submission]`

| Key | Type | Notes |
|---|---|---|
| `tz` | string | `AoE`, `UTC`, `UTC+2`, `CET`… **Absent means unknown** (§ 4.5). |
| `format` | string | Free text: length, style, paper category. |
| `abstract` | array(date) | Abstract deadline. See § 1.3. |
| `paper` | array(date) | Full paper deadline. **This is the site's sorting date.** |
| `notification` | array(date) | |
| `camera_ready` | array(date) | |
| `registration` | array(date) | Optional, rarely known. |
| `extensions` | bool \| array(string) | `false` = verified, no extension ever happened. `true` = one happened but the earlier date is unknown. An array names *which* deadlines moved from an unknown date, e.g. `["abstract"]` (§ 4.4.1). Omit when nothing is known. |
| `ai` | enum(`ai_use`) or `false` | What the call allows a machine to do in preparing the submission (§ 4.14). |
| `ai_results` | enum(`ai_use`) or `false` | Same vocabulary, applied to the *result* the paper claims — a proof, an algorithm (§ 4.14). |
| `ai_note` | string | One condition the value cannot carry. Not the policy (§ 4.14). |
| `ai_policy` | string | Full URL of the policy the call points to (§ 4.14). |

Lists must be strictly increasing. A date earlier than its predecessor is a data
entry mistake. Real-world exception: a notification date brought *forward* — put
that in `extra.notes`, not in the list.

Deadlines are **inclusive**: a deadline of `2026-06-22` expires at the end of
that day, in the applicable time zone.

#### 4.4.1 Extensions with no known earlier date

Sometimes a deadline is known to have been extended, but the date it moved from
was never recorded. The list then holds a single date — the effective one — and
`extensions = true` states the fact:

```toml
[submission]
paper = [2025-10-18]
extensions = true
```

This completes the three-state pattern of § 1.2 across the whole field: absent
means nothing is known, `false` means no extension ever happened, `true` means
one did and its earlier date is missing. A list of two or more dates is already
self-evident and needs no `extensions` key.

`true` is a claim about the edition and not about any one deadline, so the site
reads it against whichever deadline it is showing. Where it is known *which*
deadline moved, name it instead:

```toml
[submission]
abstract = [2022-02-28]
paper = [2022-03-07]
extensions = ["abstract"]
```

This says the abstract deadline was extended to 28 February from a date nobody
recorded. It says **nothing** about the paper deadline: a name left out of the
array is unknown, as silence is everywhere else in this document, and only
`extensions = false` is a claim about all of them. The names allowed are the
deadline keys of § 4.4, and each one must be a deadline the edition actually
records.

Note what this is not: an empty slot inside the date list. `abstract = [,
2022-02-28]` is not valid TOML, and a sentinel such as `["?", 2022-02-28]`
would put a string into a list that the exports, the calendar feeds and the
front page all read as dates. The unknown is recorded beside the list rather
than inside it.

On the page, a deadline named this way is drawn in the same shape as a measured
extension, with a question mark where the earlier date would be: ~~?~~ → 28 Feb
2022 +? days.

### 4.5 Time zones

A three-step rule:

1. `tz` absent means **unknown**.
2. For every computation (sorting, colour coding, `.ics` timestamps) the
   generator **assumes AoE** (UTC−12, the latest and therefore most conservative
   convention).
3. Display **never mentions the assumed zone**. A time zone is shown only when
   `tz` is explicit.

In short: decide internally, assert nothing publicly. In practice `tz = "AoE"`
will be explicit on a large share of recent editions.

### 4.6 Rounds

Some conferences offer several submission deadlines for the same edition.

```toml
[submission]
tz = "AoE"
format = "12 pages"

[[submission.round]]
name = "Round 1"
paper = [2026-04-01]
notification = [2026-05-15]

[[submission.round]]
name = "Round 2"
paper = [2026-07-01]
notification = [2026-08-15]
```

Rules:

- `tz`, `format` and `extensions` stay at the `[submission]` level and are shared.
- Date keys (`abstract`, `paper`, `notification`, `camera_ready`) live **either**
  at the `[submission]` level **or** inside rounds, never both. Mixing is a
  validation error.
- An edition without `[[submission.round]]` is treated as having a single,
  unnamed implicit round.
- For front-page sorting and colours, the date used is **the next upcoming
  `paper` across all rounds**; if none is upcoming, the most recent past one.

**Reserved, not implemented**: multiple submission categories (regular / tool /
poster / short) will reuse this shape with a `kind` key inside each round. Do not
use it today.

### 4.7 `[proceedings]`

| Key | Type | Notes |
|---|---|---|
| `publisher` | string | A key in `publishers.toml`, or free text if unknown there. |
| `license` | enum | A key in `enums.toml`. **Optional**: inherited from the publisher when omitted. |
| `none` | bool | `true` = no published proceedings. |
| `post` | bool | `true` = the volume is assembled **after** the event, so notification and camera-ready legitimately fall after `event.start`. Without it, those dates are a validation error. |
| `doi` | string or array(string) | DOI of the proceedings. An array when a single edition was published across several volumes. |
| `url` | string or array(string) | Where the volume sits, for proceedings that carry no DOI. An array for the same reason as `doi`. Never a `doi.org` link — see below. |
| `editors` | array(string) | The volume's editors, one name per entry, in the order the volume prints them. See below. |

**`publisher` is a publisher's name, and nothing else.** Three things turn up
in that field that are not one, and each already has its own mechanism:

| What you mean | What to write |
|---|---|
| Nobody has checked | Omit `publisher`. An absent key is already "unknown"; a publisher named `?` is a claim nobody meant to make. |
| No proceedings were published | `none = true`, and no `publisher` line. |
| The conference published them itself, on its own site | `publisher = "informal"`, an entry of its own in `publishers.toml`. Papers posted on a conference's own site are a publishing arrangement, not a missing publisher — and not a formal publication either, which is what the name says. `PDF`, `Web page`, `Booklet` and the rest all mean this. |

A name you believe but have not confirmed is written plainly with a
`# TODO: verify` comment (§ 10), not as `IEEE (?)`: the parenthesis makes a
second publisher out of the first, and the doubt is recorded nowhere the site
can read. `make check` lists every spelling that falls into the three rows
above, with its count, and the publisher index shows the same list rather than
ranking `?` against Springer.

**The data holds the canonical name.** One publisher, one spelling, written
into the edition file — not a short form resolved at build time. `aliases` in
`publishers.toml` is the net under data that arrives from elsewhere, and it
matches on letters and digits alone, so one alias covers `IEEE Xplore`,
`IEEE-Xplore` and `IEEE eXplore`: spacing, case and punctuation carry no
meaning in a publisher's name.

**`doi` first, `url` second, and never the same thing twice.** A DOI still
resolves after a publisher has reorganised its site, which is the whole reason
it is a field of its own; a `doi.org` address written into `url` works today
and strands the identifier in the field that does not survive. So the bare
identifier goes in `doi`, and `url` is for the many volumes that have no DOI at
all — older proceedings, institutional series, anything a university hosts
itself. Recording a `url` where a DOI exists is allowed and sometimes useful,
since a publisher's landing page can carry the front matter, but it is never a
substitute. The edition page lists the DOI above the URL for the same reason.

**Editors are a bibliographic field, not a roster.** These names are printed
on the cover of a published volume and are how it is cited, which is what sets
them apart from the committees that § 9 keeps out. The consequences are worth
stating: the order is the volume's own and is never alphabetised, one entry
holds one name — `"Doe, J., Smith, K. and Martin, A."` is one string and will
be shown as one person — and **nothing here reaches the gender statistics**,
which count programme chairs and invited speakers only, by the criterion the
About page states. The same key, with the same rules, records the guest editors
of a special issue (§ 4.11).

**Inheritance.** Most publishers use the same licence everywhere, so
`publishers.toml` carries a `default_license` and edition files stay silent. An
explicit `license` always wins — this is how a Springer volume published open
access is recorded, and the case is common enough that the override must never
be treated as an anomaly.

Writing a `license` identical to the publisher's default is not flagged. Every
migrated edition carries one explicitly, because the legacy publisher/licence
mapping was too irregular to compress safely: Springer LNCS alone appears with
four different licences, and some of those differences are real.

### 4.8 `[review]`

| Key | Type | Notes |
|---|---|---|
| `blind` | enum, string or `false` | Enum key from `enums.toml`, or free text for an unusual model. |
| `rebuttal` | bool or string | `true` when a rebuttal phase exists; a string describes an unusual process. |
| `rebuttal_start`, `rebuttal_end` | date | The rebuttal window, when known. `rebuttal_end` is omitted for a single day. |
| `artifact` | bool or string | |
| `award` | bool or string | |
| `competition` | bool or string | |
| `chairs` | array(string) | The programme chairs, one name per entry, in the order the call prints them. |
| `speakers` | array(string) | The invited speakers, same shape. |
| `gender_balance` | enum | `male-only`, `mixed`, `women-only`. Summarises the chairs and invited speakers. |
| `gender.chairs` | table | `women`, `men`, `other`, as integers. |
| `gender.speakers` | table | Same shape, for invited speakers. |
| `gender.committee` | table | Same shape, for the programme committee. |
| `environment` | bool or string | Environmental or travel policy. |
| `ai` | enum(`ai_review`) or `false` | What the call allows a *reviewer* to do. Its own vocabulary, because the question put to a reviewer is mostly one of confidentiality (§ 4.14). |
| `ai_note` | string | One condition the value cannot carry (§ 4.14). |
| `ai_policy` | string | Full URL of the policy for reviewers (§ 4.14). |

`gender_balance` is the claim the site displays; the `gender` counts are the
evidence for it. Record either, or both. Counting is the slow part, so most
editions will carry only the summary, and that is enough — per § 1.2, an
absent key says nothing rather than asserting balance.

**`chairs` and `speakers` are the evidence under the evidence.** The site
states, prominently, that an edition was led by men only. A figure with
nobody behind it cannot be checked by the reader it is addressed to, so where
the names are known they are recorded beside the counts and shown with them.
`make check` holds the two to the same number: a list of three names beside a
count of four says one of them is incomplete, and that is worth a warning.

One name per entry, as for `proceedings.editors` — a whole line pasted into a
single string looks fine in TOML and comes out as one person on the page, so
the same check applies. The order is the call's, never alphabetised.

The names are a *fact printed in the call*. A gender is not, and is never
derived from a name: see § 9.

Every key here accepts a descriptive string wherever a bare `true` would lose
information. Per § 1.2, these keys are simply **absent** for most older editions,
and the corresponding information — where it exists at all — sits in
`extra.notes`. That is expected, not a defect.

### 4.9 `[stats]` — acceptance rates

Simple form:

```toml
[stats]
submitted = 50
accepted = 22
```

Degraded form, when only the percentage is known:

```toml
[stats]
rate = 36.0
```

Per-track form:

```toml
[stats]
# global figures optional: computed as the sum of tracks when omitted

[[stats.track]]
name = "regular"
submitted = 20
accepted = 10

[[stats.track]]
name = "tool"
submitted = 10
accepted = 9
```

Computation rules:

- `rate` is **always derived** from `accepted / submitted` when both are present.
  An explicit `rate` is used only when the counts are missing.
- Tracks without global figures produce a computed global, displayed as
  "overall".
- When both are present and the track sums differ from the global, the validator
  emits a **warning, not an error**: this is a legitimate situation (papers moved
  between tracks, categories not exhaustively listed). A `note` key in `[stats]`
  documents the discrepancy and silences the warning.
- `accepted > submitted` is an error.

### 4.10 `[[cfp]]` — calls for papers

```toml
[[cfp]]
file = "cfp/2026-04-12.txt"
retrieved = 2026-04-12       # optional: see below
stage = "extended"           # optional: initial | extended
kind = "participation"       # optional: participation | poster | image
note = "after extension"     # optional
source = "https://..."       # optional, original URL
```

- `file` is relative to the conference directory and must exist (checked at
  build time).
- `retrieved` is **optional**: the calls collected before 2026 carry no date
  at all, and inventing one would be worse than leaving it out. Order in the
  array is what tells the versions apart.
- `stage` distinguishes the original call from the one reissued after an
  extension; `kind` marks a call that is not a call for papers.
- Naming: `YYYY-MM-DD.ext`, the date being the day of **collection**, not of
  publication. Accepted extensions: `.txt`, `.pdf`, `.md`, `.html`.
- Several entries mean several versions over time, displayed chronologically.
  The generator renders `/icfem/2026/cfp/` as HTML from the most recent version
  (for indexing) and serves the raw files alongside.

### 4.11 `[[special_issue]]` — special issues that were published

`extra.journal` (§ 4.12) is an *announcement*, in prose, usually copied from the
call: "selected papers will be invited to a special issue of …". This key
records what actually appeared, which is a different claim and arrives years
later.

```toml
[[special_issue]]
journal = "Science of Computer Programming"
publisher = "Elsevier"
title = "Special Issue on Formal Methods for Industrial Critical Systems"
volume = "204"
issue = "S1"
year = 2021
papers = 6
doi = "10.1016/j.scico.2021.102600"
url = "https://www.sciencedirect.com/journal/science-of-computer-programming/vol/204"
note = "guest-edited with the programme chairs"
```

| Key | Type | Notes |
|---|---|---|
| `journal` | string | ✅ The one thing an issue cannot be found without. |
| `publisher` | string | Free text, **not** a key in `publishers.toml`: a journal's publisher is rarely the proceedings'. |
| `title` | string | The issue's own title, where it has one beyond "Selected papers from …". |
| `volume` | string | A string, not an integer — see below. |
| `issue` | string | A string, not an integer — see below. |
| `year` | int | Year of publication. Normally later than the edition's. |
| `papers` | int | How many of the edition's papers it carries. |
| `doi` | string | Bare identifier, never a URL. Same rule as `proceedings.doi` (§ 4.7). |
| `url` | string | Full URL to the issue. |
| `editors` | array(string) | The issue's guest editors, one name per entry, in the printed order. Same rules as `proceedings.editors` (§ 4.7). |
| `note` | string | Free text. |

An **array** because several per edition is ordinary: a joint edition often
produces one issue per constituent, and a conference can place its papers in
two journals a year apart. Order is not significant; the page shows them as
written.

**Why `volume` and `issue` are strings.** Journals number them `3-4`, `S1` and
`36(4)` as readily as `4`. An integer would silently drop whichever half of
those carries the information, and nothing here does arithmetic on them, so
there is nothing to gain in exchange.

**Three states, as everywhere else (§ 1.2).** No key at all: nobody has looked.
`special_issue = false`: somebody looked, and nothing was published — which is
worth recording precisely when the call promised otherwise. One or more
`[[special_issue]]` tables: here is what came out.

```toml
# the call promised an issue; it never appeared
special_issue = false

[extra]
journal = "Selected papers will be invited to a special issue of …"
```

**The announcement is not deleted once the record exists.** An edition can
announce two issues and publish one, so the edition page shows what appeared
and demotes the prose beneath it, labelled as the announcement. Deleting
`extra.journal` would close the gap between promise and outcome, which is the
part worth keeping.

The conference page carries a **Special issue** row in the practices grid, built
from this key alone. An announcement with no recorded outcome leaves that year
blank rather than marking it as a no.

### 4.12 `[extra]` — free text

| Key | Type | Notes |
|---|---|---|
| `journal` | string | Special issue, invited extended versions. |
| `colocated` | string | Co-located events that have no page here, as prose. Complements `event.colocated_with` (§ 4.3.1) rather than being replaced by it. |
| `notes` | string | Catch-all. Trusted HTML fragment — see below. |

`notes` and `colocated` are rendered as **HTML**, not Markdown: the legacy page
emitted them raw and they contain links that would otherwise break. This is
first-party content written by the maintainer, so there is no injection concern;
content arriving from the public submission form is escaped instead.

These are the only unstructured fields. Anything added here should be considered
temporary: once a pattern recurs five or six times, it deserves a proper key and
an entry in this document.

### 4.13 `[legacy]` — migration residue

Present only on migrated conferences, in `conference.toml`:

```toml
[legacy]
# TODO: extract — cross-year prose kept once, verbatim.
acceptance = "29% (2009, 36/121), 30% (2011, 31/103), …"
extensions = "1 week (2013), 2 weeks (2014), …"
notes = "…"
```

The pre-2026 data restated a conference's entire history inside every edition.
The most recent copy of each is kept **once** here, so nothing is lost while the
per-edition fields become authoritative. Every key is temporary: extract what is
worth structuring, delete the rest. A conference you have finished reviewing has
no `[legacy]` table at all.

### 4.14 Generative AI, on both sides of the process

Three stances, living in the tables they belong to — `submission.ai`,
`submission.ai_results`, `review.ai` — because somebody looking for the rules
of reviewing looks in `[review]`.

**Why three and not one.** A call asks the author two separable questions: may a
machine help *write* the paper, and may a machine produce the *result* the paper
claims. A proof is not prose, and some calls say so. The reviewer is asked
something else entirely, where the dominant concern is not quality but
confidentiality: an unpublished manuscript pasted into a hosted service has left
the building. Hence a vocabulary of its own, with a value the authors' side has
no use for.

| Vocabulary | Values |
|---|---|
| `ai_use` (authors) | `banned`, `disclose`, `allowed` |
| `ai_review` (reviewers) | `banned`, `no-upload`, `disclose`, `allowed` |

`no-upload` is **not** a prohibition. It closes one route — the manuscript must
not go to a third party — and says nothing about the rest; recording it as
"not permitted" would make a prohibitionist of a venue that is only protecting
its authors' unpublished work. Only `banned` carries `permitted = false`, on
either side, and only that is counted as forbidding anything.

**`false` is the state that makes the figures worth having.** Per § 1.2 an absent
key means nobody has read the call; `ai = false` means somebody read it and it
mentions nothing. A share counted only over the calls that happen to discuss AI
would measure which calls got typed up, not what the field does — the same
mistake the artifact and open-access bars made before they were rewritten. So
`false` has to be allowed to mean *silence*, which is why nothing may ride
beside it: a note or a policy link next to `ai = false` is a contradiction and
`make check` says so.

Each side takes two optional companions. `ai_policy` is the full URL of the
document the call points to — Dagstuhl's, ACM's, the conference's own. It lives
on the **edition**, not on the publisher, even when every LIPIcs call cites the
same page: a publisher entry has no time dimension, so pinning the policy there
would attribute to a 2024 call a text written in 2027. `ai_note` is for the one
condition the value cannot carry — *language polishing only* — and not for the
policy. The archived call (§ 4.10) already holds that, verbatim and dated;
`make check` warns past 400 characters.

```toml
[submission]
ai = "disclose"
ai_results = "disclose"
ai_policy = "https://drops.dagstuhl.de/docs/gen-ai"

[review]
ai = "banned"
```

One consistency rule: `ai_results` may not be laxer than `ai`. A call that
forbids a machine from writing the prose has forbidden it the proof as well.
The reverse is merely odd, so it is a warning rather than an error.

The site displays these as facts and ranks nothing. Whether a machine belongs in
peer review is not settled — the confidentiality argument is strong, the quality
argument is contested — and unlike a publisher's for-profit status, there is no
finding here for the site to be firm about.

---

## 5. `enums.toml`

The single source of truth for closed vocabularies. Any enum value missing from
this file **fails the build** — this is the safeguard against typos silently
creating phantom categories.

Values carry **attributes**, not just labels, and front-end filters are derived
from those attributes rather than from hard-coded lists of keys. "Show open
access only" means `open_license = true`, so adding a licence never requires
touching filter code.

Licences are described along three independent axes:

| Attribute | Question it answers |
|---|---|
| `free_to_read` | Can a reader obtain the paper without paying? |
| `open_license` | Is it under a proper open licence (Creative Commons)? |
| `authors_keep_rights` | Do the authors retain their copyright? |

"Free but not open" is a real and frequent case — a publisher hosting free PDFs
while holding the copyright — and collapsing it into "open access" would
misrepresent it.

Whether a publisher is for-profit is deliberately **not** a licence attribute: it
is a property of the publisher, and lives in `publishers.toml`.

---

## 6. `publishers.toml`

```toml
["Springer LNCS"]
default_license = "pay-profit"
for_profit = true
url = "https://www.springer.com/gp/computer-science/lncs"

["EPTCS"]
default_license = "cc-by"
for_profit = false

["Elsevier"]
default_license = "pay-profit"
for_profit = true
note = "lobbying against open science"
```

- `default_license` applies to every edition of every conference using this
  publisher, unless overridden (§ 4.7).
- `note` carries commentary about the publisher itself, so it displays wherever
  that publisher appears — including on volumes published under a different
  licence.
- `for_profit` drives the publisher's own page at `/publisher/<slug>/`, which
  states the fact plainly and, where that publisher also issues open-licensed
  volumes, says what an article processing charge is. It is a claim about the
  publisher, never about any one edition's licence.
- A publisher used in `data/` but absent here produces a **warning**, not an
  error: the name renders as plain text with no licence styling, and its page
  says it is not described here yet rather than guessing.

---

## 7. `cities.toml`

A shared gazetteer. Editions reference a **text key** identical to what is
already displayed, which makes filling it in gradual and painless.

```toml
["Southampton, England"]
country = "GB"
display = "Southampton"
continent = "EU"
lat = 50.9097
lon = -1.4044

["Beijing, China"]
country = "CN"
display = "Beijing"
native = "北京"
native_lang = "zh-Hans"
continent = "AS"
lat = 39.9042
lon = 116.4074
```

| Key | Type | Notes |
|---|---|---|
| `country` | string | Two-letter uppercase ISO 3166-1 code. Names come from `countries.py`, never from the key. |
| `subdivision` | string | Only where a country has its own recognised flags: `GB-ENG`, `GB-SCT`, `GB-WLS`. |
| `display` | string | Short form for dense lists. Defaults to the part of the key before the first comma. |
| `native` | string | The name the city uses for itself. A `native` identical to `display` is dropped rather than printed twice, so it is safe to fill in everywhere. |
| `native_lang` | string | BCP-47 tag labelling that name's language. Set it whenever the script is not Latin: it switches a screen reader's voice and lets the browser pick a font that has the glyphs. |
| `lat`, `lon` | float | Both or neither. |
| `continent` | string | `EU`, `AS`, `NA`, `SA`, `AF`, `OC`. |

The key doubles as the address of the city's own page: it is transliterated
to ASCII, so `Besançon, France` becomes `/city/besancon-france/`. Two keys
that reduce to the same address are reported — in practice this is the
quickest way to find the same city spelled twice.

- A `city` referenced but missing here produces a **warning**, never an error:
  the edition renders normally, with the text as-is.
- `lat`/`lon` are optional. Without them the entry is still useful (country,
  continent → per-continent `.ics` feeds, coarse geographic filters).
- Fully online events use `event.online = true` and no `city`.
- Filling one or two entries a month is enough to cover the corpus within a year,
  with no dedicated effort. Maps and "conferences near me" then become pure
  presentation, requiring no new data entry.

---

## 8. Validation (`make check`)

The build fails on any **error** and reports **warnings** without blocking.

### Errors

1. Unknown key at any level (this is what catches typos).
2. Missing required field (`acronym`, `name`).
3. Wrong type (date expected, list expected…).
4. Invalid or reserved slug, or a collision with another slug or alias.
5. Enum value missing from `enums.toml`.
6. Date list not strictly increasing.
7. Chronological inconsistency: `abstract ≤ paper ≤ notification ≤ camera_ready ≤
   event.start`, evaluated on effective dates (the last element of each list).
8. `paper` present both at the `[submission]` level and inside rounds.
9. `extensions` naming something that is not a deadline key, or naming a
   deadline the edition does not record.
10. `event.online` and `event.hybrid` both set.
11. `accepted > submitted`.
12. A referenced CFP file missing from disk.
13. `predecessors` pointing at a non-existent slug.
14. Edition file name not matching `YYYY.toml` or `YYYYx.toml`.
15. Both `core.rank` and `core.history` present.
16. `core.history` entries not strictly increasing by `from`.
17. `joint_with` pointing at a non-existent edition, or at an edition that is
    itself `status = "joint"`.
18. `colocated_with` or `part_of` malformed, pointing at a non-existent
    edition, or naming the edition itself.
19. `part_of` forming a loop.
20. Both `workshop` and `umbrella` on one series.
21. In `cities.toml`: an unknown key, a `country` that is not two uppercase
    letters, a malformed `native_lang`, a coordinate out of range, or one
    coordinate without the other.
22. `special_issue` set to anything other than `false` or an array of tables.
23. A `[[special_issue]]` with no `journal`, a `doi` written as a URL, a `url`
    that is not one, or `papers` below 1.
24. `proceedings.url` that is not a full URL, or is empty.

### Warnings

- `city` missing from `cities.toml`, or two gazetteer keys sharing one
  `/city/` address.
- `publisher` missing from `publishers.toml`.
- A member's city or date range disagreeing with the edition it is
  `part_of` (§ 4.3.2).
- `part_of` naming a series that is not an umbrella and no `part_of_role`
  given — the role is inferred as `workshop`, which is worth saying once.
- An umbrella edition that no member names.
- `license` missing from `enums.toml`: the key is shown as-is, unstyled.
- Track sums differing from global figures (unless `[stats].note` is present).
- A future edition with neither `paper` nor `status` — except on an umbrella,
  which has no call of its own.
- `url` returning HTTP ≥ 400 (only under `make check --network`).
- More than **365 days** between `notification` and `event.start`. Long gaps are
  normal in this field, so this threshold targets one specific mistake: a
  mistyped year.
- `review.chairs` or `review.speakers` disagreeing in length with the
  matching `review.gender` count (§ 4.8).
- An entry in either that looks like several names in one string, or a
  repeated name — the same check `proceedings.editors` gets.
- `ai_note` or `ai_policy` recorded with no `ai` to qualify, or recorded
  beside `ai = false` — a call that mentions nothing has nothing to quote
  or link (§ 4.14).
- `submission.ai_results` laxer than `submission.ai` (§ 4.14).
- An `ai` field on an edition before 2023, which predates the clauses
  (§ 4.14).
- An `ai_note` longer than 400 characters: the archived call is where a policy
  belongs (§ 4.14).
- A `publisher` value that is not a publisher's name: `?`, `none`,
  `No formal proceedings`, `informal`, `PDF`, `Web page` and their variants
  (§ 4.7). Reported once per spelling with a count, not once per file.
- `proceedings.url` pointing at doi.org, or recorded alongside
  `proceedings.none` (§ 4.7).
- An `editors` entry that looks like several names in one string, a repeated
  name, an empty array, or editors recorded against `proceedings.none`
  (§ 4.7).
- `extensions` naming a deadline whose own dates already show the extension
  (the earlier date is not missing, so the name adds nothing), or an empty
  `extensions = []` where `false` was meant (§ 4.4.1).
- A `[[special_issue]]` with neither `doi` nor `url` (nothing to follow), one
  published before the edition it collects, one carrying more papers than the
  edition accepted, a repeated journal/volume/issue, or an empty
  `special_issue = []` where `false` was meant (§ 4.11).
- Presence of `TODO: extract` or `TODO: verify` (informational count, never
  blocking).

---

## 9. Deliberately out of scope

None of the following may be added without also updating this document, the
validator, and the schema version:

- multiple submission categories (§ 4.6);
- two editions in one year (§ 2.2 — the naming is accepted, the rendering is not);
- named programme committees — the full membership, hundreds of names on a
  large edition; only its counts by gender are recorded (§ 4.8). The chairs
  and the invited speakers *are* named, since a call prints them and they are
  the people the balance claim is actually about. The editors of a published
  volume or special issue are a citation field printed on the work itself
  (§ 4.7), and feed no statistic;
- **a gender inferred from a name, or looked up on somebody's page.** A
  gender here is recorded because a person established it, never because a
  tool guessed it. Name-based inference is markedly less accurate for several
  of the world's naming traditions — including those best represented on
  these committees — so its error is a bias rather than noise, pointing the
  same way every time, and it would land in the one statistic this site
  asserts outright about conferences it names. Per § 1.2, unknown stays
  unknown; the names exist to make the human count quick, not to replace it;
- registration fees;
- per-edition DBLP keys.

---

## Appendix A — Legacy data

The pre-2026 site stored every conference in a single large PHP array, with one
flat entry per edition. That file is archived at `legacy/data.php` and kept
indefinitely as the reference for anything the migration could not interpret. It
is not a live source and must never be edited.

Three shapes from that era have no equivalent here, by design:

- **Numbered pre-extension fields** (`absbefext`, `deadbefext2`, `notifbefext3`,
  and so on) become earlier elements of the corresponding date list (§ 1.3).
- **Cross-year aggregate strings**, which restated a conference's full history of
  acceptance rates and extensions inside every entry, are split across
  per-edition files and recomputed by the generator (§ 1.1).
- **Publisher-specific licences**, where one publisher's name was encoded as a
  licence value, become a publisher entry with a `note` (§ 6). Commentary about
  a publisher now follows the publisher rather than the licence terms.

Everything the migration could not map lands in `extra.notes` with a
`# TODO: extract` marker. The detailed field-by-field mapping lives in
`MIGRATION.md`, alongside the conversion scripts; it is a migration concern, not
part of this schema.

---

## Appendix B — Version history

| Version | Change |
|---|---|
| 1.11 | `review.chairs` and `review.speakers`: the names behind the balance figures, checked against the counts (§ 4.8). Inferring a gender from a name is stated out of scope (§ 9). |
| 1.10 | Generative AI on both sides of the process: `submission.ai`, `submission.ai_results` and `review.ai`, with two vocabularies and the `false` state that keeps their coverage honest (§ 4.14). |
| 1.9 | `publisher` stated to be a name and nothing else, with the three non-names routed to their own mechanisms; aliases matched on letters and digits alone (§ 4.7). |
| 1.8 | `url` on `[proceedings]`, for volumes with no DOI (§ 4.7). |
| 1.7 | `editors` on `[proceedings]` and `[[special_issue]]` (§ 4.7). `event.hybrid` documented and made exclusive with `event.online` (§ 4.3). |
| 1.6 | `extensions` accepts an array naming which deadlines moved from an unknown date (§ 4.4.1). |
| 1.5 | `[[special_issue]]`: special issues actually published, as against the announcement in `extra.journal` (§ 4.11). `[extra]` and `[legacy]` renumbered to § 4.12 and § 4.13. |
| 1.4 | Umbrella events and affiliation: `umbrella` and `workshop` on a series, `event.part_of` and `part_of_role` on an edition, per-edition `acronym` (§ 4.3.2). Co-location documented as implemented (§ 4.3.1). Catching up with the generator, which had moved ahead of this document: `scope`, `languages`, `core.national_of` (§ 3); `event.dates_text` (§ 4.3); `proceedings.post` and `proceedings.doi` (§ 4.7); `diversity` renamed `gender_balance` and the `gender` counts added (§ 4.8); `cfp.stage` and `cfp.kind`, `retrieved` made optional (§ 4.10); `display`, `subdivision`, `native`, `native_lang` in the gazetteer, which now also addresses the per-city pages (§ 7). Structured co-location and DOIs leave § 9. |
| 1.3 | `extensions` accepts `true` for an extension whose earlier date is unknown (§ 4.4.1). `rebuttal_start` / `rebuttal_end` added (§ 4.8). |
| 1.2 | `complete_since` becomes optional (§ 1.4, § 3). Joint editions get `status = "joint"` and `joint_with` (§ 4.2.1). `one_off` added (§ 3.2). `extra.colocated` added and `notes` declared as trusted HTML (§ 4.12). `[legacy]` documented (§ 4.13). `links.twitter` added. Slug rule relaxed for leading digits, with transliteration and `&` → `and` spelled out (§ 2.1). Redundant-licence warning removed (§ 4.7). |
| 1.1 | CORE ranks become an open-ended interval history (§ 3.1); per-edition CORE field removed. Licences inherited from `publishers.toml` with override (§ 4.7, § 6). `defunct` accepts a year or `"seemingly"` (§ 3.2). `blind` and `rebuttal` accept free text (§ 4.8). `frequency` is free text. CORE `absent` and `unranked` distinguished; invented `national` rank removed. |
| 1.0 | Initial version. |
