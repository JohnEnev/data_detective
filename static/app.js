// Data Detective (Zeitgeist X-Ray) — server-redacted SVG clue engine, X-Ray photo blender & dossier UI

const state = {
  view: "cases", // 'cases' | 'explore'
  playMode: "mystery", // 'mystery' | 'explorer'
  casesSummary: [],
  languages: [],
  daily: null, // { date, number, case_id, case_number, max_misses, share_url }
  activeKey: "case-001", // a case id, or "daily"
  activeCaseId: "case-001",
  activeDossier: null,
  activeAssetId: "chart",
  quizModeActive: false,
  revealedLocal: new Set(),
  revealedServerTexts: new Map(), // token -> real clue text returned by POST /clue
  xrayOpacity: 55,
  crispLabels: true,
  // Free explore state
  exploreData: null,
  exploreAssetId: "chart",
  exploreQuizActive: false,
  exploreRevealed: new Set(),
  exploreXrayOpacity: 55,
  exploreCrispLabels: true,
};

// In-memory store for client-side Quiz Mode redaction (in Explorer / Solved mode)
const redactedDomStore = new WeakMap();

const $ = (id) => document.getElementById(id);

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  const data = await res.json();
  if (!res.ok) {
    throw new Error(data.error || `HTTP ${res.status}`);
  }
  return data;
}

// =========================================================================
// PER-PLAYER STATE (browser only)
// The server is stateless: each case's progress is an HMAC-signed token the
// server hands back after every move. We keep tokens in localStorage (with an
// in-memory fallback when storage is blocked) and send them with each request.
// =========================================================================

const STORE_PREFIX = "dd.v2.";
const memStore = new Map();
const store = {
  get(key) {
    try {
      const v = window.localStorage.getItem(STORE_PREFIX + key);
      if (v !== null) return v;
    } catch {
      /* storage blocked */
    }
    return memStore.has(key) ? memStore.get(key) : null;
  },
  set(key, value) {
    memStore.set(key, value);
    try {
      window.localStorage.setItem(STORE_PREFIX + key, value);
    } catch {
      /* storage blocked or full: keep in memory for this tab */
    }
  },
  clearAll() {
    memStore.clear();
    try {
      Object.keys(window.localStorage)
        .filter((k) => k.startsWith(STORE_PREFIX))
        .forEach((k) => window.localStorage.removeItem(k));
    } catch {
      /* ignore */
    }
  },
};

function caseTokenKey(caseId) {
  return `case.${caseId}`;
}
function dailyTokenKey(date) {
  return `daily.${date}`;
}
function activeTokenKey() {
  return state.activeKey === "daily" && state.daily ? dailyTokenKey(state.daily.date) : caseTokenKey(state.activeCaseId);
}
function getActiveToken() {
  return store.get(activeTokenKey());
}
function saveActiveToken(token) {
  if (token) store.set(activeTokenKey(), token);
}

function decodeToken(token) {
  if (!token) return null;
  try {
    const body = token.split(".")[0].replace(/-/g, "+").replace(/_/g, "/");
    return JSON.parse(atob(body + "===".slice((body.length + 3) % 4)));
  } catch {
    return null;
  }
}

function readStreak() {
  try {
    const s = JSON.parse(store.get("streak") || "{}");
    return { streak: Number(s.streak || 0), best: Number(s.best || 0) };
  } catch {
    return { streak: 0, best: 0 };
  }
}
function writeStreak(s) {
  store.set("streak", JSON.stringify(s));
}

function detectiveRank(totalScore, solvedCount) {
  if (solvedCount >= 4 && totalScore >= 3000) return "Chief Archivist";
  if (solvedCount >= 3 || totalScore >= 2100) return "Lead Forensic Analyst";
  if (solvedCount >= 2 || totalScore >= 1300) return "Senior Investigator";
  if (solvedCount >= 1 || totalScore >= 500) return "Field Detective";
  return "Junior Sleuth";
}

function computeOverallProgress() {
  let total = 0;
  const solvedIds = [];
  const perCase = {};
  state.casesSummary.forEach((c) => {
    const s = decodeToken(store.get(caseTokenKey(c.id)));
    const best = Number(s?.best || 0);
    const solved = Boolean(s?.solved);
    perCase[c.id] = { solved, best_score: best };
    total += best;
    if (solved) solvedIds.push(c.id);
  });
  const { streak, best } = readStreak();
  return {
    total_score: total,
    solved_count: solvedIds.length,
    total_cases: state.casesSummary.length,
    streak,
    best_streak: best,
    rank: detectiveRank(total, solvedIds.length),
    cases: perCase,
  };
}

