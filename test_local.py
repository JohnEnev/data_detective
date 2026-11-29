#!/usr/bin/env python3
"""
Offline unit & HTTP integration tests for Data Detective (v3 — server-side choice shuffling,
zero DevTools JSON clue/SQL leaks, Wildcard paid progression, itemized Case Bounty math,
complete language names, and full progress reset).
Zero external network calls — safe to run anytime!
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path

os.environ["QUIET_LOGS"] = "1"

from cases import CASES, build_shuffled_choices, evaluate_guess, render_fallback_asset_svg, render_fallback_bar_chart
from clickhouse_client import (
    ClickHouseClient,
    compute_spike_metrics,
    escape_sql_str,
    normalize_wiki_path,
    peak_window_bounds,
)
from espresso_client import SUPPORTED_LANGUAGES, build_bar_chart_prompt, build_espresso_payload, build_line_chart_prompt
from server import AppState, make_handler, redact_sql_for_mystery
from svg_processor import process_svg
from tavily_client import clean_tavily_text


class TestSvgProcessor(unittest.TestCase):
    def test_sanitizes_xss_and_redacts_unrevealed_clues_server_side(self) -> None:
        dirty_svg = """
        <svg xmlns="http://www.w3.org/2000/svg" width="800" height="500" onload="alert(1)">
          <title>Mount Etna Secret</title>
          <desc>Stratovolcano in Sicily</desc>
          <rect x="0" y="0" width="800" height="500" fill="#ffffff"/>
          <script>alert('xss')</script>
          <a href="javascript:evil()"><text x="10" y="30" onclick="steal()">Mount Etna</text></a>
          <text x="10" y="70">2023-08-14</text>
          <text x="10" y="110">16,072</text>
          <text x="10" y="150">Ash Cloud Plume</text>
        </svg>
        """
        res = process_svg(
            dirty_svg,
            redact_keywords=["Etna", "Sicily"],
            prefix="map",
            strip_metadata=True,
            redact_unrevealed=True,
            asset_kind="map",
        )
        self.assertTrue(res["valid"])
        self.assertNotIn("<script", res["svg"])
        self.assertNotIn("<title", res["svg"])
        self.assertNotIn("<desc", res["svg"])
        self.assertNotIn("Mount Etna", res["svg"])
        self.assertNotIn("Ash Cloud Plume", res["svg"])
        self.assertIn("████", res["svg"])
        self.assertIn('data-dd-bg="true"', res["svg"])

        # Public clues list must NOT leak unrevealed text
        public_texts = [c["text"] for c in res["clues"]]
        self.assertNotIn("Mount Etna", public_texts)
        self.assertNotIn("Ash Cloud Plume", public_texts)
        self.assertIn("[REDACTED]", public_texts)

        # Secret server-side map retains true values for paid reveal
        self.assertEqual(res["secret_clues_map"]["map-1"]["text"], "Mount Etna")
        self.assertEqual(res["secret_clues_map"]["map-4"]["text"], "Ash Cloud Plume")


class TestSpoilerFreeMysteryAndSanitizers(unittest.TestCase):
    def test_case_titles_and_briefings_do_not_spoil_answers(self) -> None:
        forbidden = {
            "case-001": ["sicily", "sicilian", "etna", "catania"],
            "case-002": ["north america", "solar eclipse", "april 8"],
            "case-003": ["berlin", "brandenburg", "euro 2024"],
            "case-004": ["caffeine", "espresso", "coffee"],
        }
        for c in CASES:
            haystack = f"{c['title']} {c['briefing']}".lower()
            for word in forbidden[c["id"]]:
                self.assertNotIn(word, haystack, f"Spoiler '{word}' leaked in {c['id']} title/briefing!")

    def test_choices_shuffled_across_slots_and_opaque_ids(self) -> None:
        letters = []
        for c in CASES:
            pub, correct_id = build_shuffled_choices(c["id"], c["choices"], shuffle_seed=0)
            self.assertEqual([x["id"] for x in pub], ["choice-1", "choice-2", "choice-3", "choice-4"])
            self.assertEqual([x["letter"] for x in pub], ["A", "B", "C", "D"])
            correct_letter = next(x["letter"] for x in pub if x["id"] == correct_id)
            letters.append(correct_letter)
            # Never leak internal key or 'correct' boolean in public choices
            for x in pub:
                self.assertNotIn("correct", x)
                self.assertNotIn("key", x)
        # Initial Cases 1-4 distributed across B, C, D, A!
        self.assertEqual(letters, ["B", "C", "D", "A"])

    def test_complete_language_names_in_bar_chart(self) -> None:
        svg = render_fallback_bar_chart("Lang Mix", [{"project": "cs", "views": 500}, {"project": "nl", "views": 400}])
        self.assertIn("Czech (cs)", svg)
        self.assertIn("Dutch (nl)", svg)
        self.assertNotIn("cs.wikipedia", svg)

    def test_sql_redaction_and_tavily_html_scrubbing(self) -> None:
        sql = "SELECT toDate(time) FROM wiki.wikistat WHERE project = 'en' AND path = 'Mount_Etna' AND path IN ('Mount_Etna', 'Etna')"
        redacted = redact_sql_for_mystery(sql)
        self.assertNotIn("Mount_Etna", redacted)
        self.assertNotIn("'Etna'", redacted)
        self.assertIn("[SOLVE CASE TO UNLOCK]", redacted)

        dirty = '## Breaking &lt;img class="no-script" src="x.png"/&gt; <a href="#">Mount Etna</a> **erupted** &amp; halted flights!'
        cleaned = clean_tavily_text(dirty)
        self.assertNotIn("<img", cleaned)
        self.assertNotIn("<a", cleaned)
        self.assertIn("Mount Etna erupted & halted flights!", cleaned)


class TestClickHouseHelpers(unittest.TestCase):
    def test_path_normalization_peak_window_and_cache(self) -> None:
        self.assertEqual(normalize_wiki_path("  mount etna "), "Mount_etna")
        self.assertEqual(normalize_wiki_path("https://en.wikipedia.org/wiki/Brandenburg_Gate"), "Brandenburg_Gate")
        self.assertEqual(escape_sql_str("O'Connor\\test"), "O\\'Connor\\\\test")
        self.assertEqual(peak_window_bounds("2023-08-14"), ("2023-08-13", "2023-08-16"))

        series = [
            {"day": "2023-08-10", "views": 1350},
            {"day": "2023-08-11", "views": 1380},
            {"day": "2023-08-12", "views": 1410},
            {"day": "2023-08-13", "views": 2180},
            {"day": "2023-08-14", "views": 16072},
        ]
        m = compute_spike_metrics(series)
        self.assertEqual(m["peak_day"], "2023-08-14")
        self.assertEqual(m["peak_views"], 16072)

        with tempfile.TemporaryDirectory() as td:
            ch = ClickHouseClient(Path(td) / "cache.db")
            sql = ch.build_daily_series_sql("Mount_Etna", "2023-08-01", "2023-08-25")
            ch.put_cached(sql, series, 720.0, server_ms=48.2, rows_read=270336)
            cached = ch.get_daily_series("Mount_Etna", "2023-08-01", "2023-08-25", allow_live=False)
            self.assertEqual(cached["source"], "cache")
            self.assertEqual(cached["server_ms"], 48.2)
            self.assertEqual(cached["elapsed_ms"], 48.2)
            self.assertEqual(cached["rows_read"], 270336)


class TestEspressoParameterRules(unittest.TestCase):
    def test_strict_mode_gating(self) -> None:
        for kind in ("chart", "map", "timeline"):
            p = build_espresso_payload("test", kind=kind, labels=True, language="de", photo=True)
            self.assertNotIn("labels", p)
            self.assertNotIn("language", p)
            self.assertNotIn("photo", p)

        diag = build_espresso_payload("cross-section of a volcano", kind="diagram", labels=True, language="de", photo=True)
        self.assertTrue(diag["photo"])
        self.assertNotIn("labels", diag)

        draw = build_espresso_payload("the Brandenburg Gate", kind="drawing", labels=True, language="ja", photo=True)
        self.assertTrue(draw["photo"])
        self.assertTrue(draw["labels"])
        self.assertEqual(draw["language"], "ja")

    def test_all_55_espresso_languages_supported(self) -> None:
        self.assertEqual(len(SUPPORTED_LANGUAGES), 55)
        codes = {l["code"] for l in SUPPORTED_LANGUAGES}
        for required in ("en", "de", "fr", "es", "pt-PT", "pt-BR", "sr-Latn", "zh-Hans", "zh-Hant", "ja", "ko", "fil", "he", "ur"):
            self.assertIn(required, codes)

    def test_prompt_builders_include_explicit_units(self) -> None:
        line_p = build_line_chart_prompt("Case 001", [{"day": "2023-08-14", "views": 16072}])
        self.assertIn("en.wikipedia daily views", line_p)
        self.assertIn("08-14: 16,072", line_p)
        bar_p = build_bar_chart_prompt("Language Mix", [{"project": "en", "views": 28092}])
        self.assertIn("3-day peak window", bar_p)


class TestCasesAndGuesses(unittest.TestCase):
    def test_all_four_cases_have_valid_fallback_svgs_and_ordered_costs(self) -> None:
        self.assertEqual(len(CASES), 4)
        for c in CASES:
            costs = [a["unlock_cost"] for a in c["assets"]]
            self.assertEqual(costs[0], 0)
            self.assertEqual(costs, sorted(costs))
            for asset in c["assets"]:
                svg = render_fallback_asset_svg(c, asset, c["fallback_daily_series"], c["fallback_lang_breakdown"])
                proc = process_svg(svg, c["redact_keywords"])
                self.assertTrue(proc["valid"])
                self.assertGreater(proc["stats"]["text_count"], 2)

    def test_guess_evaluation_fuzzy_and_choice(self) -> None:
        case1 = CASES[0]
        pub, correct_id = build_shuffled_choices("case-001", case1["choices"], 0)
        self.assertEqual(correct_id, "choice-2")  # Slot B
        self.assertTrue(evaluate_guess(case1, choice_id="choice-2", correct_choice_id=correct_id, public_choices=pub)["correct"])
        self.assertFalse(evaluate_guess(case1, choice_id="choice-1", correct_choice_id=correct_id, public_choices=pub)["correct"])
        self.assertTrue(evaluate_guess(case1, guess_text="Mnt Etna")["correct"])


class _MockSocket:
    def __init__(self, raw_request: bytes) -> None:
        self._rfile = io.BytesIO(raw_request)
        self._wfile = io.BytesIO()

    def makefile(self, mode: str, *args, **kwargs):
        return self._rfile if "r" in mode else self._wfile

    def sendall(self, data: bytes) -> None:
        self._wfile.write(data)

    def close(self) -> None:
        pass

    @property
    def raw_response(self) -> bytes:
        return self._wfile.getvalue()


class _DummyServer:
    server_address = ("127.0.0.1", 8002)


class TestHttpServerRoutes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        db_path = Path(self.tmpdir.name) / "test.db"
        assets_dir = Path(self.tmpdir.name) / "assets"
        self.state = AppState(db_path=db_path, assets_dir=assets_dir)
        self.handler_cls = make_handler(self.state)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _req(self, path: str, method: str = "GET", body: dict | None = None) -> tuple[int, bytes, str]:
        payload_bytes = json.dumps(body).encode("utf-8") if body is not None else b""
        headers = [f"{method} {path} HTTP/1.1", "Host: localhost:8002"]
        if body is not None:
            headers.append("Content-Type: application/json")
            headers.append(f"Content-Length: {len(payload_bytes)}")
        raw_req = ("\r\n".join(headers) + "\r\n\r\n").encode("utf-8") + payload_bytes
        sock = _MockSocket(raw_req)
        self.handler_cls(sock, ("127.0.0.1", 12345), _DummyServer())
        raw_resp = sock.raw_response
        head_bytes, _, body_bytes = raw_resp.partition(b"\r\n\r\n")
        head_lines = head_bytes.decode("latin-1").split("\r\n")
        status_code = int(head_lines[0].split(" ", 2)[1])
        ctype = ""
        for line in head_lines[1:]:
            if line.lower().startswith("content-type:"):
                ctype = line.split(":", 1)[1].strip()
        return status_code, body_bytes, ctype

    def test_end_to_end_zero_leak_workflow(self) -> None:
        # 1. Static files & path traversal defense
        status, html_bytes, ctype = self._req("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn(b"Wildcard Anomaly", html_bytes)
        self.assertEqual(self._req("/static/styles.css")[0], 200)
        self.assertEqual(self._req("/static/app.js")[0], 200)
        self.assertEqual(self._req("/static/../server.py")[0], 403)

        # 2. Consistent spike_pct across /api/cases and /api/cases/case-001
        st, raw_cases, _ = self._req("/api/cases")
        self.assertEqual(st, 200)
        c1_summary = json.loads(raw_cases)["cases"][0]

        st, raw_d1, _ = self._req("/api/cases/case-001?mode=mystery&live=0")
        self.assertEqual(st, 200)
        dossier = json.loads(raw_d1)
        self.assertEqual(c1_summary["spike_pct"], dossier["clickhouse"]["metrics"]["spike_pct"])

        # 3. Shuffled choices: Mount Etna is NOT choice A (it's B / choice-2 on seed 0!)
        c1_choices = dossier["case"]["choices"]
        self.assertNotIn("Mount Etna", c1_choices[0]["label"])
        self.assertIn("Mount Etna", c1_choices[1]["label"])
        self.assertEqual(c1_choices[1]["id"], "choice-2")
        self.assertEqual(c1_choices[1]["letter"], "B")

        # 4. Unlock Geo Map (-100) and verify ZERO DevTools JSON leaks in SVG & clues!
        st, raw_u, _ = self._req("/api/cases/case-001/unlock", method="POST", body={"asset_id": "map"})
        self.assertEqual(st, 200)
        prog = json.loads(raw_u)["progress"]
        self.assertEqual(prog["potential_score"], 900)
        self.assertEqual(prog["score_breakdown"]["items"][0], {"label": "Geo Map", "delta": -100})

        st, raw_d1_map, _ = self._req("/api/cases/case-001?mode=mystery&live=0")
        d1_map = json.loads(raw_d1_map)
        map_asset = next(a for a in d1_map["assets"] if a["id"] == "map")
        self.assertFalse(map_asset["locked"])
        # Mount Etna & Catania MUST NOT appear in map SVG or clues JSON before reveal!
        self.assertNotIn("Mount Etna", map_asset["svg"])
        self.assertNotIn("Catania", map_asset["svg"])
        for cl in map_asset["clues"]:
            if cl["redacted"]:
                self.assertEqual(cl["text"], "[REDACTED]")

        # 5. Click to pay for a redacted clue -> server returns real clue_text & itemized bounty updates!
        first_redacted = next(cl for cl in map_asset["clues"] if cl["redacted"])
        st, raw_cl, _ = self._req(
            "/api/cases/case-001/clue",
            method="POST",
            body={"asset_id": "map", "clue_id": first_redacted["id"]},
        )
        self.assertEqual(st, 200)
        cl_res = json.loads(raw_cl)
        self.assertIsNotNone(cl_res["clue_text"])
        self.assertNotEqual(cl_res["clue_text"], "[REDACTED]")
        expected_bounty = 900 - (50 if cl_res["spoiler"] else 25)
        self.assertEqual(cl_res["progress"]["potential_score"], expected_bounty)

        # 6. Solve Case 001 via opaque choice-2 -> wins exact bounty!
        st, raw_s, _ = self._req("/api/cases/case-001/guess", method="POST", body={"choice_id": "choice-2"})
        self.assertEqual(st, 200)
        solved = json.loads(raw_s)
        self.assertTrue(solved["correct"])
        self.assertEqual(solved["score_awarded"], expected_bounty)

        # 7. ★ Wildcard Anomaly: neutral category, no discovery_sql leak, paid unlocks, server-side clue redaction!
        st, raw_wc, _ = self._req("/api/daily-case?mode=mystery&live=0")
        self.assertEqual(st, 200)
        wc = json.loads(raw_wc)
        self.assertEqual(wc["case"]["title"], "★ Wildcard Anomaly")
        self.assertEqual(wc["case"]["category"], "Global Curiosity Spike")
        self.assertNotIn("discovery_sql", wc["clickhouse"])
        self.assertNotIn("Mount_Fuji", wc["clickhouse"]["daily"]["sql"])
        self.assertTrue(wc["assets"][1]["locked"])  # Language Mix locked (-60)
        self.assertTrue(wc["assets"][2]["locked"])  # 55-Lang X-Ray locked (-125)
        self.assertTrue(wc["tavily"]["locked"])

        # Unlock Wildcard Language Mix (-60) and X-Ray (-125)
        st, raw_wu1, _ = self._req("/api/daily-case/unlock", method="POST", body={"asset_id": "lang_mix"})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw_wu1)["progress"]["potential_score"], 940)

        st, raw_wu2, _ = self._req("/api/daily-case/unlock", method="POST", body={"asset_id": "xray"})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw_wu2)["progress"]["potential_score"], 815)

        st, raw_wc2, _ = self._req("/api/daily-case?mode=mystery&live=0")
        wc2 = json.loads(raw_wc2)
        wc_xray = next(a for a in wc2["assets"] if a["id"] == "xray")
        self.assertFalse(wc_xray["locked"])
        self.assertNotIn("Mount Fuji", wc_xray["svg"])

        # Solve Wildcard via fuzzy text
        st, raw_wg, _ = self._req("/api/daily-case/guess", method="POST", body={"guess": "Mount Fuji"})
        self.assertEqual(st, 200)
        wg = json.loads(raw_wg)
        self.assertTrue(wg["correct"])
        self.assertEqual(wg["score_awarded"], 815)

        # 8. Reset ALL progress cleanly for fresh judge demo!
        st, raw_ra, _ = self._req("/api/progress/reset", method="POST", body={})
        self.assertEqual(st, 200)
        ra = json.loads(raw_ra)
        self.assertEqual(ra["progress"]["total_score"], 0)
        self.assertEqual(ra["progress"]["solved_count"], 0)
        self.assertEqual(ra["progress"]["streak"], 0)

    def test_explorer_peek_sets_zero_bounty_and_neutral_wildcard_urls(self) -> None:
        # 1. Verify /api/languages returns all 55 Espresso languages
        st, raw_l, _ = self._req("/api/languages")
        self.assertEqual(st, 200)
        self.assertEqual(len(json.loads(raw_l)["languages"]), 55)

        # 2. Explorer peek exploit prevention: peek at unsolved Case 002 -> bounty drops to 0!
        st, raw_exp, _ = self._req("/api/cases/case-002?mode=explorer&live=0")
        self.assertEqual(st, 200)
        d_exp = json.loads(raw_exp)
        self.assertTrue(d_exp["progress"]["explorer_peeked"])
        self.assertEqual(d_exp["progress"]["potential_score"], 0)
        self.assertTrue(d_exp["progress"]["score_breakdown"]["explorer_peeked"])

        # Switch back to Mystery and submit the right answer -> earns 0 pts & 0 streak!
        st, raw_g, _ = self._req("/api/cases/case-002/guess", method="POST", body={"guess": "Total Solar Eclipse of April 8, 2024"})
        self.assertEqual(st, 200)
        g_res = json.loads(raw_g)
        self.assertTrue(g_res["correct"])
        self.assertEqual(g_res["score_awarded"], 0)
        self.assertEqual(g_res["overall_progress"]["total_score"], 0)
        self.assertEqual(g_res["overall_progress"]["streak"], 0)

        # Reset Case 002 -> explorer_peeked cleared, bounty restored to 1,000!
        st, raw_rst, _ = self._req("/api/cases/case-002/reset", method="POST", body={})
        self.assertEqual(st, 200)
        rst = json.loads(raw_rst)["progress"]
        self.assertFalse(rst["explorer_peeked"])
        self.assertEqual(rst["potential_score"], 1000)

        # 3. Legacy wildcard asset filenames migrate to opaque neutral wildcard_plate_* URLs!
        assets_dir = self.state.assets_dir
        (assets_dir / "wildcard_xray_aurora_en.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"><text x="10" y="20">Aurora</text></svg>', encoding="utf-8")
        (assets_dir / "wildcard_xray_aurora_en.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
        with self.state._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO espresso_cache
                (cache_key, kind, prompt, language, photo, svg_file, png_file, latency_ms, created_at)
                VALUES ('wildcard_xray_aurora_en', 'drawing', 'Aurora', 'en', 1, 'wildcard_xray_aurora_en.svg', 'wildcard_xray_aurora_en.png', 10.0, '2026-01-01')
                """
            )
        legacy_snap = {
            "id": "case-daily",
            "wiki_path": "Aurora",
            "answer_label": "Aurora Borealis",
            "accepted_answers": ["aurora", "aurora borealis"],
            "category": "Astronomy & Space Weather",
            "raw_choices": [
                {"key": "t", "label": "Aurora Borealis", "correct": True},
                {"key": "d1", "label": "Decoy 1", "correct": False},
                {"key": "d2", "label": "Decoy 2", "correct": False},
                {"key": "d3", "label": "Decoy 3", "correct": False},
            ],
            "peak_day": "2024-05-11",
            "discovery_sql": "SELECT 1",
            "discovery_source": "wikistat_indexed_scan",
            "daily": {"data": [{"day": "2024-05-11", "views": 10000}], "sql": "SELECT path='Aurora'", "elapsed_ms": 12.0, "server_ms": 12.0, "rows_note": "ok", "source": "cache", "metrics": compute_spike_metrics([{"day": "2024-05-11", "views": 10000}])},
            "languages": {"data": [{"project": "en", "views": 10000}], "sql": "SELECT path IN ('Aurora')", "elapsed_ms": 10.0, "server_ms": 10.0, "rows_note": "ok", "source": "cache", "unit": "3-day peak"},
            "tavily_report": {"answer": "Geomagnetic storm", "results": []},
            "chart_title": "Wildcard",
            "chart_slug": None,
            "xray_slug": "wildcard_xray_aurora_en",
            "redact_keywords": ["Aurora"],
        }
        self.state._set_meta("wildcard_snapshot", json.dumps(legacy_snap))
        self.state._daily_cache = None
        self.state._migrate_legacy_wildcard_assets()

        # Unlock X-Ray in Mystery mode and verify png_url is neutral (no 'aurora'!)
        self._req("/api/daily-case/unlock", method="POST", body={"asset_id": "xray"})
        st, raw_wc, _ = self._req("/api/daily-case?mode=mystery&live=0")
        self.assertEqual(st, 200)
        wc = json.loads(raw_wc)
        xray_asset = next(a for a in wc["assets"] if a["id"] == "xray")
        self.assertEqual(xray_asset["png_url"], "/assets/wildcard_plate_xray_en.png")
        self.assertNotIn("aurora", (xray_asset["png_url"] or "").lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
