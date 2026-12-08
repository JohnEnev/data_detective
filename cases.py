"""Curated Data Detective case dossiers (spoiler-free Mystery Mode, shuffled opaque choices, full language map, fallback SVGs)."""

from __future__ import annotations

import difflib
import html
import random
import re
import unicodedata
from typing import Any

from clickhouse_client import compute_spike_metrics
from espresso_client import build_bar_chart_prompt, build_line_chart_prompt, build_timeline_prompt

TAVILY_UNLOCK_COST = 150

# Complete Wikipedia edition display names (prevents raw "cs.wikipedia" fallback!)
WIKI_LANG_NAMES: dict[str, str] = {
    "en": "English (en)",
    "de": "German (de)",
    "fr": "French (fr)",
    "es": "Spanish (es)",
    "it": "Italian (it)",
    "ja": "Japanese (ja)",
    "ko": "Korean (ko)",
    "zh": "Chinese (zh)",
    "ar": "Arabic (ar)",
    "hi": "Hindi (hi)",
    "pt": "Portuguese (pt)",
    "pl": "Polish (pl)",
    "tr": "Turkish (tr)",
    "uk": "Ukrainian (uk)",
    "nl": "Dutch (nl)",
    "sv": "Swedish (sv)",
    "ru": "Russian (ru)",
    "cs": "Czech (cs)",
    "vi": "Vietnamese (vi)",
    "he": "Hebrew (he)",
    "fi": "Finnish (fi)",
    "no": "Norwegian (no)",
    "da": "Danish (da)",
    "hu": "Hungarian (hu)",
    "ro": "Romanian (ro)",
    "id": "Indonesian (id)",
    "ca": "Catalan (ca)",
    "fa": "Persian (fa)",
    "el": "Greek (el)",
    "th": "Thai (th)",
    "sr": "Serbian (sr)",
    "bg": "Bulgarian (bg)",
    "sk": "Slovak (sk)",
    "hr": "Croatian (hr)",
    "lt": "Lithuanian (lt)",
    "sl": "Slovenian (sl)",
    "et": "Estonian (et)",
    "lv": "Latvian (lv)",
    "ms": "Malay (ms)",
    "bn": "Bengali (bn)",
    "ta": "Tamil (ta)",
}

# Initial target slot index (0=A, 1=B, 2=C, 3=D) when shuffle_seed == 0 so Cases 1-4 spread across B, C, D, A!
INITIAL_CORRECT_SLOT: dict[str, int] = {
    "case-001": 1,  # B
    "case-002": 2,  # C
    "case-003": 3,  # D
    "case-004": 0,  # A
    "case-daily": 2,  # C
}

MULTILINGUAL_FALLBACK_LABELS: dict[str, dict[str, list[str]]] = {
    "the Brandenburg Gate": {
        "en": ["Quadriga Chariot", "Winged Victoria", "Doric Columns", "Attic Relief", "Central Passageway", "Sandstone Pediment"],
        "de": ["Quadriga-Streitwagen", "Siegesgöttin Viktoria", "Dorische Säulen", "Attika-Relief", "Mitteldurchgang", "Sandstein-Giebel"],
        "fr": ["Quadrige", "Victoire ailée", "Colonnes doriques", "Relief de l'attique", "Passage central", "Fronton en grès"],
        "es": ["Cuadriga", "Victoria alada", "Columnas dóricas", "Relieve del ático", "Paso central", "Frontón de arenisca"],
        "it": ["Quadriga", "Vittoria alata", "Colonne doriche", "Rilievo dell'attico", "Passaggio centrale", "Frontone in arenaria"],
        "ja": ["クアドリガ戦車", "勝利の女神", "ドーリア式円柱", "アッティカ浮彫", "中央通路", "砂岩ペディメント"],
        "ko": ["콰드리가 전차", "승리의 여신", "도리아식 기둥", "아티카 부조", "중앙 통로", "사암 박공"],
        "zh-Hans": ["四马战车", "胜利女神", "多立克柱", "阁楼浮雕", "中央通道", "砂岩山花"],
        "ar": ["عربة الكوادريجا", "تمثال النصر", "أعمدة دورية", "نقش بارز", "الممر المركزي", "واجهة حجرية"],
        "hi": ["क्वाड्रिगा रथ", "विजय देवी", "डोरिक स्तंभ", "शीर्ष नक्काशी", "केंद्रीय मार्ग", "बलुआ पत्थर शिखर"],
        "pt-BR": ["Quadriga", "Vitória Alada", "Colunas Dóricas", "Relevo do Ático", "Passagem Central", "Frontão de Arenito"],
        "pl": ["Kwadryga", "Skrzydlata Wiktoria", "Kolumny doryckie", "Płaskorzeźba attyki", "Główne przejście", "Fronton z piaskowca"],
        "tr": ["Kuadriga Arabası", "Zafer Tanrıçası", "Dor Sütunları", "Çatı Kabartması", "Merkez Geçit", "Kumtaşı Alınlık"],
        "uk": ["Квадрига", "Богиня Перемоги", "Доричні колони", "Рельєф аттика", "Центральний прохід", "Фронтон із пісковику"],
    },
    "an espresso machine": {
        "en": ["Portafilter Handle", "Group Head", "Steam Wand", "Pressure Gauge", "Cup Warmer Tray", "Drip Tray"],
        "de": ["Siebträgergriff", "Brühgruppe", "Dampflanze", "Manometer", "Tassenwärmer", "Abtropfschale"],
        "fr": ["Porte-filtre", "Groupe d'extraction", "Buse vapeur", "Manomètre", "Chauffe-tasses", "Bac d'égouttage"],
        "es": ["Portafiltro", "Grupo de erogación", "Lanza de vapor", "Manómetro", "Calientatazas", "Bandeja de goteo"],
        "it": ["Portafiltro", "Gruppo erogatore", "Lancia vapore", "Manometro", "Scaldatazze", "Vaschetta raccogligocce"],
        "ja": ["ポルタフィルター", "グループヘッド", "スチームワンド", "圧力計", "カップウォーマー", "ドリップトレイ"],
        "ko": ["포터필터", "그룹 헤드", "스팀 완드", "압력계", "컵 워머", "드립 트레이"],
        "zh-Hans": ["冲煮手柄", "冲煮头", "蒸汽棒", "压力表", "温杯区", "接水盘"],
        "ar": ["مقبض البورتافلتر", "رأس الاستخلاص", "عصا البخار", "مقياس الضغط", "سخان الأكواب", "صينية التنقيط"],
        "hi": ["पोर्टाफ़िल्टर", "ग्रुप हेड", "स्टीम वैंड", "प्रेशर गेज", "कप वार्मर", "ड्रिप ट्रे"],
        "pt-BR": ["Porta-filtro", "Grupo de Extração", "Bico de Vapor", "Manômetro", "Aquecedor de Xícaras", "Bandeja Coletora"],
        "pl": ["Kolba ekspresu", "Grupa zaparzająca", "Dysza pary", "Manometr", "Podgrzewacz filiżanek", "Tacka ociekowa"],
        "tr": ["Portafiltre", "Grup Başlığı", "Buhar Çubuğu", "Basınç Göstergesi", "Fincan Isıtıcı", "Damlama Tepsisi"],
        "uk": ["Портафільтр", "Варильна група", "Парова трубка", "Манометр", "Підігрів чашок", "Піддон для крапель"],
    },
}