function dailyState() {
  return state.daily ? decodeToken(store.get(dailyTokenKey(state.daily.date))) : null;
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function stripRawHtml(str) {
  return String(str ?? "")
    .replace(/<[^>]+>/g, " ")
    .replace(/&lt;[^&]+&gt;/gi, " ")
    .replace(/\s+/g, " ")
    .trim();
}

function fmtNum(n) {
  return Number(n || 0).toLocaleString("en-US");
}

function fmtLatency(chRes) {
  if (!chRes) return "Snapshot";
  const serverMs = Number(chRes.server_ms || 0);
  if (serverMs > 0) return `${serverMs} ms engine`;
  const elapsed = Number(chRes.elapsed_ms || 0);
  if (elapsed > 0) return `${elapsed} ms`;
  return "Snapshot";
}

// =========================================================================
// X-RAY PHOTO + TRANSPARENT SVG BLENDING ENGINE
// =========================================================================

function isCanvasBgRect(rectEl, vbW, vbH) {
  if (rectEl.getAttribute("data-dd-bg") === "true" || rectEl.getAttribute("data-role") === "background") {
    return true;
  }
  const fill = (rectEl.getAttribute("fill") || "").trim().toLowerCase();
  if (!["#fff", "#ffffff", "white", "rgb(255,255,255)", "rgb(255, 255, 255)"].includes(fill)) {
    return false;
  }
  const rw = parseFloat(rectEl.getAttribute("width") || "0");
  const rh = parseFloat(rectEl.getAttribute("height") || "0");
  return vbW > 0 && vbH > 0 && rw >= vbW * 0.8 && rh >= vbH * 0.8;
}

function applyXrayBlend(svgMount, photoImg, opacityPct, crispLabels, readoutEl) {
  const pct = Math.max(0, Math.min(100, Math.round(Number(opacityPct))));
  if (readoutEl) readoutEl.textContent = `${pct}%`;

  const svg = svgMount?.querySelector("svg");
  if (!svg) return;

  const alpha = pct / 100;
  const hasPhoto = Boolean(photoImg && !photoImg.classList.contains("hidden") && photoImg.getAttribute("src"));

  const vb = svg.viewBox?.baseVal;
  const vbW = vb && vb.width > 0 ? vb.width : 1024;
  const vbH = vb && vb.height > 0 ? vb.height : 688;

  const shapes = svg.querySelectorAll("path, polygon, rect, circle, ellipse, polyline, line");

  if (!hasPhoto) {
    svg.style.opacity = "1";
    shapes.forEach((el) => {
      if (!el.closest(".dd-redaction-layer")) el.style.opacity = "";
    });
    return;
  }

  const bgAlpha = alpha < 0.96 ? Math.pow(alpha, 2.2) : 1;

  if (crispLabels) {
    svg.style.opacity = "1";
    shapes.forEach((el) => {
      if (el.closest(".dd-redaction-layer")) return;
      if (el.tagName.toLowerCase() === "rect" && isCanvasBgRect(el, vbW, vbH)) {
        el.style.opacity = String(bgAlpha);
        return;
      }
      if (el.closest("[data-labels]") || el.closest("[data-label]")) {
        el.style.opacity = "1";
        return;
      }
      el.style.opacity = String(alpha);
    });
  } else {
    shapes.forEach((el) => {
      if (el.closest(".dd-redaction-layer")) return;
      if (el.tagName.toLowerCase() === "rect" && isCanvasBgRect(el, vbW, vbH)) {
        el.style.opacity = String(bgAlpha);
      } else {
        el.style.opacity = "";
      }
    });
    svg.style.opacity = String(alpha);
  }
}

// =========================================================================
// VIEWBOX-CLAMPED, COLLISION-SAFE SVG REDACTION ENGINE
// =========================================================================

function getRootSvgBBox(svg, el) {
  let bbox;
  try {
    bbox = el.getBBox();
  } catch {
    return null;
  }
  if (!bbox || bbox.width <= 0 || bbox.height <= 0) return null;

  try {
    const svgCtm = svg.getScreenCTM();
    const elCtm = el.getScreenCTM();
    if (svgCtm && elCtm) {
      const mat = svgCtm.inverse().multiply(elCtm);
      const pts = [
        new DOMPoint(bbox.x, bbox.y).matrixTransform(mat),
        new DOMPoint(bbox.x + bbox.width, bbox.y).matrixTransform(mat),
        new DOMPoint(bbox.x, bbox.y + bbox.height).matrixTransform(mat),
        new DOMPoint(bbox.x + bbox.width, bbox.y + bbox.height).matrixTransform(mat),
      ];
      const xs = pts.map((p) => p.x);
      const ys = pts.map((p) => p.y);
      const xMin = Math.min(...xs);
      const yMin = Math.min(...ys);
      const xMax = Math.max(...xs);
      const yMax = Math.max(...ys);
      if (Number.isFinite(xMin) && Number.isFinite(yMin) && xMax > xMin && yMax > yMin) {
        return { x: xMin, y: yMin, width: xMax - xMin, height: yMax - yMin };
      }
    }
  } catch {
    // Fallback to raw bbox
  }
  return { x: bbox.x, y: bbox.y, width: bbox.width, height: bbox.height };
}

function wipeTextElementInDom(textEl) {
  if (redactedDomStore.has(textEl)) return;
  const savedNodes = [];
  const walker = document.createTreeWalker(textEl, NodeFilter.SHOW_TEXT);
  let node;
  while ((node = walker.nextNode())) {
    savedNodes.push({ node, original: node.nodeValue });
    if (node.nodeValue && node.nodeValue.trim()) {
      node.nodeValue = "████";
    }
  }
  const savedAttr = textEl.getAttribute("data-clue-text");
  redactedDomStore.set(textEl, { savedNodes, savedAttr });
  textEl.removeAttribute("data-clue-text");
  textEl.classList.add("dd-clue-redacted");
}

function restoreTextElementInDom(textEl, serverRevealedText = null) {
  const saved = redactedDomStore.get(textEl);
  if (saved) {
    saved.savedNodes.forEach(({ node, original }) => {
      node.nodeValue = original;
    });
    if (saved.savedAttr) {
      textEl.setAttribute("data-clue-text", saved.savedAttr);
    }
    redactedDomStore.delete(textEl);
  } else if (serverRevealedText) {
    // Server originally sent masked "████" — inject real text returned by POST /clue!
    const tspans = textEl.querySelectorAll("tspan");
    if (tspans.length === 1) {
      tspans[0].textContent = serverRevealedText;
    } else if (tspans.length > 1) {
      tspans[0].textContent = serverRevealedText;
      for (let i = 1; i < tspans.length; i++) tspans[i].textContent = "";
    } else {
      textEl.textContent = serverRevealedText;
    }
    textEl.setAttribute("data-clue-text", serverRevealedText);
    textEl.setAttribute("data-clue-redacted", "false");
  }
  textEl.classList.remove("dd-clue-redacted");
  textEl.classList.add("dd-clue-revealed");
}

function boxesOverlap(a, b, gap = 0) {
  return a.x < b.x + b.w + gap && a.x + a.w + gap > b.x && a.y < b.y + b.h + gap && a.y + a.h + gap > b.y;
}

function mountInteractiveSvg({
  mountEl,
  photoEl,
  stackEl,
  stageEl,
  asset,
  shouldRedactFn,
  revealedSet,
  onRevealClue,
  xrayOpacity,
  crispLabels,
  readoutEl,
  counterEl,
  chipsEl,
}) {
  if (stageEl) {
    stageEl.classList.toggle("is-map", asset.kind === "map");
  }

  mountEl.innerHTML = asset.svg || "<p style='padding:24px'>No SVG available.</p>";

  if (asset.png_url) {
    photoEl.src = asset.png_url;
    photoEl.classList.remove("hidden");
    if (stackEl) stackEl.classList.add("has-photo");
  } else {
    photoEl.removeAttribute("src");
    photoEl.classList.add("hidden");
    if (stackEl) stackEl.classList.remove("has-photo");
  }

  const svg = mountEl.querySelector("svg");
  if (!svg) return;

  svg.removeAttribute("width");
  svg.removeAttribute("height");

  const clueMap = new Map();
  (asset.clues || []).forEach((c) => clueMap.set(c.id, c));

  requestAnimationFrame(() => {
    const textEls = Array.from(svg.querySelectorAll("text[data-clue-id]"));
    svg.querySelectorAll(".dd-redaction-layer").forEach((n) => n.remove());

    const vb = svg.viewBox?.baseVal;
    const vbX = vb ? vb.x : 0;
    const vbY = vb ? vb.y : 0;
    const vbW = vb && vb.width > 0 ? vb.width : 1024;
    const vbH = vb && vb.height > 0 ? vb.height : 688;
    const marginX = vbW * 0.01;
    const marginY = vbH * 0.01;
    const strokeW = Math.max(0.14, Math.min(1.5, vbW * 0.0016));

    let redactedTotal = 0;
    const clueStates = [];
    const pillSpecs = [];
    const visibleBoxes = [];

    textEls.forEach((textEl) => {
      const clueId = textEl.getAttribute("data-clue-id");
      const meta = clueMap.get(clueId);
      const token = `${asset.id}:${clueId}`;
      const serverMasked = textEl.getAttribute("data-clue-redacted") === "true" || Boolean(meta?.redacted);
      const serverText = state.revealedServerTexts.get(token);

      const clueKind = meta?.kind || textEl.getAttribute("data-clue-kind") || "label";
      const isSpoiler = meta ? Boolean(meta.spoiler) : textEl.getAttribute("data-clue-spoiler") === "true";
      const clueText =
        serverText || (serverMasked ? "[REDACTED]" : meta?.text || textEl.getAttribute("data-clue-text") || textEl.textContent.trim());

      const alreadyRevealed = revealedSet.has(token) || Boolean(serverText);
      const wantRedact =
        !alreadyRevealed &&
        (serverMasked || shouldRedactFn({ clueId, clueText, clueKind, isSpoiler, totalCount: textEls.length }));

      if (wantRedact) {
        redactedTotal += 1;
        const rbox = getRootSvgBBox(svg, textEl);
        if (!serverMasked) {
          wipeTextElementInDom(textEl);
        } else {
          textEl.classList.add("dd-clue-redacted");
        }

        if (rbox) {
          const isMap = asset.kind === "map";
          const padX = isMap ? Math.max(rbox.height * 0.12, vbW * 0.002) : Math.max(rbox.height * 0.16, vbW * 0.004);
          const padY = isMap ? Math.max(rbox.height * 0.06, vbH * 0.0015) : Math.max(rbox.height * 0.08, vbH * 0.002);
          // Keep pills compact to text geometry (especially on maps so adjacent city names like Messina stay clear!)
          const minW = isMap ? rbox.width + padX * 2 : Math.max(rbox.height * 2.0, rbox.width + padX * 2);
          let pw = Math.min(vbW * (isMap ? 0.28 : 0.4), Math.max(minW, rbox.height * 1.6));
          let ph = Math.min(rbox.height * 1.2, rbox.height + padY * 2);
          let px = rbox.x - padX;
          let py = rbox.y - padY;

          if (px < vbX + marginX) px = vbX + marginX;
          if (px + pw > vbX + vbW - marginX) px = Math.max(vbX + marginX, vbX + vbW - marginX - pw);
          if (py < vbY + marginY) py = vbY + marginY;
          if (py + ph > vbY + vbH - marginY) py = Math.max(vbY + marginY, vbY + vbH - marginY - ph);

          pillSpecs.push({
            textEl,
            clueId,
            clueText,
            isSpoiler,
            token,
            serverMasked,
            x: px,
            y: py,
            w: pw,
            h: ph,
          });
        }
        clueStates.push({ clueId, clueText: "[REDACTED]", isSpoiler, redacted: true, token });
      } else {
        restoreTextElementInDom(textEl, serverText || null);
        const vbox = getRootSvgBBox(svg, textEl);
        if (vbox) {
          visibleBoxes.push({ x: vbox.x, y: vbox.y, w: vbox.width, h: vbox.height });
        }
        const finalText = serverText || textEl.getAttribute("data-clue-text") || textEl.textContent.trim();
        clueStates.push({ clueId, clueText: finalText, isSpoiler, redacted: false, token });
      }
    });

    // De-overlap pills against BOTH visible labels (e.g. Messina) AND other pills!
    const minGap = vbH * 0.003;
    pillSpecs.forEach((p) => {
      for (const vbBox of visibleBoxes) {
        if (boxesOverlap(p, vbBox, minGap)) {
          // Prefer moving slightly vertically away from the visible label so neither covers the other
          if (p.y + p.h / 2 <= vbBox.y + vbBox.h / 2) {
            p.y = Math.max(vbY + marginY, vbBox.y - p.h - minGap);
          } else {
            p.y = Math.min(vbY + vbH - marginY - p.h, vbBox.y + vbBox.h + minGap);
          }
        }
      }
    });

    pillSpecs.sort((a, b) => a.y - b.y || a.x - b.x);
    for (let i = 1; i < pillSpecs.length; i++) {
      const curr = pillSpecs[i];
      for (let j = i - 1; j >= 0; j--) {
        const prev = pillSpecs[j];
        const xOverlap = curr.x < prev.x + prev.w && curr.x + curr.w > prev.x;
        const yOverlap = curr.y < prev.y + prev.h + minGap;
        if (xOverlap && yOverlap) {
          const overlapAmt = prev.y + prev.h + minGap - curr.y;
          const trim = Math.min(overlapAmt * 0.5, prev.h * 0.14);
          prev.h = Math.max(prev.h - trim, vbH * 0.015);
          curr.y = Math.min(vbY + vbH - marginY - curr.h, prev.y + prev.h + minGap);
        }
      }
    }

    const ns = "http://www.w3.org/2000/svg";
    if (pillSpecs.length > 0) {
      const layer = document.createElementNS(ns, "g");
      layer.setAttribute("class", "dd-redaction-layer");

      pillSpecs.forEach((p) => {
        const g = document.createElementNS(ns, "g");
        g.setAttribute("class", "dd-redact-pill");
        g.setAttribute("data-target-clue", p.clueId);
        g.setAttribute("role", "button");
        g.setAttribute("tabindex", "0");

        const rect = document.createElementNS(ns, "rect");
        rect.setAttribute("x", p.x.toFixed(2));
        rect.setAttribute("y", p.y.toFixed(2));
        rect.setAttribute("width", p.w.toFixed(2));
        rect.setAttribute("height", p.h.toFixed(2));
        rect.setAttribute("rx", Math.max(0.35, Math.min(4, p.h * 0.22)).toFixed(2));
        rect.setAttribute("stroke-width", strokeW.toFixed(2));

        const stamp = document.createElementNS(ns, "text");
        stamp.setAttribute("x", (p.x + p.w / 2).toFixed(2));
        stamp.setAttribute("y", (p.y + p.h * 0.68).toFixed(2));
        stamp.setAttribute("text-anchor", "middle");
        const fontSize = Math.max(vbH * 0.011, Math.min(p.h * 0.56, p.w / 6.2));
        stamp.setAttribute("font-size", fontSize.toFixed(2));
        stamp.textContent = p.w < p.h * 4.2 ? "CLUE" : "REDACTED";

        g.appendChild(rect);
        g.appendChild(stamp);

        const triggerReveal = async () => {
          if (revealedSet.has(p.token)) return;
          revealedSet.add(p.token);
          g.classList.add("dd-peeling");
          const revealedText = await onRevealClue({
            assetId: asset.id,
            clueId: p.clueId,
            clueText: p.clueText,
            isSpoiler: p.isSpoiler,
            serverMasked: p.serverMasked,
          });
          if (revealedText) {
            state.revealedServerTexts.set(p.token, revealedText);
          }
          restoreTextElementInDom(p.textEl, revealedText || null);
          setTimeout(() => g.remove(), 180);
        };

        g.addEventListener("click", triggerReveal);
        g.addEventListener("keydown", (e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            triggerReveal();
          }
        });
        layer.appendChild(g);
      });

      svg.appendChild(layer);
    }

    const visibleCount = textEls.length - redactedTotal;
    if (counterEl) {
      counterEl.textContent = `${visibleCount} / ${textEls.length} <text> visible`;
    }

    if (chipsEl) {
      renderClueChips(chipsEl, clueStates, svg, asset.id, revealedSet, onRevealClue);
    }

    applyXrayBlend(mountEl, photoEl, xrayOpacity, crispLabels, readoutEl);
  });
}

