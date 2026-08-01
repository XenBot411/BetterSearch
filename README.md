# BetterSearch

A single-user desktop tool that searches two HVAC/refrigeration supplier
catalogs at once, merges the results, and ranks them with a transparent
confidence score. Built for a parts counter, where the question is always
"which of these is the part" and the answer needs to arrive before the
customer gets bored.

Python · PySide6 (Qt) · requests · BeautifulSoup · rapidfuzz · SQLite FTS5 ·
PyInstaller

---

## Why not just use Google?

Version 1 of this tool was fourteen lines that appended `site:supplier.com` to
a query and opened a Google tab. That existed because the supplier's own site
search is close to unusable, and it is worth being precise about why, because
the reason determines the whole architecture of version 2.

The site search has **OR semantics**. Given `copeland scroll compressor 3 ton`
it matches each term independently and returns the union — so it returns
everything containing the word "compressor", everything containing "scroll",
and so on. It then sorts that union by **sales volume**, not by relevance. The
part you want is real, it is in the results, and it is on page four behind a
best-selling capacitor.

Google fixed this by being a better ranker. But routing every counter lookup
through Google costs a round trip through a third party, depends on Google's
index being current, cannot see anything behind the dealer login, and can only
ever search one supplier at a time.

The insight that produced v2: **the site search does not need to be a good
ranker, because it is already a good candidate generator.** OR semantics give
near-perfect recall and terrible precision. Precision is a local problem. So
v2 over-fetches a wide candidate pool from each source and enforces AND
semantics itself, in a scoring layer it controls, against results from *both*
suppliers at once. No third party, no API keys, and a relevance model that can
be explained and tuned.

That scoring layer is the product. Everything else is plumbing.

---

## Architecture

```
                    ┌───────────────────────────┐
                    │        gui.py             │
                    │  PySide6, GUI thread      │
                    │  ─────────────────────    │
                    │  entry · status · results │
                    └────────────┬──────────────┘
                                 │  QThreadPool + Qt signals
                                 │  + generation counter
                                 │  (stale responses discarded)
                    ┌────────────▼──────────────┐
                    │      aggregator.py        │
                    │  ThreadPoolExecutor       │
                    │  merge · error isolation  │
                    └──┬─────────────────────┬──┘
                       │                     │
          ┌────────────▼─────────┐ ┌─────────▼────────────┐
          │  uri_provider.py     │ │  neuco_provider.py   │
          │  kind: html_tiles    │ │  kind: embedded_json │
          │  ──────────────────  │ │  ──────────────────  │
          │  login + session     │ │  login + session     │
          │  over-fetch 3 pages  │ │  one page            │
          │  part-number variant │ │  clean JSON fields   │
          │  parse product tiles │ │  brace-balanced lift │
          └────────────┬─────────┘ └─────────┬────────────┘
                       │   providers/base.py │
                       │   ABC · cookie jar · request budget
                       │   re-auth once · never raises
                       └──────────┬──────────┘
                                  │  list[SearchResult]
                    ┌─────────────▼─────────────┐
                    │        ranking.py         │
                    │  weighted blend of        │
                    │  4 signals, then the      │
                    │  AND-semantics penalty    │
                    │  (pure functions)         │
                    └─────────────┬─────────────┘
                                  │  list[MergedResult], sorted
                    ┌─────────────▼─────────────┐
                    │         store.py          │
                    │  SQLite + FTS5            │
                    │  write-through only (v2)  │
                    │  → read path is v3        │
                    └───────────────────────────┘

  config.py      TOML-backed; every site-specific value lives outside the code
  credentials.py OS keyring; passwords never touch a file
```

**Data model.** `SearchResult` is one hit from one provider — dumb, no scoring,
no cross-source knowledge. `MergedResult` is the post-dedupe unit the ranker
scores and the UI renders, carrying one or more `SearchResult`s, a canonical
title, every source link, a confidence score and the component scores that
produced it. Keeping the two separate is what lets a third source be added
later without reshaping anything the UI depends on.

---

## The confidence score

Each merged result is scored 0–100 as a weighted blend of four independent
signals, then multiplied by a coverage penalty.

| Signal | Weight | What it measures |
|---|---|---|
| Fuzzy title relevance | 0.45 | `token_set_ratio(query, title)` — order-insensitive, because catalogs and people word things differently |
| Part-number match | 0.30 | 100 for an exact match on the query or any token; `partial_ratio` otherwise; 0 with no part number |
| Token coverage | 0.15 | Share of meaningful query terms literally present in title + snippet |
| Cross-source agreement | 0.10 | 100 when both suppliers returned this part |