CASES: list[dict[str, Any]] = [
    {
        "id": "case-001",
        "number": "001",
        "title": "Operation Mediterranean Plume",
        "codename": "CASE FILE // MED-2023-08",
        "difficulty": "Field Agent",
        "category": "Earth & Geological Events",
        "location_hint": "Southern Europe · Volcanic Arc",
        "era_hint": "August 2023",
        "briefing": (
            "In mid-August 2023, English Wikipedia traffic for a major Mediterranean geological site surged "
            "more than tenfold above its summer baseline as dark particulate fallout disrupted regional aviation. "
            "Start with the free Attention Curve, then strategically unlock the Language Mix, Geo Map, Timeline, "
            "or X-Ray Diagram to narrow down which Mediterranean site triggered the spike."
        ),
        "wiki_path": "Mount_Etna",
        "fallback_wiki_paths": [],
        "lang_paths": ["Mount_Etna", "Etna", "Ätna"],
        "window_start": "2023-08-01",
        "window_end": "2023-08-25",
        "spike_date": "2023-08-14",
        "answer_label": "Mount Etna",
        "accepted_answers": ["mount etna", "etna", "mt etna", "mt. etna", "mount etna eruption"],
        "choices": [
            {"key": "etna", "label": "Mount Etna — Explosive eruption & regional airport disruption", "correct": True},
            {"key": "stromboli", "label": "Stromboli — Pyroclastic flow & coastal tsunami alert", "correct": False},
            {"key": "vesuvius", "label": "Mount Vesuvius — Bay of Naples seismic swarm", "correct": False},
            {"key": "santorini", "label": "Santorini Caldera — Aegean submarine tremor & ash advisory", "correct": False},
        ],
        "redact_keywords": [
            "Etna", "Sicily", "Catania", "Mount Etna", "Italy", "Palermo",
            "Messina", "Stratovolcano", "Southeast Crater", "Fontanarossa",
        ],
        "tavily_query": "Mount Etna eruption August 14 2023 Catania airport flights suspended",
        "explanation": (
            "Mount Etna's Southeast Crater erupted late on August 13–14, 2023, sending lava fountains and volcanic "
            "ash clouds over eastern Sicily. Catania–Fontanarossa Airport suspended all flights during peak August "
            "holiday travel, driving an 11.7× spike on English Wikipedia (16,072 daily views) and an even sharper surge on Italian Wikipedia."
        ),
        "fallback_daily_series": [
            {"day": "2023-08-01", "views": 1290},
            {"day": "2023-08-02", "views": 1310},
            {"day": "2023-08-03", "views": 1245},
            {"day": "2023-08-04", "views": 1280},
            {"day": "2023-08-05", "views": 1340},
            {"day": "2023-08-06", "views": 1390},
            {"day": "2023-08-07", "views": 1320},
            {"day": "2023-08-08", "views": 1365},
            {"day": "2023-08-09", "views": 1380},
            {"day": "2023-08-10", "views": 1410},
            {"day": "2023-08-11", "views": 1395},
            {"day": "2023-08-12", "views": 1450},
            {"day": "2023-08-13", "views": 2180},
            {"day": "2023-08-14", "views": 16072},
            {"day": "2023-08-15", "views": 9840},
            {"day": "2023-08-16", "views": 4620},
            {"day": "2023-08-17", "views": 2910},
            {"day": "2023-08-18", "views": 2190},
            {"day": "2023-08-19", "views": 1890},
            {"day": "2023-08-20", "views": 1720},
            {"day": "2023-08-21", "views": 1540},
            {"day": "2023-08-22", "views": 1460},
            {"day": "2023-08-23", "views": 1410},
            {"day": "2023-08-24", "views": 1375},
        ],
        "fallback_lang_breakdown": [
            {"project": "en", "views": 28092},
            {"project": "it", "views": 21450},
            {"project": "de", "views": 9840},
            {"project": "fr", "views": 7120},
            {"project": "es", "views": 5410},
            {"project": "cs", "views": 3290},
        ],
        "fallback_tavily": {
            "answer": (
                "On August 14, 2023, Europe's most active volcano, Mount Etna in Sicily, erupted with lava fountains "
                "and a dense ash plume from its Southeast Crater. Volcanic ashfall forced Catania Airport to suspend "
                "all flights during the peak Ferragosto summer travel week."
            ),
            "results": [
                {
                    "title": "Mount Etna eruption shuts down Sicily's Catania Airport",
                    "url": "https://www.reuters.com/world/europe/mount-etna-eruption-forces-closure-sicilys-catania-airport-2023-08-14/",
                    "content": "Catania Airport suspended operations until evening after Mount Etna spewed ash over eastern Sicily overnight.",
                },
                {
                    "title": "INGV Observatory: Southeast Crater Paroxysm — August 13–14, 2023",
                    "url": "https://www.ct.ingv.it/",
                    "content": "Strombolian activity escalated into lava fountaining at 3,300m elevation with southeastward ash dispersion.",
                },
                {
                    "title": "Mount Etna — Wikipedia",
                    "url": "https://en.wikipedia.org/wiki/Mount_Etna",
                    "content": "Mount Etna is an active stratovolcano on the east coast of Sicily, Italy, between Messina and Catania.",
                },
            ],
        },
        "assets": [
            {
                "id": "chart",
                "tab_label": "Attention Curve",
                "kind": "chart",
                "chart_mode": "line",
                "unlock_cost": 0,
                "title": "en.wikipedia Daily Views — Case 001 (Aug 2023)",
                "solved_title": "en.wikipedia Daily Views — Mount Etna (Aug 2023)",
                "slug": "case001_chart_v2",
                "photo": False,
                "labels": False,
                "multilingual": False,
            },
            {
                "id": "lang_mix",
                "tab_label": "Language Mix",
                "kind": "lang_chart",
                "chart_mode": "bar",
                "unlock_cost": 60,
                "title": "3-Day Peak Window Views Across 8 Wikipedia Editions",
                "solved_title": "3-Day Peak Window Views by Language — Mount Etna",
                "slug": "case001_lang_mix",
                "photo": False,
                "labels": False,
                "multilingual": False,
            },
            {
                "id": "map",
                "tab_label": "Geo Map",
                "kind": "map",
                "unlock_cost": 100,
                "title": "Geographic Pinpoint — Regional Sector Map",
                "solved_title": "Geographic Pinpoint — Southern Italy & Sicily",
                "prompt": "map of southern Italy and Sicily with Palermo, Messina, Catania and Mount Etna marked",
                "slug": "case001_map_v2",
                "photo": False,
                "labels": False,
                "multilingual": False,
                "fallback_pins": [
                    ("Naples", 435, 190),
                    ("Palermo", 345, 455),
                    ("Messina", 615, 420),
                    ("Mount Etna", 580, 495),
                    ("Catania", 605, 555),
                ],
            },
            {
                "id": "timeline",
                "tab_label": "Event Timeline",
                "kind": "timeline",
                "unlock_cost": 125,
                "title": "Chronological Dispatch — August 2023 Sequence",
                "solved_title": "Timeline of the August 2023 Mount Etna Eruption",
                "slug": "case001_timeline",
                "photo": False,
                "labels": False,
                "multilingual": False,
                "timeline_events": [
                    ("Aug 13, 18:00", "Seismic tremors rise beneath Southeast Crater"),
                    ("Aug 13, 23:30", "Lava fountains reach 400m above summit vent"),
                    ("Aug 14, 04:00", "Volcanic ash blankets Catania streets & roofs"),
                    ("Aug 14, 06:30", "Catania Airport suspends all flights"),
                    ("Aug 15, 09:00", "Runways cleared & Wikipedia surge subsides"),
                ],
            },
            {
                "id": "xray",
                "tab_label": "X-Ray Visual",
                "kind": "diagram",
                "unlock_cost": 125,
                "title": "X-Ray Anatomy Plate — Geological Cross-Section",
                "solved_title": "X-Ray Anatomy — Cross-Section of a Volcano",
                "prompt": "cross-section of a volcano",
                "slug": "case001_xray",
                "photo": True,
                "labels": False,
                "multilingual": False,
                "fallback_parts": [
                    "Ash Cloud Plume",
                    "Crater Vent",
                    "Lava Flow",
                    "Secondary Cone",
                    "Magma Conduit",
                    "Magma Chamber",
                ],
            },
        ],
    },
    {
        "id": "case-002",
        "number": "002",
        "title": "Operation Noon Shadow",
        "codename": "CASE FILE // ASTRO-2024-04",
        "difficulty": "Senior Analyst",
        "category": "Astronomy & Sky Events",
        "location_hint": "Continental Corridor · Sky Anomaly",
        "era_hint": "Spring 2024",
        "briefing": (
            "In spring 2024, Wikipedia recorded one of the sharpest single-day sky-watching spikes of the decade "
            "as tens of millions stepped outdoors simultaneously across multiple countries. Compare the Attention Curve, "
            "Language Mix, Path Map, Timeline, and X-Ray Astronomy plate to determine which celestial event occurred."
        ),
        "wiki_path": "Solar_eclipse_of_April_8,_2024",
        "fallback_wiki_paths": ["Solar_eclipse"],
        "lang_paths": [
            "Solar_eclipse_of_April_8,_2024",
            "Solar_eclipse",
            "Eclipse_solar_del_8_de_abril_de_2024",
            "Éclipse_solaire_du_8_avril_2024",
        ],
        "window_start": "2024-03-28",
        "window_end": "2024-04-18",
        "spike_date": "2024-04-08",
        "answer_label": "Total Solar Eclipse of April 8, 2024",
        "accepted_answers": [
            "solar eclipse",
            "solar eclipse of april 8 2024",
            "solar eclipse of april 8, 2024",
            "total solar eclipse",
            "great north american eclipse",
            "april 2024 eclipse",
            "eclipse",
        ],
        "choices": [
            {"key": "eclipse2024", "label": "Total Solar Eclipse of April 8, 2024 — Continental path of totality", "correct": True},
            {"key": "aurora2024", "label": "May 2024 G5 Geomagnetic Storm — Mid-latitude Aurora Borealis", "correct": False},
            {"key": "perseids", "label": "Perseid Meteor Shower — Peak zenithal meteor outburst", "correct": False},
            {"key": "annular2023", "label": "October 2023 Annular Solar Eclipse — Ring of Fire transit", "correct": False},
        ],
        "redact_keywords": [
            "Solar Eclipse", "Eclipse", "Totality", "April 8", "Mazatlán",
            "Moon", "Mexico", "United States", "Canada", "Dallas", "Niagara",
        ],
        "tavily_query": "April 8 2024 total solar eclipse North America path of totality Mexico US Canada",
        "explanation": (
            "On April 8, 2024, a total solar eclipse swept diagonally across Mexico, 15 US states, and eastern Canada. "
            "With over 31 million people living inside the path of totality, English, Spanish, and French Wikipedia "
            "articles surged simultaneously."
        ),
        "fallback_daily_series": [
            {"day": "2024-03-28", "views": 42100},
            {"day": "2024-03-29", "views": 46800},
            {"day": "2024-03-30", "views": 51200},
            {"day": "2024-03-31", "views": 58400},
            {"day": "2024-04-01", "views": 84500},
            {"day": "2024-04-02", "views": 96200},
            {"day": "2024-04-03", "views": 118400},
            {"day": "2024-04-04", "views": 146800},
            {"day": "2024-04-05", "views": 212400},
            {"day": "2024-04-06", "views": 284900},
            {"day": "2024-04-07", "views": 498200},
            {"day": "2024-04-08", "views": 2145600},
            {"day": "2024-04-09", "views": 618400},
            {"day": "2024-04-10", "views": 194200},
            {"day": "2024-04-11", "views": 98400},
            {"day": "2024-04-12", "views": 64100},
            {"day": "2024-04-13", "views": 47800},
            {"day": "2024-04-14", "views": 38900},
            {"day": "2024-04-15", "views": 31200},
            {"day": "2024-04-16", "views": 26400},
            {"day": "2024-04-17", "views": 22900},
        ],
        "fallback_lang_breakdown": [
            {"project": "en", "views": 3262200},
            {"project": "es", "views": 482400},
            {"project": "fr", "views": 218100},
            {"project": "de", "views": 82800},
            {"project": "ja", "views": 44200},
            {"project": "pt", "views": 31900},
        ],
        "fallback_tavily": {
            "answer": (
                "The April 8, 2024 total solar eclipse crossed North America from Mazatlán, Mexico through Texas, "
                "the US Midwest, Niagara Falls, and Atlantic Canada, delivering up to 4 minutes 28 seconds of midday darkness."
            ),
            "results": [
                {
                    "title": "NASA 2024 Total Solar Eclipse Overview & Path",
                    "url": "https://science.nasa.gov/eclipses/future-eclipses/eclipse-2024/",
                    "content": "The path of totality entered North America on Mexico's Pacific coast and exited over Newfoundland.",
                },
                {
                    "title": "Solar eclipse of April 8, 2024 — Wikipedia",
                    "url": "https://en.wikipedia.org/wiki/Solar_eclipse_of_April_8,_2024",
                    "content": "Known as the Great North American Eclipse, it was the first total solar eclipse visible in Canada since 1979.",
                },
            ],
        },
        "assets": [
            {
                "id": "chart",
                "tab_label": "Attention Curve",
                "kind": "chart",
                "chart_mode": "line",
                "unlock_cost": 0,
                "title": "en.wikipedia Daily Views — Case 002 (Spring 2024)",
                "solved_title": "en.wikipedia Daily Views — Solar Eclipse (Apr 2024)",
                "slug": "case002_chart_v2",
                "photo": False,
                "labels": False,
                "multilingual": False,
            },
            {
                "id": "lang_mix",
                "tab_label": "Language Mix",
                "kind": "lang_chart",
                "chart_mode": "bar",
                "unlock_cost": 60,
                "title": "3-Day Peak Window Views Across 8 Wikipedia Editions",
                "solved_title": "3-Day Peak Window Views by Language — April 2024 Eclipse",
                "slug": "case002_lang_mix",
                "photo": False,
                "labels": False,
                "multilingual": False,
            },
            {
                "id": "map",
                "tab_label": "Geo Map",
                "kind": "map",
                "unlock_cost": 100,
                "title": "Geographic Pinpoint — Continental Visibility Zone",
                "solved_title": "Continental Corridor — Mexico, United States & Canada",
                "prompt": "map of North America with Mexico, United States and Canada highlighted",
                "slug": "case002_map",
                "photo": False,
                "labels": False,
                "multilingual": False,
                "fallback_pins": [
                    ("Mazatlán, Mexico", 295, 515),
                    ("Dallas, United States", 440, 410),
                    ("Indianapolis", 555, 340),
                    ("Niagara Falls", 640, 295),
                    ("Newfoundland, Canada", 805, 225),
                ],
            },
            {
                "id": "timeline",
                "tab_label": "Event Timeline",
                "kind": "timeline",
                "unlock_cost": 125,
                "title": "Chronological Dispatch — April 8 Transit Sequence",
                "solved_title": "Timeline of the April 8, 2024 Eclipse Path",
                "slug": "case002_timeline",
                "photo": False,
                "labels": False,
                "multilingual": False,
                "timeline_events": [
                    ("18:07 UTC", "Totality hits Mazatlán, Mexico (4m 20s)"),
                    ("18:40 UTC", "Umbra crosses Dallas & central Texas"),
                    ("19:18 UTC", "Niagara Falls & Lake Erie go dark"),
                    ("19:26 UTC", "Montreal experiences midday totality"),
                    ("19:46 UTC", "Shadow exits Atlantic coast at Newfoundland"),
                ],
            },
            {
                "id": "xray",
                "tab_label": "X-Ray Visual",
                "kind": "diagram",
                "unlock_cost": 125,
                "title": "X-Ray Astronomy Plate — Orbital Geometry",
                "solved_title": "X-Ray Astronomy — The Phases of the Moon",
                "prompt": "the phases of the Moon",
                "slug": "case002_xray",
                "photo": True,
                "labels": False,
                "multilingual": False,
                "fallback_parts": [
                    "New Moon (Alignment)",
                    "Waxing Crescent",
                    "First Quarter",
                    "Full Moon",
                    "Third Quarter",
                    "Earth Umbra Shadow",
                ],
            },
        ],
    },
    {
        "id": "case-003",
        "number": "003",
        "title": "Operation Stone Arch",
        "codename": "CASE FILE // CIVIC-2024-07",
        "difficulty": "Special Investigator",
        "category": "Architecture & Global Events",
        "location_hint": "European Capital · Historic Monument",
        "era_hint": "June – July 2024",
        "briefing": (
            "Across June and July 2024, global television broadcasts repeatedly framed a storied European "
            "stone monument turned into the centerpiece of a massive international summer event. Check the "
            "free Attention Curve, unlock the Language Mix to spot which European audience spiked hardest, "
            "then inspect the City Map and 55-language X-Ray drawing."
        ),
        "wiki_path": "Brandenburg_Gate",
        "fallback_wiki_paths": [],
        "lang_paths": [
            "Brandenburg_Gate",
            "Brandenburger_Tor",
            "Porte_de_Brandebourg",
            "Puerta_de_Brandeburgo",
            "ブランデンブルク門",
        ],
        "window_start": "2024-06-10",
        "window_end": "2024-07-20",
        "spike_date": "2024-07-14",
        "answer_label": "Brandenburg Gate",
        "accepted_answers": [
            "brandenburg gate",
            "brandenburger tor",
            "the brandenburg gate",
            "berlin brandenburg gate",
        ],
        "choices": [
            {"key": "brandenburg", "label": "Brandenburg Gate — Euro 2024 Fan Zone & Final broadcast", "correct": True},
            {"key": "triomphe", "label": "Arc de Triomphe — Paris 2024 Olympic Games ceremonies", "correct": False},
            {"key": "colosseum", "label": "Colosseum — Rome heritage illumination & summer surge", "correct": False},
            {"key": "towerbridge", "label": "Tower Bridge — London civic river pageant & celebration", "correct": False},
        ],
        "redact_keywords": [
            "Brandenburg", "Brandenburger", "Quadriga", "Berlin", "Gate",
            "Euro 2024", "Alexanderplatz", "Tempelhofer", "Tiergarten",
        ],
        "tavily_query": "Brandenburg Gate Euro 2024 Berlin fan zone July 14 2024 final giant goal",
        "explanation": (
            "During UEFA Euro 2024 (June 14 – July 14, 2024), Berlin transformed Straße des 17. Juni in front of "
            "the Brandenburg Gate into a giant turf-covered Fan Zone crowned by a 63-meter football goal frame, "
            "peaking as Spain defeated England in the Berlin Final on July 14."
        ),
        "fallback_daily_series": [
            {"day": "2024-06-10", "views": 4120},
            {"day": "2024-06-12", "views": 5490},
            {"day": "2024-06-14", "views": 9840},
            {"day": "2024-06-16", "views": 8420},
            {"day": "2024-06-19", "views": 7650},
            {"day": "2024-06-22", "views": 6910},
            {"day": "2024-06-25", "views": 7120},
            {"day": "2024-06-29", "views": 8940},
            {"day": "2024-07-02", "views": 7820},
            {"day": "2024-07-05", "views": 9310},
            {"day": "2024-07-09", "views": 10420},
            {"day": "2024-07-12", "views": 11980},
            {"day": "2024-07-13", "views": 14620},
            {"day": "2024-07-14", "views": 21840},
            {"day": "2024-07-15", "views": 16210},
            {"day": "2024-07-16", "views": 9420},
            {"day": "2024-07-18", "views": 6120},
            {"day": "2024-07-19", "views": 5240},
        ],
        "fallback_lang_breakdown": [
            {"project": "en", "views": 52670},
            {"project": "de", "views": 41450},
            {"project": "es", "views": 18210},
            {"project": "fr", "views": 9920},
            {"project": "it", "views": 6840},
            {"project": "ja", "views": 4190},
        ],
        "fallback_tavily": {
            "answer": (
                "For UEFA Euro 2024, Berlin installed the world's largest football goal frame in front of the "
                "Brandenburg Gate and rolled out 24,000 square meters of green turf along Straße des 17. Juni, "
                "drawing hundreds of thousands of fans through the July 14 final."
            ),
            "results": [
                {
                    "title": "Berlin transforms Brandenburg Gate into giant Euro 2024 Fan Zone",
                    "url": "https://www.dw.com/en/euro-2024-berlin-fan-zone-brandenburg-gate/a-69348210",
                    "content": "A monumental goal frame and public viewing lawn turned Berlin's iconic gate into the visual symbol of Euro 2024.",
                },
                {
                    "title": "Brandenburg Gate — Wikipedia",
                    "url": "https://en.wikipedia.org/wiki/Brandenburg_Gate",
                    "content": "Built 1788–1791 by Carl Gotthard Langhans, topped by Johann Gottfried Schadow's bronze Quadriga.",
                },
            ],
        },
        "assets": [
            {
                "id": "chart",
                "tab_label": "Attention Curve",
                "kind": "chart",
                "chart_mode": "line",
                "unlock_cost": 0,
                "title": "en.wikipedia Daily Views — Case 003 (Summer 2024)",
                "solved_title": "en.wikipedia Daily Views — Brandenburg Gate (Euro 2024)",
                "slug": "case003_chart_v2",
                "photo": False,
                "labels": False,
                "multilingual": False,
            },
            {
                "id": "lang_mix",
                "tab_label": "Language Mix",
                "kind": "lang_chart",
                "chart_mode": "bar",
                "unlock_cost": 60,
                "title": "3-Day Peak Window Views Across 8 Wikipedia Editions",
                "solved_title": "3-Day Peak Window Views by Language — Brandenburg Gate",
                "slug": "case003_lang_mix",
                "photo": False,
                "labels": False,
                "multilingual": False,
            },
            {
                "id": "map",
                "tab_label": "Geo Map",
                "kind": "map",
                "unlock_cost": 100,
                "title": "Geographic Pinpoint — Capital City Sector",
                "solved_title": "City Sector Map — Berlin Landmarks",
                "prompt": "map of Berlin with the Brandenburg Gate, Alexanderplatz and Tempelhofer Feld marked",
                "slug": "case003_map",
                "photo": False,
                "labels": False,
                "multilingual": False,
                "fallback_pins": [
                    ("Tiergarten", 335, 315),
                    ("Brandenburg Gate", 465, 305),
                    ("Alexanderplatz", 650, 275),
                    ("Spree River", 560, 350),
                    ("Tempelhofer Feld", 525, 530),
                ],
            },
            {
                "id": "xray",
                "tab_label": "55-Lang X-Ray",
                "kind": "drawing",
                "unlock_cost": 125,
                "title": "Multilingual X-Ray Drawing — Monument Anatomy",
                "solved_title": "Multilingual X-Ray Drawing — The Brandenburg Gate",
                "prompt": "the Brandenburg Gate",
                "slug": "case003_xray",
                "photo": True,
                "labels": True,
                "language": "en",
                "multilingual": True,
                "fallback_parts": MULTILINGUAL_FALLBACK_LABELS["the Brandenburg Gate"]["en"],
            },
        ],
    },
    {
        "id": "case-004",
        "number": "004",
        "title": "Operation Bitter Alkaloid",
        "codename": "CASE FILE // CHEM-2023-10",
        "difficulty": "Master Sleuth",
        "category": "Biochemistry & Everyday Science",
        "location_hint": "Global · Daily Consumption",
        "era_hint": "Full Year 2023",
        "briefing": (
            "Unlike sudden news spikes, this everyday bioactive compound sustains massive daily readership across "
            "English, German, Spanish, French, and Japanese Wikipedias — peaking around October 1. Inspect the "
            "Attention Curve, then unlock the Language Mix, 55-language Apparatus X-Ray, and Molecular Structure plate."
        ),
        "wiki_path": "Caffeine",
        "fallback_wiki_paths": [],
        "lang_paths": ["Caffeine", "Koffein", "Cafeína", "Caféine", "カフェイン", "Caffeina"],
        "window_start": "2023-01-01",
        "window_end": "2023-12-31",
        "spike_date": "2023-10-01",
        "answer_label": "Caffeine",
        "accepted_answers": ["caffeine", "koffein", "cafeina", "cafeine", "coffee", "espresso", "c8h10n4o2"],
        "choices": [
            {"key": "caffeine", "label": "Caffeine — Central-nervous-system methylxanthine stimulant", "correct": True},
            {"key": "theobromine", "label": "Theobromine — Bitter cacao alkaloid & vasodilator", "correct": False},
            {"key": "capsaicin", "label": "Capsaicin — Chili pepper TRPV1 heat receptor agonist", "correct": False},
            {"key": "melatonin", "label": "Melatonin — Pineal circadian rhythm sleep hormone", "correct": False},
        ],
        "redact_keywords": [
            "Caffeine", "Koffein", "Cafeína", "Caféine", "Espresso",
            "C8H10N4O2", "Coffee", "Portafilter", "Steam",
        ],
        "tavily_query": "Caffeine chemistry espresso extraction International Coffee Day October 1",
        "explanation": (
            "Caffeine (C₈H₁₀N₄O₂) is the world's most widely consumed psychoactive alkaloid — and the fitting star "
            "of an F13 Espresso hackathon! ClickHouse's 649.5B-row wikistat confirms sustained global readership across "
            "English, German, Spanish, French, and Japanese Wikipedias, with peaks around International Coffee Day (Oct 1)."
        ),
        "fallback_daily_series": [
            {"day": "2023-01-15", "views": 6420},
            {"day": "2023-02-15", "views": 6890},
            {"day": "2023-03-15", "views": 7120},
            {"day": "2023-04-15", "views": 6980},
            {"day": "2023-05-15", "views": 7340},
            {"day": "2023-06-15", "views": 7090},
            {"day": "2023-07-15", "views": 6810},
            {"day": "2023-08-15", "views": 7250},
            {"day": "2023-09-15", "views": 7940},
            {"day": "2023-10-01", "views": 11840},
            {"day": "2023-10-15", "views": 7820},
            {"day": "2023-11-15", "views": 7490},
            {"day": "2023-12-15", "views": 7110},
        ],
        "fallback_lang_breakdown": [
            {"project": "en", "views": 27420},
            {"project": "de", "views": 7920},
            {"project": "es", "views": 6410},
            {"project": "fr", "views": 4890},
            {"project": "ja", "views": 4120},
            {"project": "it", "views": 2980},
        ],
        "fallback_tavily": {
            "answer": (
                "Caffeine (1,3,7-trimethylxanthine, C8H10N4O2) blocks adenosine receptors in the brain, promoting "
                "alertness. Under 9 bars of pressure in an espresso machine, hot water extracts aromatic oils and "
                "caffeine in roughly 25 to 30 seconds."
            ),
            "results": [
                {
                    "title": "Caffeine — Wikipedia",
                    "url": "https://en.wikipedia.org/wiki/Caffeine",
                    "content": "Caffeine is a central nervous system stimulant of the methylxanthine class.",
                },
                {
                    "title": "The Science of Espresso Extraction",
                    "url": "https://www.compoundchem.com/2014/01/30/why-is-coffee-bitter-the-chemistry-of-coffee/",
                    "content": "Temperature, grind size, and 9-bar pressure govern how caffeine and chlorogenic acids dissolve into crema.",
                },
            ],
        },
        "assets": [
            {
                "id": "chart",
                "tab_label": "Attention Curve",
                "kind": "chart",
                "chart_mode": "line",
                "unlock_cost": 0,
                "title": "en.wikipedia Daily Views — Case 004 (2023)",
                "solved_title": "en.wikipedia Daily Views — Caffeine (2023)",
                "slug": "case004_daily_v2",
                "photo": False,
                "labels": False,
                "multilingual": False,
            },
            {
                "id": "lang_mix",
                "tab_label": "Language Mix",
                "kind": "chart",
                "chart_mode": "bar",
                "unlock_cost": 60,
                "title": "3-Day Peak Window Views Across 8 Wikipedia Editions",
                "solved_title": "3-Day Peak Window Views by Language — Caffeine",
                "slug": "case004_chart_v2",
                "photo": False,
                "labels": False,
                "multilingual": False,
            },
            {
                "id": "xray",
                "tab_label": "55-Lang X-Ray",
                "kind": "drawing",
                "unlock_cost": 125,
                "title": "Multilingual X-Ray Drawing — Extraction Apparatus",
                "solved_title": "Multilingual X-Ray Drawing — An Espresso Machine",
                "prompt": "an espresso machine",
                "slug": "case004_xray",
                "photo": True,
                "labels": True,
                "language": "en",
                "multilingual": True,
                "fallback_parts": MULTILINGUAL_FALLBACK_LABELS["an espresso machine"]["en"],
            },
            {
                "id": "diagram",
                "tab_label": "Molecule X-Ray",
                "kind": "diagram",
                "unlock_cost": 125,
                "title": "Textbook X-Ray Diagram — Molecular Structure",
                "solved_title": "Textbook X-Ray Diagram — Caffeine Molecule Structure",
                "prompt": "the structure of a caffeine molecule",
                "slug": "case004_diagram",
                "photo": True,
                "labels": False,
                "multilingual": False,
                "fallback_parts": [
                    "Methyl Group (CH3)",
                    "Purine Ring Core",
                    "Carbonyl Oxygen (=O)",
                    "Nitrogen Atom (N)",
                    "Imidazole Ring",
                    "Formula: C8H10N4O2",
                ],
            },
        ],
    },
]

