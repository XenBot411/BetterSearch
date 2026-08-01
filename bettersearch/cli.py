"""Command-line entry point — ``python -m bettersearch "<query>"``.

Exists for two reasons. It is the Phase 1 smoke test: run a real query, see
the ranked list with scores, confirm the providers and ranker work before any
GUI code is written. And it stays useful afterwards as the debugging surface —
when a result ranks somewhere surprising, ``--explain`` prints the component
scores that put it there.

``--replay`` runs the whole ranking pipeline against saved fixture files with
no network and no credentials, which is how the pipeline gets exercised end to
end on a machine that cannot reach either portal.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__, build_app
from .aggregator import Aggregator, SearchOutcome
from .config import ConfigError, load_config
from .logging_setup import configure_logging, log_path
from .models import MergedResult
from .providers import build_provider

BUCKET_MARK = {"high": "###", "medium": "## ", "low": "#  "}


def _format_row(index: int, result: MergedResult, width: int = 78) -> str:
    sources = "+".join(s.upper() for s in result.sources)
    part = result.part_number or "-"
    title = result.title or "(untitled)"
    if len(title) > width:
        title = title[: width - 1] + "…"
    head = (
        f"{index:>2}. [{result.confidence:>3}] {BUCKET_MARK[result.bucket()]} "
        f"{sources:<10} {part:<20} {title}"
    )
    lines = [head]
    if result.snippet and result.snippet != result.title:
        snippet = result.snippet if len(result.snippet) <= width else result.snippet[: width - 1] + "…"
        lines.append(f"      {snippet}")
    for source, url in result.links:
        lines.append(f"      {source}: {url}")
    return "\n".join(lines)


def _print_outcome(outcome: SearchOutcome, limit: int, explain: bool) -> None:
    for warning in outcome.warnings:
        print(f"!  {warning}", file=sys.stderr)

    if not outcome.results:
        print("No results.")
        return

    print(
        f"\n{len(outcome.results)} merged results from {outcome.total_raw} raw hits "
        f"in {outcome.elapsed_seconds:.2f}s\n"
    )
    for index, result in enumerate(outcome.results[:limit], start=1):
        print(_format_row(index, result))
        if explain:
            for line in result.annotations.get("explain", "").splitlines():
                print(f"        {line}")
        print()


def _replay(config_path: str | None, fixture_paths: list[str], query: str,
            limit: int, explain: bool) -> int:
    """Rank saved fixture bodies without touching the network.

    Each fixture is matched to a provider by its filename prefix, which is why
    the fixtures are named after their source.
    """
    config = load_config(config_path)
    aggregator = Aggregator(config, providers=[], store=None)
    raw = []

    for raw_path in fixture_paths:
        path = Path(raw_path)
        if not path.is_file():
            print(f"!  fixture not found: {path}", file=sys.stderr)
            return 2
        provider_config = next(
            (p for p in config.providers if path.name.lower().startswith(p.name.lower())), None
        )
        if provider_config is None:
            print(
                f"!  cannot tell which provider {path.name} belongs to — name the "
                "fixture after its provider (e.g. uri_*.html, neuco_*.json)",
                file=sys.stderr,
            )
            return 2
        provider = build_provider(provider_config, config.app)
        results = provider.parse(path.read_text(encoding="utf-8", errors="replace"))
        print(f"   {path.name}: {len(results)} results via {provider.name}", file=sys.stderr)
        raw.extend(results)

    from .ranking import rank

    outcome = SearchOutcome(query=query, results=rank(query, aggregator.merge(raw), config.ranking))
    outcome.elapsed_seconds = 0.0
    print(f"\n{len(outcome.results)} merged results from {len(raw)} raw hits (replay, no network)\n")
    for index, result in enumerate(outcome.results[:limit], start=1):
        print(_format_row(index, result))
        if explain:
            for line in result.annotations.get("explain", "").splitlines():
                print(f"        {line}")
        print()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bettersearch",
        description="Federated parts search across two supplier catalogs.",
    )
    parser.add_argument("query", nargs="*", help="search terms")
    parser.add_argument("-n", "--limit", type=int, default=10, help="results to show (default 10)")
    parser.add_argument("-c", "--config", help="path to bettersearch.toml")
    parser.add_argument("--explain", action="store_true", help="show component scores")
    parser.add_argument("--replay", nargs="+", metavar="FIXTURE",
                        help="rank saved fixture files instead of searching (no network)")
    parser.add_argument("--no-store", action="store_true", help="skip writing to the result index")
    parser.add_argument("--version", action="version", version=f"BetterSearch {__version__}")
    args = parser.parse_args(argv)

    query = " ".join(args.query).strip()

    try:
        if args.replay:
            configure_logging(console=True)
            return _replay(args.config, args.replay, query, args.limit, args.explain)

        if not query:
            parser.error("a query is required (or use --replay)")

        config, aggregator, _ = build_app(args.config, enable_store=not args.no_store)
        configure_logging(config.app, console=True)
        print(f"Logging to {log_path()}", file=sys.stderr)
        _print_outcome(aggregator.search(query), args.limit, args.explain)
        return 0
    except ConfigError as exc:
        print(f"Configuration problem:\n{exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
