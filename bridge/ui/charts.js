// charts.js — Pure offline SVG visualization components.
window.CCP = window.CCP || {};

CCP.charts = {
  wireSvg(active = false) {
    return `<svg class="f-wire ${active ? "active" : ""}" viewBox="0 0 24 22" preserveAspectRatio="none"><path d="M0 11 C 7 11, 17 11, 24 11"/></svg>`;
  },

  stackedDailyBars(svgId, rows, tooltipEl) {
    const svg = document.getElementById(svgId);
    if (!svg) return;
    if (!rows.length) {
      svg.innerHTML = `<text x="360" y="130" text-anchor="middle" fill="#78849a" font-size="14">当前窗口无数据</text>`;
      return;
    }
    const W = 720, H = 260, pad = { l: 58, r: 10, t: 18, b: 34 };
    const plotW = W - pad.l - pad.r;
    const plotH = H - pad.t - pad.b;
    const maxVal = Math.max(1, ...rows.map((d) => d.total || 0));
    const parts = [];

    for (let i = 0; i <= 4; i++) {
      const y = pad.t + plotH - (plotH * i) / 4;
      parts.push(`<line x1="${pad.l}" y1="${y}" x2="${W - pad.r}" y2="${y}" stroke="rgba(255,255,255,0.06)"/>`);
      parts.push(`<text x="${pad.l - 10}" y="${y + 4}" text-anchor="end" fill="#78849a" font-size="11.5" font-family="var(--font-mono)">${CCP.fmtTok((maxVal * i) / 4)}</text>`);
    }

    const slot = plotW / rows.length;
    const bw = Math.max(8, Math.min(44, slot * 0.42));
    const stride = Math.max(1, Math.ceil(rows.length / 9));

    rows.forEach((d, idx) => {
      const x = pad.l + idx * slot + (slot - bw) / 2;
      const ch = ((d.cache_read_input_tokens || 0) / maxVal) * plotH;
      const fh = ((d.input_tokens || 0) / maxVal) * plotH;
      const oh = ((d.output_tokens || 0) / maxVal) * plotH;
      let y = pad.t + plotH;
      let segs = "";
      if (ch > 0) {
        y -= ch;
        segs += `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${bw.toFixed(1)}" height="${ch.toFixed(1)}" rx="2" fill="#2dd4bf" opacity="0.88"/>`;
      }
      if (fh > 0) {
        y -= fh;
        segs += `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${bw.toFixed(1)}" height="${fh.toFixed(1)}" fill="#38bdf8"/>`;
      }
      if (oh > 0) {
        y -= oh;
        segs += `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${bw.toFixed(1)}" height="${Math.max(2, oh).toFixed(1)}" rx="2" fill="#fbbf24"/>`;
      }
      parts.push(`<g class="bar-hit" data-i="${idx}" style="cursor:pointer"><rect x="${(pad.l + idx * slot).toFixed(1)}" y="${pad.t}" width="${slot.toFixed(1)}" height="${plotH}" fill="transparent"/>${segs}</g>`);
      const isLast = idx === rows.length - 1;
      const farFromLast = rows.length - 1 - idx >= Math.max(2, Math.ceil(stride * 0.6));
      if (isLast || (idx % stride === 0 && farFromLast)) {
        parts.push(`<text x="${(x + bw / 2).toFixed(1)}" y="${H - 10}" text-anchor="middle" fill="#78849a" font-size="11.5" font-family="var(--font-mono)">${CCP.esc(d.key.slice(5))}</text>`);
      }
    });

    svg.innerHTML = parts.join("");
    if (!tooltipEl) return;

    svg.querySelectorAll(".bar-hit").forEach((g) => {
      g.addEventListener("mouseenter", () => {
        const d = rows[Number(g.dataset.i)];
        tooltipEl.innerHTML = `
          <div class="tt-h">${CCP.esc(d.key)} · ${d.requests} req</div>
          <div class="tt-r"><span style="color:#38bdf8">Fresh</span><span class="mono">${CCP.fmtTok(d.input_tokens)}</span></div>
          <div class="tt-r"><span style="color:#2dd4bf">Cache</span><span class="mono">${CCP.fmtTok(d.cache_read_input_tokens)} (${d.cache_hit_pct}%)</span></div>
          <div class="tt-r"><span style="color:#fbbf24">Output</span><span class="mono">${CCP.fmtTok(d.output_tokens)}</span></div>
          <div class="tt-r" style="color:#fff"><span>总计</span><span class="mono">${CCP.fmtTok(d.total)}</span></div>
        `;
        tooltipEl.classList.add("show");
      });
      g.addEventListener("mousemove", (ev) => {
        const lx = Math.min(window.innerWidth - 210, Math.max(12, ev.clientX + 14));
        const ty = Math.min(window.innerHeight - 150, Math.max(12, ev.clientY - 24));
        tooltipEl.style.left = lx + "px";
        tooltipEl.style.top = ty + "px";
      });
      g.addEventListener("mouseleave", () => tooltipEl.classList.remove("show"));
    });
  },

  latencySpectrum(containerEl, lat) {
    if (!containerEl) return;
    const items = [
      ["等待上游", "queue_ms"],
      ["首字 TTFT", "ttft_ms"],
      ["生成尾段", "duration_ms"],
      ["端到端", "total_ms"],
      ["上游自报", "upstream_ms"],
      ["桥接开销", "overhead_ms"],
    ].filter(([, k]) => lat[k]);
    if (!items.length) {
      containerEl.innerHTML = `<div class="empty">暂无延迟样本</div>`;
      return;
    }
    const maxP95 = Math.max(1, ...items.map(([, k]) => lat[k].p95 || 0));
    containerEl.innerHTML = items
      .map(([lbl, k]) => {
        const st = lat[k];
        const p50 = Math.min(100, (100 * st.p50) / maxP95);
        const p95 = Math.min(100, (100 * st.p95) / maxP95);
        return `
          <div class="spec-row">
            <div class="spec-label">${lbl}</div>
            <div class="spec-axis">
              <div class="spec-range" style="left:${p50.toFixed(1)}%;width:${Math.max(1, p95 - p50).toFixed(1)}%"></div>
              <div class="spec-dot" style="left:${p50.toFixed(1)}%"></div>
            </div>
            <div class="spec-val">${CCP.fmtMs(st.p50)} <span>→ ${CCP.fmtMs(st.p95)}</span></div>
          </div>
        `;
      })
      .join("");
  },

  quotaRing(pct) {
    const p = Math.max(0, Math.min(100, Number(pct || 0)));
    const c = 2 * Math.PI * 26;
    const off = c * (1 - p / 100);
    const col = p < 15 ? "#fbbf24" : "#34d399";
    return `
      <svg width="64" height="64" viewBox="0 0 64 64">
        <circle cx="32" cy="32" r="26" fill="none" stroke="rgba(255,255,255,0.08)" stroke-width="5"/>
        <circle cx="32" cy="32" r="26" fill="none" stroke="${col}" stroke-width="5" stroke-dasharray="${c.toFixed(1)}" stroke-dashoffset="${off.toFixed(1)}" stroke-linecap="round" transform="rotate(-90 32 32)"/>
        <text x="32" y="36" text-anchor="middle" fill="#fff" font-size="12.5" font-family="var(--font-mono)" font-weight="600">${Math.round(p)}%</text>
      </svg>
    `;
  },

  /**
   * Glowing smooth spline oscilloscope for real-time TPS / TTFT / total latency.
   */
  liveSpline(svgId, series, metric, tooltipEl) {
    const svg = document.getElementById(svgId);
    if (!svg) return;

    const metaMap = {
      tps: { label: "Decode TPS", color: "#38bdf8", glow: "rgba(56,189,248,0.28)", fmt: (v) => `${Number(v).toFixed(1)} tok/s`, tick: (v) => `${Math.round(v)}` },
      ttft_ms: { label: "首字 TTFT", color: "#2dd4bf", glow: "rgba(45,212,191,0.26)", fmt: (v) => CCP.fmtMs(v), tick: (v) => CCP.fmtMs(v) },
      total_ms: { label: "端到端延迟", color: "#fbbf24", glow: "rgba(251,191,36,0.24)", fmt: (v) => CCP.fmtMs(v), tick: (v) => CCP.fmtMs(v) },
    };
    const cfg = metaMap[metric] || metaMap.tps;

    const pts = (series || [])
      .map((item, idx) => ({ item, idx, val: item[metric] }))
      .filter((p) => typeof p.val === "number" && !Number.isNaN(p.val) && p.val >= 0);

    if (pts.length < 2) {
      svg.innerHTML = `<text x="410" y="135" text-anchor="middle" fill="#78849a" font-size="14">${cfg.label} 样本不足，等待更多实时流式请求…</text>`;
      return;
    }

    const W = 820, H = 270;
    const pad = { l: 62, r: 22, t: 24, b: 36 };
    const plotW = W - pad.l - pad.r;
    const plotH = H - pad.t - pad.b;

    const vals = pts.map((p) => p.val);
    const maxV = Math.max(1, ...vals) * 1.16;
    const sorted = [...vals].sort((a, b) => a - b);
    const medV = sorted[Math.floor(sorted.length / 2)];

    const xOf = (i) => pad.l + (plotW * i) / (pts.length - 1);
    const yOf = (v) => pad.t + plotH - (v / maxV) * plotH;

    // Build smooth Catmull-Rom / cubic Bezier path
    const coords = pts.map((p, i) => ({ x: xOf(i), y: yOf(p.val), ...p }));
    let lineD = `M ${coords[0].x.toFixed(1)} ${coords[0].y.toFixed(1)}`;
    for (let i = 0; i < coords.length - 1; i++) {
      const p0 = coords[Math.max(0, i - 1)];
      const p1 = coords[i];
      const p2 = coords[i + 1];
      const p3 = coords[Math.min(coords.length - 1, i + 2)];
      const c1x = p1.x + (p2.x - p0.x) / 6;
      const c1y = Math.max(pad.t, Math.min(pad.t + plotH, p1.y + (p2.y - p0.y) / 6));
      const c2x = p2.x - (p3.x - p1.x) / 6;
      const c2y = Math.max(pad.t, Math.min(pad.t + plotH, p2.y - (p3.y - p1.y) / 6));
      lineD += ` C ${c1x.toFixed(1)} ${c1y.toFixed(1)}, ${c2x.toFixed(1)} ${c2y.toFixed(1)}, ${p2.x.toFixed(1)} ${p2.y.toFixed(1)}`;
    }
    const baseY = pad.t + plotH;
    const areaD = `${lineD} L ${coords[coords.length - 1].x.toFixed(1)} ${baseY.toFixed(1)} L ${coords[0].x.toFixed(1)} ${baseY.toFixed(1)} Z`;

    const gradId = `liveGrad-${metric}`;
    const glowId = `liveGlow-${metric}`;
    const parts = [
      `<defs>
        <linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="${cfg.color}" stop-opacity="0.32"/>
          <stop offset="85%" stop-color="${cfg.color}" stop-opacity="0.02"/>
          <stop offset="100%" stop-color="${cfg.color}" stop-opacity="0"/>
        </linearGradient>
        <filter id="${glowId}" x="-20%" y="-20%" width="140%" height="140%">
          <feGaussianBlur stdDeviation="3.2" result="blur"/>
          <feMerge><feMergeNode in="blur"/><feMergeNode in="SourceGraphic"/></feMerge>
        </filter>
      </defs>`,
    ];

    // Gridlines & Y labels
    for (let i = 0; i <= 4; i++) {
      const y = pad.t + plotH - (plotH * i) / 4;
      const v = (maxV * i) / 4;
      parts.push(`<line x1="${pad.l}" y1="${y}" x2="${W - pad.r}" y2="${y}" stroke="rgba(255,255,255,0.055)"/>`);
      parts.push(`<text x="${pad.l - 10}" y="${y + 4}" text-anchor="end" fill="#78849a" font-size="11" font-family="var(--font-mono)">${CCP.esc(cfg.tick(v))}</text>`);
    }

    // Dashed median reference line
    const my = yOf(medV);
    parts.push(`<line x1="${pad.l}" y1="${my.toFixed(1)}" x2="${W - pad.r}" y2="${my.toFixed(1)}" stroke="${cfg.color}" stroke-opacity="0.38" stroke-dasharray="4 5"/>`);
    parts.push(`<text x="${W - pad.r}" y="${Math.max(pad.t + 10, my - 6).toFixed(1)}" text-anchor="end" fill="${cfg.color}" font-size="10.5" font-family="var(--font-mono)" opacity="0.88">p50 ${CCP.esc(cfg.tick(medV))}</text>`);

    // Area + glowing spline
    parts.push(`<path d="${areaD}" fill="url(#${gradId})"/>`);
    parts.push(`<path d="${lineD}" fill="none" stroke="${cfg.color}" stroke-width="2.4" stroke-linecap="round" filter="url(#${glowId})"/>`);

    // X time ticks (first, mid, last)
    [0, Math.floor((coords.length - 1) / 2), coords.length - 1].forEach((idx) => {
      const c = coords[idx];
      const lbl = (c.item.ts || "").slice(11, 19) || `#${idx + 1}`;
      parts.push(`<text x="${c.x.toFixed(1)}" y="${H - 10}" text-anchor="${idx === 0 ? "start" : (idx === coords.length - 1 ? "end" : "middle")}" fill="#78849a" font-size="11" font-family="var(--font-mono)">${CCP.esc(lbl)}</text>`);
    });

    // Subtle dots + pulsing live head dot
    coords.forEach((c, i) => {
      if (i === coords.length - 1) {
        parts.push(`<circle cx="${c.x.toFixed(1)}" cy="${c.y.toFixed(1)}" r="10" fill="${cfg.glow}" class="pulse-ring"/>`);
        parts.push(`<circle cx="${c.x.toFixed(1)}" cy="${c.y.toFixed(1)}" r="4.5" fill="#fff" stroke="${cfg.color}" stroke-width="2.2"/>`);
      } else if (c.item.error) {
        parts.push(`<circle cx="${c.x.toFixed(1)}" cy="${c.y.toFixed(1)}" r="4" fill="#fb7185"/>`);
      }
    });

    // Crosshair + interactive hit zones
    parts.push(`<line id="spCross-${metric}" x1="0" y1="${pad.t}" x2="0" y2="${baseY}" stroke="rgba(255,255,255,0.22)" stroke-dasharray="3 3" opacity="0"/>`);
    parts.push(`<circle id="spFocus-${metric}" cx="0" cy="0" r="5" fill="#fff" stroke="${cfg.color}" stroke-width="2.2" opacity="0"/>`);

    const stepW = plotW / Math.max(1, coords.length - 1);
    coords.forEach((c, i) => {
      parts.push(`<rect class="sp-hit" data-i="${i}" x="${Math.max(pad.l, c.x - stepW / 2).toFixed(1)}" y="${pad.t}" width="${stepW.toFixed(1)}" height="${plotH}" fill="transparent" style="cursor:crosshair"/>`);
    });

    svg.innerHTML = parts.join("");
    const cross = document.getElementById(`spCross-${metric}`);
    const focus = document.getElementById(`spFocus-${metric}`);

    svg.querySelectorAll(".sp-hit").forEach((rect) => {
      rect.addEventListener("mouseenter", () => {
        const c = coords[Number(rect.dataset.i)];
        const d = c.item;
        if (cross) {
          cross.setAttribute("x1", c.x.toFixed(1));
          cross.setAttribute("x2", c.x.toFixed(1));
          cross.setAttribute("opacity", "1");
        }
        if (focus) {
          focus.setAttribute("cx", c.x.toFixed(1));
          focus.setAttribute("cy", c.y.toFixed(1));
          focus.setAttribute("opacity", "1");
        }
        if (!tooltipEl) return;
        const route = d.upstream_model ? `${d.model} → ${d.upstream_model}` : d.model;
        tooltipEl.innerHTML = `
          <div class="tt-h">${CCP.esc((d.ts || "").slice(11, 19))} · ${CCP.esc(d.source || "unknown")}</div>
          <div class="tt-r" style="color:#fff"><span>${CCP.esc(route)}</span></div>
          <div class="tt-r"><span style="color:#38bdf8">TPS</span><span class="mono">${d.tps != null ? d.tps.toFixed(1) + "/s" : "—"}</span></div>
          <div class="tt-r"><span style="color:#2dd4bf">TTFT</span><span class="mono">${CCP.fmtMs(d.ttft_ms)}</span></div>
          <div class="tt-r"><span style="color:#fbbf24">Total</span><span class="mono">${CCP.fmtMs(d.total_ms)}</span></div>
          <div class="tt-r"><span>Out / Total</span><span class="mono">${CCP.fmtTok(d.output_tokens)} / ${CCP.fmtTok(d.total)}</span></div>
        `;
        tooltipEl.classList.add("show");
      });
      rect.addEventListener("mousemove", (ev) => {
        if (!tooltipEl) return;
        tooltipEl.style.left = Math.min(window.innerWidth - 260, Math.max(12, ev.clientX + 16)) + "px";
        tooltipEl.style.top = Math.min(window.innerHeight - 170, Math.max(12, ev.clientY - 28)) + "px";
      });
      rect.addEventListener("mouseleave", () => {
        if (cross) cross.setAttribute("opacity", "0");
        if (focus) focus.setAttribute("opacity", "0");
        if (tooltipEl) tooltipEl.classList.remove("show");
      });
    });
  },
};