CASES_BY_ID: dict[str, dict[str, Any]] = {c["id"]: c for c in CASES}


def build_shuffled_choices(
    case_id: str,
    raw_choices: list[dict[str, Any]],
    shuffle_seed: int = 0,
) -> tuple[list[dict[str, str]], str]:
    """
    Deterministically shuffle choices and assign opaque IDs ('choice-1'..'choice-4')
    + display letters ('A'..'D'). For shuffle_seed == 0, distributes correct answers
    across B, C, D, A across Cases 1-4 so the answer is NEVER always A!
    Returns (public_choices, correct_opaque_id).
    """
    correct_item = next((c for c in raw_choices if c.get("correct")), raw_choices[0])
    decoys = [c for c in raw_choices if c is not correct_item]

    rng = random.Random(f"dd-shuffle:{case_id}:{shuffle_seed}")
    rng.shuffle(decoys)

    if shuffle_seed == 0 and case_id in INITIAL_CORRECT_SLOT:
        target_slot = INITIAL_CORRECT_SLOT[case_id] % len(raw_choices)
    else:
        target_slot = rng.randrange(len(raw_choices))

    ordered = list(decoys)
    ordered.insert(target_slot, correct_item)

    letters = ["A", "B", "C", "D"]
    public_choices: list[dict[str, str]] = []
    correct_id = "choice-1"
    for idx, item in enumerate(ordered):
        opaque_id = f"choice-{idx + 1}"
        if item is correct_item:
            correct_id = opaque_id
        public_choices.append(
            {
                "id": opaque_id,
                "letter": letters[idx] if idx < len(letters) else str(idx + 1),
                "label": item["label"],
            }
        )
    return public_choices, correct_id


