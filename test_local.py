#!/usr/bin/env python3
"""
Offline unit & HTTP integration tests for Data Detective.

Covers: allowlist SVG sanitizer (incl. XSS payloads), server-side Mystery redaction,
stateless HMAC-signed per-player state, answer-leak checks, guess matching, credit
lockdown (admin-only paid calls, cached-only relabel, rate limits), opaque media URLs,
security headers, and the daily case.

Zero external network calls: anything that could reach ClickHouse/Espresso/Tavily is
either cache-only in these code paths or explicitly stubbed.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

os.environ["QUIET_LOGS"] = "1"
os.environ["DD_STATE_SECRET"] = "test-secret-not-for-production"
os.environ.pop("ADMIN_TOKEN", None)

from cases import CASES, CASES_BY_ID, build_shuffled_choices, evaluate_guess, render_fallback_asset_svg, render_fallback_bar_chart
from clickhouse_client import (
    ClickHouseClient,
    compute_spike_metrics,
    escape_sql_str,
    normalize_wiki_path,
    peak_window_bounds,
)
from espresso_client import SUPPORTED_LANGUAGES, build_bar_chart_prompt, build_espresso_payload, build_line_chart_prompt
from player_state import new_state, sign_state, verify_state
from server import DAILY_MAX_MISSES, AppState, RateLimiter, daily_pick, make_handler, redact_sql_for_mystery
from svg_processor import process_svg
from tavily_client import clean_tavily_text

BASE_DIR = Path(__file__).resolve().parent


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
        for bad in ("<script", "<title", "<desc", "onload", "onclick", "javascript", "Mount Etna", "Ash Cloud Plume"):
            self.assertNotIn(bad, res["svg"])
        self.assertIn("████", res["svg"])
        self.assertIn('data-dd-bg="true"', res["svg"])
        public_texts = [c["text"] for c in res["clues"]]
        self.assertNotIn("Mount Etna", public_texts)
        self.assertIn("[REDACTED]", public_texts)
        self.assertEqual(res["secret_clues_map"]["map-1"]["text"], "Mount Etna")
        self.assertEqual(res["secret_clues_map"]["map-4"]["text"], "Ash Cloud Plume")

    def test_allowlist_blocks_xss_payloads(self) -> None:
        ns = 'xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"'
        payloads = [
            f'<svg {ns}><animate attributeName="href" to="javascript:alert(1)"/><a href="javascript:alert(1)"><text>x</text></a></svg>',
            f'<svg {ns}><set attributeName="xlink:href" to="javascript:alert(1)"/></svg>',
            f'<svg {ns}><animate attributeName="xlink:href" values="javascript:alert(1)" begin="0s"/></svg>',
            f'<svg {ns}><use xlink:href=" &#10;java&#9;script:alert(1)"/></svg>',
            f'<svg {ns}><use href="&#x0;javascript:alert(1)"/></svg>',
            f'<svg {ns}><use href="data:image/svg+xml;base64,PHN2Zy8+"/></svg>',
            f'<svg {ns}><use href="https://evil.example/sprite.svg#x"/></svg>',
            f'<svg {ns}><foreignObject><iframe src="javascript:alert(1)"/></foreignObject></svg>',
            f'<svg {ns}><image href="https://evil.example/x.png" onerror="alert(1)"/></svg>',
            f'<svg {ns}><style>@import url(//evil.example/x.css)</style></svg>',
            f'<svg {ns}><rect style="background:url(&quot;https://evil.example/x&quot;)"/></svg>',
            f'<svg {ns}><rect fill="url(javascript:alert(1))"/></svg>',
            f'<svg {ns}><g ONMOUSEOVER="x()"><text onfocusin="y()">hi</text></g></svg>',
            f'<svg {ns}><script xlink:href="//evil.example/x.js"/></svg>',
            f'<svg {ns}><handler type="application/ecmascript">alert(1)</handler></svg>',
            f'<svg {ns}><text style="behavior:url(x.htc)">a</text></svg>',
        ]
        forbidden = (
            "javascript", "animate", "<set", "foreignobject", "iframe", "<image", "<style", "onerror",
            "onmouseover", "onfocusin", "<script", "evil", "data:image/svg", "handler", "behavior",
        )
        for p in payloads:
            out = process_svg(p)["svg"].lower()
            for bad in forbidden:
                self.assertNotIn(bad, out, f"{bad!r} survived sanitizing {p!r}: {out}")

    def test_allowlist_keeps_internal_refs_and_all_real_asset_text(self) -> None:
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg"><defs><clipPath id="c"><rect width="5" height="5"/></clipPath></defs>'
            '<g clip-path="url(#c)"><use href="#c"/><text font-size="12">Label</text></g></svg>'
        )
        out = process_svg(svg)["svg"]
        self.assertIn('clip-path="url(#c)"', out)
        self.assertIn('href="#c"', out)
        import re

        for f in sorted((BASE_DIR / "assets").glob("*.svg")):
            raw = f.read_text(encoding="utf-8")
            res = process_svg(raw)
            self.assertTrue(res["valid"], f.name)
            self.assertEqual(res["stats"]["text_count"], len(re.findall(r"<text\b", raw)), f.name)


class TestSpoilerFreeMysteryAndSanitizers(unittest.TestCase):
    def test_case_titles_and_briefings_do_not_spoil_answers(self) -> None:
        forbidden = {
            "case-001": ["sicily", "sicilian", "etna", "catania"],
            "case-002": ["north america", "solar eclipse", "april 8"],
            "case-003": ["berlin", "brandenburg", "euro 2024"],
            "case-004": ["aurora", "northern lights", "borealis", "geomagnetic"],
        }
        for c in CASES:
            haystack = f"{c['title']} {c['briefing']} {c['category']} {c['location_hint']}".lower()
            for word in forbidden[c["id"]]:
                self.assertNotIn(word, haystack, f"Spoiler '{word}' leaked in {c['id']}")

    def test_choices_shuffled_uniform_and_opaque(self) -> None:
        letters = []
        for c in CASES:
            pub, correct_id = build_shuffled_choices(c["id"], c["choices"], shuffle_seed=0)
            self.assertEqual([x["id"] for x in pub], ["choice-1", "choice-2", "choice-3", "choice-4"])
            letters.append(next(x["letter"] for x in pub if x["id"] == correct_id))
            for x in pub:
                self.assertEqual(set(x), {"id", "letter", "label"})
                # Every choice uses the same "Subject — description" shape; no tell-tale suffix.
                self.assertEqual(x["label"].count(" — "), 1, x["label"])
                self.assertNotIn("Live ClickHouse", x["label"])
        self.assertEqual(letters, ["B", "C", "D", "A"])

    def test_no_case_uses_another_cases_answer_as_decoy(self) -> None:
        answers = {c["answer_label"].lower().split(" (")[0] for c in CASES}
        for c in CASES:
            for ch in c["choices"]:
                if not ch["correct"]:
                    subject = ch["label"].split(" — ")[0].lower()
                    self.assertFalse(any(a in subject or subject in a for a in answers), (c["id"], subject))

    def test_complete_language_names_in_bar_chart(self) -> None:
        svg = render_fallback_bar_chart("Lang Mix", [{"project": "cs", "views": 500}, {"project": "nl", "views": 400}])
        self.assertIn("Czech (cs)", svg)
        self.assertIn("Dutch (nl)", svg)

    def test_sql_redaction_and_tavily_html_scrubbing(self) -> None:
        sql = "SELECT toDate(time) FROM wiki.wikistat WHERE project = 'en' AND path = 'Mount_Etna' AND path IN ('Mount_Etna', 'Etna')"
        redacted = redact_sql_for_mystery(sql)
        self.assertNotIn("Mount_Etna", redacted)
        self.assertNotIn("'Etna'", redacted)
        dirty = '## Breaking &lt;img class="no-script" src="x.png"/&gt; <a href="#">Mount Etna</a> **erupted** &amp; halted flights!'
        self.assertIn("Mount Etna erupted & halted flights!", clean_tavily_text(dirty))


class TestClickHouseHelpers(unittest.TestCase):
    def test_path_normalization_peak_window_and_cache(self) -> None:
        self.assertEqual(normalize_wiki_path("  mount etna "), "Mount_etna")
        self.assertEqual(normalize_wiki_path("https://en.wikipedia.org/wiki/Brandenburg_Gate"), "Brandenburg_Gate")
        self.assertEqual(escape_sql_str("O'Connor\\test"), "O\\'Connor\\\\test")
        self.assertEqual(peak_window_bounds("2023-08-14"), ("2023-08-13", "2023-08-16"))
        series = [{"day": "2023-08-1%d" % i, "views": v} for i, v in enumerate([1350, 1380, 1410, 2180, 16072])]
        m = compute_spike_metrics(series)
        self.assertEqual(m["peak_day"], "2023-08-14")
        with tempfile.TemporaryDirectory() as td:
            ch = ClickHouseClient(Path(td) / "cache.db")
            sql = ch.build_daily_series_sql("Mount_Etna", "2023-08-01", "2023-08-25")
            ch.put_cached(sql, series, 720.0, server_ms=48.2, rows_read=270336)
            cached = ch.get_daily_series("Mount_Etna", "2023-08-01", "2023-08-25", allow_live=False)
            self.assertEqual(cached["source"], "cache")
            self.assertEqual(cached["rows_read"], 270336)


class TestEspressoParameterRules(unittest.TestCase):
    def test_strict_mode_gating(self) -> None:
        for kind in ("chart", "map", "timeline"):
            p = build_espresso_payload("test", kind=kind, labels=True, language="de", photo=True)
            for key in ("labels", "language", "photo"):
                self.assertNotIn(key, p)
        draw = build_espresso_payload("the Brandenburg Gate", kind="drawing", labels=True, language="ja", photo=True)
        self.assertTrue(draw["photo"])
        self.assertEqual(draw["language"], "ja")

    def test_all_55_espresso_languages_and_prompt_units(self) -> None:
        self.assertEqual(len(SUPPORTED_LANGUAGES), 55)
        self.assertIn("08-14: 16,072", build_line_chart_prompt("Case 001", [{"day": "2023-08-14", "views": 16072}]))
        self.assertIn("3-day peak window", build_bar_chart_prompt("Language Mix", [{"project": "en", "views": 28092}]))


class TestCasesAndGuesses(unittest.TestCase):
    def test_cases_have_valid_fallback_svgs_ordered_costs_and_data_matching_story(self) -> None:
        self.assertEqual(len(CASES), 4)
        for c in CASES:
            costs = [a["unlock_cost"] for a in c["assets"]]
            self.assertEqual(costs[0], 0)
            self.assertEqual(costs, sorted(costs))
            peak = max(c["fallback_daily_series"], key=lambda r: r["views"])
            self.assertEqual(peak["day"], c["spike_date"], f"{c['id']} story date != data peak")
            for asset in c["assets"]:
                svg = render_fallback_asset_svg(c, asset, c["fallback_daily_series"], c["fallback_lang_breakdown"])
                proc = process_svg(svg, c["redact_keywords"])
                self.assertTrue(proc["valid"])
                self.assertGreater(proc["stats"]["text_count"], 2)
        brandenburg = CASES_BY_ID["case-003"]
        self.assertEqual(brandenburg["spike_date"], "2024-06-16")
        self.assertNotIn("July 14", brandenburg["explanation"])

    def test_choice_and_alias_matching(self) -> None:
        case1 = CASES[0]
        pub, correct_id = build_shuffled_choices("case-001", case1["choices"], 0)
        self.assertEqual(correct_id, "choice-2")
        self.assertTrue(evaluate_guess(case1, choice_id="choice-2", correct_choice_id=correct_id, public_choices=pub)["correct"])
        self.assertTrue(evaluate_guess(case1, choice_id="b", correct_choice_id=correct_id, public_choices=pub)["correct"])
        self.assertFalse(evaluate_guess(case1, choice_id="choice-1", correct_choice_id=correct_id, public_choices=pub)["correct"])
        bogus = evaluate_guess(case1, choice_id="choice-9", correct_choice_id=correct_id, public_choices=pub)
        self.assertFalse(bogus["correct"])
        self.assertFalse(bogus["counted"])
        for guess in ("Mnt Etna", "etna", "Mount Etna", "MOUNT ETNA!"):
            self.assertTrue(evaluate_guess(case1, guess_text=guess)["correct"], guess)
        self.assertTrue(evaluate_guess(CASES_BY_ID["case-004"], guess_text="Northern Lights")["correct"])
        self.assertTrue(evaluate_guess(CASES_BY_ID["case-003"], guess_text="Brandenburger Tor")["correct"])

    def test_typing_every_candidate_never_wins(self) -> None:
        for c in CASES:
            all_subjects = " ".join(ch["label"].split(" — ")[0] for ch in c["choices"])
            for guess in (all_subjects, ", ".join(ch["label"] for ch in c["choices"]), " ".join(c["accepted_answers"])):
                self.assertFalse(evaluate_guess(c, guess_text=guess)["correct"], (c["id"], guess))
        decoy = evaluate_guess(CASES[0], guess_text="Stromboli")
        self.assertFalse(decoy["correct"])
        self.assertTrue(decoy["counted"])
        self.assertFalse(evaluate_guess(CASES[0], guess_text="x" * 200)["counted"])

    def test_guess_matching_several_choices_is_rejected_without_penalty(self) -> None:
        fake = {
            "answer_label": "Alpha",
            "accepted_answers": ["alpha"],
            "choices": [
                {"label": "Alpha Centauri — star", "correct": True, "aliases": ["alpha"]},
                {"label": "Alpha Ursae — star", "correct": False, "aliases": ["alpha"]},
            ],
        }
        res = evaluate_guess(fake, guess_text="alpha")
        self.assertFalse(res["correct"])
        self.assertFalse(res["counted"])
        self.assertEqual(res["method"], "ambiguous")


class TestPlayerStateTokens(unittest.TestCase):
    def test_sign_verify_and_tamper_detection(self) -> None:
        st = new_state("case-001")
        tok = sign_state(st)
        self.assertEqual(verify_state(tok, "case-001")["unlocked"], ["chart"])
        self.assertIsNone(verify_state(tok, "case-002"), "token must be bound to its case")
        body, sig = tok.rsplit(".", 1)
        import base64

        forged = dict(st, solved=True, score=1000, best=1000)
        forged_body = base64.urlsafe_b64encode(json.dumps(forged).encode()).decode().rstrip("=")
        self.assertIsNone(verify_state(f"{forged_body}.{sig}", "case-001"))
        self.assertIsNone(verify_state(tok[:-2] + "AA", "case-001"))
        self.assertIsNone(verify_state("garbage", "case-001"))
        self.assertIsNone(verify_state("x" * 20000, "case-001"))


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


class _HttpHarness(unittest.TestCase):
    use_real_cache = False

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        db_path = Path(self.tmpdir.name) / "test.db"
        if self.use_real_cache:
            shutil.copy2(BASE_DIR / "cache.db", db_path)
            assets_dir = BASE_DIR / "assets"
        else:
            assets_dir = Path(self.tmpdir.name) / "assets"
        self.state = AppState(db_path=db_path, assets_dir=assets_dir)
        # Hard guarantee that tests never reach a paid API.
        self.paid_calls: list[str] = []
        real_generate = self.state.espresso.generate

        def guarded_generate(*args, **kwargs):
            if kwargs.get("allow_live"):
                self.paid_calls.append("espresso")
            kwargs["allow_live"] = False
            return real_generate(*args, **kwargs)

        self.state.espresso.generate = guarded_generate
        self.handler_cls = make_handler(self.state)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _raw(self, path: str, method: str = "GET", body: dict | None = None, headers: dict | None = None):
        payload = json.dumps(body).encode("utf-8") if body is not None else b""
        lines = [f"{method} {path} HTTP/1.1", "Host: localhost:8002"]
        for k, v in (headers or {}).items():
            lines.append(f"{k}: {v}")
        if body is not None:
            lines += ["Content-Type: application/json", f"Content-Length: {len(payload)}"]
        sock = _MockSocket(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + payload)
        self.handler_cls(sock, ("127.0.0.1", 12345), _DummyServer())
        head, _, resp_body = sock.raw_response.partition(b"\r\n\r\n")
        head_lines = head.decode("latin-1").split("\r\n")
        hdrs = {}
        for line in head_lines[1:]:
            k, _, v = line.partition(":")
            hdrs[k.strip().lower()] = v.strip()
        return int(head_lines[0].split(" ", 2)[1]), resp_body, hdrs

    def _json(self, path: str, method: str = "GET", body: dict | None = None, headers: dict | None = None):
        st, raw, _ = self._raw(path, method, body, headers)
        return st, json.loads(raw)

    def _dossier(self, case_id: str, token: str | None = None, mode: str = "mystery", extra: str = ""):
        return self._json(f"/api/cases/{case_id}?mode={mode}{extra}", headers={"X-DD-State": token} if token else None)

    def _act(self, case_id: str, action: str, token: str | None, **body):
        return self._json(f"/api/cases/{case_id}/{action}", "POST", {**body, "state": token})


class TestHttpGameFlow(_HttpHarness):
    def test_end_to_end_stateless_zero_leak_workflow(self) -> None:
        status, html_bytes, hdrs = self._raw("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", hdrs["content-type"])
        self.assertIn("script-src 'self'", hdrs["content-security-policy"])
        self.assertEqual(hdrs["x-content-type-options"], "nosniff")
        self.assertIn(b'property="og:image"', html_bytes)
        self.assertEqual(self._raw("/static/app.js")[0], 200)
        self.assertEqual(self._raw("/static/../server.py")[0], 403)

        st, cases = self._json("/api/cases")
        self.assertEqual(st, 200)
        self.assertNotIn("progress", cases)

        # Fresh player: no token -> server issues one; nothing is stored server-side.
        st, d = self._dossier("case-001")
        self.assertEqual(st, 200)
        tok = d["state"]
        self.assertIsNone(d["case"]["answer_label"])
        self.assertIsNone(d["case"]["explanation"])
        self.assertEqual(d["case"]["wiki_path"], "[REDACTED]")
        self.assertNotIn("Mount_Etna", json.dumps(d["clickhouse"]))
        self.assertNotIn(CASES_BY_ID["case-001"]["explanation"][:40], json.dumps(d))
        self.assertEqual(cases["cases"][0]["spike_pct"], d["clickhouse"]["metrics"]["spike_pct"])
        self.assertIn("Mount Etna", d["case"]["choices"][1]["label"])  # slot B on seed 0

        # Clue on a locked plate is refused.
        st, err = self._act("case-001", "clue", tok, asset_id="map", clue_id="map-1")
        self.assertEqual(st, 403)

        st, u = self._act("case-001", "unlock", tok, asset_id="map")
        self.assertEqual(st, 200)
        tok = u["state"]
        self.assertEqual(u["progress"]["potential_score"], 900)
        self.assertEqual(u["progress"]["score_breakdown"]["items"][0], {"label": "Geo Map", "delta": -100})
        st, bad = self._act("case-001", "unlock", tok, asset_id="../../etc")
        self.assertEqual(st, 400)

        st, d = self._dossier("case-001", tok)
        map_asset = next(a for a in d["assets"] if a["id"] == "map")
        self.assertFalse(map_asset["locked"])
        self.assertNotIn("Mount Etna", map_asset["svg"])
        self.assertNotIn("Catania", map_asset["svg"])

        first_redacted = next(cl for cl in map_asset["clues"] if cl["redacted"])
        st, cl = self._act("case-001", "clue", tok, asset_id="map", clue_id=first_redacted["id"], spoiler=False)
        self.assertEqual(st, 200)
        tok = cl["state"]
        self.assertNotEqual(cl["clue_text"], "[REDACTED]")
        expected = 900 - (50 if cl["spoiler"] else 25)
        self.assertEqual(cl["progress"]["potential_score"], expected)

        st, s = self._act("case-001", "guess", tok, choice_id="choice-2")
        self.assertTrue(s["correct"])
        self.assertTrue(s["first_solve"])
        self.assertEqual(s["score_awarded"], expected)
        tok = s["state"]
        self.assertEqual(verify_state(tok, "case-001")["best"], expected)

        # Replay after solving is practice: reshuffled, no points, best kept.
        st, r = self._act("case-001", "reset", tok)
        tok = r["state"]
        self.assertTrue(r["progress"]["practice"])
        self.assertEqual(r["progress"]["potential_score"], 0)
        st, d = self._dossier("case-001", tok)
        correct_now = next(c["id"] for c in d["case"]["choices"] if "Mount Etna" in c["label"])
        st, s2 = self._act("case-001", "guess", tok, choice_id=correct_now)
        self.assertTrue(s2["correct"])
        self.assertEqual(s2["score_awarded"], 0)
        self.assertEqual(verify_state(s2["state"], "case-001")["best"], expected)

        # Global reset endpoint is gone.
        self.assertEqual(self._json("/api/progress/reset", "POST", {})[0], 404)

    def test_players_are_isolated_and_tokens_cannot_be_forged(self) -> None:
        _, a = self._dossier("case-002")
        _, b = self._dossier("case-002")
        _, a_unlock = self._act("case-002", "unlock", a["state"], asset_id="xray")
        # Player B is unaffected by A's unlock.
        _, b2 = self._dossier("case-002", b["state"])
        self.assertTrue(next(x for x in b2["assets"] if x["id"] == "xray")["locked"])
        _, a2 = self._dossier("case-002", a_unlock["state"])
        self.assertFalse(next(x for x in a2["assets"] if x["id"] == "xray")["locked"])

        # A forged "solved" token is ignored (treated as a fresh player).
        import base64

        forged = dict(new_state("case-002"), solved=True, unlocked=["chart", "map", "timeline", "xray"])
        body = base64.urlsafe_b64encode(json.dumps(forged).encode()).decode().rstrip("=")
        _, f = self._dossier("case-002", f"{body}.AAAAAAAAAAAAAAAAAAAAAAAA")
        self.assertTrue(f["state_reset"])
        self.assertFalse(f["unlocked"])
        self.assertIsNone(f["case"]["answer_label"])
        # Token for another case is rejected too.
        _, g = self._dossier("case-003", a_unlock["state"])
        self.assertTrue(g["state_reset"])

    def test_explorer_peek_is_sticky_across_reset(self) -> None:
        _, d = self._dossier("case-002", mode="explorer")
        self.assertTrue(d["progress"]["explorer_peeked"])
        self.assertEqual(d["progress"]["potential_score"], 0)
        self.assertIsNotNone(d["case"]["answer_label"])
        _, r = self._act("case-002", "reset", d["state"])
        self.assertTrue(r["progress"]["explorer_peeked"], "reset must not clear an Explorer peek")
        self.assertEqual(r["progress"]["potential_score"], 0)
        _, g = self._act("case-002", "guess", r["state"], guess="Total Solar Eclipse of April 8, 2024")
        self.assertTrue(g["correct"])
        self.assertEqual(g["score_awarded"], 0)
        self.assertFalse(g["first_solve"])

    def test_mystery_dossiers_never_leak_answers_even_fully_unlocked(self) -> None:
        for c in CASES:
            _, d = self._dossier(c["id"])
            tok = d["state"]
            for a in c["assets"]:
                _, u = self._act(c["id"], "unlock", tok, asset_id=a["id"])
                tok = u["state"]
            _, d = self._dossier(c["id"], tok)
            self.assertIsNone(d["case"]["answer_label"])
            blob = json.dumps(d)
            self.assertNotIn(c["explanation"][:40], blob)
            self.assertNotIn("/assets/", blob)
            for asset in d["assets"]:
                for clue in asset["clues"]:
                    if clue["spoiler"]:
                        self.assertTrue(clue["redacted"], (c["id"], asset["id"], clue))

    def test_ambiguous_text_guess_costs_nothing(self) -> None:
        _, d = self._dossier("case-001")
        _, g = self._act("case-001", "guess", d["state"], guess="Mount Etna Stromboli Mount Vesuvius Santorini Caldera")
        self.assertFalse(g["correct"])
        self.assertEqual(g["progress"]["attempts"], 1)  # counted miss, never a win
        _, g2 = self._act("case-001", "guess", g["state"], guess="")
        self.assertFalse(g2["counted"])
        self.assertEqual(g2["progress"]["attempts"], 1)


class TestCreditLockdownAndAssets(_HttpHarness):
    use_real_cache = True

    def test_raw_assets_and_db_not_served_media_is_opaque(self) -> None:
        for p in ("/assets/case001_map_v2.svg", "/assets/case003_xray.png", "/cache.db", "/cases.py", "/media/nope.png"):
            self.assertEqual(self._raw(p)[0], 404, p)
        _, d = self._dossier("case-003")
        tok = d["state"]
        self.assertIsNone(next(a for a in d["assets"] if a["id"] == "xray")["png_url"])
        _, u = self._act("case-003", "unlock", tok, asset_id="xray")
        _, d = self._dossier("case-003", u["state"])
        url = next(a for a in d["assets"] if a["id"] == "xray")["png_url"]
        self.assertTrue(url.startswith("/media/"))
        self.assertNotIn("case003", url)
        self.assertNotIn("brandenburg", url.lower())
        st, body, hdrs = self._raw(url)
        self.assertEqual(st, 200)
        self.assertEqual(hdrs["content-type"], "image/png")
        self.assertTrue(body.startswith(b"\x89PNG"))

    def test_relabel_is_cached_only_and_requires_unlocked_plate(self) -> None:
        _, d = self._dossier("case-003")
        tok = d["state"]
        st, _ = self._json("/api/espresso/relabel", "POST", {"case_id": "case-003", "asset_id": "xray", "language": "de", "state": tok})
        self.assertEqual(st, 403)  # plate still locked
        _, u = self._act("case-003", "unlock", tok, asset_id="xray")
        tok = u["state"]
        st, r = self._json("/api/espresso/relabel", "POST", {"case_id": "case-003", "asset_id": "xray", "language": "de", "state": tok})
        self.assertEqual(st, 200)
        self.assertEqual(r["language"], "de")
        self.assertNotIn("Brandenburger", r["svg"])  # still redacted in Mystery
        st, _ = self._json("/api/espresso/relabel", "POST", {"case_id": "case-003", "asset_id": "xray", "language": "ko", "state": tok, "allow_live": True})
        self.assertEqual(st, 404)  # not cached; anonymous may not trigger a live photo call
        st, _ = self._json("/api/espresso/relabel", "POST", {"subject": "anything", "language": "de"})
        self.assertEqual(st, 404)  # free-form subjects are gone
        self.assertEqual(self.paid_calls, [])

    def test_live_flags_ignored_without_admin_token(self) -> None:
        self._dossier("case-001", extra="&live=1")
        self._raw("/api/daily-case?refresh=1&live=1")
        self.assertEqual(self.paid_calls, [])
        os.environ["ADMIN_TOKEN"] = "s3cret-admin"
        try:
            self.assertFalse(self.state.is_admin("wrong"))
            self.assertFalse(self.state.is_admin(None))
            self.assertTrue(self.state.is_admin("s3cret-admin"))
        finally:
            os.environ.pop("ADMIN_TOKEN", None)
        self.assertFalse(self.state.is_admin("s3cret-admin"))
        self.assertFalse(self.state.is_admin(""))

    def test_free_explore_anonymous_is_cache_only_for_paid_apis(self) -> None:
        series = [{"day": f"2024-06-{d:02d}", "views": 100 + (5000 if d == 15 else 0)} for d in range(1, 29)]

        def fake_spike(path, year, **kw):
            return {"data": series, "sql": "SELECT 1", "metrics": compute_spike_metrics(series), "source": "live",
                    "server_ms": 1.0, "elapsed_ms": 1.0, "rows_note": "", "unit": "en.wikipedia daily views"}

        self.state.ch.find_topic_spike = fake_spike
        tavily_live = []
        real_search = self.state.tavily.search

        def guarded_search(q, **kw):
            tavily_live.append(kw.get("allow_live"))
            kw["allow_live"] = False
            return real_search(q, **kw)

        self.state.tavily.search = guarded_search
        st, res = self._json("/api/explore", "POST", {"topic": "Some_Topic", "year": 2024, "language": "de", "allow_live": True})
        self.assertEqual(st, 200)
        self.assertFalse(res["paid_apis_live"])
        self.assertTrue(res["notice"])
        self.assertEqual(tavily_live, [False])
        self.assertEqual(self.paid_calls, [])
        # Rate limit: the explore bucket is small.
        codes = [self._json("/api/explore", "POST", {"topic": "Some_Topic"})[0] for _ in range(8)]
        self.assertIn(429, codes)

    def test_rate_limiter_token_bucket(self) -> None:
        rl = RateLimiter()
        results = [rl.allow("b", "1.2.3.4", 3, 60.0)[0] for _ in range(5)]
        self.assertEqual(results, [True, True, True, False, False])
        self.assertTrue(rl.allow("b", "5.6.7.8", 3, 60.0)[0])  # other IPs unaffected


class TestDailyCase(_HttpHarness):
    def test_daily_pick_is_deterministic_and_cycles_pool(self) -> None:
        self.assertEqual(daily_pick(date(2027, 1, 5)), daily_pick(date(2027, 1, 5)))
        self.assertEqual(daily_pick(date(2026, 12, 1))["number"], 1)
        first_cycle = {daily_pick(date(2026, 12, d))["case_id"] for d in range(1, 1 + len(CASES))}
        self.assertEqual(first_cycle, set(CASES_BY_ID))

    def test_daily_flow_three_misses_reveals_answer(self) -> None:
        st, info = self._json("/api/daily-case?refresh=1")
        self.assertEqual(st, 200)
        today = datetime.now(timezone.utc).date().isoformat()
        self.assertEqual(info["date"], today)
        cid = info["case_id"]
        other = next(c for c in CASES if c["id"] != cid)["id"]
        self.assertEqual(self._dossier(other, extra=f"&daily={today}")[0], 400)
        self.assertEqual(self._dossier(cid, extra="&daily=1999-01-01")[0], 409)

        _, d = self._dossier(cid, extra=f"&daily={today}")
        tok = d["state"]
        self.assertEqual(d["progress"]["daily"], today)
        self.assertEqual(d["progress"]["misses_left"], DAILY_MAX_MISSES)
        correct_label = next(ch["label"] for ch in CASES_BY_ID[cid]["choices"] if ch["correct"])
        wrong_ids = [c["id"] for c in d["case"]["choices"] if c["label"] != correct_label]
        for i, wid in enumerate(wrong_ids):
            _, g = self._act(cid, "guess", tok, choice_id=wid)
            tok = g["state"]
        self.assertTrue(g["progress"]["failed"])
        self.assertEqual(g["answer_label"], CASES_BY_ID[cid]["answer_label"])
        self.assertEqual(self._act(cid, "guess", tok, choice_id=wrong_ids[0])[0], 409)
        self.assertEqual(self._act(cid, "reset", tok)[0], 409)
        _, d = self._dossier(cid, tok, extra=f"&daily={today}")
        self.assertTrue(d["unlocked"])

        # A regular (non-daily) token for the same case is independent of the daily run.
        _, reg = self._dossier(cid)
        self.assertFalse(reg["unlocked"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
