#!/usr/bin/env python3
"""
Prewarm ClickHouse snapshots (true server-side timing + fast 3-day peak language windows),
Tavily field reports (HTML-sanitized), F13 Espresso visuals (Charts strictly grounded in
live ClickHouse numbers, Maps, Timelines, X-Ray Diagrams, and Multilingual Drawings),
AND the ★ Wildcard Anomaly live case (--include-wildcard, default ON!).

Politely paces Espresso requests at 1.5s/req to respect the 2 req/s limit.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "cache.db"
ASSETS_DIR = BASE_DIR / "assets"

from cases import CASES, get_asset_prompt
from clickhouse_client import ClickHouseClient
from espresso_client import EspressoClient
from server import AppState
from svg_processor import process_svg
from tavily_client import TavilyClient


def main() -> int:
    parser = argparse.ArgumentParser(description="Prewarm Data Detective caches (ClickHouse, Tavily, Espresso, Wildcard).")
    parser.add_argument("--case", help="Only prewarm a single case id (e.g. case-001)")
    parser.add_argument("--skip-clickhouse", action="store_true", help="Skip live ClickHouse queries")
    parser.add_argument("--skip-tavily", action="store_true", help="Skip live Tavily field reports")
    parser.add_argument("--skip-espresso", action="store_true", help="Skip live Espresso SVG generation")
    parser.add_argument("--only-assets", help="Comma-separated asset IDs to prewarm (e.g. chart,map)")
    parser.add_argument("--languages", default="en,de,ja", help="Comma-separated languages for multilingual drawings")
    parser.add_argument("--delay", type=float, default=1.5, help="Seconds to pause between live Espresso calls")
    parser.add_argument("--force", action="store_true", help="Bypass existing cache entries")
    parser.add_argument(
        "--include-wildcard",
        dest="include_wildcard",
        action="store_true",
        default=True,
        help="Prewarm the ★ Wildcard Anomaly live ClickHouse + Tavily + Espresso assets (default: ON)",
    )
    parser.add_argument(
        "--skip-wildcard",
        dest="include_wildcard",
        action="store_false",
        help="Skip prewarming the ★ Wildcard Anomaly",
    )
    args = parser.parse_args()

    ch = ClickHouseClient(DB_PATH, base_dir=BASE_DIR)
    espresso = EspressoClient(DB_PATH, ASSETS_DIR, base_dir=BASE_DIR)
    tavily = TavilyClient(DB_PATH, base_dir=BASE_DIR)

    langs = [x.strip() for x in args.languages.split(",") if x.strip()]
    only_assets = {x.strip() for x in args.only_assets.split(",") if x.strip()} if args.only_assets else None
    selected = [c for c in CASES if not args.case or c["id"] == args.case]
    if args.case and args.case != "case-daily" and not selected:
        print(f"No case matched {args.case!r}. Valid IDs: {[c['id'] for c in CASES]} + case-daily", file=sys.stderr)
        return 1

    espresso_calls = 0

    for case in selected:
        print(f"\n=== Case {case['number']}: {case['title']} ({case['id']}) ===")

        daily_data = case["fallback_daily_series"]
        daily_source = "snapshot"
        peak_day = case["spike_date"]
        lang_data = case["fallback_lang_breakdown"]

        paths_to_try = [case["wiki_path"], *case.get("fallback_wiki_paths", [])]
        for p in paths_to_try:
            try:
                res = ch.get_daily_series(
                    p,
                    case["window_start"],
                    case["window_end"],
                    allow_live=not args.skip_clickhouse,
                    force_refresh=args.force and not args.skip_clickhouse,
                    fallback_data=case["fallback_daily_series"],
                )
                if res["data"]:
                    daily_data = res["data"]
                    daily_source = res["source"]
                    m = res["metrics"]
                    peak_day = m.get("peak_day") or case["spike_date"]
                    print(
                        f"  [ClickHouse] daily({p}): {len(daily_data)} days, peak={peak_day} "
                        f"({m['peak_views']:,} views, {m['spike_multiplier']}x / +{m['spike_pct']}%) "
                        f"[{res['source']} engine={res['server_ms']}ms wall={res.get('wall_ms', 0)}ms]"
                    )
                    break
            except Exception as exc:
                print(f"  [ClickHouse] daily({p}) error: {exc}", file=sys.stderr)

        try:
            lres = ch.get_language_breakdown(
                case["lang_paths"],
                case["window_start"],
                case["window_end"],
                peak_date=peak_day,
                allow_live=not args.skip_clickhouse,
                force_refresh=args.force and not args.skip_clickhouse,
                fallback_data=case["fallback_lang_breakdown"],
            )
            if lres["data"]:
                lang_data = lres["data"]
            print(
                f"  [ClickHouse] 3-day peak langs ({lres.get('window_start')}..{lres.get('window_end')}): "
                f"{len(lang_data)} langs [{lres['source']} engine={lres['server_ms']}ms wall={lres.get('wall_ms', 0)}ms]"
            )
        except Exception as exc:
            print(f"  [ClickHouse] langs error: {exc}", file=sys.stderr)

        if not args.skip_tavily:
            try:
                tres = tavily.search(
                    case["tavily_query"],
                    allow_live=True,
                    force_refresh=args.force,
                    fallback_report=case["fallback_tavily"],
                )
                print(f"  [Tavily] report: {len(tres.get('results', []))} sources [{tres.get('source')}]")
            except Exception as exc:
                print(f"  [Tavily] error: {exc}", file=sys.stderr)

        if not args.skip_espresso:
            if not espresso.api_key:
                print("  [Espresso] ESPRESSO_API_KEY not set — skipping live generation.", file=sys.stderr)
                continue

            for asset in case["assets"]:
                if only_assets and asset["id"] not in only_assets:
                    continue
                if asset["kind"] == "lang_chart":
                    continue
                if asset["kind"] == "chart" and daily_source == "snapshot" and not args.skip_clickhouse:
                    print(f"  [Espresso] WARNING: skipping {asset['slug']} because ClickHouse daily data fell back to snapshot.")
                    continue

                prompt = get_asset_prompt(case, asset, daily_data, lang_data)
                target_langs = langs if asset.get("multilingual") else [asset.get("language")]

                for lang in target_langs:
                    slug = asset["slug"] if (not asset.get("multilingual") or lang == "en") else f"{asset['slug']}_{lang}"
                    if espresso_calls > 0:
                        time.sleep(args.delay)

                    print(f"  [Espresso] generating {slug} (kind={asset['kind']}, photo={asset.get('photo')}, lang={lang}) ...")
                    try:
                        eres = espresso.generate(
                            prompt,
                            kind=asset["kind"],
                            labels=bool(asset.get("labels")),
                            language=lang,
                            photo=bool(asset.get("photo")),
                            explicit_slug=slug,
                            allow_live=True,
                            force_refresh=args.force,
                        )
                        if eres:
                            if eres["source"] == "espresso_live":
                                espresso_calls += 1
                            proc = process_svg(eres["svg"], case["redact_keywords"])
                            print(
                                f"    OK [{eres['source']}] {eres['latency_ms']}ms | "
                                f"<text>={proc['stats']['text_count']} (spoilers={proc['stats']['spoiler_count']}) | "
                                f"png={'yes' if eres['png_file'] else 'no'}"
                            )
                    except Exception as exc:
                        espresso_calls += 1
                        print(f"    FAILED {slug}: {exc}", file=sys.stderr)

    # Prewarm ★ Wildcard Anomaly (default ON unless --skip-wildcard or a specific other --case was requested)
    if args.include_wildcard and (not args.case or args.case == "case-daily"):
        print("\n=== ★ Wildcard Anomaly (case-daily) ===")
        if espresso_calls > 0:
            time.sleep(args.delay)
        try:
            app_state = AppState(db_path=DB_PATH, assets_dir=ASSETS_DIR)
            dossier = app_state.build_daily_case(
                mode="explorer",
                allow_live=not args.skip_clickhouse,
                force_refresh=args.force,
                record_peek=False,
            )
            m = dossier["clickhouse"]["metrics"]
            print(
                f"  [Wildcard] discovered '{dossier['case']['answer_label']}' "
                f"(peak={m['peak_day']}, {m['peak_views']:,} views, +{m['spike_pct']}%) | "
                f"assets={[a['source'] for a in dossier['assets']]}"
            )
        except Exception as exc:
            print(f"  [Wildcard] error: {exc}", file=sys.stderr)

    print("\nPrewarm complete!")
    print("  ClickHouse:", ch.get_cache_stats())
    print("  Espresso:  ", espresso.get_cache_stats())
    print("  Tavily:    ", tavily.get_cache_stats())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