def get_asset_prompt(
    case: dict[str, Any],
    asset: dict[str, Any],
    daily_series: list[dict[str, Any]],
    lang_breakdown: list[dict[str, Any]],
) -> str:
    """Compute the exact Espresso prompt for a case asset grounded in real ClickHouse data."""
    if asset["kind"] in ("chart", "lang_chart"):
        if asset.get("chart_mode") == "bar":
            return build_bar_chart_prompt(
                asset["title"],
                lang_breakdown,
                label_key="project",
                value_key="views",
                unit="3-day peak window views across 8 Wikipedia editions",
            )
        return build_line_chart_prompt(asset["title"], daily_series, y_label="en.wikipedia daily views")
    if asset["kind"] == "timeline":
        return build_timeline_prompt(asset["title"], asset.get("timeline_events", []))
    return asset["prompt"]


def normalize_guess(text: str) -> str:
    """Lowercase, strip accents/punctuation and collapse whitespace for answer matching."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()
    return " ".join(re.sub(r"[^a-z0-9\s]", " ", ascii_only).split())


def _choice_aliases(case: dict[str, Any], choice: dict[str, Any]) -> set[str]:
    subject = str(choice.get("label", "")).split(" — ")[0]
    aliases = {normalize_guess(subject)}
    aliases.update(normalize_guess(a) for a in choice.get("aliases", []))
    if choice.get("correct"):
        aliases.update(normalize_guess(a) for a in case.get("accepted_answers", []))
    return {a for a in aliases if a}


FUZZY_THRESHOLD = 0.82
MAX_GUESS_LEN = 80


def match_guess_to_choices(case: dict[str, Any], guess_text: str) -> set[int]:
    """Indexes of raw choices whose aliases the guess matches exactly or by close fuzzy ratio."""
    cleaned = normalize_guess(guess_text)
    hits: set[int] = set()
    if not cleaned:
        return hits
    for idx, choice in enumerate(case.get("choices") or case.get("raw_choices") or []):
        for alias in _choice_aliases(case, choice):
            if cleaned == alias or difflib.SequenceMatcher(None, cleaned, alias).ratio() >= FUZZY_THRESHOLD:
                hits.add(idx)
                break
    return hits


def evaluate_guess(
    case: dict[str, Any],
    guess_text: str = "",
    choice_id: str | None = None,
    *,
    correct_choice_id: str | None = None,
    public_choices: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """
    Evaluate a multiple-choice pick (opaque choice-N or letter A-D) or a typed guess.

    Typed guesses must name exactly one suspect: they are normalized and compared against
    each choice's subject (plus the case's accepted aliases for the correct one) by exact
    match or a high fuzzy ratio. A guess that matches several choices, or is too long, is
    rejected without counting as an attempt ("counted": False), so typing every candidate
    at once never wins.
    """
    if choice_id:
        submitted = str(choice_id).strip().lower()
        target_id = (correct_choice_id or "choice-1").lower()
        if public_choices and len(submitted) == 1 and submitted in ("a", "b", "c", "d"):
            submitted = next((c["id"].lower() for c in public_choices if c["letter"].lower() == submitted), submitted)
        valid_ids = {c["id"].lower() for c in public_choices} if public_choices else None
        if valid_ids is not None and submitted not in valid_ids:
            return {"correct": False, "counted": False, "method": "choice", "confidence": 0.0,
                    "feedback": "Unknown choice."}
        correct = submitted == target_id
        return {
            "correct": correct,
            "counted": True,
            "method": "choice",
            "confidence": 1.0 if correct else 0.0,
            "feedback": (
                f"Case cracked! Confirmed subject: {case['answer_label']}."
                if correct
                else "Not quite — unlock another evidence plate or peel back a redacted <text> clue and try again."
            ),
        }

    cleaned = normalize_guess(guess_text)
    if not cleaned:
        return {"correct": False, "counted": False, "method": "text", "confidence": 0.0,
                "feedback": "Enter a suspect name or select one of the four hypotheses."}
    if len(cleaned) > MAX_GUESS_LEN:
        return {"correct": False, "counted": False, "method": "rejected", "confidence": 0.0,
                "feedback": "Keep it short: name a single suspect."}

    raw_choices = case.get("choices") or case.get("raw_choices") or []
    hits = match_guess_to_choices(case, guess_text)
    if len(hits) > 1:
        return {"correct": False, "counted": False, "method": "ambiguous", "confidence": 0.0,
                "feedback": "That matches more than one suspect. Name exactly one."}
    correct_idx = next((i for i, c in enumerate(raw_choices) if c.get("correct")), -1)
    if hits == {correct_idx}:
        return {"correct": True, "counted": True, "method": "text", "confidence": 1.0,
                "feedback": f"Spot-on deduction! Confirmed subject: {case['answer_label']}."}
    return {
        "correct": False,
        "counted": True,
        "method": "text",
        "confidence": 0.0,
        "feedback": "Cold lead — try unlocking another evidence plate to narrow the suspects.",
    }


# ---------------------------------------------------------------------------
# Crisp Archival Fallback & ClickHouse-Direct SVG Generators
# ---------------------------------------------------------------------------

def render_fallback_line_chart(
    title: str,
    series: list[dict[str, Any]],
    subtitle: str = "ClickHouse wiki.wikistat · en.wikipedia daily views",
) -> str:
    pts = series or [{"day": "2023-08-01", "views": 1000}, {"day": "2023-08-14", "views": 16072}]
    metrics = compute_spike_metrics(pts)
    max_v = max((int(r.get("views", 0)) for r in pts), default=1) or 1

    left, right, top, bottom = 110, 940, 125, 560
    width = right - left
    height = bottom - top

    coords = []
    n = len(pts)
    for i, row in enumerate(pts):
        x = left + (width * i / max(n - 1, 1))
        y = bottom - (height * (int(row.get("views", 0)) / max_v))
        coords.append((x, y, row))

    poly_pts = " ".join(f"{x:.1f},{y:.1f}" for x, y, _ in coords)
    area_pts = f"{left},{bottom} {poly_pts} {right},{bottom}"

    peak_x, peak_y, peak_row = max(coords, key=lambda c: int(c[2].get("views", 0)))

    grid_lines = []
    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        gy = bottom - height * frac
        val = int(round(max_v * frac))
        grid_lines.append(
            f'<line x1="{left}" y1="{gy:.1f}" x2="{right}" y2="{gy:.1f}" stroke="#d8cdb8" stroke-dasharray="4 4" stroke-width="1"/>'
            f'<text x="{left - 14}" y="{gy + 5:.1f}" text-anchor="end" font-family="monospace" font-size="14" fill="#5e5446">{val:,}</text>'
        )

    step = max(1, n // 6)
    x_labels = []
    for idx in range(0, n, step):
        x, _, row = coords[idx]
        lbl = str(row.get("day", ""))[5:]
        x_labels.append(
            f'<text x="{x:.1f}" y="{bottom + 32}" text-anchor="middle" font-family="monospace" font-size="14" fill="#5e5446">{html.escape(lbl)}</text>'
        )

    peak_day_short = str(peak_row.get("day", ""))
    peak_views_str = f"{int(peak_row.get('views', 0)):,} en.wiki views"
    callout_x = min(max(peak_x, 220), 760)
    callout_y = max(peak_y - 44, 145)

    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 688" width="1024" height="688" preserveAspectRatio="xMidYMid meet">
  <rect width="1024" height="688" fill="#fbf7ee" data-role="background"/>
  <rect x="24" y="24" width="976" height="640" rx="12" fill="#fffdf8" stroke="#d9ceb8" stroke-width="2"/>
  <text x="64" y="72" font-family="Georgia, serif" font-size="25" font-weight="bold" fill="#181c22">{html.escape(title)}</text>
  <text x="64" y="98" font-family="monospace" font-size="13" fill="#6f6556">{html.escape(subtitle)} · Peak {metrics['spike_multiplier']}× (+{metrics['spike_pct']:,}%)</text>
  {''.join(grid_lines)}
  <polygon points="{area_pts}" fill="#b9322c" fill-opacity="0.12"/>
  <polyline points="{poly_pts}" fill="none" stroke="#b9322c" stroke-width="4" stroke-linejoin="round" stroke-linecap="round"/>
  <circle cx="{peak_x:.1f}" cy="{peak_y:.1f}" r="9" fill="#b9322c" stroke="#fffdf8" stroke-width="3"/>
  <line x1="{peak_x:.1f}" y1="{peak_y:.1f}" x2="{callout_x:.1f}" y2="{callout_y + 18:.1f}" stroke="#181c22" stroke-width="1.5" stroke-dasharray="3 3"/>
  <rect x="{callout_x - 116:.1f}" y="{callout_y - 24:.1f}" width="232" height="46" rx="8" fill="#181c22"/>
  <text x="{callout_x:.1f}" y="{callout_y - 5:.1f}" text-anchor="middle" font-family="monospace" font-size="13" font-weight="bold" fill="#f7d794">PEAK {html.escape(peak_day_short)}</text>
  <text x="{callout_x:.1f}" y="{callout_y + 14:.1f}" text-anchor="middle" font-family="monospace" font-size="13" fill="#ffffff">{html.escape(peak_views_str)}</text>
  {''.join(x_labels)}
  <text x="940" y="644" text-anchor="end" font-family="monospace" font-size="11" fill="#9a8e7a" data-dd-ignore="true">CLICKHOUSE VERIFIED · en.wikipedia DAILY VIEWS</text>
</svg>"""