```
blend = 0.45·title + 0.30·part + 0.15·coverage + 0.10·cross_source
final = blend × (0.35 + 0.65 × c)        c = fraction of query terms present
```

### The AND-semantics penalty

This is the line that fixes the OR-search failure mode. `c` is the fraction of
meaningful query terms (length ≥ 3, stop-words dropped) found anywhere in the
result — fuzzily, at `partial_ratio ≥ 85`, because catalogs abbreviate
("compressor" → "Comp.", "refrigeration" → "REFRIG") and a strict substring
test would punish correct results for the catalog's shorthand.

A result matching every term keeps its full score. One matching half loses
about a third. One matching a single term of four is multiplied by 0.51 and
sinks.

This matters more than the weights do, because of a specific property of fuzzy
matching: `token_set_ratio` returns **100** when one token set is a subset of
the other. A junk result titled just `Compressor` scores a perfect 100 on title
relevance against the query `copeland scroll compressor 3 ton` — the same score
as a result that matches every word. Raw fuzzy matching cannot tell those two
apart. The penalty can, and does; there is a test that pins exactly this case.

### The exact-part-number exception

An exact part-number hit skips the penalty. If someone types a part number and
their own words for it, the catalog's phrasing will not match — but the part
number is right and the words are noise.

Waiving the penalty turned out not to be enough, and the reason is worth
recording. A bare part number has almost no fuzzy overlap with a prose product
title, so a *correct* part-number search scored around 54/100 — an amber badge
on a certain match, which is worse than useless because it teaches the user not
to trust the badge. So an exact part-number match also sets a confidence floor
(90 by default, in config). The blend can still push higher — cross-source
agreement does — it simply cannot pull an exact identifier match out of the
green band. A *near*-miss part number gets no such treatment, since that is
precisely how you ship the wrong compressor.

### Explainability

Every result keeps its component scores. Hovering the confidence badge shows
the breakdown, and `--explain` prints it on the CLI:

```
 1. [ 60] ##  URI        68310   KLEIN RATCHETING REFRIG WRENCH
        title match      100.0
        part number        0.0
        token coverage   100.0
        cross-source       0.0
        weighted blend    60.0
        AND penalty      x1.00  (100% of query terms present)
        final             60.0
```

Badges bucket at ≥ 80 high (green), 50–79 medium (amber), < 50 low (grey).

---

## Over-fetching, and what the logs said about it

The primary provider is meant to pull a wide candidate pool so the ranker has
something to work with. A production log showed it doing the opposite: four
requests per search, twelve results — precisely what the first request had
already returned.

The site's own pagination links point at a filter endpoint that, for an
authenticated session, returns **zero parseable product tiles**. The provider
asked it for a wide page, got nothing, and then — because the fallback path
assumed pagination would work — walked two more pages of the same dead
endpoint. Three wasted requests against a supplier's site, every search.

Over-fetch is now an ordered list of strategies with one rule: **a strategy
that returns zero tiles is abandoned immediately.** An endpoint answering with
nothing parseable will not answer differently on page two. The strategies are
config, in order of confidence — ask the endpoint that served page one for a
bigger page first, since it is the only one known to return tiles this parser
understands. The log names whichever one won, so the question is answerable
from a log line rather than a debugging session.

Two smaller things from the same log, both worth recording because both were
silent:

* The result-count regex demanded the plural — `([\d,]+)\s+Results` — so a
  search returning exactly one hit renders "1 Result" and reported its count as
  unknown. That is the single most common precise search there is.
* A "no results" response from the secondary supplier raised a parse error,
  surfacing as *"the site's markup may have changed."* A warning that fires
  every time a search legitimately finds nothing teaches the user to ignore the
  warning that will one day be real.

## Two search modes, and the bug they caused

The secondary supplier's search box has a mode dropdown — "Part or Model" and
"Keyword" — and the two modes query **different indexes**. The first build sent
every query through the part-number mode, which meant `zp21lxepfj800` returned
a perfect match while `1/3hp 1550rpm condenser fan motor` returned nothing at
all. Not "poor results": zero. We were asking a part-number index for prose.

The provider now chooses the mode from the query's shape, and runs both when a
query mixes a part number with descriptive words — the part token alone to the
part index, the whole phrase to the keyword index. That is the same tactic the
primary provider uses with its part-number variant query.