function renderClueChips(chipsEl, clueStates, svg, assetId, revealedSet, onRevealClue) {
  if (!clueStates.length) {
    chipsEl.innerHTML = `<span class="mono-muted">No &lt;text&gt; labels detected in this vector plate.</span>`;
    return;
  }

  chipsEl.innerHTML = "";
  clueStates.slice(0, 28).forEach((c) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "clue-chip";
    if (c.redacted) {
      btn.classList.add("redacted");
      btn.textContent = c.isSpoiler ? "[REDACTED ★]" : "[REDACTED]";
      btn.title = "Click to peel back this <text> clue";
      btn.addEventListener("click", () => {
        const pill = svg.querySelector(`.dd-redact-pill[data-target-clue="${c.clueId}"]`);
        if (pill) {
          pill.dispatchEvent(new Event("click"));
        } else {
          revealedSet.add(c.token);
          onRevealClue({ assetId, clueId: c.clueId, clueText: c.clueText, isSpoiler: c.isSpoiler, serverMasked: true });
        }
      });
    } else {
      if (c.isSpoiler) btn.classList.add("spoiler-revealed");
      btn.textContent = c.clueText;
    }
    chipsEl.appendChild(btn);
  });
}

// =========================================================================
// SCORE BREAKDOWN & PROGRESS UI
// =========================================================================

function renderScoreBreakdown(progress, isExplorerPeekView = false) {
  const badge = $("potential-score-badge");
  const box = $("score-breakdown");
  if (!progress || !badge || !box) return;

  const bd = progress.score_breakdown;
  const peeked = Boolean(progress.explorer_peeked || bd?.explorer_peeked || isExplorerPeekView);
  const bounty = peeked ? 0 : (progress.potential_score ?? bd?.final_bounty ?? 1000);

  if (peeked && !progress.solved) {
    badge.textContent = "Bounty: 0 pts (Explorer Peek)";
    box.innerHTML = `<span class="bd-deduct">Explorer peek used</span> — this case no longer awards points; replays are practice.`;
    return;
  }
  if (progress.practice) {
    badge.textContent = "Practice replay · 0 pts";
    box.innerHTML = `You already know this answer, so replays are practice and award no points.`;
    return;
  }
  const dailyNote =
    progress.daily && !progress.solved && !progress.failed && progress.misses_left != null
      ? ` · <strong>${progress.misses_left} guess${progress.misses_left === 1 ? "" : "es"} left today</strong>`
      : "";

  badge.textContent = `Case Bounty: ${fmtNum(bounty)} / 1,000 pts`;

  if (!bd || !bd.items || bd.items.length === 0) {
    box.innerHTML = `1,000 base · No deductions yet = <span class="bd-total">${fmtNum(bounty)} pts</span>${dailyNote}`;
    return;
  }

  const parts = [`${fmtNum(bd.base)} base`];
  bd.items.forEach((it) => {
    parts.push(`<span class="bd-deduct">−${fmtNum(Math.abs(it.delta))} ${escapeHtml(it.label)}</span>`);
  });
  const floorTag = bd.floored ? " (min floor)" : "";
  box.innerHTML = `${parts.join(" · ")} = <span class="bd-total">${fmtNum(bd.final_bounty)} pts${floorTag}</span>${dailyNote}`;
}

