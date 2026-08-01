"""Secondary supplier provider — results lifted from JSON embedded in the page.

This site returns a normal HTML document, but the result set is not in the
markup: the page ships a JSON payload in a ``<script>`` tag and renders the
list client-side. Parsing the HTML would mean parsing a template. The JSON is
parsed instead, which is both more robust and better structured than the other
supplier's markup — part numbers, manufacturer and description arrive as clean
fields, so none of the SKU-from-URL guesswork is needed here.

Two search modes
----------------
The critical thing about this source, and the cause of a real bug in the first
build: its search box has a **mode selector**, and the two modes hit different
indexes.

* "Part or Model" matches part numbers and model numbers.
* "Keyword" matches descriptive text.

The first build sent every query through the part-number mode, so
``zp21lxepfj800`` worked perfectly and ``1/3hp condenser fan motor`` returned
nothing at all — we were asking a part-number index for prose. This provider
now chooses the mode from the shape of the query, and runs both when a query
mixes a part number with descriptive words, which is the same tactic the other
provider uses with its part-number variant query.
"""

from __future__ import annotations

import json
import logging

from bs4 import BeautifulSoup

from ..models import SearchResult, looks_like_part_number, normalize_part_number
from .base import BudgetExhausted, RequestBudget, SearchProvider

log = logging.getLogger(__name__)

__all__ = ["NeucoProvider", "CrossReference"]


class CrossReference(SearchResult):
    """A superseding / cross-referenced part. Same shape as a search result."""


def template_text(node, separator: str = " ") -> str:
    """Flatten a node's text, including anything inside a ``<template>``.

    BeautifulSoup deliberately hides ``<template>`` content from ``get_text()``
    — it wraps those strings in ``TemplateString`` and excludes them, on the
    reasonable theory that an inert template is not page content.

    This site puts its real cross-reference rows inside templates and fills
    them in client-side, so that reasonable default silently returns empty
    strings for the exact data we came for. ``types=None`` asks for every
    string type instead of the interesting ones. This cost an afternoon; the
    markup looked perfect in the saved page and the parser saw nothing.
    """
    if node is None:
        return ""
    return " ".join(node.get_text(separator, strip=True, types=None).split())


