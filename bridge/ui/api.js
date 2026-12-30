// api.js — Single versioned API client and pure formatting helpers.
window.CCP = window.CCP || {};

CCP.esc = (s) =>
  String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");

CCP.fmtTok = (v) => {
  const n = Number(v || 0);
  if (n >= 1e9) return (n / 1e9).toFixed(2) + "B";
  if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
  if (n >= 1e4) return (n / 1e3).toFixed(1) + "k";
  return n.toLocaleString("en-US");
};

CCP.fmtMs = (v) => {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
  const n = Number(v);
  if (n >= 10000) return (n / 1000).toFixed(1) + "s";
  if (n >= 1000) return (n / 1000).toFixed(2) + "s";
  return Math.round(n) + "ms";
};

CCP.fmtCtx = (v) => {
  if (!v) return "—";
  if (v >= 990000 && v <= 1100000) return "1M";
  return v >= 1000000 ? (v / 1000000).toFixed(1) + "M" : Math.round(v / 1000) + "K";
};

// Ledger timestamps are ISO UTC; all web UI times are displayed in Shanghai
// time (UTC+8, no DST). Manual offset keeps this independent of browser TZ.
CCP.pad2 = (n) => String(n).padStart(2, "0");
CCP.toShanghai = (ts) => {
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return null;
  return new Date(d.getTime() + 8 * 3600 * 1000);
};
CCP.fmtClock = (ts) => {
  const d = CCP.toShanghai(ts);
  if (!d) return "";
  return `${CCP.pad2(d.getUTCHours())}:${CCP.pad2(d.getUTCMinutes())}:${CCP.pad2(d.getUTCSeconds())}`;
};
CCP.fmtDateTime = (ts) => {
  const d = CCP.toShanghai(ts);
  if (!d) return "";
  return `${d.getUTCFullYear()}-${CCP.pad2(d.getUTCMonth() + 1)}-${CCP.pad2(d.getUTCDate())} ${CCP.fmtClock(ts)}`;
};
CCP.fmtShortDateTime = (ts) => {
  const s = CCP.fmtDateTime(ts);
  return s ? s.slice(5) : "";
};

CCP.api = {
  async get(path, params = {}) {
    const qs = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== "" && v !== false) {
        qs.set(k, String(v));
      }
    });
    const url = `/api/v1${path}${qs.toString() ? "?" + qs.toString() : ""}`;
    const r = await fetch(url, { cache: "no-store" });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    return r.json();
  },

  async post(path, body = {}) {
    const r = await fetch(`/api/v1${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok || data.ok === false) {
      throw new Error(data.error || `HTTP ${r.status}`);
    }
    return data;
  },

  status: () => CCP.api.get("/status"),
  live: (days = "7", windowSize = 48, excludeProbes = false) =>
    CCP.api.get("/live", {
      days,
      window: windowSize,
      exclude_probes: excludeProbes ? "1" : "",
    }),
  benchmarks: (days = "7", excludeProbes = false) =>
    CCP.api.get("/benchmarks", {
      days,
      exclude_probes: excludeProbes ? "1" : "",
    }),
  refreshBenchmarks: () => CCP.api.post("/benchmarks/refresh", {}),
  providers: () => CCP.api.get("/providers"),
  detectProvider: (payload) => CCP.api.post("/providers/detect", payload),
  overview: (days, opts = {}) =>
    CCP.api.get("/overview", {
      days,
      source: opts.source || "",
      exclude_probes: opts.excludeProbes ? "1" : "",
    }),
  requests: (opts = {}) =>
    CCP.api.get("/requests", {
      days: opts.days || "7",
      limit: opts.limit || 150,
      status: opts.status || "",
      source: opts.source || "",
      exclude_probes: opts.excludeProbes ? "1" : "",
      q: opts.q || "",
    }),
  report: (period = "day", key = "", includeProbes = false) =>
    CCP.api.get("/report", {
      period,
      key: key || "",
      include_probes: includeProbes ? "1" : "",
    }),
  probe: (target = "") => CCP.api.post("/probe", { target }),
  switchProvider: (provider, model = "") =>
    CCP.api.post("/switch", { provider, model }),
};