// =========================================================================
// CASE FILES RENDERING & STRATEGIC PROGRESSION
// =========================================================================

async function loadInitialData() {
  const [langsRes, casesRes, healthRes, dailyRes] = await Promise.all([
    api("/api/languages"),
    api("/api/cases"),
    api("/api/health"),
    api("/api/daily-case").catch(() => null),
  ]);

  state.languages = langsRes.languages || [];
  state.casesSummary = casesRes.cases || [];
  state.daily = dailyRes;

  populateLanguageSelects();
  updateHeaderProgress();
  updateHealthStats(healthRes);
  renderCaseRail();
  if (new URLSearchParams(window.location.search).has("daily") && state.daily) {
    await selectDaily();
  } else {
    await selectCase(state.activeCaseId);
  }
}

function languageOptionsHtml(codes = null) {
  const langs = codes ? state.languages.filter((l) => codes.includes(l.code)) : state.languages;
  return langs
    .map((l) => `<option value="${escapeHtml(l.code)}">${escapeHtml(l.name)} — ${escapeHtml(l.native)} (${escapeHtml(l.code)})</option>`)
    .join("");
}

function populateLanguageSelects() {
  const el = $("exp-lang");
  if (el) el.innerHTML = languageOptionsHtml();
}

function updateHeaderProgress() {
  const progress = computeOverallProgress();
  $("hdr-rank").textContent = progress.rank;
  $("hdr-score").textContent = fmtNum(progress.total_score);
  $("hdr-streak").textContent = String(progress.streak);
  $("rail-solved-count").textContent = `${progress.solved_count} / ${progress.total_cases} CLOSED`;

  const ds = dailyState();
  const badge = $("daily-badge");
  if (badge && state.daily) {
    badge.textContent = ds?.solved ? `SOLVED · ${ds.score}` : ds?.failed ? "MISSED" : "PLAY TODAY";
    $("daily-title").textContent = `★ Daily Case #${state.daily.number}`;
  }
}

function updateHealthStats(health) {
  if (!health) return;
  const ch = health.clickhouse?.cached_queries ?? 0;
  const es = health.espresso?.cached_svgs ?? 0;
  const px = health.espresso?.cached_xray_pngs ?? 0;
  const tv = health.tavily?.cached_reports ?? 0;
  $("drawer-cache-stats").textContent = `Cache · CH: ${ch} queries · Espresso: ${es} SVGs (${px} X-Ray PNGs) · Tavily: ${tv} reports`;
}

function renderCaseRail() {
  const container = $("case-list");
  const overall = computeOverallProgress();
  container.innerHTML = state.casesSummary
    .map((c) => {
      const active = state.activeKey === c.id ? "active" : "";
      const p = overall.cases[c.id] || { solved: false, best_score: 0 };
      const tags = c.asset_kinds.slice(0, 4).map((k) => `<span class="mini-tag">${escapeHtml(k)}</span>`).join("");
      const solvedBadge = p.solved
        ? `<span class="solved-chip">CLOSED · ${fmtNum(p.best_score)}</span>`
        : `<span class="folder-spike">+${fmtNum(c.spike_pct)}%</span>`;
      return `
        <button class="case-folder ${active}" data-case-id="${escapeHtml(c.id)}">
          <div class="folder-top">
            <span class="folder-num">CASE ${escapeHtml(c.number)}</span>
            ${solvedBadge}
          </div>
          <div class="folder-title">${escapeHtml(c.title)}</div>
          <div class="folder-meta">${escapeHtml(c.era_hint)} · ${escapeHtml(c.category)}</div>
          <div class="folder-tags">${tags}</div>
        </button>
      `;
    })
    .join("");

  container.querySelectorAll(".case-folder").forEach((btn) => {
    btn.addEventListener("click", () => selectCase(btn.dataset.caseId));
  });

  const dailyBtn = $("btn-daily-case");
  dailyBtn.classList.toggle("active", state.activeKey === "daily");
  dailyBtn.classList.toggle("hidden", !state.daily);
}

function showStageTransitionLoader(title, sub = "") {
  // Immediately clear/hide previous case's visual canvas so it never bleeds underneath!
  $("svg-mount").innerHTML = "";
  $("xray-photo").classList.add("hidden");
  $("xray-photo").removeAttribute("src");
  $("xray-stack").classList.add("hidden");
  $("plate-locked-gate").classList.add("hidden");
  $("stage-loading-text").textContent = title;
  $("stage-loading-sub").textContent = sub;
  $("stage-loading").classList.remove("hidden");
}

async function selectDaily() {
  if (!state.daily) return;
  await openDossier("daily", state.daily.case_id);
}

async function selectCase(caseId, preserveAssetId = false) {
  await openDossier(caseId, caseId, preserveAssetId);
}

async function reloadActive() {
  await openDossier(state.activeKey, state.activeCaseId, true);
}

async function openDossier(key, caseId, preserveAssetId = false) {
  const switched = key !== state.activeKey;
  state.activeKey = key;
  state.activeCaseId = caseId;
  if (switched) {
    state.quizModeActive = false;
    state.revealedLocal = new Set();
    state.revealedServerTexts = new Map();
    if (!preserveAssetId) state.activeAssetId = "chart";
  }
  renderCaseRail();

  if (switched || !state.activeDossier) {
    showStageTransitionLoader("Opening sealed case dossier…", "Verifying ClickHouse spike metrics & Espresso plates");
  }

  try {
    const params = new URLSearchParams({ mode: state.playMode });
    if (key === "daily") params.set("daily", state.daily.date);
    const token = getActiveToken();
    const dossier = await api(`/api/cases/${encodeURIComponent(caseId)}?${params}`, {
      headers: token ? { "X-DD-State": token } : {},
    });
    saveActiveToken(dossier.state);
    if (dossier.state_reset) {
      console.warn("Saved progress for this case could not be verified and was reset.");
    }
    state.activeDossier = dossier;

    state.revealedLocal = new Set();
    const decoded = decodeToken(dossier.state);
    (decoded?.revealed || []).forEach(([assetId, clueId]) => state.revealedLocal.add(`${assetId}:${clueId}`));

    if (!dossier.assets.some((a) => a.id === state.activeAssetId)) {
      state.activeAssetId = dossier.assets[0]?.id || "chart";
    }
    updateHeaderProgress();
    renderActiveDossier();
  } catch (err) {
    $("case-title").textContent = `Could not load dossier: ${err.message}`;
  } finally {
    $("stage-loading").classList.add("hidden");
  }
}

// Every game POST carries the active token and stores the returned one.
async function gamePost(action, payload = {}) {
  const res = await api(`/api/cases/${encodeURIComponent(state.activeCaseId)}/${action}`, {
    method: "POST",
    body: JSON.stringify({ ...payload, state: getActiveToken() }),
  });
  saveActiveToken(res.state);
  return res;
}