Working out what "looks like a part number" turned out to be the interesting
part. The naïve rule — alphanumeric, contains a digit, four or more characters
— classifies `1550rpm`, `1/3hp`, `460v`, `3ton`, `R410A` and `265/1/60` as part
numbers, because structurally they are indistinguishable from one. In this
trade the query line is *full* of those. So the heuristic also rejects tokens
that are purely number-plus-unit, refrigerant designations, and slash-separated
numeric groups. `ZP137KCE-TFD-950` and `69508` survive; the specs do not.

This matters in three places: mode selection here, whether the primary provider
issues a wasted part-number-only query, and whether the ranker waives its AND
penalty. Getting it wrong in the first was worth an empty result list.

## Deduplication

Results collapse on **normalized part number** — uppercased, non-alphanumerics
stripped, so `ZP137KCE-TFD-950`, `zp137kce tfd 950` and `ZP137KCETFD950` are one
key. Display strings are preserved untouched.

Results with no part number fall back to fuzzy title similarity at a
deliberately high threshold (92), and only merge across suppliers when the
manufacturers agree or are unknown.

The bias is toward **under**-merging. A duplicate row is a minor annoyance. Two
different compressors displayed as one item is how the wrong part gets ordered,
so a result that *has* a part number never fuzzy-merges into anything — the
identifier gets the final say. Two model numbers differing by one character are
~97% similar as strings and are not the same part; there is a test for that too.

---

## Authentication and sessions

Both suppliers are behind dealer logins, with different credential models:
one is a **personal, per-user login**, the other a **shared branch login**.
They are labelled as such in the Accounts dialog and namespaced separately in
Windows Credential Manager, because storing one under the other's name is an
easy mistake with annoying consequences.

- Passwords are collected once, in the app's own dialog, and stored via
  `keyring` (Windows Credential Manager). Never in a config file, never in the
  database, never in a log line, never in source. `Credentials.__repr__` is
  overridden so a stray traceback cannot leak one.
- Each provider owns a `requests.Session` and persists its own cookie jar to
  the app-data directory, so the tool logs in when its saved session is gone or
  stale — not on every launch.
- **The tool never reads the browser's cookie store.** Chrome's App-Bound
  Encryption exists specifically to prevent that, and code that attempts it
  pattern-matches to infostealer behaviour as far as endpoint security is
  concerned. BetterSearch maintains its own sessions, exclusively.
- Session expiry is detected by recognising a login page in a response, then
  re-authenticating and retrying the original request **exactly once**. An
  expired cookie should be invisible; a wrong password must not become a login
  loop against a supplier's site.
- If a login page ever presents a CAPTCHA or bounces to an external identity
  provider, the app stops and says so rather than attempting a workaround.

### Politeness

Every search is bounded: a 6-second per-request timeout, a ~300 ms pause
between paged fetches, a hard cap of 5 requests per provider per search (logins
count), and a 1-second debounce so holding Enter down cannot turn into a burst.
The User-Agent is honest: `BetterSearch/2.0 (internal tool)`.

---

## The self-building index

The primary supplier has no browsable catalog — product pages are reachable
only through search — and no `robots.txt` or `sitemap.xml`. There is nothing
for a conventional crawler to crawl.

But an index does not have to be crawled. It can be **accumulated**. Every
result the tool fetches is written to a local SQLite database with an FTS5
index over title, snippet and part number. After a few weeks of real counter
searches, the database covers precisely the parts this branch actually looks
up — which is a more useful index than a complete one, and it cost nothing to
build.

**v2 ships the write path only.** Nothing reads from the database and search
behaviour is unchanged. Writes happen after results render, off the UI thread,
wrapped so that a locked or corrupt database produces a log line and nothing
else. Each search logs its growth (`indexed 14 new, updated 9`).