def render_fallback_bar_chart(
    title: str,
    items: list[dict[str, Any]],
    subtitle: str = "ClickHouse wiki.wikistat · 3-day peak window across Wikipedia editions",
) -> str:
    rows = items[:8] or [{"project": "en", "views": 10000}]
    max_v = max((int(r.get("views", 0)) for r in rows), default=1) or 1
    total_v = sum(int(r.get("views", 0)) for r in rows) or 1
    bars = []
    colors = ["#b9322c", "#1c6e72", "#c47d1a", "#3d5a80", "#6c5b7b", "#2a9d8f", "#8d5b4c", "#52677d"]
    top = 148
    row_h = 60
    bar_left = 225
    max_bar_w = 560

    for idx, row in enumerate(rows):
        y = top + idx * row_h
        proj = str(row.get("project", "?")).lower()
        views = int(row.get("views", 0))
        share = round((views / total_v) * 100.0, 1)
        bw = max(14.0, max_bar_w * (views / max_v))
        color = colors[idx % len(colors)]
        lbl = WIKI_LANG_NAMES.get(proj, f"{proj.upper()} ({proj})")
        bars.append(
            f'<text x="{bar_left - 16}" y="{y + 25}" text-anchor="end" font-family="Georgia, serif" font-size="16" font-weight="bold" fill="#181c22">{html.escape(lbl)}</text>'
            f'<rect x="{bar_left}" y="{y + 4}" width="{bw:.1f}" height="32" rx="6" fill="{color}"/>'
            f'<text x="{bar_left + bw + 12:.1f}" y="{y + 25}" font-family="monospace" font-size="14" font-weight="bold" fill="#2c2822">{views:,} ({share}%)</text>'
        )

    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 688" width="1024" height="688" preserveAspectRatio="xMidYMid meet">
  <rect width="1024" height="688" fill="#fbf7ee" data-role="background"/>
  <rect x="24" y="24" width="976" height="640" rx="12" fill="#fffdf8" stroke="#d9ceb8" stroke-width="2"/>
  <text x="64" y="74" font-family="Georgia, serif" font-size="25" font-weight="bold" fill="#181c22">{html.escape(title)}</text>
  <text x="64" y="102" font-family="monospace" font-size="13" fill="#6f6556">{html.escape(subtitle)}</text>
  {''.join(bars)}
  <text x="940" y="644" text-anchor="end" font-family="monospace" font-size="11" fill="#9a8e7a" data-dd-ignore="true">CLICKHOUSE CROSS-LANGUAGE FOOTPRINT</text>