function renderActiveDossier() {
  const d = state.activeDossier;
  if (!d) return;

  const c = d.case;
  const metrics = d.clickhouse.metrics;

  const isDaily = state.activeKey === "daily";
  $("case-number-tag").textContent = isDaily ? `★ DAILY #${state.daily.number}` : `CASE ${c.number}`;
  $("case-codename").textContent = c.codename;
  $("case-meta-hint").textContent = `· ${c.category} · ${c.era_hint}`;
  $("case-title").textContent = c.title;
  $("spike-multiplier").textContent = `+${fmtNum(metrics.spike_pct)}% (${metrics.spike_multiplier}×)`;
  $("spike-date-label").textContent = `Peak: ${metrics.peak_day || c.spike_date}`;

  const tabsEl = $("evidence-tabs");
  tabsEl.innerHTML = d.assets
    .map((a) => {
      const active = a.id === state.activeAssetId ? "active" : "";
      const lockedCls = a.locked ? "locked-tab" : "";
      const tag = a.locked ? `🔒 −${a.unlock_cost}` : a.photo ? "X-RAY" : a.kind === "lang_chart" ? "LANGS" : a.kind.toUpperCase();
      return `
        <button class="ev-tab ${active} ${lockedCls}" role="tab" data-asset-id="${escapeHtml(a.id)}">
          <span>${escapeHtml(a.tab_label)}</span>
          <span class="tab-badge">${escapeHtml(tag)}</span>
        </button>
      `;
    })
    .join("");

  tabsEl.querySelectorAll(".ev-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.activeAssetId = btn.dataset.assetId;
      const targetAsset = d.assets.find((x) => x.id === state.activeAssetId);
      if (targetAsset?.png_url) {
        state.xrayOpacity = 55;
        $("xray-slider").value = "55";
        $("xray-pct-readout").textContent = "55%";
      }
      renderActiveDossier();
    });
  });

  const asset = d.assets.find((a) => a.id === state.activeAssetId) || d.assets[0];
  renderCaseAsset(asset);

  // Deduction Panel & Itemized Case Bounty (single source of truth from server!)
  $("case-briefing").textContent = c.briefing;
  const isExplorerPeekView = d.mode === "explorer" && !d.progress.solved && !d.progress.failed;
  renderScoreBreakdown(d.progress, isExplorerPeekView);

  if (d.unlocked) {
    $("mystery-controls").classList.add("hidden");
    const banner = $("solved-banner");
    banner.classList.remove("hidden");
    banner.classList.toggle("explorer-peek-banner", isExplorerPeekView);
    $("solved-stamp").textContent = isExplorerPeekView
      ? "EXPLORER MODE · ANSWER REVEALED"
      : d.progress.failed
        ? "CASE UNSOLVED · ANSWER REVEALED"
        : `CASE CLOSED · ${fmtNum(d.progress.score)} PTS`;
    $("solved-subject").textContent = `${c.answer_label || c.title} (${c.wiki_path})`;
    $("solved-explanation").textContent = stripRawHtml(c.explanation || "");
    $("btn-reset-case").textContent = "Replay (practice, reshuffled · no points)";
    $("btn-reset-case").classList.toggle("hidden", isDaily);
    const canShare = isDaily && (d.progress.solved || d.progress.failed || d.progress.explorer_peeked);
    $("share-box").classList.toggle("hidden", !canShare);
    if (canShare) $("share-preview").textContent = buildShareText();
  } else {
    $("mystery-controls").classList.remove("hidden");
    $("solved-banner").classList.add("hidden");
    $("share-box").classList.add("hidden");
    $("solved-banner").classList.remove("explorer-peek-banner");
    // Explicitly wipe stale answer text from hidden DOM!
    $("solved-subject").textContent = "";
    $("solved-explanation").textContent = "";
    $("guess-feedback").classList.add("hidden");
    $("guess-input").value = "";

    const choicesEl = $("choices-list");
    choicesEl.innerHTML = c.choices
      .map(
        (ch) => `
        <button type="button" class="choice-btn" data-choice-id="${escapeHtml(ch.id)}">
          <span class="choice-key">${escapeHtml(ch.letter)}.</span>
          ${escapeHtml(ch.label)}
        </button>`
      )
      .join("");
    choicesEl.querySelectorAll(".choice-btn").forEach((btn) => {
      btn.addEventListener("click", () => submitCaseGuess({ choice_id: btn.dataset.choiceId }));
    });
  }

  renderTavilyPanel(
    $("tavily-body"),
    d.tavily.locked ? { locked: true, unlock_cost: d.tavily.unlock_cost, ...d.tavily.report } : d.tavily.report,
    true
  );

  renderClickHouseTelemetry(
    $("telemetry-grid"),
    $("mini-sparkline"),
    $("lang-bars"),
    d.clickhouse.daily,
    d.clickhouse.languages
  );
  updateSqlDrawer(d.clickhouse.daily, d.clickhouse.languages);
}

function renderCaseAsset(asset) {
  if (!asset) return;
  const d = state.activeDossier;

  $("asset-title-bar").textContent = asset.title;
  $("asset-kind-pill").textContent = asset.photo ? `${asset.kind.toUpperCase()} + PHOTO` : asset.kind.toUpperCase();

  const gateEl = $("plate-locked-gate");
  const stackEl = $("xray-stack");
  const frostedPill = $("frosted-note-pill");
  if (asset.locked) {
    $("asset-source-pill").textContent = "SEALED";
    if (frostedPill) frostedPill.classList.add("hidden");
    $("xray-photo").classList.remove("mystery-frosted");
    gateEl.classList.remove("hidden");
    stackEl.classList.add("hidden");
    $("svg-stage").classList.remove("is-map");
    $("locked-plate-title").textContent = asset.tab_label;
    $("locked-plate-desc").textContent =
      `Unlock this evidence plate to narrow down the 4 lookalike suspects. Unlocking deducts ${asset.unlock_cost} pts from your case bounty.`;
    $("btn-unlock-plate").textContent = `Unlock ${asset.tab_label} (−${asset.unlock_cost} pts)`;
    $("btn-unlock-plate").onclick = () => unlockEvidencePlate(asset.id);
    $("btn-gate-explorer").onclick = () => setPlayMode("explorer");
    $("xray-controls").classList.add("disabled");
    $("lang-controls").classList.add("hidden");
    $("clue-counter-pill").textContent = "Locked plate";
    $("clues-chips").innerHTML = `<span class="mono-muted">Unlock this plate above to inspect its embedded SVG &lt;text&gt; clues.</span>`;
    return;
  }

  gateEl.classList.add("hidden");
  stackEl.classList.remove("hidden");

  const srcMap = {
    espresso_cache: "ESPRESSO SVG",
    espresso_live: "ESPRESSO LIVE",
    clickhouse_svg: "CLICKHOUSE SVG",
    fallback_svg: "LOCAL SVG (NOT ESPRESSO)",
  };
  $("asset-source-pill").textContent = srcMap[asset.source] || "SVG";

  $("btn-quiz-toggle").classList.toggle("active", state.quizModeActive);
  $("quiz-toggle-label").textContent = state.quizModeActive ? "Quiz Mode: ON" : "Quiz / Redact <text>";

  const hasPhoto = Boolean(asset.png_url);
  const shouldFrostPhoto = !d.unlocked && hasPhoto && asset.kind === "drawing";
  $("xray-photo").classList.toggle("mystery-frosted", shouldFrostPhoto);
  if (frostedPill) frostedPill.classList.toggle("hidden", !shouldFrostPhoto);
  $("xray-controls").classList.toggle("disabled", !hasPhoto);
  $("xray-slider").value = String(state.xrayOpacity);
  $("xray-pct-readout").textContent = `${state.xrayOpacity}%`;

  const langControls = $("lang-controls");
  if (asset.multilingual && (asset.languages || []).length > 1) {
    langControls.classList.remove("hidden");
    $("lang-select").innerHTML = languageOptionsHtml(asset.languages);
    $("lang-select").value = asset.language || "en";
  } else {
    langControls.classList.add("hidden");
  }

  mountInteractiveSvg({
    mountEl: $("svg-mount"),
    photoEl: $("xray-photo"),
    stackEl,
    stageEl: $("svg-stage"),
    asset,
    revealedSet: state.revealedLocal,
    xrayOpacity: state.xrayOpacity,
    crispLabels: state.crispLabels,
    readoutEl: $("xray-pct-readout"),
    counterEl: $("clue-counter-pill"),
    chipsEl: $("clues-chips"),
    shouldRedactFn: ({ clueKind, isSpoiler, totalCount }) => {
      if (state.quizModeActive) {
        return totalCount <= 14 ? true : clueKind !== "number";
      }
      if (!d.unlocked) {
        if (isSpoiler) return true;
        if (!["chart", "lang_chart"].includes(asset.kind) && clueKind === "label") return true;
      }
      return false;
    },
    onRevealClue: async ({ assetId, clueId }) => {
      let realText = null;
      if (!d.unlocked) {
        try {
          const res = await gamePost("clue", { asset_id: assetId, clue_id: clueId, language: asset.language });
          d.progress = res.progress;
          realText = res.clue_text || null;
          if (realText) {
            state.revealedServerTexts.set(`${assetId}:${clueId}`, realText);
            // Update local clue metadata so chip strip updates accurately
            const targetClue = (asset.clues || []).find((x) => x.id === clueId);
            if (targetClue) {
              targetClue.text = realText;
              targetClue.redacted = false;
            }
          }
          renderScoreBreakdown(res.progress);
        } catch {
          // Non-fatal
        }
      }
      // Re-render chips & SVG counter cleanly
      renderCaseAsset(asset);
      return realText;
    },
  });
}

