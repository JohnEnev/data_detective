# Data Detective — guess what caused the Wikipedia spike

**Big Berlin Hack · F13 Espresso + ClickHouse + Tavily** · live at https://datadetective-zeta.vercel.app

> *Look at an attention curve, spend points on clues, and name what the internet suddenly became obsessed with.*

---

## Overview

**Data Detective** turns ClickHouse's **649.5-billion-row** `wiki.wikistat` Wikipedia pageview archive into a
newspaper-styled deduction game. Each case starts from a real spike in English Wikipedia traffic. You get the
attention curve for free and pay points from a 1,000-point bounty to unlock more evidence: a cross-language
breakdown, a map, a timeline, an F13 Espresso X-Ray drawing, or the Tavily field report. Then you name the cause.

Every SVG plate is a real Espresso vector graphic whose `<text>` elements are the clues: the server masks
unrevealed labels before they reach the browser, and you click the `[REDACTED]` bars to buy them one by one.

### The cases

All four cases use real `wiki.wikistat` data, and each narrative was checked against the ClickHouse curve
(the peak day in the story is the peak day in the data):

| Case | Peak (en.wikipedia) | What happened |
| :--- | :--- | :--- |
| 001 · Mediterranean Plume | 2023-08-14 · 16,072 views (11.7×) | Mount Etna eruption closes Catania airport |
| 002 · Noon Shadow | 2024-04-08 · 1.47M views (20.8×) | Total solar eclipse across North America |
| 003 · Stone Arch | 2024-06-16 · 21,614 views (8.2×) | Brandenburg Gate: backdrop of the BBC/ITV Euro 2024 studios on England's opening night (English-only spike, hourly bursts follow the evening's matches) |
| 004 · Midnight Curtain | 2024-05-11 · 347,633 views (77.7×) | Aurora: the G5 "Gannon" geomagnetic storm |

### Daily Case

`GET /api/daily-case` picks one case per **UTC day**, deterministically (a fresh shuffle of the pool each
cycle, so every player gets the same case and choice order). You get 3 guesses. When you finish, a **Share**
button copies a Wordle-style result:

```
Data Detective #8 📈 🟨⬜⬜⬜⬜ 🟥🟩
2 clues, 1 miss · 790 pts
https://datadetective-zeta.vercel.app
```

`🟨` means you opened that evidence plate (in tab order, Tavily last) and `⬜` means you left it sealed. `🟥` is a
miss and `🟩` the solve; `👀` means you used Explorer mode. With four cases the daily rotation repeats every four days.
More cases are the obvious next step.

---

## Architecture

```mermaid
flowchart LR
    UI["Browser (localStorage: signed per-case tokens)"] -->|REST + X-DD-State token| SRV["Python stdlib server (stateless)"]
    SRV -->|Primary-index SQL on 649.5B rows| CH["ClickHouse playground (wiki.wikistat)"]
    SRV -.->|admin only| ES["F13 Espresso API"]
    SRV -.->|admin only| TV["Tavily Search API"]
    SRV -->|read-mostly cache| DB["cache.db & assets/ (committed)"]
```

### Player state: stateless server, signed tokens

The server stores **no game progress**. Each case's progress (unlocked plates, revealed clue IDs, misses, score)
is an HMAC-SHA256-signed token (`player_state.py`). The browser keeps the token in `localStorage` and sends it
with every move, and the server verifies it, applies the move, and returns a new token. Because the token is
signed, a player can read it but cannot forge "solved" or unlock plates without paying through the API.
"Reset My Progress" clears only that browser. There is no server-wide reset.

Once you have seen a case's answer (solved, failed the daily, or used **Explorer mode**), the case is "known".
Replays reshuffle the choices but are practice: they award no points and no streak, and a reset does not
clear an Explorer peek.

### Asset & answer handling

- Raw Espresso SVGs are **never served directly**. Every plate is sanitized and redacted server-side and
  delivered inside the dossier JSON. Plates you have not unlocked are not sent at all.
- X-Ray photos are served from `/media/<opaque-id>.png`. The ID is an HMAC of the filename, so URLs reveal
  nothing about the subject and cannot be guessed. The URL is only handed out once the plate is unlocked.
- Choices are shuffled server-side with opaque IDs, the answer, explanation, article path and SQL literals are
  withheld until you solve, and all four choices share the same "Subject — description" shape.
- **Trade-off:** this is open source, so the answers are in `cases.py` and anyone can read them. The goal is
  that an honest player never sees the answer by accident (Network tab, image URLs, Ctrl+F), not secrecy.
- `vercel.json` sets `outputDirectory: "public"`, so only `public/` (favicon, og image) is served statically.
  Previously Vercel served the whole repo, including `cache.db` and the raw `assets/`.

### Typed guesses

A typed guess is normalized (case, accents, punctuation) and must match **exactly one** suspect, either
exactly or with a fuzzy ratio of at least 0.82 against that suspect's name or the case's accepted aliases.
Typing several candidates at once is a miss, never a win. A guess that matches more than one suspect is
rejected without penalty.

### Paid-API lockdown

- Anonymous requests **never** make live Espresso or Tavily calls; they are served from the committed cache.
  `live=1`, `refresh`, `force` and `allow_live` flags are ignored unless the request carries an
  `X-Admin-Token` header that matches the `ADMIN_TOKEN` env var.