</svg>"""


def render_fallback_map(title: str, pins: list[tuple[str, int, int]]) -> str:
    grid = []
    for gx in range(120, 960, 120):
        grid.append(f'<line x1="{gx}" y1="115" x2="{gx}" y2="610" stroke="#e4dac7" stroke-width="1"/>')
    for gy in range(160, 610, 90):
        grid.append(f'<line x1="60" y1="{gy}" x2="964" y2="{gy}" stroke="#e4dac7" stroke-width="1"/>')

    path_coords = " ".join(f"{x},{y}" for _, x, y in pins)
    markers = []
    for idx, (label, x, y) in enumerate(pins):
        fill = "#b9322c" if idx in (len(pins) - 1, 1) else "#1c6e72"
        markers.append(
            f'<circle cx="{x}" cy="{y}" r="18" fill="{fill}" fill-opacity="0.18"/>'
            f'<circle cx="{x}" cy="{y}" r="8" fill="{fill}" stroke="#fffdf8" stroke-width="2.5"/>'
            f'<rect x="{x + 14}" y="{y - 17}" width="{max(110, len(label) * 10 + 24)}" height="30" rx="6" fill="#fffdf8" stroke="#cfc3ad" stroke-width="1.5"/>'
            f'<text x="{x + 26}" y="{y + 3}" font-family="Georgia, serif" font-size="15" font-weight="bold" fill="#181c22">{html.escape(label)}</text>'
        )

    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 688" width="1024" height="688" preserveAspectRatio="xMidYMid meet">
  <rect width="1024" height="688" fill="#efe7d6" data-role="background"/>
  <rect x="24" y="24" width="976" height="640" rx="12" fill="#f7f1e3" stroke="#cfc2aa" stroke-width="2"/>
  {''.join(grid)}
  <path d="M180,220 Q360,150 560,210 T840,260 Q880,410 740,540 T320,560 Q140,440 180,220 Z" fill="#e5dcc8" stroke="#b9ab90" stroke-width="2"/>
  <polyline points="{path_coords}" fill="none" stroke="#b9322c" stroke-width="3" stroke-dasharray="8 6"/>
  <text x="64" y="72" font-family="Georgia, serif" font-size="25" font-weight="bold" fill="#181c22">{html.escape(title)}</text>
  <text x="64" y="96" font-family="monospace" font-size="13" fill="#6f6556">CARTOGRAPHIC SECTOR BRIEF · CLICK REDACTED LABELS TO REVEAL</text>
  {''.join(markers)}
  <text x="940" y="644" text-anchor="end" font-family="monospace" font-size="11" fill="#8b7f6b" data-dd-ignore="true">ARCHIVE MAP PREVIEW · ESPRESSO READY</text>
</svg>"""