Schema (the contract v3's read path will use):

```sql
results(
    id, dedupe_key, part_number, part_number_norm, title, snippet,
    url, source, manufacturer, price, first_seen, last_seen, times_seen,
    UNIQUE (source, dedupe_key)          -- dedupe_key = part number, else url
)
results_fts USING fts5(title, snippet, part_number,
                       content='results', content_rowid='id')
    -- kept in sync by AFTER INSERT / UPDATE / DELETE triggers
```

`source` is part of the uniqueness key on purpose: the same physical part
carried by two suppliers is two catalog entries with two URLs and two prices,
and collapsing them at the storage layer would discard information the ranker
uses.

---

## Repository hygiene

Both suppliers are login-gated dealer portals. Publishing their endpoint paths,
DOM selectors, login field names or captured responses would amount to
publishing a map of two private systems.

So **no site-specific value appears anywhere in the Python source.** Domains,
URL templates, selectors, login field names, provider labels — all of it lives
in `bettersearch.toml`, which is gitignored, along with `tests/fixtures/` and
any `.har` capture. The repository ships `config.example.toml` with placeholder
suppliers, so the architecture is completely legible without exposing either
portal's internals.

This started as a compliance constraint and ended up improving the design. The
providers are now structural rather than site-specific — one knows how to parse
HTML product tiles, the other how to lift JSON out of a script tag — and adding
a third supplier on the same e-commerce platform is a config block, not a new
module.

Tests that need the gitignored fixtures skip cleanly when they are absent, so a
fresh clone still runs green. The ranking tests, which are the interesting
ones, need no fixtures at all.

---

## Layout

```
bettersearch/
  config.py            TOML-backed config; all site-specific values
  credentials.py       keyring-backed credential storage
  models.py            SearchResult, MergedResult, part-number normalization
  providers/
    base.py            SearchProvider ABC, sessions, auth, request budget
    uri_provider.py    HTML product tiles; over-fetch + part-number variant
    neuco_provider.py  JSON lifted from a script tag
  aggregator.py        parallel fan-out, dedupe/merge, error isolation
  ranking.py           the confidence score (pure functions)
  store.py             SQLite + FTS5 write-through persistence
  gui.py               PySide6 UI, QThreadPool workers
  theme.py             light / dark / high-contrast palettes + stylesheet
  branches.py          remembered branch + recents (cache, not source of truth)
  cli.py               python -m bettersearch "<query>"
  main.py              GUI entry point
  logging_setup.py     rotating file logs
tests/
  fixtures/            saved responses (gitignored)
  test_parsers.py      parsing, against real captures
  test_ranking.py      scoring and merge behaviour
  test_aggregator.py   fan-out, graceful degradation, persistence
  test_overfetch.py    over-fetch strategy selection and request economy
  test_theme.py        palette completeness, high-contrast guarantees
  test_gui.py          widget behaviour, offscreen
  test_branches.py     branch grid alignment, switcher, remembered state
bettersearch.toml      real config (gitignored)
config.example.toml    placeholder config, committed
run_bettersearch.py    PyInstaller entry script
BetterSearch.spec      one-file windowed build
icon2.ico              application icon
```

---

## Running it

```bash
pip install -r requirements.txt
cp config.example.toml bettersearch.toml     # then fill in real endpoints
```

GUI:

```bash
python -m bettersearch.main
```

CLI (also the smoke test and the debugging surface):

```bash
python -m bettersearch "copeland zp137 compressor"
python -m bettersearch --explain -n 5 "klein ratcheting wrench"

# Rank saved fixtures with no network and no credentials:
python -m bettersearch --replay tests/fixtures/uri_search_klein_wrench.html \
                                tests/fixtures/neuco_search_embedded.json \
                       --explain "klein ratcheting wrench"
```

Tests:

```bash
python -m pytest tests/ -q
```

Build the Windows executable:

```bash
pyinstaller BetterSearch.spec
```

Produces `dist/BetterSearch.exe` — one file, windowed, no console. Copy
`bettersearch.toml` next to the exe; it is read from there at startup and is
deliberately not bundled, so weights and endpoints can be retuned without a
rebuild.

Runtime files live in `%APPDATA%\BetterSearch\`: `bettersearch.log` (rotating),
`results.sqlite3`, per-provider cookie jars, and `accounts.json` (usernames
only — passwords are in Credential Manager).

---

## Threading

Searches run on a `QThreadPool` worker and return through Qt signals, which Qt
delivers on the GUI thread by queued connection. No background thread ever
touches a widget. The search button disables while a search is in flight.

Every search carries a **generation number**, and a response whose generation
is no longer current is discarded — so a slow first search cannot land on top
of a fast second one. This is the bug that makes a naive threaded UI feel
haunted, and it costs one integer to avoid.

## The result list

Rows expand in place rather than navigating away. At a counter the question
after "is this the part" is almost always "who has one", and losing the whole
result list to a browser tab to answer that is the wrong trade.

The panel leads with **branch stock**, listing the store numbers that hold the
part and how many each has, with the user's own branch marked. That is the
answer to the real question — "not in stock here, but #118 has four" is
actionable in a way that "not in stock" is not. Below it sit the per-source
part numbers and prices side by side, then the supplier's **cross-reference
table**, which for a compressor is the supersedes list.

The score breakdown used to live in this panel and has moved to the confidence
badge's tooltip. Once you can see it is the right part, nobody reads why it
ranked where it did — but it is still one hover away when a ranking looks
wrong.

Two things are located by **visible text** rather than CSS class: the
cross-reference table, found by its `PART` / `DESCRIPTION` / `STOCK` headers,
and branch identity, matched on the `#402 CITY, ST` pattern. Header labels and
branch numbers are user-visible and change rarely; generated class names change
with every restyle.

Both lookups fire the first time a row is expanded, and never for a whole
list — a search returning 36 rows must not become 72 extra requests.

## Which branches have it

The obvious endpoint does not answer this. The availability summary says
*"8 can be available for pickup"* and never names a store, and adding
`ShowClosestBranches=true` to it — which the site's own detail view does —
changes nothing about that. The answer lives on a separate product-scoped page
whose "Check Nearby Branches" form searches by postal code within a distance,
and that page renders **a column per branch**: identity in one row, quantity in
another, aligned by column index.

Positional parsing is normally a smell. Here the position *is* the relationship
the page encodes — there is no id or data attribute tying a quantity back to
its branch — so the parser walks columns, and checks the two rows have the same
column count before reading anything. A grid that has changed shape yields no
quantities rather than one branch's stock attributed to another, which is the
one genuinely dangerous failure this feature has.

**The default search area comes from the supplier, not the machine.** That
page arrives with its search box pre-filled with the signed-in branch's postal
code, which is exactly the right default and costs nothing. Device geolocation
would have been wrong here anyway: on this company's network every workstation
reports the corporate registered address, several hundred miles from the
counter it is sitting on.

## Branch switching

The header carries a chip showing which branch the stock figures belong to,
because figures without that label are actively misleading. Clicking it opens a
single text field: type `402` and it looks up a branch number, type
`Charlotte, NC` and it searches that area. Length disambiguates — branch codes
run to four digits, a ZIP is five.

The supplier's own version of this is a modal with a toggle switch that changes
what the text box means, plus a separate Search button: three decisions before
you have looked anything up. Recently used branches are listed for one-click
switching, which is the case that actually matters when someone is covering
another counter.

Switching writes to the **user's account** — it changes their default branch on
the supplier's site, not just inside this app — so the first switch asks for
confirmation and offers "don't ask again". Asking every time is the friction
that made the original unpleasant; never asking would be dishonest about what
the button does. Afterwards, any stock already on screen is invalidated rather
than left in place, since it refers to a branch the user is no longer on.

## Interface details worth recording

**Context menus are styled explicitly.** Qt does not apply an application
palette to right-click menus on Windows — they render with the native light
palette regardless. In dark mode that produced a white menu with white text on
a white highlight: three separate defaults, all wrong, all invisible. Every
piece is named in the stylesheet, including the disabled and separator states,
with a test per theme asserting the rules exist.

**Part numbers copy on click**, with a toast confirming what landed on the
clipboard. Selecting text first is a tax charged on the single most common
action in the app; text selection still works for a partial copy.

**Compare** puts ticked results in columns with a shared label column and
highlights the rows that differ. Mini-split line sets differ by one fraction in
the middle of an otherwise identical description — spotting which character
moved is exactly what a person is bad at and a column layout is good at.

**Settings live behind one Options button** with Accounts, Appearance and Logs
tabs. The header had grown to four controls competing with the search box,
three of which are touched about monthly. The branch chip stayed in the header
because it is not a setting: it labels the stock figures on screen and changes
several times a day.

## Appearance

Four modes: light, dark, high contrast, and **auto**, which follows Windows and
is the default. Auto reads Qt's colour scheme where available and falls back to
the registry, and it follows the system live rather than at next launch — an
appearance setting that needs a restart is one users assume is broken.

Themes are data. A palette is a set of semantic tokens — `surface`, `accent`,
`text_muted`, `success` — and one function renders them into a Qt stylesheet.
Widgets name roles, never colours. That is what makes a fourth theme a dict
instead of a rewrite, and it is what keeps high contrast honest: a widget that
hardcoded `#0054a4` would silently ignore an accessibility setting the user
deliberately turned on.

High contrast switches off every gradient, shadow and corner radius at the
palette level rather than per widget. Those effects exist to suggest depth, and
depth is exactly what someone who enabled high contrast has asked the interface
to stop doing. There is a test asserting the rendered stylesheet contains no
gradient at all in that mode.

## Credentials, and why there is no browser autofill

The account setup is a panel inside the main window, not a modal dialog. A
password popup thrown at the user the instant an app opens is unpleasant, and
worse, it looks exactly like the thing people are trained not to type into. It
also fills the space below the search box, which on first run is empty anyway.

**Chrome's saved passwords are not available to this app, and that is by
design.** Chrome's password manager only autofills inside Chrome; there is no
API for a native application to ask it for a credential, and being signed into
Chrome makes no difference. The only way to reach those passwords is to read
and decrypt Chrome's local credential store — which is precisely what App-Bound
Encryption exists to prevent, and precisely the behaviour endpoint security
software flags as an infostealer. This project will not do that.

What it does instead is use **Windows Credential Manager**, which is the
operating system's own equivalent of the same feature. The user enters each
login once, in the panel; after that the app signs in silently, persists its own
session, and never asks again. In day-to-day use that is indistinguishable from
autofill — the difference is only visible on the one day it is set up.

## Why PySide6

The GUI is Qt via **PySide6**, Qt's official binding, which is **LGPL**. The
alternative binding, PyQt, is GPL v3 or a paid commercial license — bundling it
would force GPL v3 onto this entire repository and onto any `.exe` handed to a
coworker. PySide6's obligations attach to Qt itself, not to this code, so the
project keeps its own license. The two bindings are near-identical in API;
this was a licensing decision, not a technical one.

Qt over tkinter buys real layout management, native-feeling widgets, proper
tooltips, stylesheets, and a threading model with cross-thread signal delivery
built in rather than hand-rolled around a polled queue.

The `.exe` bundles Qt under the LGPL. The build spec excludes the Qt modules
this app does not use — QML, WebEngine, Multimedia, 3D — which is worth roughly
100 MB in a one-file build.

---

## v3 roadmap

**1. Local index read path.** Add a `LocalIndexProvider` behind the existing
`SearchProvider` ABC that queries the FTS5 store first: instant, offline-capable
and AND-semantics by construction, while live providers refresh in the
background and update both the display and the store. Staleness handled with a
`last_seen` TTL. v3 should begin by re-checking `robots.txt` and `sitemap.xml`
— Google indexes the site somehow, and a product sitemap would make this
trivial. An optional gap-filler (slow, off-hours seeded searches from
manufacturer prefixes and part-number patterns, rate-limited well below human
usage) can extend coverage later.

**2. Internal system reconciliation.** The company's internal system holds data
that conflicts with the public site; unifying them is the actual end goal. This
requires employer approval before any automation touches internal systems, so
the v3 step is a written proposal to management and IT, not code.
`MergedResult` already carries a free-form `annotations` map so a third source
with a "conflicts with" note can be represented without schema surgery.

---

## Acceptance criteria

| Criterion | Status |
|---|---|
| Known part number returns at rank 1 with a high-confidence badge | `test_bare_part_number_query_still_lands_in_the_green_band` |
| Part carried by both suppliers appears once, tagged both, boosted, two links | `test_same_part_number_across_sources_merges_into_one_row`, `test_cross_source_result_outranks_identical_single_source_result` |
| One source unreachable degrades gracefully with a warning | `test_one_source_failing_degrades_gracefully` |
| UI stays responsive mid-search | signals delivered on the GUI thread; stale generations dropped |
| Parser and ranking tests pass | `python -m pytest tests/ -q` — 51 passing |
| Exe launches and searches on a machine without Python | **verify manually** after `pyinstaller BetterSearch.spec` |
| Live search against both portals, logged in | **verify manually** — see below |

### Still to verify against the live sites

Three things could not be settled without an authenticated session, and the
code is written to handle either answer rather than assume one:

1. **Whether the primary supplier honours an inflated `PageSize`.** The
   provider tries a single large-page request, checks whether it actually got
   more tiles back, and falls back to walking pages if not. Either path is
   logged, so one search tells you which one is in effect. Set
   `page_size_overfetch = 0` in config to skip the attempt.
2. **Whether the login flow ever escalates.** The captured sign-in was a plain
   form POST, but that login page also offers single sign-on and loads a
   CAPTCHA script. If either ever becomes mandatory, the app stops with a
   message rather than attempting a workaround.
3. **Branch-scoped stock.** The inventory endpoint is expected to return the
   branch tied to the authenticated session; the capture is consistent with
   that but it has not been confirmed against a second branch.