async function unlockEvidencePlate(assetId) {
  try {
    await gamePost("unlock", { asset_id: assetId });
    if (assetId !== "tavily") {
      state.activeAssetId = assetId;
    }
    await reloadActive();
  } catch (err) {
    alert(`Unlock failed: ${err.message}`);
  }
}

function renderTavilyPanel(container, report, allowPaidUnlock = false) {
  if (!report || report.locked) {
    const cost = Number(report?.unlock_cost || 150);
    const unlockBtnHtml =
      allowPaidUnlock && cost > 0
        ? `<button type="button" class="btn-primary" id="btn-unlock-tavily">Unlock Dispatch (−${cost} pts)</button>`
        : "";
    container.innerHTML = `
      <div class="tavily-locked">
        <div class="classified-stamp">CLASSIFIED DISPATCH</div>
        <p style="font-size:12.5px; color: var(--ink-muted); margin: 4px 0 10px;">
          ${escapeHtml(report?.teaser || "Solve the mystery to unlock the live Tavily Field Report explaining why this spike happened.")}
        </p>
        <div class="tavily-lock-actions">
          ${unlockBtnHtml}
          <button type="button" class="btn-outline" id="btn-switch-explorer-inline">Explorer Mode</button>
        </div>
      </div>
    `;
    const uBtn = container.querySelector("#btn-unlock-tavily");
    if (uBtn) uBtn.addEventListener("click", () => unlockEvidencePlate("tavily"));
    const eBtn = container.querySelector("#btn-switch-explorer-inline");
    if (eBtn) eBtn.addEventListener("click", () => setPlayMode("explorer"));
    return;
  }

  const cleanAnswer = stripRawHtml(report.answer || "");
  const archived = ["dossier_archive", "offline_fallback"].includes(report.source);
  const sourceNote = archived
    ? `<p class="mono-muted" style="font-size:11px;margin:0 0 6px">Archived dossier summary, not a live Tavily search.</p>`
    : "";
  const sourcesHtml = (report.results || [])
    .map(
      (r) => `
      <a class="tavily-source" href="${escapeHtml(r.url)}" target="_blank" rel="noopener noreferrer">
        <div class="tavily-source-title">${escapeHtml(stripRawHtml(r.title))} ↗</div>
        <div class="tavily-source-snippet">${escapeHtml(stripRawHtml(r.content || ""))}</div>
      </a>`
    )
    .join("");

  container.innerHTML = `
    ${sourceNote}<p class="tavily-answer">${escapeHtml(cleanAnswer)}</p>
    <div class="tavily-sources">${sourcesHtml || '<span class="mono-muted">No web citations cached yet.</span>'}</div>
  `;
}

function renderClickHouseTelemetry(gridEl, sparkEl, langEl, dailyRes, langRes) {
  const m = dailyRes.metrics || {};
  const unitNote = $("telemetry-unit-note");
  if (unitNote && dailyRes.unit) {
    unitNote.textContent = `Unit: ${dailyRes.unit}`;
  }

  gridEl.innerHTML = `
    <div class="stat-box"><div class="stat-label">PEAK DAY (en.wiki)</div><div class="stat-value">${fmtNum(m.peak_views)}</div></div>
    <div class="stat-box"><div class="stat-label">BASELINE MEDIAN</div><div class="stat-value">${fmtNum(m.median_views)}</div></div>
    <div class="stat-box"><div class="stat-label">SPIKE RATIO</div><div class="stat-value" style="color:var(--crimson)">${m.spike_multiplier || 1}×</div></div>
    <div class="stat-box"><div class="stat-label">CH ENGINE TIME</div><div class="stat-value">${escapeHtml(fmtLatency(dailyRes))}</div></div>
  `;

  if (sparkEl) {
    const pts = dailyRes.data || [];
    const maxV = Math.max(...pts.map((p) => Number(p.views || 0)), 1);
    const w = 300;
    const h = 60;
    const poly = pts
      .map((p, i) => {
        const x = (i / Math.max(pts.length - 1, 1)) * (w - 8) + 4;
        const y = h - 6 - (Number(p.views || 0) / maxV) * (h - 14);
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      })
      .join(" ");
    sparkEl.innerHTML = `
      <svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">
        <polyline points="${poly}" fill="none" stroke="#b9322c" stroke-width="2.5" stroke-linejoin="round"/>
      </svg>
    `;
  }

  if (langEl) {
    const langUnit = $("lang-unit-note");
    if (langRes?.locked) {
      if (langUnit) langUnit.textContent = "Language Mix sealed — unlock plate (−60 pts) to inspect";
      langEl.innerHTML = `<button type="button" class="btn-outline" style="width:100%" id="btn-inline-unlock-lang">Unlock Language Mix (−60 pts)</button>`;
      const b = langEl.querySelector("#btn-inline-unlock-lang");
      if (b) b.addEventListener("click", () => unlockEvidencePlate("lang_mix"));
    } else if (langRes?.data?.length) {
      if (langUnit) langUnit.textContent = langRes.unit || "3-day peak window across Wikipedia editions";
      const maxL = Math.max(...langRes.data.map((r) => Number(r.views || 0)), 1);
      langEl.innerHTML = langRes.data
        .slice(0, 6)
        .map((r) => {
          const pct = Math.max(4, Math.round((Number(r.views || 0) / maxL) * 100));
          return `
            <div class="lang-bar-row">
              <strong>${escapeHtml(r.project)}</strong>
              <div class="lang-bar-track"><div class="lang-bar-fill" style="width:${pct}%"></div></div>
              <span style="text-align:right">${fmtNum(r.views)}</span>
            </div>
          `;
        })
        .join("");
    }
  }
}

function updateSqlDrawer(dailyRes, langRes) {
  if (dailyRes) {
    $("sql-daily-code").textContent = dailyRes.sql || "";
    $("sql-daily-meta").textContent = `${dailyRes.source || "snapshot"} · ${fmtLatency(dailyRes)} · ${dailyRes.rows_note || ""}`;
  }
  if (langRes) {
    $("sql-lang-code").textContent = langRes.sql || "";
    $("sql-lang-meta").textContent = `${langRes.source || "snapshot"} · ${fmtLatency(langRes)} · ${langRes.unit || ""}`;
  } else {
    $("sql-lang-code").textContent = "-- Free Explore runs the full-year primary spike scan on wiki.wikistat";
    $("sql-lang-meta").textContent = "—";
  }
}

