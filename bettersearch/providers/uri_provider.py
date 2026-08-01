"""Primary supplier provider — HTML product tiles from a commercial storefront platform.

Why this provider over-fetches
------------------------------
This site's search has OR semantics: it matches each query term independently
and unions the results. "copeland scroll compressor 3 ton" therefore returns
everything matching *any* of those words, and the part you want is buried on
page four. Its default sort makes it worse — results come back ordered by
sales volume, not by relevance to the query.

So this provider is not treated as a relevance engine. It is a **candidate
generator**: high recall, near-zero precision. The job here is to pull a wide
pool of candidates cheaply; deciding which of them is actually the right part
is :mod:`bettersearch.ranking`'s job, where AND semantics get enforced
locally. Precision is ours, not the site's.

Every selector, URL template and parameter name is injected from config — see
the module docstring in :mod:`bettersearch.config` for why.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from ..models import SearchResult, looks_like_part_number
from .base import BudgetExhausted, RequestBudget, SearchProvider

log = logging.getLogger(__name__)

__all__ = ["UriProvider", "StockInfo", "Branch"]


@dataclass
class Branch:
    """One branch's holding of a part."""

    code: str
    name: str = ""
    quantity: int | None = None
    is_home: bool = False
    address: str = ""
    phone: str = ""
    note: str = ""

    @property
    def label(self) -> str:
        return f"#{self.code} {self.name}".strip()

    @property
    def contact(self) -> str:
        return " · ".join(p for p in (self.address, self.phone) if p)

    @property
    def quantity_label(self) -> str:
        if self.quantity is None:
            return self.note or "in stock"
        if self.quantity > 0:
            return f"{self.quantity} in stock"
        return self.note or "none"

    @property
    def has_stock(self) -> bool:
        return bool(self.quantity)


@dataclass
class StockInfo:
    """Branch availability for a single part."""

    summary: str = ""
    quantity: int | None = None
    available_elsewhere: int | None = None
    branches: list[Branch] = field(default_factory=list)

    @property
    def home(self) -> Branch | None:
        return next((b for b in self.branches if b.is_home), None)

    @property
    def others(self) -> list[Branch]:
        return [b for b in self.branches if not b.is_home]

    @property
    def in_stock_here(self) -> bool:
        return bool(self.quantity)