class NeucoProvider(SearchProvider):
    """Parses an embedded JSON result payload out of a rendered search page."""

    kind = "embedded_json"

    @property
    def _sel(self) -> dict:
        return self.config.extra

    # ------------------------------------------------------------------ parsing

    def extract_payload(self, body: str) -> dict:
        """Pull the JSON object containing the results out of the page.

        Accepts either a full HTML page or a bare JSON document, so the same
        function serves both the live response and the saved JSON fixture.
        """
        stripped = body.lstrip()
        if stripped.startswith("{"):
            return json.loads(stripped)

        marker = self._sel.get("json_marker", "searchInfo")
        idx = body.find(marker)
        if idx == -1:
            raise ValueError(f"marker {marker!r} not found in response")

        start = body.rfind("{", 0, idx)
        if start == -1:
            raise ValueError("could not find the start of the embedded JSON object")

        depth, in_string, escaped = 0, False, False
        for pos in range(start, len(body)):
            ch = body[pos]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return json.loads(body[start:pos + 1])
        raise ValueError("embedded JSON object was not brace-balanced")

    def looks_like_our_page(self, body: str) -> bool:
        """True when the response is this site's page, payload or not.

        Used to tell "the search matched nothing" from "the parser is broken".
        The first build conflated them and reported an alarming *"the site's
        markup may have changed"* warning every time a query simply had no
        hits, which trains the user to ignore a warning that will one day be
        real.
        """
        marker = self._sel.get("page_marker")
        return bool(marker) and marker in body

    def parse(self, body: str) -> list[SearchResult]:
        payload = self.extract_payload(body)
        items_key = self._sel.get("items_key", "parts")
        url_template = self._sel.get("product_url_template", "")
        fields = self._sel.get("fields", {})
        f_part = fields.get("part_number", "pid")
        f_desc = fields.get("description", "description")
        f_manu = fields.get("manufacturer", "manu_name")
        f_slug = fields.get("slug", "slug")
        f_photos = fields.get("photos", "photos")

        results: list[SearchResult] = []
        for item in payload.get(items_key) or []:
            if not isinstance(item, dict):
                continue
            part_number = (item.get(f_part) or "").strip() or None
            description = (item.get(f_desc) or "").strip()
            manufacturer = (item.get(f_manu) or "").strip() or None
            slug = (item.get(f_slug) or "").strip()

            if not (slug and url_template):
                continue
            url = url_template.format(slug=slug)

            # The description alone is terse ("460v3ph 168,000btu R410A Comp.");
            # prefixing the manufacturer makes both the display and the fuzzy
            # title match line up with how the other supplier names things.
            title = " ".join(p for p in (manufacturer, part_number) if p) or description

            image = None
            photos = item.get(f_photos)
            if isinstance(photos, list) and photos and isinstance(photos[0], dict):
                image = photos[0].get("fileUrl")

            results.append(SearchResult(
                title=title,
                url=url,
                snippet=description,
                part_number=part_number,
                source=self.name,
                manufacturer=manufacturer,
                image_url=image,
            ))
        return results

    def parse_total_count(self, body: str) -> int | None:
        try:
            payload = self.extract_payload(body)
        except (ValueError, json.JSONDecodeError):
            return None
        total = payload.get("totalCount")
        if isinstance(total, int):
            return total
        info = payload.get(self._sel.get("json_marker", "searchInfo")) or {}
        value = info.get("total_count") if isinstance(info, dict) else None
        return value if isinstance(value, int) else None

    # ------------------------------------------------------------------ modes

    def plan_modes(self, query: str) -> list[tuple[str, str]]:
        """Decide which search mode(s) to run, and with what query text.

        Returns ``(mode_value, query)`` pairs.

        * A query that is nothing but a part number → part mode only. One
          request, exact answer; this is the common counter case.
        * A query with no part-number-looking token → keyword mode only.
          Sending prose to the part-number index is what produced the empty
          results this method exists to fix.
        * A mixed query ("zp21lxepfj800 compressor") → both. The part token
          alone goes to part mode, because that index does not want the extra
          words either; the full query goes to keyword mode.
        """
        mode_part = self._sel.get("mode_part")
        mode_keyword = self._sel.get("mode_keyword")
        tokens = query.split()
        part_tokens = [t for t in tokens if looks_like_part_number(t)]

        if not mode_part or not mode_keyword:
            # Single-mode site; keep the configured default.
            return [(self.config.search_params.get(self._sel.get("mode_param", ""), ""), query)]

        if part_tokens and len(part_tokens) == len(tokens):
            return [(mode_part, query)]
        if not part_tokens:
            return [(mode_keyword, query)]
        return [(mode_part, max(part_tokens, key=len)), (mode_keyword, query)]

    # ------------------------------------------------------------------ searching

    def _params(self, query: str, page: int, mode: str | None = None) -> dict[str, str]:
        params = dict(self.config.search_params)
        params[self.config.query_param] = query
        if self.config.page_param:
            params[self.config.page_param] = str(page)
        mode_param = self._sel.get("mode_param")
        if mode_param and mode:
            params[mode_param] = mode
        return params

    def _run_mode(self, mode: str, query: str, budget: RequestBudget) -> list[SearchResult]:
        page = self.config.page_start
        resp = self.fetch(self.config.search_url, budget, params=self._params(query, page, mode))

        try:
            results = self.parse(resp.text)
        except (ValueError, json.JSONDecodeError):
            if self.looks_like_our_page(resp.text):
                # A valid page with no payload means no matches, not a broken
                # parser. Reporting it as breakage cries wolf.
                log.info("%s: mode=%s query=%r returned no matches.", self.name, mode, query)
                return []
            raise

        total = self.parse_total_count(resp.text)
        log.info("%s: mode=%s query=%r page=%s hits=%d total_reported=%s",
                 self.name, mode, query, page, len(results),
                 total if total is not None else "?")

        # Extra pages are opt-in; this source's search is precise enough that
        # one page is normally everything worth having.
        if self.config.max_pages > 1 and total is not None and total > len(results) and results:
            pages_wanted = min(self.config.max_pages, -(-total // len(results)))
            for offset in range(1, pages_wanted):
                if budget.remaining <= 1:
                    break
                self.polite_pause()
                nxt = self.fetch(
                    self.config.search_url, budget,
                    params=self._params(query, page + offset, mode),
                )
                results.extend(self.parse(nxt.text))
        return results

    def _search(self, query: str, budget: RequestBudget) -> list[SearchResult]:
        candidates: list[SearchResult] = []
        plan = self.plan_modes(query)
        log.info("%s: query=%r plan=%s", self.name, query,
                 [(m, q) for m, q in plan])

        try:
            for index, (mode, mode_query) in enumerate(plan):
                if index and budget.remaining <= 1:
                    break
                if index:
                    self.polite_pause()
                candidates.extend(self._run_mode(mode, mode_query, budget))
        except BudgetExhausted:
            log.info("%s: request cap reached; using %d candidates.", self.name, len(candidates))

        deduped = self.dedupe(candidates)
        log.info("%s: %d candidates after dedupe (%d requests).",
                 self.name, len(deduped), budget.used)
        return deduped

    # ------------------------------------------------------- cross references

    def parse_cross_references(self, body: str) -> list[CrossReference]:
        """Parse the cross-referenced / superseding parts from a product page.

        For a compressor this is the supersedes list — the part that replaces a
        discontinued one, which at a counter is usually the actual answer to
        "do you have this".

        **Found by link marker, not by table headers.** The first attempt at
        this located the table by its ``PART`` / ``DESCRIPTION`` / ``STOCK``
        header row, which failed on the real page for two compounding reasons:
        the visible headers belong to an empty table that this site fills in
        client-side, and the table that actually holds the rows sits inside a
        ``<template>`` whose header cells are blank. Four tables on the page,
        and the headers and the data were never in the same one.

        Every cross-reference link, however, carries a marker in its query
        string identifying it as one. That is a statement of meaning rather
        than of layout, so it survives restyling and does not care which of the
        four tables won. The header-based scan is kept as a fallback for the
        server-rendered layout, which does exist on some views.
        """
        soup = BeautifulSoup(body, "lxml")
        marker = self._sel.get("xref_link_marker", "mc=xr")

        references: list[CrossReference] = []
        seen: set[str] = set()

        for link in soup.select(f'a[href*="{marker}"]'):
            href = link.get("href") or ""
            part_number = template_text(link)
            container = link.find_parent("tr") or link.find_parent(["li", "div"])

            # An image link and a text link point at the same part; the one
            # carrying the part number is the one worth reading.
            if not part_number or not any(ch.isdigit() for ch in part_number):
                continue
            key = normalize_part_number(part_number) or part_number
            if key in seen:
                continue
            seen.add(key)

            manufacturer, description, note = None, "", ""
            if container is not None:
                cells = container.find_all("td") or []
                texts = [template_text(c) for c in cells]
                # The manufacturer sits above the part link in the same cell.
                cell = link.find_parent("td")
                if cell is not None:
                    lines = [ln.strip() for ln in
                             cell.get_text("\n", strip=True, types=None).splitlines()
                             if ln.strip() and ln.strip() != part_number]
                    if lines:
                        manufacturer = lines[0]
                # Longest remaining cell is the description; anything shorter
                # after it is a note ("Supersedes", "Direct replacement").
                candidates = [t for t in texts if t and part_number not in t and t != manufacturer]
                if candidates:
                    description = max(candidates, key=len)
                    shorter = [t for t in candidates if t != description and len(t) < 40]
                    note = shorter[0] if shorter else ""

            references.append(CrossReference(
                title=" ".join(p for p in (manufacturer, part_number) if p),
                url=href if href.startswith("http") else f"{self.config.base_url}{href}",
                snippet=description,
                part_number=part_number,
                source=self.name,
                manufacturer=manufacturer,
                price=note or None,
            ))

        return references or self._parse_cross_reference_table(soup)

    def _parse_cross_reference_table(self, soup) -> list[CrossReference]:
        """Fallback: a server-rendered table located by its header labels."""
        wanted = {w.lower() for w in self._sel.get("xref_headers", ["part", "description"])}
        for table in soup.find_all("table"):
            header_cells = [c.get_text(strip=True).lower()
                            for c in table.find_all(["th", "td"], limit=8)]
            if not wanted.issubset(set(header_cells)):
                continue

            columns = {name: i for i, name in enumerate(header_cells)}
            body_rows = (table.find("tbody").find_all("tr") if table.find("tbody")
                         else table.find_all("tr")[1:])
            rows: list[CrossReference] = []

            for row in body_rows:
                cells = row.find_all("td")
                if len(cells) < 2 or "part" not in columns:
                    continue

                def cell(name: str) -> str:
                    index = columns.get(name)
                    if index is None or index >= len(cells):
                        return ""
                    return " ".join(cells[index].get_text(" ", strip=True).split())

                part_cell = cells[columns["part"]]
                lines = [ln.strip() for ln in part_cell.get_text("\n", strip=True).splitlines()
                         if ln.strip()]
                if not lines:
                    continue
                part_number = lines[-1]
                manufacturer = lines[0] if len(lines) > 1 else None

                link = part_cell.find("a", href=True)
                href = link["href"] if link else ""
                rows.append(CrossReference(
                    title=" ".join(p for p in (manufacturer, part_number) if p),
                    url=(href if href.startswith("http")
                         else f"{self.config.base_url}{href}" if href else ""),
                    snippet=cell("description"),
                    part_number=part_number,
                    source=self.name,
                    manufacturer=manufacturer,
                    price=cell("stock") or None,
                ))
            if rows:
                return rows
        return []

    def fetch_details(self, url: str, budget: RequestBudget | None = None) -> list[CrossReference]:
        """Fetch a product page and return its cross-referenced parts.

        On demand only — one product, when the user expands a row. Never
        prefetched for a whole result list.
        """
        budget = budget or RequestBudget(3)
        try:
            resp = self.fetch(url, budget)
            refs = self.parse_cross_references(resp.text)
            log.info("%s: %d cross-references found.", self.name, len(refs))
            return refs
        except Exception as exc:  # noqa: BLE001 - enrichment must never break the UI
            log.warning("%s: cross-reference fetch failed: %s", self.name, type(exc).__name__)
            return []