async function submitCaseGuess(payload) {
  const feedbackEl = $("guess-feedback");
  try {
    const res = await gamePost("guess", payload);

    // Streak is a per-browser vanity counter: first-time solves extend it, counted misses reset it.
    const streak = readStreak();
    if (res.correct && res.first_solve && res.score_awarded > 0) {
      streak.streak += 1;
      streak.best = Math.max(streak.best, streak.streak);
    } else if (!res.correct && res.counted) {
      streak.streak = 0;
    }
    writeStreak(streak);
    updateHeaderProgress();
    renderCaseRail();

    if (res.correct || res.progress?.failed) {
      await reloadActive();
    } else {
      feedbackEl.textContent = res.feedback;
      feedbackEl.className = "guess-feedback feedback-error";
      feedbackEl.classList.remove("hidden");
      if (state.activeDossier) {
        state.activeDossier.progress = res.progress;
        renderScoreBreakdown(res.progress);
      }
    }
  } catch (err) {
    feedbackEl.textContent = err.message;
    feedbackEl.className = "guess-feedback feedback-error";
    feedbackEl.classList.remove("hidden");
  }
}

// Wordle-style share text for the daily case. Plates: 🟨 opened, ⬜ left sealed.
// Guesses: 🟥 per miss, 🟩 for the solve. 👀 if Explorer mode was peeked.
function buildShareText() {
  const s = dailyState();
  if (!s || !state.daily) return "";
  const summary = state.casesSummary.find((c) => c.id === state.daily.case_id);
  const plateIds = [...(summary?.asset_ids || []), "tavily"];
  const plates = plateIds
    .map((id) => ((id === "tavily" ? s.tavily : (s.unlocked || []).includes(id)) ? "🟨" : "⬜"))
    .join("");
  const guesses = "🟥".repeat(Number(s.attempts || 0)) + (s.solved ? "🟩" : "");
  const clues = (s.revealed || []).length;
  const misses = Number(s.attempts || 0);
  const outcome = s.peeked ? "👀 peeked" : s.solved ? `${fmtNum(s.score)} pts` : "unsolved";
  return [
    `Data Detective #${state.daily.number} 📈 ${plates} ${guesses}`.trim(),
    `${clues} clue${clues === 1 ? "" : "s"}, ${misses} miss${misses === 1 ? "" : "es"} · ${outcome}`,
    state.daily.share_url || window.location.origin,
  ].join("\n");
}

async function copyShareText() {
  const text = buildShareText();
  const btn = $("btn-share");
  try {
    await navigator.clipboard.writeText(text);
    btn.textContent = "Copied!";
  } catch {
    // Clipboard blocked: select the preview so the player can copy manually.
    const range = document.createRange();
    range.selectNodeContents($("share-preview"));
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
    btn.textContent = "Press Ctrl/Cmd+C";
  }
  setTimeout(() => (btn.textContent = "Share result"), 1800);
}

async function handleRelabelCaseAsset(newLang) {
  const d = state.activeDossier;
  if (!d) return;
  const asset = d.assets.find((a) => a.id === state.activeAssetId);
  if (!asset) return;

  $("stage-loading-text").textContent = `Loading cached [${newLang.toUpperCase()}] Espresso labels…`;
  $("stage-loading-sub").textContent = "";
  $("stage-loading").classList.remove("hidden");
  try {
    const res = await api("/api/espresso/relabel", {
      method: "POST",
      body: JSON.stringify({
        case_id: state.activeCaseId,
        asset_id: asset.id,
        language: newLang,
        mode: state.playMode,
        state: getActiveToken(),
      }),
    });
    saveActiveToken(res.state);
    Object.assign(asset, {
      svg: res.svg,
      png_url: res.png_url || asset.png_url,
      clues: res.clues,
      stats: res.stats,
      language: res.language,
      source: res.source,
      title: res.title,
    });
    renderCaseAsset(asset);
  } catch (err) {
    alert(`Could not re-label visual: ${err.message}`);
  } finally {
    $("stage-loading").classList.add("hidden");
  }
}

// =========================================================================
// FREE EXPLORE RABBIT HOLE
// =========================================================================

async function runFreeExplore(topic, year, language) {
  const pipe = $("explore-pipeline");
  const errEl = $("explore-error");
  errEl.classList.add("hidden");
  pipe.classList.remove("hidden");
  $("btn-launch-explore").disabled = true;
  $("btn-launch-explore").textContent = "Investigating...";

  ["pipe-1", "pipe-2", "pipe-3"].forEach((id, i) => $(id).classList.toggle("active", i === 0));
  const timer1 = setTimeout(() => $("pipe-2").classList.add("active"), 1800);
  const timer2 = setTimeout(() => $("pipe-3").classList.add("active"), 3800);

  try {
    const data = await api("/api/explore", {
      method: "POST",
      body: JSON.stringify({ topic, year: Number(year), language }),
    });

    if (!data.found) {
      errEl.textContent = data.message || "No Wikipedia data found for that topic.";
      errEl.classList.remove("hidden");
      $("explore-results").classList.add("hidden");
      return;
    }

    state.exploreData = data;
    state.exploreAssetId = "chart";
    state.exploreQuizActive = false;
    state.exploreRevealed = new Set();
    renderExploreResults();
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove("hidden");
  } finally {
    clearTimeout(timer1);
    clearTimeout(timer2);
    pipe.classList.add("hidden");
    $("btn-launch-explore").disabled = false;
    $("btn-launch-explore").textContent = "Launch Investigation";
  }
}

function renderExploreResults() {
  const data = state.exploreData;
  if (!data) return;

  $("explore-results").classList.remove("hidden");
  const m = data.clickhouse.metrics;
  $("exp-wiki-badge").textContent = `wiki.wikistat · ${data.wiki_path} (${data.year})`;
  $("exp-result-title").textContent = data.topic;
  $("exp-spike-mult").textContent = `${m.spike_multiplier}× (+${fmtNum(m.spike_pct)}%)`;
  $("exp-peak-day").textContent = `Peak: ${m.peak_day}`;

  const tabsEl = $("exp-tabs");
  tabsEl.innerHTML = data.assets
    .map((a) => {
      const active = a.id === state.exploreAssetId ? "active" : "";
      return `<button class="ev-tab ${active}" data-exp-asset="${escapeHtml(a.id)}">${escapeHtml(a.tab_label)}</button>`;
    })
    .join("");

  tabsEl.querySelectorAll(".ev-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.exploreAssetId = btn.dataset.expAsset;
      renderExploreResults();
    });
  });

  const asset = data.assets.find((a) => a.id === state.exploreAssetId) || data.assets[0];
  $("exp-asset-title").textContent = asset.title;
  $("exp-asset-source").textContent = asset.source.startsWith("espresso") ? "ESPRESSO SVG" : "CLICKHOUSE SVG (LOCAL)";
  $("exp-quiz-toggle").classList.toggle("active", state.exploreQuizActive);

  const hasPhoto = Boolean(asset.png_url);
  $("exp-xray-controls").classList.toggle("disabled", !hasPhoto);
  $("exp-xray-slider").value = String(state.exploreXrayOpacity);
  $("exp-xray-pct-readout").textContent = `${state.exploreXrayOpacity}%`;

  $("exp-lang-controls").classList.add("hidden");
  const notice = $("explore-notice");
  notice.textContent = data.notice || "";
  notice.classList.toggle("hidden", !data.notice);

  mountInteractiveSvg({
    mountEl: $("exp-svg-mount"),
    photoEl: $("exp-xray-photo"),
    stackEl: $("exp-xray-stack"),
    stageEl: $("exp-svg-stage"),
    asset,
    revealedSet: state.exploreRevealed,
    xrayOpacity: state.exploreXrayOpacity,
    crispLabels: state.exploreCrispLabels,
    readoutEl: $("exp-xray-pct-readout"),
    counterEl: $("exp-clue-count"),
    chipsEl: null,
    shouldRedactFn: ({ clueKind, totalCount }) => {
      if (!state.exploreQuizActive) return false;
      return totalCount <= 14 ? true : clueKind !== "number";
    },
    onRevealClue: async () => {
      renderExploreResults();
      return null;
    },
  });

  renderTavilyPanel($("exp-tavily-body"), data.tavily, false);
  renderClickHouseTelemetry($("exp-telemetry-grid"), null, null, data.clickhouse.daily, null);
  updateSqlDrawer(data.clickhouse.daily, null);
}

