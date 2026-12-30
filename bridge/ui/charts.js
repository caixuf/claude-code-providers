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
};