- `/api/espresso/relabel` only accepts multilingual plates of existing cases, only in languages that are
  already cached (currently en/de/ja for the Brandenburg Gate X-Ray), and only after that plate is unlocked.
- **Free Explore** queries ClickHouse live (the public playground is free) for any topic. Espresso and Tavily
  are cache-only, so uncached topics get a chart rendered locally from the ClickHouse data, no X-Ray, and a
  clearly labelled data-only summary instead of a news report.
- An in-memory per-IP token-bucket rate limit applies to game routes (120/min), relabel (12/min) and
  Free Explore (6/min). It is per serverless instance, so treat it as best effort.

### Security headers

Every response carries a strict `Content-Security-Policy` (`script-src 'self'`, `object-src 'none'`,
`frame-ancestors 'none'`, …), `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` and a referrer policy.
The SVG sanitizer is an **allowlist** of elements and attributes. `<script>`, `<foreignObject>`, `<image>`,
`<style>` and all animation elements (`<animate>`, `<set>`, …) are dropped. `href` may only point to an internal
`#fragment`, and URL and CSS values are checked after stripping whitespace and control characters, so
`java&#9;script:` does not slip through.

---

## Partner technologies

| Partner | How it's used |
| :--- | :--- |
| **ClickHouse** | `wiki.wikistat` (649.5B rows, primary key `(path, time)`) for each case's daily curve and 3-day peak language breakdown, plus live full-year spike detection in Free Explore. |
| **F13 Espresso** | Prewarmed charts, maps, timelines and `photo: true` X-Ray drawings/diagrams. The Brandenburg Gate drawing has `labels: true` variants in English, German and Japanese. |
| **Tavily** | Cached field reports explaining each spike. Where no cached report matches the case story, the panel shows an archived dossier summary and says so. |
| **Backend** | Pure Python 3.10+ stdlib (`http.server`, `urllib`, `sqlite3`, `xml.etree`, `hmac`). No `pip install`. |
| **Frontend** | Vanilla HTML/CSS/ES-module JS with in-SVG redaction pills and the X-Ray photo blend. No `npm install`. |

A plate rendered locally (not by Espresso) is labelled `LOCAL SVG (NOT ESPRESSO)` in the UI, e.g. the
Aurora event timeline, which uses the built-in renderer so the new case needed no new paid calls.

---

## Setup

Requires only **Python 3.10+**.

```bash
cp .env.example .env          # add keys only if you want to prewarm new assets
python3 server.py             # http://127.0.0.1:8002
python3 test_local.py         # 28 offline unit & HTTP integration tests
```

Environment variables:

| Variable | Purpose |
| :--- | :--- |
| `DD_STATE_SECRET` | **Required in production.** HMAC key for player tokens and media IDs. If unset, a random per-process key is used, so tokens stop validating after every restart/cold start (players silently lose progress). Use a long random string and keep it stable. |
| `ADMIN_TOKEN` | Optional. Requests with a matching `X-Admin-Token` header may trigger live Espresso/Tavily calls. Leave unset to disable all live paid calls. |
| `ESPRESSO_API_KEY`, `TAVILY_API_KEY` | Only needed for `prewarm.py` or admin live calls. |
| `CLICKHOUSE_URL/USER/PASSWORD` | Optional; defaults to the public ClickHouse SQL playground. |

Prewarm (paid calls: run deliberately):

```bash
python3 prewarm.py --skip-espresso --skip-tavily   # ClickHouse only (free)
python3 prewarm.py --case case-003 --only-assets xray --languages en,de,ja
```

---

## HTTP API

All game routes take the player's token: `X-DD-State` header on GET, `"state"` field in POST bodies. Every
response returns the updated `state` plus a `progress` summary.

- `GET /api/health`: status and cache counts
- `GET /api/cases`: case rail summaries (no player data)
- `GET /api/cases/<id>?mode=mystery|explorer[&daily=YYYY-MM-DD]`: dossier, redacted in Mystery mode
- `POST /api/cases/<id>/unlock`: `{asset_id, state}`
- `POST /api/cases/<id>/clue`: `{asset_id, clue_id, language?, state}`; the plate must already be unlocked
- `POST /api/cases/<id>/guess`: `{choice_id | guess, state}`
- `POST /api/cases/<id>/reset`: reshuffled practice replay (not allowed for daily runs)
- `GET /api/daily-case`: today's case `{date, number, case_id, max_misses}`
- `POST /api/espresso/relabel`: `{case_id, asset_id, language, state}`; cached languages only
- `POST /api/explore`: `{topic, year, language}`; live ClickHouse, cached Espresso/Tavily
- `GET /media/<id>.png`: X-Ray photo by opaque ID

---

## Known limitations & remaining cheat vectors

- **Token replay:** state lives with the player, so keeping an old token (e.g. from before a wrong guess or an
  Explorer peek) and sending it again rolls the case back. Clearing site data makes you a new player. Scores
  are per-browser with no leaderboard, so this only inflates your own score. A leaderboard would need
  server-side nonces or accounts.
- **Answers are in the source** (`cases.py`), by design for an open-source hackathon project.
- **Unlocked photos are shareable:** once you have a `/media/` URL you can pass it on.
- **Small daily pool:** four cases, so the daily repeats every four days, and a case you already solved can
  come up as the daily.
- **Rate limits are per instance** and in-memory. Vercel can run several instances.