// =========================================================================
// VIEW & EVENT WIRING
// =========================================================================

function setView(viewName) {
  state.view = viewName;
  $("view-cases").classList.toggle("hidden", viewName !== "cases");
  $("view-explore").classList.toggle("hidden", viewName !== "explore");
  $("nav-cases").classList.toggle("active", viewName === "cases");
  $("nav-explore").classList.toggle("active", viewName === "explore");
}

function setPlayMode(mode) {
  const p = state.activeDossier?.progress;
  if (
    mode === "explorer" &&
    state.view === "cases" &&
    p &&
    !p.solved &&
    !p.failed &&
    !p.explorer_peeked &&
    !window.confirm("Explorer mode reveals the answer. This case will stop awarding points (even after a replay). Continue?")
  ) {
    return;
  }
  state.playMode = mode;
  $("btn-mode-mystery").classList.toggle("active", mode === "mystery");
  $("btn-mode-explorer").classList.toggle("active", mode === "explorer");
  if (state.view === "cases") {
    reloadActive();
  }
}

function wireEvents() {
  $("nav-cases").addEventListener("click", () => setView("cases"));
  $("nav-explore").addEventListener("click", () => setView("explore"));
  $("btn-mode-mystery").addEventListener("click", () => setPlayMode("mystery"));
  $("btn-mode-explorer").addEventListener("click", () => setPlayMode("explorer"));
  $("btn-daily-case").addEventListener("click", () => selectDaily());
  $("btn-share").addEventListener("click", copyShareText);

  // Reset MY progress: clears only this browser's saved tokens. Nothing on the server changes.
  $("btn-reset-all").addEventListener("click", async () => {
    if (!window.confirm("Clear all of your saved progress in this browser? Other players are not affected.")) return;
    $("solved-subject").textContent = "";
    $("solved-explanation").textContent = "";
    store.clearAll();
    state.revealedLocal = new Set();
    state.revealedServerTexts = new Map();
    state.activeDossier = null;
    updateHeaderProgress();
    renderCaseRail();
    setPlayMode("mystery");
  });

  // SQL Drawer
  const toggleDrawer = () => $("sql-drawer").classList.toggle("hidden");
  $("btn-toggle-sql").addEventListener("click", toggleDrawer);
  $("btn-close-sql").addEventListener("click", () => $("sql-drawer").classList.add("hidden"));
  $("btn-open-sql-inline").addEventListener("click", () => $("sql-drawer").classList.remove("hidden"));
  $("btn-exp-sql").addEventListener("click", () => $("sql-drawer").classList.remove("hidden"));

  // Quiz / Redact toggle & Reveal All (Cases)
  $("btn-quiz-toggle").addEventListener("click", () => {
    state.quizModeActive = !state.quizModeActive;
    const asset = state.activeDossier?.assets.find((a) => a.id === state.activeAssetId);
    if (asset) renderCaseAsset(asset);
  });

  $("btn-reveal-all").addEventListener("click", async () => {
    const d = state.activeDossier;
    const asset = d?.assets.find((a) => a.id === state.activeAssetId);
    if (!asset || asset.locked) return;
    if (!d.unlocked) {
      // Reveal each server-redacted clue cleanly through the API
      const redactedClues = (asset.clues || []).filter((c) => c.redacted);
      if (redactedClues.length && !window.confirm(`Reveal ${redactedClues.length} labels? Each costs 25–50 pts.`)) return;
      for (const c of redactedClues) {
        const res = await gamePost("clue", { asset_id: asset.id, clue_id: c.id, language: asset.language });
        d.progress = res.progress;
        if (res.clue_text) {
          c.text = res.clue_text;
          c.redacted = false;
          state.revealedServerTexts.set(`${asset.id}:${c.id}`, res.clue_text);
        }
        state.revealedLocal.add(`${asset.id}:${c.id}`);
      }
      renderScoreBreakdown(d.progress);
    } else {
      (asset.clues || []).forEach((c) => state.revealedLocal.add(`${asset.id}:${c.id}`));
    }
    renderCaseAsset(asset);
  });

  // X-Ray opacity slider (Cases)
  const onCaseSlider = (e) => {
    state.xrayOpacity = Number(e.target.value);
    applyXrayBlend($("svg-mount"), $("xray-photo"), state.xrayOpacity, state.crispLabels, $("xray-pct-readout"));
  };
  $("xray-slider").addEventListener("input", onCaseSlider);
  $("xray-slider").addEventListener("change", onCaseSlider);

  document.querySelectorAll(".mini-preset").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.xrayOpacity = Number(btn.dataset.xray);
      $("xray-slider").value = String(state.xrayOpacity);
      applyXrayBlend($("svg-mount"), $("xray-photo"), state.xrayOpacity, state.crispLabels, $("xray-pct-readout"));
    });
  });

  $("chk-crisp-labels").addEventListener("change", (e) => {
    state.crispLabels = e.target.checked;
    applyXrayBlend($("svg-mount"), $("xray-photo"), state.xrayOpacity, state.crispLabels, $("xray-pct-readout"));
  });

  $("lang-select").addEventListener("change", (e) => handleRelabelCaseAsset(e.target.value));

  // Deduction form & reset
  $("guess-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const val = $("guess-input").value.trim();
    if (val) submitCaseGuess({ guess: val });
  });

  $("btn-reset-case").addEventListener("click", async () => {
    $("solved-subject").textContent = "";
    $("solved-explanation").textContent = "";
    await gamePost("reset");
    updateHeaderProgress();
    state.revealedServerTexts = new Map();
    renderCaseRail();
    setPlayMode("mystery");
  });

  // Free Explore form & presets
  $("explore-form").addEventListener("submit", (e) => {
    e.preventDefault();
    runFreeExplore($("exp-topic").value.trim(), $("exp-year").value, $("exp-lang").value);
  });

  document.querySelectorAll(".chip-btn").forEach((chip) => {
    chip.addEventListener("click", () => {
      $("exp-topic").value = chip.dataset.topic;
      $("exp-year").value = chip.dataset.year;
      runFreeExplore(chip.dataset.topic, chip.dataset.year, $("exp-lang").value);
    });
  });

  $("exp-quiz-toggle").addEventListener("click", () => {
    state.exploreQuizActive = !state.exploreQuizActive;
    state.exploreRevealed = new Set();
    renderExploreResults();
  });
  $("exp-reveal-all").addEventListener("click", () => {
    const asset = state.exploreData?.assets.find((a) => a.id === state.exploreAssetId);
    if (!asset) return;
    (asset.clues || []).forEach((c) => state.exploreRevealed.add(`${asset.id}:${c.id}`));
    renderExploreResults();
  });

  const onExpSlider = (e) => {
    state.exploreXrayOpacity = Number(e.target.value);
    applyXrayBlend(
      $("exp-svg-mount"),
      $("exp-xray-photo"),
      state.exploreXrayOpacity,
      state.exploreCrispLabels,
      $("exp-xray-pct-readout")
    );
  };
  $("exp-xray-slider").addEventListener("input", onExpSlider);
  $("exp-xray-slider").addEventListener("change", onExpSlider);
  $("exp-crisp-labels").addEventListener("change", (e) => {
    state.exploreCrispLabels = e.target.checked;
    applyXrayBlend(
      $("exp-svg-mount"),
      $("exp-xray-photo"),
      state.exploreXrayOpacity,
      state.exploreCrispLabels,
      $("exp-xray-pct-readout")
    );
  });
}

wireEvents();
loadInitialData().catch((err) => {
  console.error("Failed to initialize Data Detective:", err);
  $("case-title").textContent = `Initialization error: ${err.message}`;
});