class UriProvider(SearchProvider):
    """Parses product tiles out of an HTML search fragment."""

    kind = "html_tiles"

    # ------------------------------------------------------------------ config

    @property
    def _sel(self) -> dict:
        return self.config.extra

    def _selector(self, key: str, default: str = "") -> str:
        return self._sel.get(key, default)

    # ------------------------------------------------------------------ parsing

    def parse(self, body: str) -> list[SearchResult]:
        """Extract results from one search-response fragment.

        Field notes, from the Phase 0 capture:

        * The anchor text of a tile is usually the bare SKU, not a product
          name, so the human-readable description is pulled separately and
          carried as the snippet. :class:`~bettersearch.models.MergedResult`
          knows to prefer the description for display.
        * The SKU is available two ways — a hidden input on the tile, and
          embedded in the product URL slug. The input is used when present and
          the slug regex is the fallback, because a hidden field is far less
          likely to change than a URL scheme.
        """
        soup = BeautifulSoup(body, "lxml")
        tiles = soup.select(self._selector("tile_selector", ".product-list-item"))
        results: list[SearchResult] = []

        title_sel = self._selector("title_selector")
        desc_sel = self._selector("description_selector")
        price_sel = self._selector("price_selector")
        logo_sel = self._selector("manufacturer_selector")
        sku_field = self._selector("sku_input_name")
        sku_pattern = self._selector("sku_url_regex")
        sku_re = re.compile(sku_pattern) if sku_pattern else None

        for tile in tiles:
            anchor = tile.select_one(title_sel) if title_sel else None
            if anchor is None:
                anchor = tile.find("a", href=True)
            if anchor is None or not anchor.get("href"):
                continue

            url = urljoin(self.config.base_url, anchor["href"])
            anchor_text = anchor.get_text(strip=True)

            desc_el = tile.select_one(desc_sel) if desc_sel else None
            description = desc_el.get_text(strip=True) if desc_el else ""

            part_number = None
            if sku_field:
                hidden = tile.find("input", attrs={"name": sku_field})
                if hidden and hidden.get("value"):
                    part_number = hidden["value"].strip()
            if not part_number and sku_re:
                match = sku_re.search(url)
                if match:
                    part_number = match.group(1)

            price_el = tile.select_one(price_sel) if price_sel else None
            price = " ".join(price_el.get_text(strip=True).split()) if price_el else None

            manufacturer = None
            if logo_sel:
                logo = tile.select_one(logo_sel)
                if logo and logo.get("alt"):
                    manufacturer = logo["alt"].strip()

            # Prefer the description as the title when the anchor is just a SKU.
            title = description or anchor_text
            if not description:
                snippet = ""
            elif anchor_text and anchor_text not in (description, part_number):
                snippet = anchor_text
            else:
                # The anchor was just the SKU again; the part-number field
                # already carries it, so repeating it in the snippet is noise.
                snippet = ""

            results.append(SearchResult(
                title=title,
                url=url,
                snippet=snippet,
                part_number=part_number,
                source=self.name,
                manufacturer=manufacturer,
                price=price,
            ))
        return results

    def parse_total_count(self, body: str) -> int | None:
        """Total hits reported by the site, used to decide whether to page."""
        pattern = self._selector("result_count_regex")
        if not pattern:
            return None
        match = re.search(pattern, body)
        if not match:
            return None
        try:
            return int(match.group(1).replace(",", ""))
        except (ValueError, IndexError):
            return None

    # ------------------------------------------------------------------ searching

    def _search_params(self, query: str) -> dict[str, str]:
        params = dict(self.config.search_params)
        params[self.config.query_param] = query
        return params

    def _page_params(self, query: str, page: int, page_size: int) -> dict[str, str]:
        """Build the params for a paged/filtered request.

        ``search_parameter_template`` exists because this platform wants the
        query echoed a second time in an opaque filter expression as well as in
        the plain search term. The exact shape lives in config.
        """
        params = dict(self.config.page_params)
        params[self.config.query_param] = query
        if self.config.page_param:
            params[self.config.page_param] = str(page)
        if self.config.page_size_param:
            params[self.config.page_size_param] = str(page_size)
        template = self._selector("search_parameter_template")
        param_name = self._selector("search_parameter_name")
        if template and param_name:
            params[param_name] = template.format(query=query.replace(" ", "+"))
        return params

    def _fetch_page(self, query: str, page: int, page_size: int, budget: RequestBudget) -> str:
        if not self.config.page_url_template:
            raise ValueError("page_url_template is not configured for this provider")
        url = self.config.page_url_template.format(page=page)
        resp = self.fetch(url, budget, params=self._page_params(query, page, page_size))
        return resp.text

    def _search(self, query: str, budget: RequestBudget) -> list[SearchResult]:
        candidates: list[SearchResult] = []

        # --- page one, via the lightweight AJAX search endpoint -------------
        resp = self.fetch(self.config.search_url, budget, params=self._search_params(query))
        first_page = self.parse(resp.text)
        candidates.extend(first_page)
        total = self.parse_total_count(resp.text)
        log.info(
            "%s: query=%r page=1 hits=%d total_reported=%s",
            self.name, query, len(first_page), total if total is not None else "?",
        )

        page_size = self.config.page_size_default or len(first_page) or 12
        if total is None and len(first_page) >= page_size:
            # The result-count text could not be read — a full page of tiles is
            # itself evidence there is more behind it. Assuming "no more pages"
            # here silently disables over-fetch, which is the whole point of
            # this provider, so the safer default is to look.
            log.info("%s: result count unreadable; assuming more pages exist.", self.name)
        needs_more = self.config.max_pages > 1 and (
            (total is not None and total > len(first_page))
            or (total is None and len(first_page) >= page_size)
        )

        try:
            if needs_more:
                candidates.extend(self._gather_more(query, page_size, total or 0, budget))

            # --- part-number variant --------------------------------------
            # A query like "copeland zp137 compressor" contains one token that
            # is almost certainly the part. Searching that token alone finds
            # the exact item even when the descriptive words drag the main
            # query off course.
            if self.config.part_query_variant:
                candidates.extend(self._part_variant(query, budget))
        except BudgetExhausted:
            log.info("%s: request cap reached; using %d candidates gathered so far.",
                     self.name, len(candidates))

        deduped = self.dedupe(candidates)
        log.info("%s: %d candidates after dedupe (%d requests).",
                 self.name, len(deduped), budget.used)
        return deduped

    def _gather_more(
        self, query: str, page_size: int, total: int, budget: RequestBudget
    ) -> list[SearchResult]:
        """Widen the candidate pool, trying strategies in order of confidence.

        Which of these a given storefront honours is not documented anywhere and
        cannot be worked out without an authenticated session, so the code tries
        them and *checks*:

        1. ``search_page_size`` — ask the same endpoint that served page one for
           a bigger page. Cheapest by far, and it reuses the only endpoint known
           to return parseable tiles.
        2. ``search_paged`` — page through that same endpoint.
        3. ``filter_paged`` — the separate filter endpoint the site's own
           pagination links point at.

        The rule that matters: **a strategy returning zero tiles is abandoned
        immediately.** An earlier build walked three pages of an endpoint that
        had already returned nothing on the first try, spending four requests
        per search to collect the same twelve results page one had produced.
        Zero tiles means the endpoint is not answering the way this parser
        expects; asking it twice more is not going to change that.
        """
        gathered: list[SearchResult] = []
        strategies = self._sel.get(
            "overfetch_strategies", ["search_page_size", "search_paged", "filter_paged"]
        )
        if total <= 0:
            total = self.config.max_pages * page_size
        pages_wanted = min(
            self.config.max_pages,
            max(2, -(-total // page_size)) if page_size else self.config.max_pages,
        )

        for strategy in strategies:
            if budget.remaining <= 1:  # keep one in reserve for a re-login
                break
            batch = self._try_strategy(strategy, query, page_size, pages_wanted, budget)
            if batch:
                gathered.extend(batch)
                if len(gathered) + page_size >= total or strategy == "search_page_size":
                    break
        return gathered

    def _try_strategy(
        self, strategy: str, query: str, page_size: int, pages_wanted: int,
        budget: RequestBudget,
    ) -> list[SearchResult]:
        gathered: list[SearchResult] = []

        if strategy == "search_page_size":
            overfetch = self.config.page_size_overfetch
            if not overfetch or overfetch <= page_size or not self.config.page_size_param:
                return []
            params = self._search_params(query)
            params[self.config.page_size_param] = str(overfetch)
            resp = self.fetch(self.config.search_url, budget, params=params)
            batch = self.parse(resp.text)
            if len(batch) > page_size:
                log.info("%s: over-fetch via search page size honoured (%d tiles, 1 request).",
                         self.name, len(batch))
                return batch
            log.info("%s: search endpoint ignored page size (%d tiles); trying next strategy.",
                     self.name, len(batch))
            return []

        if strategy == "search_paged":
            if not self.config.page_param:
                return []
            for page in range(self.config.page_start + 1, self.config.page_start + pages_wanted):
                if budget.remaining <= 1:
                    break
                params = self._search_params(query)
                params[self.config.page_param] = str(page)
                if self.config.page_size_param:
                    params[self.config.page_size_param] = str(page_size)
                self.polite_pause()
                batch = self.parse(self.fetch(self.config.search_url, budget, params=params).text)
                if not batch:
                    log.info("%s: search endpoint returned no tiles for page %d; "
                             "abandoning this strategy.", self.name, page)
                    break
                gathered.extend(batch)
            return gathered

        if strategy == "filter_paged":
            if not self.config.page_url_template:
                return []
            for page in range(self.config.page_start + 1, self.config.page_start + pages_wanted):
                if budget.remaining <= 1:
                    break
                self.polite_pause()
                batch = self.parse(self._fetch_page(query, page, page_size, budget))
                if not batch:
                    log.info("%s: filter endpoint returned no tiles for page %d; "
                             "abandoning this strategy.", self.name, page)
                    break
                gathered.extend(batch)
            return gathered

        log.warning("%s: unknown over-fetch strategy %r; skipping.", self.name, strategy)
        return []

    def _part_variant(self, query: str, budget: RequestBudget) -> list[SearchResult]:
        tokens = query.split()
        if len(tokens) < 2 or budget.remaining <= 1:
            return []
        part_tokens = [t for t in tokens if looks_like_part_number(t)]
        if not part_tokens:
            return []
        token = max(part_tokens, key=len)
        self.polite_pause()
        log.info("%s: issuing part-number variant query %r.", self.name, token)
        resp = self.fetch(self.config.search_url, budget, params=self._search_params(token))
        return self.parse(resp.text)

    # ------------------------------------------------------------------ stock

    def check_stock(self, part_number: str, budget: RequestBudget | None = None) -> StockInfo | None:
        """On-demand branch availability for one part.

        Strictly on demand — one part, when a row is expanded. Fetching this for
        every result of every search would multiply request volume by the page
        size for information nobody asked for.

        Which branch counts as "yours" is determined by the authenticated
        session, not by any parameter here.

        Two requests at most: the branch summary, and — when the summary offers
        a "nearby locations" link — the branch list behind it. The second is
        what actually answers the counter question, which is not "is it in
        stock" but "who has it".
        """
        url_template = self._selector("inventory_url_template")
        if not url_template:
            return None
        budget = budget or RequestBudget(4)
        try:
            url = url_template.format(sku=part_number)
            resp = self.fetch(url, budget, params=self._sel.get("inventory_params"))
            info = self.parse_stock(resp.text)

            # The summary never names a branch — it only ever says "N can be
            # available for pickup". The branch-availability grid is what
            # answers "who has one", so it is fetched here rather than being
            # left as a second thing the user has to go and click.
            if budget.remaining >= 2:
                nearby = self.fetch_branch_availability(part_number, budget=budget)
                if nearby:
                    known = {b.code for b in nearby}
                    for existing in info.branches:
                        if existing.code not in known:
                            nearby.append(existing)
                    # Branches holding stock first, then the user's own branch,
                    # then everything else — the counter reads top-down.
                    nearby.sort(key=lambda b: (not b.has_stock, not b.is_home, b.code))
                    info.branches = nearby
            return info
        except Exception as exc:  # noqa: BLE001 - enrichment must never break the UI
            log.warning("%s: stock check failed for %s: %s",
                        self.name, part_number, type(exc).__name__)
            return None

    # Branch identity appears in two different shapes depending on which view
    # rendered it. Both are handled rather than picking one and hoping.
    #   "#402 CHARLOTTE/PINEVILLE, NC"   — product tile / store list
    #   "Pineville,NC 402"               — availability detail panel
    _BRANCH_HASH_RE = re.compile(r"#\s*(\d{2,5})\s+([A-Za-z0-9 ./'\-]+?,\s*[A-Z]{2})")
    _BRANCH_TRAIL_RE = re.compile(r"([A-Za-z][A-Za-z .'/\-]*,\s*[A-Z]{2})\s+(\d{2,5})\b")

    @classmethod
    def parse_branch_label(cls, text: str) -> tuple[str, str] | None:
        """Pull ``(code, name)`` out of a branch label in either known shape."""
        cleaned = " ".join((text or "").split())
        hashed = cls._BRANCH_HASH_RE.search(cleaned)
        if hashed:
            return hashed.group(1), " ".join(hashed.group(2).split())
        trailing = cls._BRANCH_TRAIL_RE.search(cleaned)
        if trailing:
            return trailing.group(2), " ".join(trailing.group(1).split())
        return None

    def parse_stock(self, body: str) -> StockInfo:
        """Summarise the branch-availability fragment.

        The availability sentence is taken from the pickup pane specifically,
        not from the whole fragment flattened. Flattening swept up the branch
        address, opening hours and fax number and ran them into the sentence
        shown to the user — which is how a stock line ended up long enough to
        run off the window.
        """
        soup = BeautifulSoup(body, "lxml")

        pane = soup.select_one(self._selector("stock_pane_selector", "#pickup-option"))
        source = pane or soup
        summary = " ".join(source.get_text(" ", strip=True).split())

        # Everything from "You are shopping in" onward is branch boilerplate.
        for cutoff in ("You are shopping in", "See Nearby Locations",
                       "See Delivery Information", "Branch:"):
            index = summary.find(cutoff)
            if index > 0:
                summary = summary[:index].strip()
        # Some layouts run the branch label straight on from the sentence with
        # no phrase to cut at, so cut at the label itself.
        label = self._BRANCH_HASH_RE.search(summary)
        if label and label.start() > 0:
            summary = summary[:label.start()].strip()
        summary = summary.rstrip(" .") + "." if summary else ""

        info = StockInfo(summary=summary or "No stock information returned.")

        quantity = re.search(r"(\d+)\s+in stock", summary, re.I)
        if quantity:
            info.quantity = int(quantity.group(1))
        elif re.search(r"not in stock", summary, re.I):
            info.quantity = 0

        available = re.search(r"(\d+)\s+can be available", summary, re.I)
        if available:
            info.available_elsewhere = int(available.group(1))

        home = self._parse_home_branch(soup, info.quantity)
        if home:
            info.branches.append(home)
        return info

    def _parse_home_branch(self, soup, quantity: int | None) -> "Branch | None":
        """Identify the signed-in user's own branch.

        Preferred source is the dedicated element the page uses for it; the
        loose text pattern is only a fallback, because scanning the whole
        fragment for something branch-shaped also matches street numbers and
        ZIP prefixes.
        """
        parsed = None
        marker = soup.select_one(self._selector("home_branch_selector", ".store-branch-info"))
        if marker is not None:
            parsed = self.parse_branch_label(marker.get_text(" ", strip=True))
        if parsed is None:
            parsed = self.parse_branch_label(soup.get_text(" ", strip=True))
        if parsed is None:
            return None

        code, name = parsed
        branch = Branch(code=code, name=name, quantity=quantity, is_home=True)

        details = soup.select_one(self._selector("branch_details_selector", ".store-details"))
        if details is not None:
            lines = [ln.strip() for ln in details.get_text("\n", strip=True).splitlines() if ln.strip()]
            if lines:
                branch.address = lines[0]
            phone = details.find("a", href=re.compile(r"^tel:"))
            if phone is not None:
                branch.phone = phone.get_text(strip=True)
        return branch

    def find_nearby_url(self, body: str) -> str | None:
        """The "see nearby locations" endpoint, if the fragment offers one.

        The link carries its target in a data attribute rather than an href,
        because the page loads it over AJAX. Configurable because that is a
        detail of one site's markup.
        """
        selector = self._selector("nearby_link_selector")
        attribute = self._selector("nearby_link_attribute", "data-link-attr")
        if not selector:
            return None
        tag = BeautifulSoup(body, "lxml").select_one(selector)
        if tag is None:
            return None
        url = tag.get(attribute)
        return urljoin(self.config.base_url, url) if url else None

    def parse_branches(self, body: str) -> list["Branch"]:
        """Extract branch numbers, names and stock counts from a branch list.

        **Attributes first, text last.** The page carries branch identity in
        dedicated attributes (``attr-branchcode``, ``data-store-name``), and
        those are read in preference to anything else. A first attempt at this
        scanned flattened text for a "number next to a city, state" pattern and
        confidently returned street numbers and ZIP prefixes as branch codes —
        ``2233 B Interstate N. Drive, Charlotte, NC`` parses beautifully and is
        completely wrong. Text matching only runs where no attribute exists.

        Quantities come from the per-branch hidden inputs the page uses to
        drive its own quantity display, falling back to a count in the row's
        text. A branch with no readable count is still listed, because "this
        branch has some" is most of the answer.
        """
        soup = BeautifulSoup(body, "lxml")
        branches: list[Branch] = []
        seen: set[str] = set()

        code_attr = self._selector("branch_code_attribute", "attr-branchcode")
        name_attr = self._selector("branch_name_attribute", "data-store-name")

        for node in soup.select(f"[{code_attr}]"):
            code = (node.get(code_attr) or "").strip().lstrip("#")
            if not code or code in seen:
                continue
            container = node.find_parent(["div", "li", "tr"]) or node
            named = container.select_one(f"[{name_attr}]") or node
            raw_name = named.get(name_attr) or container.get_text(" ", strip=True)
            parsed = self.parse_branch_label(raw_name)
            name = parsed[1] if parsed else " ".join(raw_name.split())[:60]

            seen.add(code)
            branches.append(Branch(
                code=code.lstrip("0") or code,
                name=name,
                quantity=self._branch_quantity(container),
                address=(node.get("attr-defaultZipCode") or "").strip(),
            ))

        if branches:
            return branches

        # No identifying attributes: fall back to labelled text, but only where
        # the label actually looks like a branch heading.
        for node in soup.find_all(["tr", "li", "p", "div"]):
            text = " ".join(node.get_text(" ", strip=True).split())
            if not text or len(text) > 200:
                continue
            parsed = self.parse_branch_label(text)
            if parsed is None:
                continue
            code, name = parsed
            if code in seen:
                continue
            seen.add(code)
            branches.append(Branch(code=code, name=name,
                                   quantity=self._branch_quantity(node)))
        return branches

    @staticmethod
    def _branch_quantity(node) -> int | None:
        hidden = node.select_one('input[name^="quantity-"]')
        if hidden is not None and (hidden.get("value") or "").strip().isdigit():
            return int(hidden["value"].strip())
        text = " ".join(node.get_text(" ", strip=True).split())
        count = re.search(r"(\d+)\s*(?:in stock|available|on hand)", text, re.I)
        return int(count.group(1)) if count else None

    # ------------------------------------------------- product branch availability

    def parse_branch_grid(self, body: str) -> list[Branch]:
        """Parse the per-branch availability grid on the product-branch page.

        The page is laid out as a column per branch: one row carries branch
        identity, a later row carries that branch's quantity, and the two line
        up **by column index**. So the parse walks columns rather than trying
        to find a self-contained "branch row" — there isn't one.

        Positional parsing is normally a smell, but here the position *is* the
        relationship the page encodes; there is no id or data attribute tying a
        quantity back to its branch. Column count is checked against the
        identity row so a layout change produces no branches rather than
        branches with someone else's stock figures.
        """
        soup = BeautifulSoup(body, "lxml")
        container = soup.select_one(
            self._selector("branch_grid_selector", ".view-container-branch-availability"))
        if container is None:
            return []

        rows = container.select(".product-list > .row") or container.select(".row")
        identity_row = next((r for r in rows if r.select(".branch-data p")), None)
        if identity_row is None:
            return []

        def columns(row):
            return [c for c in row.find_all("div", recursive=False)
                    if any(cl.startswith("col-") for cl in (c.get("class") or []))]

        identity_columns = columns(identity_row)
        quantity_row = next(
            (r for r in rows
             if r is not identity_row and r.select(".new-available-value")), None)
        quantity_columns = columns(quantity_row) if quantity_row is not None else []
        if quantity_columns and len(quantity_columns) != len(identity_columns):
            log.warning("%s: branch grid columns do not line up (%d identity, %d quantity); "
                        "not guessing.", self.name, len(identity_columns), len(quantity_columns))
            quantity_columns = []

        branches: list[Branch] = []
        for index, column in enumerate(identity_columns):
            block = column.select_one(".branch-data p")
            if block is None:
                continue
            lines = [ln.strip() for ln in block.get_text("\n", strip=True).splitlines()
                     if ln.strip()]
            if not lines:
                continue
            parsed = self.parse_branch_label(lines[0])
            if parsed is None:
                continue
            code, name = parsed

            quantity, note = None, ""
            if index < len(quantity_columns):
                cell = quantity_columns[index]
                value = cell.select_one(".new-available-value")
                if value is not None:
                    raw = (value.get("availablevalue") or value.get_text(strip=True) or "")
                    raw = raw.replace(",", "").strip()
                    if raw.lstrip("-").isdigit():
                        quantity = int(raw)
                label = cell.select_one(".product-stock-quantity")
                if label is not None:
                    note = " ".join(label.get_text(" ", strip=True).split())

            title = column.select_one(".branch-title")
            is_home = bool(title and "current" in title.get_text(strip=True).lower())

            branch = Branch(code=code, name=name, quantity=quantity, is_home=is_home)
            branch.address = lines[1] if len(lines) > 1 else ""
            phone = column.find("span", class_="glyphicon-earphone")
            if phone is not None and phone.parent is not None:
                found = re.search(r"\d{3}-\d{3}-\d{4}", phone.parent.get_text(" ", strip=True))
                if found:
                    branch.phone = found.group(0)
            if note and quantity is None:
                branch.note = note
            elif note:
                branch.note = note
            branches.append(branch)
        return branches

    def fetch_branch_availability(
        self,
        part_number: str,
        postal_code: str | None = None,
        budget: RequestBudget | None = None,
    ) -> list[Branch]:
        """Which branches hold this part, nearest first.

        Two steps, mirroring the site: open the product's branch-availability
        page, then run its "Check Nearby Branches" search. The page pre-fills
        the search box with the signed-in branch's postal code, so the default
        search area comes from the supplier's own idea of where the user is —
        no device geolocation, which on a corporate network reports the
        company's registered address rather than the counter's.
        """
        page_url = self._selector("branch_availability_url")
        if not page_url:
            return []
        budget = budget or RequestBudget(3)

        try:
            budget.spend()
            page = self.session.get(
                page_url.format(sku=part_number), timeout=self.timeout)
            page.raise_for_status()
            if self.is_logged_out_response(page.text):
                self.login(budget)
                budget.spend()
                page = self.session.get(
                    page_url.format(sku=part_number), timeout=self.timeout)

            branches = self.parse_branch_grid(page.text)
            search_url = self._selector("branch_availability_search_url")
            if not search_url or budget.remaining < 1:
                return branches

            soup = BeautifulSoup(page.text, "lxml")
            token_field = self.config.login_csrf_field or "SynchronizerToken"
            token = self._extract_hidden_field(page.text, token_field)
            product_ref = self._extract_hidden_field(page.text, "ProductRefID")
            postal = postal_code or self._prefilled_postal(soup)
            if not (token and product_ref and postal):
                return branches

            payload = dict(self._sel.get("branch_availability_params") or {})
            payload[token_field] = token
            payload["ProductRefID"] = product_ref
            payload[self._selector("branch_query_field", "StoreFinder_PostalCode")] = postal

            budget.spend()
            resp = self.session.post(search_url, data=payload, timeout=self.timeout)
            resp.raise_for_status()
            nearby = self.parse_branch_grid(resp.text)
            log.info("%s: branch availability for %s near %s -> %d branches.",
                     self.name, part_number, postal, len(nearby))
            return nearby or branches
        except Exception as exc:  # noqa: BLE001 - enrichment must never break the UI
            log.warning("%s: branch availability lookup failed: %s",
                        self.name, type(exc).__name__)
            return []

    def _prefilled_postal(self, soup) -> str | None:
        """The postal code the site itself put in the nearby-branch search box."""
        field = soup.find(
            "input", attrs={"name": self._selector("branch_query_field",
                                                   "StoreFinder_PostalCode")})
        value = (field.get("value") or "").strip() if field is not None else ""
        return value or None

    # ---------------------------------------------------------- branch switching

    def search_branches(
        self, query: str, by_number: bool = False, budget: RequestBudget | None = None
    ) -> list[Branch]:
        """Find branches by city/state, or by branch number.

        Mirrors the site's own dialog, which offers exactly these two modes.
        Read-only — this lists branches and changes nothing.
        """
        search_url = self._selector("branch_search_url")
        dialog_url = self._selector("branch_dialog_url")
        if not (search_url and dialog_url):
            return []

        budget = budget or RequestBudget(3)
        try:
            budget.spend()
            dialog = self.session.post(dialog_url, timeout=self.timeout)
            dialog.raise_for_status()
            if self.is_logged_out_response(dialog.text):
                self.login(budget)
                budget.spend()
                dialog = self.session.post(dialog_url, timeout=self.timeout)

            token_field = self.config.login_csrf_field or "SynchronizerToken"
            token = self._extract_hidden_field(dialog.text, token_field)
            if token is None:
                log.warning("%s: no %s on the branch dialog.", self.name, token_field)
                return []

            payload = dict(self._sel.get("branch_search_params") or {})
            payload[token_field] = token
            payload[self._selector("branch_mode_field", "BranchSearchMode")] = (
                self._selector("branch_mode_number", "branchMode") if by_number
                else self._selector("branch_mode_location", "zipMode")
            )
            payload[self._selector("branch_query_field", "StoreFinder_PostalCode")] = query

            budget.spend()
            resp = self.session.post(search_url, data=payload, timeout=self.timeout)
            resp.raise_for_status()
            branches = self.parse_branches(resp.text)
            log.info("%s: branch search %r (%s) returned %d branches.",
                     self.name, query, "number" if by_number else "location", len(branches))
            return branches
        except Exception as exc:  # noqa: BLE001 - never break the UI
            log.warning("%s: branch search failed: %s", self.name, type(exc).__name__)
            return []

    def current_branch(self, budget: RequestBudget | None = None) -> Branch | None:
        """Which branch the signed-in session is shopping as.

        Read from the site rather than inferred, so the app can always say
        whose stock figures it is showing. Deliberately not derived from the
        machine's location: on a corporate network every workstation reports
        the company's registered address, which for this user is several
        hundred miles from the counter they are standing at.
        """
        selector = self._selector("current_branch_selector")
        if not selector or not self.config.base_url:
            return None
        budget = budget or RequestBudget(2)
        try:
            budget.spend()
            resp = self.session.get(self.config.base_url, timeout=self.timeout)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "lxml")

            tag = soup.select_one(selector)
            code = tag.get_text(strip=True) if tag else ""
            if not code:
                return None

            name = ""
            details = soup.select_one(self._selector("current_branch_details", "#branchDetails"))
            if details is not None:
                parsed = self.parse_branch_label(details.get_text(" ", strip=True))
                if parsed:
                    name = parsed[1]
            log.info("%s: signed in at branch %s.", self.name, code)
            return Branch(code=code, name=name, is_home=True)
        except Exception as exc:  # noqa: BLE001
            log.warning("%s: could not read current branch: %s", self.name, type(exc).__name__)
            return None

    def set_default_branch(self, code: str, budget: RequestBudget | None = None) -> str | None:
        """Change the signed-in account's default branch.

        **This mutates the user's account**, not merely this application's view:
        it is the same setting their browser sees on the supplier's own site,
        and it decides which branch every later stock figure refers to. The UI
        confirms before calling it, and nothing else calls it.

        Returns the branch code the site reports afterwards, so the caller can
        verify the change took rather than assume a 200 meant success.
        """
        url = self._selector("branch_update_url")
        if not url:
            return None
        budget = budget or RequestBudget(2)
        payload = dict(self._sel.get("branch_update_params") or {})
        payload[self._selector("branch_update_field", "DefaultBranchValue")] = str(code)

        budget.spend()
        log.info("%s: changing default branch to %s (user-confirmed).", self.name, code)
        resp = self.session.post(url, data=payload, timeout=self.timeout)
        resp.raise_for_status()
        self._save_cookies()

        marker = self._selector("branch_confirm_selector", ".header-updated-store-id")
        tag = BeautifulSoup(resp.text, "lxml").select_one(marker)
        confirmed = tag.get_text(strip=True) if tag else None
        log.info("%s: site reports branch %s.", self.name, confirmed or "unknown")
        return confirmed
