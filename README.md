# Data Detective — Playable Global Curiosity & X-Ray Dossier

**Big Berlin Hack · F13 Espresso + ClickHouse + Tavily**

> *"Guess what the internet suddenly became obsessed with from the shape of its attention curve — then peel back redacted vector labels and X-ray the subject to understand why."*

---

## Overview

**Data Detective** turns ClickHouse's **649.5-billion-row** `wiki.wikistat` Wikipedia pageview archive into an interactive, newspaper-styled investigation game and curiosity explorer. Every puzzle is grounded in real global attention spikes, investigated via live **Tavily** web reports, and rendered as interactive, embedded **F13 Espresso** vector graphics (`<svg>`) where the SVG DOM itself *is* the gameplay interface.

### Why Native Vector SVG (F13 Espresso) Instead of Raster Images?
- **Server-Side Redacted `<text>` Gameplay:** Unlike static PNGs, Espresso charts, maps, timelines, diagrams, and labelled drawings emit real `<text>` elements. Our `svg_processor.py` sanitizes each SVG and redacts unrevealed `<text>` clues **server-side** (`"████"`, stripping `data-clue-text` and SQL `path` literals) so players literally click `[REDACTED]` bars inside the vector graphics to peel back clues — with zero Ctrl+F or DevTools leaks.
- **Pixel-Aligned Photo ↔ Vector X-Ray (`photo: true`):** Espresso drawings and textbook diagrams return a pixel-aligned 1024×1024 PNG underneath the SVG. Our X-Ray slider smoothly fades background `<rect>` and vector layers (`data-dd-bg`) over the real photo while keeping `<text>` callout labels sharp (**Crisp Labels** mode).
- **55-Language Dynamic Re-labelling (`labels: true`, `language`):** On real-world object drawings (e.g., *Brandenburg Gate*, *Espresso Machine*, or any Free-Explore subject), players switch languages (`en`, `de`, `ja`, `es`, `fr`, `ko`, `ar`, `hi`, …) live.

---

## Architecture

```mermaid
flowchart LR
    UI["Browser UI (Editorial Dossier & SVG Puzzle Engine)"] -->|REST API| SRV["Python 3.13 Server (:8002)"]
    SRV -->|Primary-index SQL on 649.5B rows| CH["ClickHouse (wiki.wikistat)"]
    SRV -->|4 Modes: Chart, Map, Timeline, X-Ray + 55-Lang| ES["F13 Espresso API"]
    SRV -->|Live Field Reports + HTML Scrubbing| TV["Tavily Search API"]
    SRV <-->|Local Asset & Query Cache + Score State| DB["cache.db & assets/"]
```

---

## Partner Technologies & APIs Used

| Partner Tech | How It's Used |
| :--- | :--- |
| **ClickHouse** | Queries `wiki.wikistat` (**649.5B rows**, indexed by `(path, time)`) for daily spike curves, tight 3-day peak cross-language breakdowns (often **19–140 ms** server-side engine time via `statistics.elapsed`), live **★ Wildcard Anomaly** discovery, and **Free Explore** on any Wikipedia article. |
| **F13 Espresso API** | Uses all **4 documented Espresso modes** via the OpenAI-compatible `/v1/chat/completions` endpoint (`model: "espresso"`): **Charts** (exact ClickHouse daily/language numbers), **Maps**, **Timelines**, and **`photo: true` / `labels: true` (55 languages)** X-Ray Diagrams & Drawings. Respects the 2 req/s rate limit with automatic `Retry-After` backoff. |
| **Tavily Search API** | Synthesizes live real-world **Field Reports** explaining why each spike occurred on its exact ClickHouse peak date, with double-unescaped HTML and truncated-tag scrubbing. |
| **Backend & Storage** | Pure **Python 3.13** stdlib (`http.server.ThreadingHTTPServer`, `urllib.request`, `sqlite3`, `xml.etree.ElementTree`, `json`) + local cache (`cache.db`, `assets/`). **Zero `pip install` required.** |
| **Frontend** | Vanilla **HTML5**, editorial **CSS3**, and **ES-module JavaScript** (`static/index.html`, `static/styles.css`, `static/app.js`) with live SVG `getBBox()`/`getScreenCTM()` DOM redaction and X-Ray compositing. **Zero `npm install` required.** |

---

## Key Features

1. **4 Spoiler-Free Mystery Cases + `★ Wildcard Anomaly`:** Neutral codenames (*Operation Mediterranean Plume*, *Operation Noon Shadow*, *Operation Stone Arch*, *Operation Bitter Alkaloid*), server-side shuffled choices (`B, C, D, A`) with opaque IDs, and a dynamic **Wildcard** case discovered from ClickHouse.
2. **Strategic Clue Progression & Transparent Bounty Ledger:** Unlock plates in order of usefulness (**Attention Curve (Free) → Language Mix (`−60`) → Geo Map (`−100`) → Timeline (`−125`) → X-Ray (`−125`) → Field Report (`−150` or free on solve)**), with an itemized Career Score vs. Case Bounty breakdown.
3. **One-Click Mystery / Explorer Mode + Reset Progress:** Play the full puzzle or flip to Explorer Mode for instant walkthroughs.
4. **Free-Explore "Investigate Any Topic":** Enter any Wikipedia article + year + language to query ClickHouse live, fetch a Tavily report, and generate an Espresso Chart + multilingual `photo: true` X-Ray visual on the fly.

---

## Setup & Installation

**Zero third-party dependencies** — requires only **Python 3.10+** (tested on Python 3.13).

1. **Configure API keys** in `.env` (copy from `.env.example`):
   ```bash
   cp .env.example .env
   ```
   ```env
   ESPRESSO_API_KEY=your_f13_espresso_key
   TAVILY_API_KEY=your_tavily_key
   # Optional: omit to use ClickHouse SQL Playground (sql-clickhouse.clickhouse.com)
   CLICKHOUSE_URL=
   CLICKHOUSE_USER=
   CLICKHOUSE_PASSWORD=
   ```
2. **Prewarm live ClickHouse queries, Tavily reports, and Espresso SVGs / X-Ray PNGs *(Optional — prewarmed assets are included!)*:**
   ```bash
   python3 prewarm.py --languages en,de,ja
   ```
3. **Start the server:**
   ```bash
   python3 server.py
   ```
   Open **http://127.0.0.1:8002** in your browser.
4. **Run automated local tests (11 offline unit & integration tests):**
   ```bash
   python3 -W error::ResourceWarning test_local.py
   ```

---

## HTTP API Endpoints

- `GET /api/health` — Server status, ClickHouse dataset info, and cache counts
- `GET /api/cases` — Case rail summary with unified live ClickHouse spike percentages
- `GET /api/cases/<id>?mode=mystery|explorer` — Case dossier (server-side redacted in Mystery mode)
- `POST /api/cases/<id>/unlock` — Unlock an evidence plate for its listed point cost
- `POST /api/cases/<id>/clue` — Reveal one redacted `<text>` label from an embedded SVG
- `POST /api/cases/<id>/guess` — Submit multiple-choice or free-text guess & update Career Score
- `GET /api/daily-case` / `POST /api/daily-case/{unlock,clue,guess,reset}` — Live **★ Wildcard Anomaly** endpoints
- `POST /api/espresso/relabel` — Dynamically re-label an object drawing in any of Espresso's 55 languages
- `POST /api/explore` — End-to-end Free-Explore pipeline (ClickHouse → Tavily → Espresso)
- `POST /api/progress/reset` — Reset Career Score and all case states for clean demos