def render_fallback_timeline(title: str, events: list[tuple[str, str]]) -> str:
    n = max(len(events), 1)
    nodes = []
    start_x, end_x = 120, 904
    axis_y = 365
    for idx, (when, what) in enumerate(events):
        x = start_x + (end_x - start_x) * idx / max(n - 1, 1)
        above = idx % 2 == 0
        card_y = 170 if above else 435
        stem_y2 = card_y + 92 if above else card_y
        nodes.append(
            f'<line x1="{x:.1f}" y1="{axis_y}" x2="{x:.1f}" y2="{stem_y2}" stroke="#b9322c" stroke-width="2.5"/>'
            f'<circle cx="{x:.1f}" cy="{axis_y}" r="10" fill="#b9322c" stroke="#fffdf8" stroke-width="3"/>'
            f'<rect x="{x - 95:.1f}" y="{card_y}" width="190" height="92" rx="8" fill="#fffdf8" stroke="#d2c6b0" stroke-width="1.5"/>'
            f'<text x="{x:.1f}" y="{card_y + 26}" text-anchor="middle" font-family="monospace" font-size="13" font-weight="bold" fill="#b9322c">{html.escape(when)}</text>'
            f'<text x="{x:.1f}" y="{card_y + 52}" text-anchor="middle" font-family="Georgia, serif" font-size="13" fill="#181c22">{html.escape(what[:26])}</text>'
            f'<text x="{x:.1f}" y="{card_y + 72}" text-anchor="middle" font-family="Georgia, serif" font-size="13" fill="#181c22">{html.escape(what[26:52])}</text>'
        )

    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 688" width="1024" height="688" preserveAspectRatio="xMidYMid meet">
  <rect width="1024" height="688" fill="#fbf7ee" data-role="background"/>
  <rect x="24" y="24" width="976" height="640" rx="12" fill="#fffdf8" stroke="#d9ceb8" stroke-width="2"/>
  <text x="64" y="74" font-family="Georgia, serif" font-size="25" font-weight="bold" fill="#181c22">{html.escape(title)}</text>
  <text x="64" y="100" font-family="monospace" font-size="13" fill="#6f6556">CHRONOLOGICAL SEQUENCE · CLICK REDACTED TIMESTAMPS OR NOTES</text>
  <line x1="84" y1="{axis_y}" x2="940" y2="{axis_y}" stroke="#181c22" stroke-width="4" stroke-linecap="round"/>
  {''.join(nodes)}
  <text x="940" y="644" text-anchor="end" font-family="monospace" font-size="11" fill="#9a8e7a" data-dd-ignore="true">ARCHIVE TIMELINE PREVIEW · ESPRESSO READY</text>
</svg>"""


def render_fallback_xray(title: str, subject: str, parts: list[str], language: str = "en") -> str:
    translated = MULTILINGUAL_FALLBACK_LABELS.get(subject, {}).get(language)
    labels = translated or parts or ["Primary Structure", "Core Axis", "Outer Layer", "Key Detail", "Base Support", "Reference Frame"]

    left_slots = [(88, 210), (88, 355), (88, 500)]
    right_slots = [(708, 210), (708, 355), (708, 500)]
    anchor_pts = [(420, 235), (415, 365), (430, 485), (604, 235), (610, 365), (594, 485)]

    callouts = []
    for idx, text in enumerate(labels[:6]):
        if idx < 3:
            bx, by = left_slots[idx]
            lx1, ly1 = bx + 228, by + 22
        else:
            bx, by = right_slots[idx - 3]
            lx1, ly1 = bx, by + 22
        ax, ay = anchor_pts[idx]
        callouts.append(
            f'<g data-labels="names">'
            f'<line x1="{lx1}" y1="{ly1}" x2="{ax}" y2="{ay}" stroke="#1c6e72" stroke-width="2" stroke-dasharray="5 4"/>'
            f'<circle cx="{ax}" cy="{ay}" r="6" fill="#b9322c" stroke="#fffdf8" stroke-width="2"/>'
            f'<rect x="{bx}" y="{by}" width="228" height="44" rx="8" fill="#fffdf8" stroke="#1c6e72" stroke-width="1.5"/>'
            f'<text x="{bx + 114}" y="{by + 27}" text-anchor="middle" font-family="Georgia, serif" font-size="15" font-weight="bold" fill="#181c22">{html.escape(text)}</text>'
            f'</g>'
        )

    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 688" width="1024" height="688" preserveAspectRatio="xMidYMid meet">
  <rect width="1024" height="688" fill="#f3eee3" data-role="background"/>
  <rect x="24" y="24" width="976" height="640" rx="12" fill="#fcf9f2" stroke="#cfc2aa" stroke-width="2" data-role="background"/>
  <text x="64" y="72" font-family="Georgia, serif" font-size="25" font-weight="bold" fill="#181c22">{html.escape(title)}</text>
  <text x="64" y="98" font-family="monospace" font-size="13" fill="#1c6e72" data-dd-ignore="true">X-RAY BLUEPRINT · LANG [{html.escape(language.upper())}]</text>
  <g id="component-core" data-component-id="1">
    <circle cx="512" cy="360" r="158" fill="#1c6e72" fill-opacity="0.08" stroke="#1c6e72" stroke-width="2" stroke-dasharray="8 6"/>
    <polygon points="512,212 632,468 392,468" fill="#d9cbb3" stroke="#181c22" stroke-width="3"/>
    <circle cx="512" cy="356" r="54" fill="#b9322c" fill-opacity="0.22" stroke="#b9322c" stroke-width="2.5"/>
    <rect x="442" y="468" width="140" height="32" rx="6" fill="#2c3540"/>
  </g>
  {''.join(callouts)}
  <text x="940" y="644" text-anchor="end" font-family="monospace" font-size="11" fill="#8b7f6b" data-dd-ignore="true">ARCHIVE X-RAY PREVIEW · PREWARM FOR ESPRESSO PHOTO+SVG</text>
</svg>"""


def render_fallback_asset_svg(
    case: dict[str, Any],
    asset: dict[str, Any],
    daily_series: list[dict[str, Any]],
    lang_breakdown: list[dict[str, Any]],
    language: str | None = None,
    *,
    lang_unit: str | None = None,
) -> str:
    kind = asset["kind"]
    if kind in ("chart", "lang_chart"):
        if asset.get("chart_mode") == "bar":
            sub = f"ClickHouse wiki.wikistat · {lang_unit}" if lang_unit else "ClickHouse wiki.wikistat · 3-day peak window across Wikipedia editions"
            return render_fallback_bar_chart(asset["title"], lang_breakdown, subtitle=sub)
        return render_fallback_line_chart(asset["title"], daily_series)
    if kind == "map":
        return render_fallback_map(asset["title"], asset.get("fallback_pins", []))
    if kind == "timeline":
        return render_fallback_timeline(asset["title"], asset.get("timeline_events", []))
    eff_lang = language or asset.get("language") or "en"
    return render_fallback_xray(
        asset["title"],
        asset.get("prompt", case["answer_label"]),
        asset.get("fallback_parts", []),
        language=eff_lang,
    )
