// app.js — View orchestration and interaction layer (uses CCP.api & CCP.charts).
(() => {
  const { esc, fmtTok, fmtMs, fmtCtx, api, charts } = window.CCP;
  const $ = (id) => document.getElementById(id);

  const state = {
    tab: "cockpit",
    days: "7",
    groupTab: "main",
    ledgerGroupKey: "by_model",
    provFilter: "installed",
    reportPeriod: "day",
    liveMetric: "tps",
    liveAuto: true,
    rankBoard: "intelligence",
    rankSubFilter: "all",
    rankSort: "intelligence_index",
    liveData: null,
    benchmarks: null,
    liveTimer: null,
    excludeProbes: true,
    sourceFilter: "",
    overview: null,
    overview7: null,
    status: null,
    catalog: null,
    requests: [],
    probeMap: {},
    cmdSel: 0,
    toastTimer: null,
  };

  function showToast(html, kind = "ok", undoProvider = null) {
    const t = $("toast");
    t.className = "toast show" + (kind === "err" ? " err" : "");
    t.innerHTML = html + (undoProvider ? `<button type="button" id="undoBtn">撤销</button>` : "");
    if (undoProvider) $("undoBtn").onclick = () => switchProvider(undoProvider, null, true);
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => t.classList.remove("show"), undoProvider ? 7000 : 3200);
  }

  function setTab(tab) {
    state.tab = tab;
    document.querySelectorAll("#navDock button").forEach((b) => b.classList.toggle("on", b.dataset.tab === tab));
    document.querySelectorAll(".view").forEach((v) => v.classList.toggle("on", v.id === "view-" + tab));
    if (tab === "logs" && !state.requests.length) loadRequests();
    if (tab === "ledger" && state.overview) renderLedger(state.overview);
    if (tab === "report" && !state.report) loadReport();
    if (tab === "providers" && !state.catalog) loadProviders();
  }

  async function loadProviders(silent = false) {
    try {
      const cat = await api.providers();
      state.catalog = cat;
      renderProviderCatalog(cat);
    } catch (e) {
      if (!silent) showToast("加载服务商目录失败：" + esc(e.message), "err");
    }
  }

  async function loadStatus(silent = false) {
    try {
      const data = await api.status();
      state.status = data;
      renderStatus(data);
      renderHero();
    } catch (e) {
      if (!silent) showToast("加载状态失败：" + esc(e.message), "err");
    }
  }

  async function loadOverview(days = state.days, save7 = false) {
    try {
      const opts = { source: state.sourceFilter, excludeProbes: state.excludeProbes };
      const data = await api.overview(days, opts);
      if ((save7 || days === "7") && !state.sourceFilter) state.overview7 = data;
      if (days === state.days) state.overview = data;
      renderHero();
      if (state.liveMetric === "daily") {
        charts.stackedDailyBars("cockpitChart", (state.overview || data).by_day || [], $("chartTooltip"));
      }
      renderLedger(state.overview || data);
    } catch (e) {
      showToast("加载账本失败：" + esc(e.message), "err");
    }
  }

  async function loadLive() {
    try {
      const data = await api.live(state.days, 48, state.excludeProbes);
      state.liveData = data;
      renderLive(data);
    } catch (_) {
      // Quiet retry on transient polling hiccup
    }
  }

  async function loadBenchmarks() {
    try {
      const data = await api.benchmarks(state.days, state.excludeProbes);
      state.benchmarks = data;
      renderRankingBoard();
    } catch (_) {
      renderRankingBoard();
    }
  }

  async function triggerAaRefresh() {
    const btn = $("aaRefreshBtn");
    const orig = btn.textContent;
    btn.disabled = true;
    btn.textContent = "拉取中…";
    try {
      const res = await api.refreshBenchmarks();
      showToast(`AA v2 已更新：${res.total_models || 0} 个模型`, "ok");
      await loadBenchmarks();
    } catch (e) {
      showToast("AA 刷新失败：" + esc(e.message), "err");
    } finally {
      btn.disabled = false;
      btn.textContent = orig;
    }
  }

  function renderLive(data) {
    if (!data) return;
    const latest = data.latest;
    const pulse = data.pulse || {};
    $("lrTps").textContent = latest?.tps != null ? `${latest.tps.toFixed(1)}/s` : (pulse.tps_median != null ? `${pulse.tps_median.toFixed(1)}/s` : "—");
    $("lrPeak").textContent = pulse.tps_peak != null ? `${pulse.tps_peak.toFixed(1)}/s` : "—";
    $("lrTtft").textContent = latest?.ttft_ms != null ? fmtMs(latest.ttft_ms) : (pulse.ttft_median != null ? fmtMs(pulse.ttft_median) : "—");
    $("lrTotal").textContent = latest?.total_ms != null ? fmtMs(latest.total_ms) : "—";
    $("lrModel").textContent = latest ? (latest.upstream_model || latest.model) : "—";
    $("livePulseSub").textContent = `最近 ${pulse.count || 0} 次请求${data.probe_fallback ? "（含 ccp-ping 探针）" : " · 真实请求"} · p50 TPS ${pulse.tps_median ?? "—"}/s · TTFT p50 ${fmtMs(pulse.ttft_median)} · 悬停查看详情 · 上海时间 (UTC+8)`;

    const isDaily = state.liveMetric === "daily";
    $("liveSplineChart").style.display = isDaily ? "none" : "block";
    $("cockpitChart").style.display = isDaily ? "block" : "none";
    $("pulseLegend").style.display = isDaily ? "flex" : "none";

    if (isDaily) {
      if (state.overview) charts.stackedDailyBars("cockpitChart", state.overview.by_day || [], $("chartTooltip"));
    } else {
      charts.liveSpline("liveSplineChart", data.series || [], state.liveMetric, $("chartTooltip"));
    }

    renderRankingBoard();
  }

  function _aaSetupCard(compact = false) {
    const bm = state.benchmarks || {};
    const insights = bm.insights_url || "https://artificialanalysis.ai/insights";
    const envVar = bm.env_var || "ARTIFICIAL_ANALYSIS_API_KEY";
    const envPath = bm.proxy_env_path || "~/.config/litellm/proxy.env";
    if (compact) {
      return `
        <div class="rank-setup-card compact">
          <div class="rank-setup-desc">
            <strong style="color:#fff">AA 官方数据未接入</strong> · 仅需在 <code class="mono">${esc(envPath)}</code> 添加免费 <code class="mono">${esc(envVar)}</code> 即可解锁全球官方对比（绝不编造分数）
          </div>
          <div class="rank-setup-actions">
            <a class="btn" href="${esc(insights)}" target="_blank" rel="noopener noreferrer">获取免费 Key</a>
            <button class="btn" type="button" data-aa-sync="1">我已配置，刷新</button>
          </div>
        </div>
      `;
    }
    return `
      <div class="rank-setup-card">
        <div>
          <div class="rank-setup-title">尚未配置 Artificial Analysis 官方 API Key</div>
          <div class="rank-setup-desc">
            此榜单直连官方 <code class="mono">GET /api/v2/language/models/free</code>（Intelligence / Coding / Agentic 指数、输出速度、TTFT、价格），<strong>不展示任何伪造或硬编码分数</strong>。<br/>
            在免费账号后台申请 Key 后，写入 <code class="mono">${esc(envPath)}</code> 并点击「刷新 AA」：
          </div>
          <div class="rank-setup-code">${esc(envVar)}=your_aa_api_key</div>
        </div>
        <div class="rank-setup-actions">
          <a class="btn btn-accent" href="${esc(insights)}" target="_blank" rel="noopener noreferrer">前往 AA 获取免费 Key</a>
          <button class="btn" type="button" data-aa-sync="1">立即刷新</button>
        </div>
      </div>
    `;
  }

  function _localRowsAll() {
    const d = state.liveData || {};
    return d.ranking_all || d.ranking || [];
  }

  function _bindRowClicks() {
    $("rankList").querySelectorAll("[data-rank-model]").forEach((row) => {
      row.onclick = () => {
        $("logSearch").value = row.dataset.rankModel;
        setTab("logs");
        loadRequests();
      };
    });
    $("rankSetupMount").querySelectorAll("[data-aa-sync]").forEach((btn) => {
      btn.onclick = triggerAaRefresh;
    });
  }

  function _renderAaRows(rows, sortKey, mode = "intelligence") {
    const sorted = [...rows].sort((a, b) => {
      if (sortKey === "median_ttft_ms" || sortKey === "price_in_1m" || sortKey === "price_out_1m" || sortKey === "cost_per_task") {
        const av = a[sortKey] ?? 1e12, bv = b[sortKey] ?? 1e12;
        return av - bv;
      }
      return (b[sortKey] ?? -1) - (a[sortKey] ?? -1);
    });
    const maxVal = Math.max(
      1,
      ...sorted.map((r) => Number(sortKey === "median_tps" ? (r.median_tps ?? 0) : (sortKey === "engineering_index" ? (r.engineering_index ?? 0) : (r[sortKey] ?? r.intelligence_index ?? 0))))
    );
    const isCloud = mode === "cloud";
    const barLabel = sortKey === "engineering_index" ? "工程指数" : (sortKey === "median_tps" ? "输出速度" : (sortKey === "cost_per_task" ? "任务成本" : (sortKey === "price_in_1m" ? "输入单价" : "智力指数")));
    const head = isCloud
      ? `
        <div class="rank-row aa-row rank-head">
          <div>#</div>
          <div>模型 (AA 全球定价)</div>
          <div>厂商</div>
          <div>${barLabel}</div>
          <div style="text-align:right">智力</div>
          <div style="text-align:right">输入 $/1M</div>
          <div style="text-align:right">输出 $/1M</div>
          <div style="text-align:right">缓存 $/1M</div>
          <div style="text-align:right">AA TPS</div>
        </div>
      `
      : `
        <div class="rank-row aa-row rank-head">
          <div>#</div>
          <div>模型 (AA 官方)</div>
          <div>厂商</div>
          <div>${barLabel}</div>
          <div style="text-align:right">智力</div>
          <div style="text-align:right">工程</div>
          <div style="text-align:right">AA TPS</div>
          <div style="text-align:right">AA TTFT</div>
          <div style="text-align:right">${mode === "intelligence" ? "成本/任务" : "本机 TPS"}</div>
        </div>
      `;
    if (!sorted.length) {
      $("rankList").innerHTML = head + `<div class="empty">当前筛选下暂无 AA 官方记录</div>`;
      return;
    }
    const body = sorted.map((r, i) => {
      const rank = i + 1;
      const numCls = rank <= 3 ? `r${rank}` : "";
      const barVal = Number(r[sortKey] ?? r.intelligence_index ?? 0);
      const barPct = sortKey === "median_ttft_ms"
        ? (r[sortKey] != null ? Math.max(8, 100 - Math.min(92, barVal / 120)) : 0)
        : (sortKey.startsWith("price_") || sortKey === "cost_per_task"
          ? (r[sortKey] != null ? Math.max(8, 100 - Math.min(92, barVal * 15)) : 0)
          : Math.max(4, Math.min(100, (100 * barVal) / maxVal)));
      const barCls = rank === 1 ? "r1" : "intel";
      const channels = r.local_channels || [];
      const localPill = r.local_configured ? `<span class="tag-pill ok" style="margin-left:6px">${channels.length > 1 ? `已配 ${channels.length} 渠` : "已配"}</span>` : "";
      const creatorDot = r.creator_color ? `<span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${esc(r.creator_color)};box-shadow:inset 0 0 0 1px rgba(255,255,255,0.28);margin-right:7px;vertical-align:middle"></span>` : "";
      const chSummary = channels.length
        ? channels.map((c) => `${c.provider || c.local_model}${c.local_tps_p50 != null ? " " + c.local_tps_p50.toFixed(0) + "/s" : ""}`).join(" · ")
        : (r.local_model ? `${r.local_model} (${r.local_requests} req)` : "");
      if (isCloud) {
        return `
          <div class="rank-row aa-row ${r.local_model ? "clickable" : ""}" ${r.local_model ? `data-rank-model="${esc(r.local_model)}"` : ""}>
            <div class="rank-num ${numCls}">${String(rank).padStart(2, "0")}</div>
            <div style="min-width:0">
              <div class="mono ellipsis" style="color:#fff;font-weight:600" title="${esc(r.name)}">${esc(r.name)}${localPill}</div>
              ${chSummary ? `<div class="rank-subline mono">${esc(chSummary)}</div>` : ""}
            </div>
            <div class="ellipsis" style="color:var(--text-2);font-size:13px">${creatorDot}${esc(r.creator || "—")}</div>
            <div class="rank-bar ${barCls}"><i style="width:${barPct.toFixed(1)}%"></i></div>
            <div class="mono" style="text-align:right;font-weight:700;color:#fff">${r.intelligence_index != null ? r.intelligence_index.toFixed(1) : "—"}</div>
            <div class="mono" style="text-align:right;color:var(--warn)">${r.price_in_1m != null ? `$${r.price_in_1m.toFixed(2)}` : "—"}</div>
            <div class="mono" style="text-align:right;color:var(--text-2)">${r.price_out_1m != null ? `$${r.price_out_1m.toFixed(2)}` : "—"}</div>
            <div class="mono" style="text-align:right;color:var(--series-cache)">${r.price_cache_1m != null ? `$${r.price_cache_1m.toFixed(3)}` : "—"}</div>
            <div class="mono" style="text-align:right;color:var(--accent)">${r.median_tps != null ? r.median_tps.toFixed(0) + "/s" : "—"}</div>
          </div>
        `;
      }
      const rightCol = mode === "intelligence"
        ? (r.cost_per_task != null ? `$${r.cost_per_task.toFixed(2)}` : "—")
        : (r.local_tps_p50 != null ? `${r.local_tps_p50.toFixed(0)}/s` : "—");
      return `
        <div class="rank-row aa-row ${r.local_model ? "clickable" : ""}" ${r.local_model ? `data-rank-model="${esc(r.local_model)}"` : ""}>
          <div class="rank-num ${numCls}">${String(rank).padStart(2, "0")}</div>
          <div style="min-width:0">
            <div class="mono ellipsis" style="color:#fff;font-weight:600" title="${esc(r.name)}">${esc(r.name)}${localPill}</div>
            ${chSummary ? `<div class="rank-subline mono">${esc(chSummary)}</div>` : ""}
          </div>
          <div class="ellipsis" style="color:var(--text-2);font-size:13px">${creatorDot}${esc(r.creator || "—")}</div>
          <div class="rank-bar ${barCls}"><i style="width:${barPct.toFixed(1)}%"></i></div>
          <div class="mono" style="text-align:right;font-weight:700;color:#fff">${r.intelligence_index != null ? r.intelligence_index.toFixed(1) : "—"}</div>
          <div class="mono" style="text-align:right;color:var(--text-2)">${r.engineering_index != null ? r.engineering_index.toFixed(1) : "—"}</div>
          <div class="mono" style="text-align:right;color:var(--accent)">${r.median_tps != null ? r.median_tps.toFixed(0) + "/s" : "—"}</div>
          <div class="mono" style="text-align:right;color:var(--series-cache)">${fmtMs(r.median_ttft_ms)}</div>
          <div class="mono" style="text-align:right;color:${mode === "intelligence" ? "var(--warn)" : "var(--ok)"}">${rightCol}</div>
        </div>
      `;
    }).join("");
    $("rankList").innerHTML = head + body;
  }

  function _renderLocalRows(rows, sortKey, mode = "local") {
    const sorted = [...rows].sort((a, b) => {
      if (sortKey === "score") {
        // Fairness guard: never let non-streaming rows with zero latency/TPS steal #1.
        const aSpd = a.has_speed ? 1 : 0, bSpd = b.has_speed ? 1 : 0;
        if (aSpd !== bSpd) return bSpd - aSpd;
        const aMin = (a.requests || 0) >= 2 ? 1 : 0, bMin = (b.requests || 0) >= 2 ? 1 : 0;
        if (aMin !== bMin) return bMin - aMin;
        if ((b.score ?? -1) !== (a.score ?? -1)) return (b.score ?? -1) - (a.score ?? -1);
        return (b.requests || 0) - (a.requests || 0);
      }
      if (sortKey === "ttft_ms_p50" || sortKey === "total_ms_p50") {
        return (a[sortKey] ?? 1e12) - (b[sortKey] ?? 1e12);
      }
      return (b[sortKey] ?? -1) - (a[sortKey] ?? -1);
    });
    const maxTps = Math.max(1, ...sorted.map((r) => Number(r.decode_tps_p50 || 0)));
    const isSpeed = mode === "speed";
    const head = isSpeed
      ? `
        <div class="rank-row speed-row rank-head">
          <div>#</div>
          <div>模型</div>
          <div>Provider / 域</div>
          <div>解码速度条</div>
          <div style="text-align:right">TPS p50</div>
          <div style="text-align:right">TTFT p50</div>
          <div style="text-align:right">端到端 p50</div>
          <div style="text-align:right">Req</div>
        </div>
      `
      : `
        <div class="rank-row rank-head">
          <div>#</div>
          <div>模型</div>
          <div>Provider / 域</div>
          <div>本机综合评分条</div>
          <div style="text-align:right">TPS p50</div>
          <div style="text-align:right">TTFT p50</div>
          <div style="text-align:right">命中率</div>
          <div style="text-align:right">Req</div>
          <div style="text-align:right">Score</div>
        </div>
      `;
    if (!sorted.length) {
      $("rankList").innerHTML = head + `<div class="empty">当前筛选下无足够实测样本</div>`;
      return;
    }
    const scopeLabel = (d) => (d === "local" ? `<span class="tag-pill ok">本地</span>` : (d === "routing" ? `<span class="tag-pill accent">路由组</span>` : `<span class="tag-pill">云端</span>`));
    const body = sorted.map((r, i) => {
      const rank = i + 1;
      const numCls = rank <= 3 ? `r${rank}` : "";
      const barCls = rank === 1 ? "r1" : "";
      if (isSpeed) {
        const w = r.decode_tps_p50 != null ? Math.max(5, Math.min(100, (100 * r.decode_tps_p50) / maxTps)) : 0;
        return `
          <div class="rank-row speed-row" data-rank-model="${esc(r.model)}">
            <div class="rank-num ${numCls}">${String(rank).padStart(2, "0")}</div>
            <div class="mono ellipsis" style="color:#fff;font-weight:600">${esc(r.model)}</div>
            <div style="display:flex;gap:6px;align-items:center">${scopeLabel(r.deployment)}</div>
            <div class="rank-bar ${barCls}"><i style="width:${w.toFixed(1)}%"></i></div>
            <div class="mono" style="text-align:right;color:var(--accent);font-weight:700">${r.decode_tps_p50 != null ? r.decode_tps_p50.toFixed(1) + "/s" : "—"}</div>
            <div class="mono" style="text-align:right;color:var(--series-cache)">${fmtMs(r.ttft_ms_p50)}</div>
            <div class="mono" style="text-align:right;color:var(--text-2)">${fmtMs(r.total_ms_p50)}</div>
            <div class="mono" style="text-align:right;color:var(--text-3)">${r.requests}</div>
          </div>
        `;
      }
      return `
        <div class="rank-row" data-rank-model="${esc(r.model)}">
          <div class="rank-num ${numCls}">${String(rank).padStart(2, "0")}</div>
          <div style="min-width:0">
            <div class="mono ellipsis" style="color:#fff;font-weight:600">${esc(r.model)}</div>
            ${r.provider ? `<div class="rank-subline mono">${esc(r.provider)}</div>` : ""}
          </div>
          <div>${scopeLabel(r.deployment)}</div>
          <div class="rank-bar ${barCls}"><i style="width:${Math.max(4, Math.min(100, r.score)).toFixed(1)}%"></i></div>
          <div class="mono" style="text-align:right;color:var(--accent)">${r.decode_tps_p50 != null ? r.decode_tps_p50.toFixed(0) + "/s" : "—"}</div>
          <div class="mono" style="text-align:right;color:var(--series-cache)">${fmtMs(r.ttft_ms_p50)}</div>
          <div class="mono" style="text-align:right">${Number(r.cache_hit_pct || 0).toFixed(0)}%</div>
          <div class="mono" style="text-align:right;color:var(--text-2)">${r.requests}</div>
          <div class="rank-score">${r.score.toFixed(1)}</div>
        </div>
      `;
    }).join("");
    $("rankList").innerHTML = head + body;
  }

  function _setPillGroup(id, items, activeKey, onClick) {
    const el = $(id);
    if (!items.length) { el.innerHTML = ""; return; }
    el.innerHTML = items.map(([k, lbl]) => `<button data-k="${esc(k)}" class="${k === activeKey ? "on" : ""}" type="button">${esc(lbl)}</button>`).join("");
    el.querySelectorAll("button").forEach((b) => b.onclick = () => onClick(b.dataset.k));
  }

  function renderRankingBoard() {
    const board = state.rankBoard;
    const bm = state.benchmarks || {};
    const hasAa = Boolean(bm.has_cache);
    const localAll = _localRowsAll();
    const versionTag = bm.intelligence_index_version ? `AA v${bm.intelligence_index_version}` : "AA 未配置";

    document.querySelectorAll("#rankBoardTabs button").forEach((b) => {
      b.classList.toggle("on", b.dataset.board === board);
    });

    if (board === "intelligence") {
      $("rankSourceBadge").textContent = hasAa ? versionTag : "需配置 AA Key";
      $("rankSourceBadge").className = "tag-pill " + (hasAa ? "accent" : "warn");
      $("rankSub").textContent = hasAa
        ? `仅 AA 官方智力与工程榜（${versionTag} · ${bm.total_models} 模型 · 更新于 ${(bm.fetched_at || "").slice(0, 16).replace("T", " ")} UTC）· 本机多渠道已合并去重`
        : "官方智力指数直连 Artificial Analysis v2 API · 未配置 Key 时不展示伪造分数";
      const intelSubs = [["all", "全球 Top 30"], ["matched", `本机已配 (${(bm.matched_local || []).length} 款)`]];
      const validSub = intelSubs.some(([k]) => k === state.rankSubFilter) ? state.rankSubFilter : "all";
      state.rankSubFilter = validSub;
      const validSort = ["intelligence_index", "engineering_index", "cost_per_task", "median_ttft_ms"].includes(state.rankSort) ? state.rankSort : "intelligence_index";
      state.rankSort = validSort;
      _setPillGroup("rankSubFilter", intelSubs, validSub, (k) => { state.rankSubFilter = k; renderRankingBoard(); });
      _setPillGroup("rankSortTabs", [["intelligence_index", "智力"], ["engineering_index", "工程"], ["cost_per_task", "任务成本"], ["median_ttft_ms", "首字"]], validSort, (k) => { state.rankSort = k; renderRankingBoard(); });

      if (!hasAa) {
        $("rankSetupMount").innerHTML = _aaSetupCard(false);
        $("rankList").innerHTML = "";
        _bindRowClicks();
        return;
      }
      $("rankSetupMount").innerHTML = "";
      const rows = validSub === "matched"
        ? (bm.matched_local || []).map((x) => ({
            ...x.aa,
            local_configured: true,
            local_model: x.local_model,
            local_provider: x.provider,
            local_tps_p50: x.local_tps_p50,
            local_ttft_ms_p50: x.local_ttft_ms_p50,
            local_requests: (x.local_channels || []).reduce((acc, c) => acc + (c.local_requests || 0), 0),
            local_channels: x.local_channels || [],
          }))
        : (bm.top_intelligence || []);
      _renderAaRows(rows, validSort, "intelligence");
      _bindRowClicks();
      return;
    }

    if (board === "speed") {
      const validSub = ["local", "aa"].includes(state.rankSubFilter) ? state.rankSubFilter : "local";
      state.rankSubFilter = validSub;
      const isAaSpeed = validSub === "aa";
      $("rankSourceBadge").textContent = isAaSpeed ? (hasAa ? versionTag : "需 AA Key") : "本机实测";
      $("rankSourceBadge").className = "tag-pill " + (isAaSpeed && !hasAa ? "warn" : "ok");
      $("rankSub").textContent = isAaSpeed
        ? "速度专项 · 官方 Artificial Analysis 全球输出吞吐与 TTFT"
        : "速度专项 · 本机近 7 天真实流式 TPS / TTFT（不含无速度样本），点击行查看明细";
      _setPillGroup("rankSubFilter", [["local", "本机实测"], ["aa", "AA 全球"]], validSub, (k) => { state.rankSubFilter = k; renderRankingBoard(); });

      if (isAaSpeed) {
        const validSort = ["median_tps", "median_ttft_ms"].includes(state.rankSort) ? state.rankSort : "median_tps";
        state.rankSort = validSort;
        _setPillGroup("rankSortTabs", [["median_tps", "TPS"], ["median_ttft_ms", "TTFT"]], validSort, (k) => { state.rankSort = k; renderRankingBoard(); });
        if (!hasAa) {
          $("rankSetupMount").innerHTML = _aaSetupCard(false);
          $("rankList").innerHTML = "";
          _bindRowClicks();
          return;
        }
        $("rankSetupMount").innerHTML = "";
        _renderAaRows(bm.top_speed || [], validSort, "speed");
        _bindRowClicks();
        return;
      }
      const validSort = ["decode_tps_p50", "ttft_ms_p50", "total_ms_p50"].includes(state.rankSort) ? state.rankSort : "decode_tps_p50";
      state.rankSort = validSort;
      _setPillGroup("rankSortTabs", [["decode_tps_p50", "TPS"], ["ttft_ms_p50", "TTFT"], ["total_ms_p50", "端到端"]], validSort, (k) => { state.rankSort = k; renderRankingBoard(); });
      $("rankSetupMount").innerHTML = hasAa ? "" : _aaSetupCard(true);
      const speedRows = localAll.filter((r) => r.decode_tps_p50 != null || r.ttft_ms_p50 != null);
      _renderLocalRows(speedRows, validSort, "speed");
      _bindRowClicks();
      return;
    }

    if (board === "local") {
      const localSubs = [["self_hosted", "本地/自托管"], ["routing", "路由组"]];
      const validSub = localSubs.some(([k]) => k === state.rankSubFilter) ? state.rankSubFilter : "self_hosted";
      state.rankSubFilter = validSub;
      $("rankSourceBadge").textContent = validSub === "routing" ? "本地路由组" : "纯本地/自托管";
      $("rankSourceBadge").className = "tag-pill ok";
      $("rankSub").textContent = validSub === "routing"
        ? "仅本机 Bridge 虚拟路由组（main / pro / flash）实测表现，不含单独云端渠道"
        : "仅本地适配器与自托管节点（trae :4100 / omp :4010 / dell 自托管），不混入云端 API";
      _setPillGroup("rankSubFilter", localSubs, validSub, (k) => { state.rankSubFilter = k; renderRankingBoard(); });

      const validSort = ["score", "decode_tps_p50", "ttft_ms_p50", "cache_hit_pct", "requests"].includes(state.rankSort) ? state.rankSort : "score";
      state.rankSort = validSort;
      _setPillGroup("rankSortTabs", [["score", "综合"], ["decode_tps_p50", "TPS"], ["ttft_ms_p50", "首字"], ["cache_hit_pct", "命中率"], ["requests", "调用量"]], validSort, (k) => { state.rankSort = k; renderRankingBoard(); });
      $("rankSetupMount").innerHTML = "";
      const rows = localAll.filter((r) => r.deployment === (validSub === "routing" ? "routing" : "local"));
      _renderLocalRows(rows, validSort, "local");
      _bindRowClicks();
      return;
    }

    // board === "cloud"
    const cloudSubs = [["my_cloud", "本机已配云端"], ["aa_pricing", "AA 全球定价"]];
    const validSub = cloudSubs.some(([k]) => k === state.rankSubFilter) ? state.rankSubFilter : "my_cloud";
    state.rankSubFilter = validSub;
    $("rankSourceBadge").textContent = validSub === "aa_pricing" ? (hasAa ? `${versionTag} 定价` : "需 AA Key") : "纯云端实测";
    $("rankSourceBadge").className = "tag-pill " + (validSub === "aa_pricing" && !hasAa ? "warn" : "accent");
    $("rankSub").textContent = validSub === "aa_pricing"
      ? "AA 官方云端 API 单价对照（输入 / 输出 / 缓存 $/1M），不混入本地节点"
      : "仅远端云端 API 渠道（opencode / bailian / opendesign / ark 等），不含本地节点与路由组";
    _setPillGroup("rankSubFilter", cloudSubs, validSub, (k) => { state.rankSubFilter = k; renderRankingBoard(); });

    if (validSub === "aa_pricing") {
      const validSort = ["price_in_1m", "intelligence_index", "median_tps"].includes(state.rankSort) ? state.rankSort : "price_in_1m";
      state.rankSort = validSort;
      _setPillGroup("rankSortTabs", [["price_in_1m", "输入价"], ["intelligence_index", "智力"], ["median_tps", "TPS"]], validSort, (k) => { state.rankSort = k; renderRankingBoard(); });
      if (!hasAa) {
        $("rankSetupMount").innerHTML = _aaSetupCard(false);
        $("rankList").innerHTML = "";
        _bindRowClicks();
        return;
      }
      $("rankSetupMount").innerHTML = "";
      _renderAaRows(bm.top_cloud || [], validSort, "cloud");
      _bindRowClicks();
      return;
    }

    const validSort = ["score", "decode_tps_p50", "ttft_ms_p50", "cache_hit_pct", "requests"].includes(state.rankSort) ? state.rankSort : "score";
    state.rankSort = validSort;
    _setPillGroup("rankSortTabs", [["score", "综合"], ["decode_tps_p50", "TPS"], ["ttft_ms_p50", "首字"], ["cache_hit_pct", "命中率"], ["requests", "调用量"]], validSort, (k) => { state.rankSort = k; renderRankingBoard(); });
    $("rankSetupMount").innerHTML = hasAa ? "" : _aaSetupCard(true);
    _renderLocalRows(localAll.filter((r) => r.deployment === "cloud"), validSort, "cloud");
    _bindRowClicks();
  }

  function startStatusLoop() {
    const refresh = () => {
      if (document.hidden) return;
      loadStatus(true);
      loadProviders(true);
    };
    // Routing chain / profiles / provider catalog are served live from the
    // registry; poll them so edits show up without a manual page reload.
    setInterval(refresh, 10000);
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) refresh();
    });
  }

  function startLiveLoop() {
    clearInterval(state.liveTimer);
    if (!state.liveAuto) return;
    state.liveTimer = setInterval(() => {
      if (state.tab === "cockpit" && !document.hidden) {
        loadLive();
      }
    }, 5000);
  }

  function renderStatus(data) {
    const meta = data.meta || {};
    $("brandMeta").textContent = `${meta.git_commit || "—"} · ${meta.host || "local"}`;

    // Rely on backend `core` flag instead of hardcoding ports in JS.
    const core = (data.services || []).filter((s) => s.core);
    const upCount = core.filter((s) => s.up).length;
    $("statusSummary").textContent = `${upCount}/${core.length} online`;
    $("liveDot").className = "live-dot" + (upCount === core.length ? "" : (upCount > 0 ? " warn" : " err"));

    const issueCount = data.doctor?.issue_count || 0;
    const hb = $("healthBadge");
    if (issueCount > 0 || !data.doctor?.ok) {
      hb.style.display = "inline-block";
      hb.textContent = issueCount || "!";
    } else {
      hb.style.display = "none";
    }

    renderRoutes(data.groups || []);
    renderProviders(data.profiles || []);
    renderHealth(data);
  }

  function renderHero() {
    const data = state.status;
    const o7 = state.overview7;
    if (data) {
      const active = data.active || {};
      const ap = (data.profiles || []).find((p) => p.active);
      const name = ap ? ap.name : "";
      const bare = active.bare_model || active.model || "未配置";
      const is1m = Boolean(active.is_1m);
      $("heroTitle").innerHTML = `${name ? `<span class="dim">${esc(name)} / </span>` : ""}${esc(bare)}${is1m ? `<span class="tag">1M</span>` : ""}`;
      $("heroEndpoint").textContent = active.base_url || "";

      const docOk = Boolean(data.doctor?.ok);
      const issues = data.doctor?.issue_count || 0;
      $("heroDot").className = "live-dot" + (docOk ? "" : " err");
      $("heroEyebrow").className = "chip" + (docOk ? "" : " bad");
      $("heroEyebrow").textContent = docOk ? "LIVE ROUTING" : `${issues || 1} ALERT`;
    }
    if (o7) {
      const s = o7.summary || {};
      const lat = s.latency || {};
      $("heroTotal").innerHTML = `${fmtTok(s.total)}<small>tokens</small>`;
      $("heroReq").textContent = Number(s.requests || 0).toLocaleString();
      $("heroHit").textContent = `${Number(s.cache_hit_pct || 0).toFixed(1)}%`;
      $("heroTtft").textContent = lat.ttft_ms ? fmtMs(lat.ttft_ms.p50) : "—";
      $("heroTps").textContent = s.decode_tps_p50 != null ? `${s.decode_tps_p50.toFixed(0)}/s` : "—";
      $("heroHealth").textContent = String(s.errors || 0);
      $("heroHealth").style.color = s.errors ? "var(--bad)" : "var(--ok)";

      const docLine = state.status?.doctor?.ok
        ? `<span class="ok">doctor 通过</span>`
        : `<span class="bad">doctor 有 ${state.status?.doctor?.issue_count || 1} 项告警</span>`;
      const probeTag = state.excludeProbes ? "（已过滤 ccp-ping）" : "";
      $("heroProse").innerHTML = `近 7 天处理 <strong>${Number(s.requests || 0).toLocaleString()}</strong> 次调用${probeTag}，真实输出 <strong>${fmtTok(s.output_tokens)}</strong>${s.reasoning_tokens ? `（含 ${fmtTok(s.reasoning_tokens)} 推理）` : ""}，桥接中位开销仅 <strong>${lat.overhead_ms ? Math.round(lat.overhead_ms.p50) + "ms" : "—"}</strong>，端到端 p95 ${lat.total_ms ? fmtMs(lat.total_ms.p95) : "—"} · ${docLine}。`;
      $("footLeft").textContent = `ccp ${state.status?.meta?.git_commit || ""} · /api/v1 · 127.0.0.1 loopback only · 密钥永不上屏`;
      $("footRight").textContent = `ledger ${Number(o7.ledger_total_records || 0).toLocaleString()} rows · bridge (:4000) only`;
    }
  }

  function flowHtml(group) {
    const origin = `<div class="f-origin"><strong>Claude Code</strong><span>→ :4000/${esc(group.name)}</span></div>`;
    const nodes = (group.chain || []).map((n, i) => {
      const lead = i === 0;
      const last = i === group.chain.length - 1;
      const pr = state.probeMap[n.name] || state.probeMap[`${n.provider}/${n.upstream_id}`];
      const dead = pr && !pr.available;
      const roleLabel = lead ? "首选" : (last ? "兜底" : `#${i}`);
      const footLeft = pr
        ? `<span class="${pr.available ? "ok" : "bad"}">${pr.available ? "OK " + fmtMs(pr.ttft_ms) : esc(pr.status || "ERR")}</span>`
        : `<span>${fmtCtx(n.ctx)} / ${fmtCtx(n.max_output)}</span>`;
      const footRight = n.vision ? `<span title="支持图片/视觉输入">Vision</span>` : `<span title="仅文本输入">Text</span>`;
      return charts.wireSvg(lead) + `
        <div class="f-node ${lead ? "lead" : ""} ${dead ? "dead" : ""}" title="${esc(n.name)} (${esc(n.provider)})">
          <div class="f-role"><span class="prov">${esc(n.provider || "?")}</span><span>${roleLabel}</span></div>
          <div class="f-name">${esc(n.name)}</div>
          <div class="f-meta">${footLeft}${footRight}</div>
        </div>
      `;
    }).join("");
    return origin + nodes;
  }

  function renderRoutes(groups) {
    if (!groups.length) return;
    if (!groups.some((g) => g.name === state.groupTab)) state.groupTab = groups[0].name;
    $("cockpitGroupTabs").innerHTML = groups.map((g) =>
      `<button class="${g.name === state.groupTab ? "on" : ""}" data-g="${esc(g.name)}">${esc(g.name)}</button>`
    ).join("");
    $("cockpitGroupTabs").querySelectorAll("button").forEach((b) => b.onclick = () => {
      state.groupTab = b.dataset.g;
      renderRoutes(groups);
    });
    const cur = groups.find((g) => g.name === state.groupTab) || groups[0];
    $("cockpitFlow").innerHTML = flowHtml(cur);

    $("allRoutesWrap").innerHTML = groups.map((g) => `
      <section class="flow-stage">
        <div class="stage-head">
          <div class="stage-title"><h2>${esc(g.name)}</h2><span class="stage-sub">${(g.chain || []).length} 个节点</span></div>
          <button class="btn" data-probe="${esc(g.name)}" type="button">测速 ${esc(g.name)}</button>
        </div>
        <div class="flow-canvas"><div class="flow-track">${flowHtml(g)}</div></div>
      </section>
    `).join("");
    $("allRoutesWrap").querySelectorAll("[data-probe]").forEach((b) => b.onclick = () => runProbe(b.dataset.probe, b, "routesProbeStrip"));
  }

  function renderProviders(profiles) {
    const sorted = [...profiles].sort((a, b) => (b.active ? 1 : 0) - (a.active ? 1 : 0));
    $("quickProvList").innerHTML = sorted.slice(0, 6).map((p) => {
      const pr = state.probeMap[p.name] || state.probeMap[(p.model || "").replace(/\[1m\]$/i, "")];
      const statusTag = p.active
        ? `<span class="tag-pill accent">ACTIVE</span>`
        : (pr && !pr.available ? `<span class="tag-pill bad">${esc(pr.status)}</span>` : (pr ? `<span class="tag-pill ok">${fmtMs(pr.ttft_ms)}</span>` : `<span class="tag-pill">${p.native ? "native" : "bridge"}</span>`));
      return `
        <div class="prov-row ${p.active ? "active" : ""}">
          <div class="prov-info">
            <div class="prov-name">${esc(p.name)} ${statusTag}</div>
            <div class="prov-sub">${esc(p.model || "—")}</div>
          </div>
          <div class="prov-right">
            ${p.active ? "" : `<button class="btn switch-btn" data-switch="${esc(p.name)}" type="button">切换</button>`}
          </div>
        </div>
      `;
    }).join("");

    const q = ($("provSearch").value || "").trim().toLowerCase();
    if (state.catalog) renderProviderCatalog(state.catalog);
    document.querySelectorAll("#quickProvList [data-switch]").forEach((b) => b.onclick = () => switchProvider(b.dataset.switch, b));
  }

  function renderProviderCatalog(cat) {
    const c = cat.counts || {};
    $("pvCntInstalled").textContent = c.installed ?? 0;
    $("pvCntInGroups").textContent = `${c.in_groups ?? 0} 家正在参与路由组`;
    $("pvCntDetected").textContent = c.detected ?? 0;
    $("pvCntMissing").textContent = c.missing_key ?? 0;
    $("pvCntMissing").style.color = (c.missing_key || 0) > 0 ? "var(--bad)" : "var(--ok)";
    $("pvCntPresets").textContent = c.presets ?? 0;
    $("pvCntUnmapped").textContent = c.unmapped_keys ? `另有 ${c.unmapped_keys} 个未映射密钥变量` : "覆盖主流官方与中转";

    const pf = state.provFilter;
    let list = [];
    if (pf === "detected") list = cat.detected || [];
    else if (pf === "presets") list = cat.presets || [];
    else {
      list = (cat.installed || []).filter((p) => {
        if (pf === "groups") return (p.group_roles || []).length > 0;
        if (pf === "bridged") return !p.native;
        if (pf === "native") return p.native;
        return true;
      });
    }
    const q = ($("provSearch").value || "").trim().toLowerCase();
    if (q) {
      list = list.filter((p) => {
        const hay = `${p.id} ${p.label} ${p.auth_env} ${p.api_base} ${p.base_url} ${(p.models || []).map((m) => m.name).join(" ")}`.toLowerCase();
        return hay.includes(q);
      });
    }

    $("provCards").innerHTML = list.length
      ? list.map((p) => {
          const mono = (p.id || "?").slice(0, 2);
          const pr = state.probeMap[p.id] || state.probeMap[(p.default_model || "").replace(/\[1m\]$/i, "")];
          const protoLabel = p.routing_groups ? "Routing Groups" : (p.local_port === 4100 ? "Trae RPC" : (p.endpoint_kind === "anthropic" ? "Anthropic" : "OpenAI Chat"));
          const statePill = p.active
            ? `<span class="tag-pill accent">ACTIVE</span>`
            : (p.state === "detected"
              ? `<span class="tag-pill warn">已检测到 KEY</span>`
              : (!p.key_configured && p.installed
                ? `<span class="tag-pill bad">缺密钥</span>`
                : (pr ? `<span class="tag-pill ${pr.available ? "ok" : "bad"}">${pr.available ? fmtMs(pr.ttft_ms) : esc(pr.status)}</span>` : "")));
          const keyBadge = p.routing_groups
            ? `<span class="tag-pill ok">本地桥接</span>`
            : (p.key_configured ? `<span class="tag-pill ok">● ${esc(p.auth_env)}</span>` : `<span class="tag-pill bad">○ ${esc(p.auth_env || "未定义")}</span>`);
          const groupTags = (p.group_roles || []).slice(0, 3).map((g) => `<span class="tag-pill">${esc(g.group)} ${g.hop === 0 ? "首选" : "#" + g.hop}</span>`).join("");
          const modelsHtml = (p.models || []).length
            ? `<div class="pv-models">${p.models.slice(0, 6).map((m) => `<button class="pv-model-btn" type="button" data-sw-prov="${esc(p.id)}" data-sw-model="${esc(m.name)}" title="切换至 ${esc(p.id)} / ${esc(m.name)} (${fmtCtx(m.ctx)}${m.vision ? ", Vision" : ""})">${esc(m.name)}</button>`).join("")}</div>`
            : "";
          const canDetect = Boolean(p.api_base || p.base_url);
          const detectBtn = canDetect
            ? `<button class="btn" type="button" data-detect-base="${esc(p.api_base || p.base_url)}" data-detect-env="${esc(p.key_configured && !p.routing_groups ? p.auth_env : "")}" data-detect-kind="${esc(p.endpoint_kind)}" data-detect-name="${esc(p.label)}">探测模型</button>`
            : "";
          const switchBtn = p.installed
            ? (p.active ? `<span class="tag-pill accent">使用中</span>` : `<button class="btn btn-accent" type="button" data-switch="${esc(p.id)}">切换</button>`)
            : `<span class="tag-pill">${p.archived ? "已归档" : "预设"}</span>`;
          return `
            <div class="pv-card ${p.active ? "active" : ""} ${p.state === "detected" ? "detected" : ""}" data-open-prov="${esc(p.id)}" role="button" tabindex="0">
              <div class="pv-head">
                <div class="pv-id">
                  <div class="pv-avatar">${esc(mono)}</div>
                  <div style="min-width:0">
                    <div class="pv-title">${esc(p.label)}</div>
                    <div class="pv-sub">${esc(p.id)} · ${esc(protoLabel)}</div>
                  </div>
                </div>
                ${statePill}
              </div>
              <div class="pv-tags">${keyBadge}${groupTags}</div>
              <div class="pv-kv">
                <div>默认模型</div><div class="v">${esc(p.default_model || "未设置")}</div>
                <div>端点</div><div class="v" title="${esc(p.api_base || p.base_url || "")}">${esc(p.api_base || p.base_url || "需手动填写")}</div>
              </div>
              ${modelsHtml}
              <div class="pv-foot">
                <span class="mono" style="font-size:11.5px;color:var(--text-3)">${p.models?.length ? `${p.models.length} 已注册模型` : (p.local_port ? `:${p.local_port} ${p.local_port_up ? "ONLINE" : "DOWN"}` : esc(p.category))}</span>
                <div class="pv-actions">${detectBtn}${switchBtn}</div>
              </div>
            </div>
          `;
        }).join("")
      : `<div class="empty">当前筛选下无服务商</div>`;

    if ((cat.unmapped_env_keys || []).length) {
      $("provUnmappedSec").style.display = "block";
      $("provUnmappedNote").innerHTML = `在 <code class="mono">proxy.env</code> 中还检测到未匹配内置预设的变量名（仅显示名称，不读取值）：${cat.unmapped_env_keys.map((k) => `<span class="tag-pill" style="margin-left:6px">${esc(k)}</span>`).join("")}`;
    } else {
      $("provUnmappedSec").style.display = "none";
    }

    $("provCards").querySelectorAll("[data-switch]").forEach((b) => b.onclick = (e) => { e.stopPropagation(); switchProvider(b.dataset.switch, b); });
    $("provCards").querySelectorAll("[data-sw-prov]").forEach((b) => b.onclick = (e) => { e.stopPropagation(); switchProvider(b.dataset.swProv, b, false, b.dataset.swModel); });
    $("provCards").querySelectorAll("[data-detect-base]").forEach((b) => b.onclick = (e) => { e.stopPropagation(); runEndpointDetect(b); });
    $("provCards").querySelectorAll("[data-open-prov]").forEach((card) => {
      card.addEventListener("click", () => openProviderDrawer(card.dataset.openProv));
      card.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          openProviderDrawer(card.dataset.openProv);
        }
      });
    });
  }

  function findProviderById(pid) {
    const cat = state.catalog;
    if (!cat) return null;
    for (const bucket of [cat.installed || [], cat.detected || [], cat.presets || []]) {
      const hit = bucket.find((x) => x.id === pid);
      if (hit) return hit;
    }
    return null;
  }

  function modelUsageStats(providerId, modelName) {
    const rows = state.overview7?.by_model || [];
    const target = modelName.toLowerCase();
    const prefixed = `${providerId}-${modelName}`.toLowerCase();
    return rows.find((r) => {
      const k = String(r.key || "").toLowerCase();
      return k === target || k === prefixed || k.endsWith(`/${target}`);
    }) || null;
  }

  function openProviderDrawer(pid) {
    const p = findProviderById(pid);
    if (!p) return;
    $("drawer").classList.add("drawer-wide");
    $("drawerTitle").textContent = "服务商详情";
    const protoLabel = p.routing_groups ? "Routing Groups" : (p.local_port === 4100 ? "Trae RPC" : (p.endpoint_kind === "anthropic" ? "Anthropic" : "OpenAI Chat"));
    const keyBadge = p.routing_groups
      ? `<span class="tag-pill ok">本地桥接</span>`
      : (p.key_configured ? `<span class="tag-pill ok">● ${esc(p.auth_env)}</span>` : `<span class="tag-pill bad">○ ${esc(p.auth_env || "未定义")}</span>`);
    const groupTags = (p.group_roles || []).length
      ? p.group_roles.map((g) => `<span class="tag-pill">${esc(g.group)} ${g.hop === 0 ? "首选" : "#" + g.hop}</span>`).join(" ")
      : `<span style="color:var(--text-4)">未加入路由组</span>`;

    const bareDef = (p.default_model || "").replace(/\[1m\]$/i, "").toLowerCase();
    const models = p.models || [];
    const modelsHtml = models.length
      ? models.map((m) => {
          const isDef = bareDef && (m.name.toLowerCase() === bareDef || `${p.id}-${m.name}`.toLowerCase() === bareDef);
          const us = modelUsageStats(p.id, m.name);
          const pr = state.probeMap[m.name] || state.probeMap[`${p.id}-${m.name}`] || state.probeMap[`${p.id}/${m.name}`];
          const badges = [
            isDef ? `<span class="tag-pill accent">默认</span>` : "",
            m.vision ? `<span class="tag-pill">Vision</span>` : "",
            m.reasoning_effort ? `<span class="tag-pill">effort:${esc(m.reasoning_effort)}</span>` : "",
            pr ? `<span class="tag-pill ${pr.available ? "ok" : "bad"}">${pr.available ? `${fmtMs(pr.ttft_ms)} · ${Number(pr.tps || 0).toFixed(0)}/s` : esc(pr.status)}</span>` : "",
          ].filter(Boolean).join(" ");
          const usageLine = us
            ? `<span>7d 请求 <strong>${us.requests}</strong></span><span>Hit <strong>${Number(us.cache_hit_pct || 0).toFixed(0)}%</strong></span>${us.decode_tps_p50 != null ? `<span>TPS <strong>${us.decode_tps_p50.toFixed(0)}/s</strong></span>` : ""}<span>p50 <strong>${fmtMs(us.total_ms_p50)}</strong></span>`
            : `<span>7d 暂无经由 :4000 的用量</span>`;
          return `
            <div class="pv-model-row ${isDef ? "is-default" : ""}">
              <div class="pv-model-top">
                <div class="pv-model-name">${esc(m.name)}</div>
                <div class="pv-actions">
                  ${p.installed && !p.routing_groups ? `<button class="btn" type="button" data-dr-probe="${esc(m.name)}">测速</button>` : ""}
                  ${p.installed ? `<button class="btn ${isDef ? "" : "btn-accent"}" type="button" data-dr-switch="${esc(m.name)}">${isDef ? "重新切换" : "设为当前"}</button>` : ""}
                </div>
              </div>
              <div class="pv-tags">${badges}</div>
              <div class="pv-model-metrics">
                <span>ctx <strong>${fmtCtx(m.ctx)}</strong></span>
                <span>max_out <strong>${fmtCtx(m.max_output)}</strong></span>
                ${usageLine}
              </div>
            </div>
          `;
        }).join("")
      : `<div class="empty" style="text-align:left;padding:12px 0">尚未在 registry/models.yaml 注册模型，可点击上方「在线拉取 /models」探测可用模型。</div>`;

    const canDetect = Boolean(p.api_base || p.base_url);
    $("drawerBody").innerHTML = `
      <div class="pv-head" style="margin-bottom:14px">
        <div class="pv-id">
          <div class="pv-avatar">${esc((p.id || "?").slice(0, 2))}</div>
          <div>
            <div class="pv-title" style="font-size:20px">${esc(p.label)}</div>
            <div class="pv-sub" style="max-width:360px">${esc(p.id)} · ${esc(protoLabel)}</div>
          </div>
        </div>
        ${p.active ? `<span class="tag-pill accent">ACTIVE</span>` : (p.state === "detected" ? `<span class="tag-pill warn">已检测到 KEY</span>` : "")}
      </div>

      <div class="pv-drawer-actions">
        ${canDetect ? `<button class="btn btn-accent" type="button" id="drDetectBtn">在线拉取 /models</button>` : ""}
        ${p.installed && !p.dynamic ? `<button class="btn" type="button" id="drProbeProvBtn">测速此服务商</button>` : ""}
        ${p.installed && !p.active ? `<button class="btn" type="button" id="drSwitchProvBtn">切换默认模型</button>` : ""}
      </div>

      <div class="kv">
        <div class="k">密钥变量</div><div class="v">${keyBadge}</div>
        <div class="k">默认模型</div><div class="v mono">${esc(p.default_model || "未设置")}</div>
        <div class="k">API 端点</div><div class="v mono">${esc(p.api_base || p.base_url || "需手动填写")}</div>
        <div class="k">Claude 入口</div><div class="v mono">${esc(p.base_url || "—")}</div>
        <div class="k">路由组归属</div><div class="v">${groupTags}</div>
      </div>

      <div id="drLiveBox" style="display:none;margin-bottom:16px"></div>

      <div class="pv-drawer-sec">已注册模型（${models.length}）</div>
      <div class="pv-drawer-list">${modelsHtml}</div>
    `;

    $("drawerBg").classList.add("show");
    $("drawer").classList.add("show");

    const drSwitch = $("drSwitchProvBtn");
    if (drSwitch) drSwitch.onclick = () => switchProvider(p.id, drSwitch);

    $("drawerBody").querySelectorAll("[data-dr-switch]").forEach((b) => {
      b.onclick = () => switchProvider(p.id, b, false, b.dataset.drSwitch);
    });

    $("drawerBody").querySelectorAll("[data-dr-probe]").forEach((b) => {
      b.onclick = async () => {
        const live = $("drLiveBox");
        live.style.display = "block";
        live.innerHTML = `<div class="stage-sub">正在测速 ${esc(b.dataset.drProbe)}…</div>`;
        try {
          const res = await api.probe(b.dataset.drProbe);
          const rows = res.results || [];
          rows.forEach((x) => { state.probeMap[x.wire_name] = x; state.probeMap[x.display_name] = x; state.probeMap[b.dataset.drProbe] = x; });
          openProviderDrawer(p.id);
          showToast("测速完成", "ok");
        } catch (e) {
          live.innerHTML = `<div style="color:var(--bad);font-size:12.5px">测速失败：${esc(e.message)}</div>`;
        }
      };
    });

    const drProbeProv = $("drProbeProvBtn");
    if (drProbeProv) {
      drProbeProv.onclick = async () => {
        const live = $("drLiveBox");
        drProbeProv.disabled = true;
        drProbeProv.textContent = "测速中…";
        live.style.display = "block";
        live.innerHTML = `<div class="stage-sub">正在测速 ${esc(p.id)} 全部可用模型…</div>`;
        try {
          const res = await api.probe(p.id);
          const rows = res.results || [];
          rows.forEach((x) => { state.probeMap[x.wire_name] = x; state.probeMap[x.display_name] = x; });
          live.innerHTML = `<div class="pv-drawer-sec" style="margin-top:0">测速结果（${rows.length}）</div><div class="pv-tags">`
            + rows.map((x) => `<span class="tag-pill ${x.available ? "ok" : "bad"}">${esc(x.display_name || x.wire_name)}: ${x.available ? `${fmtMs(x.ttft_ms)} · ${Number(x.tps || 0).toFixed(0)}/s` : esc(x.status)}</span>`).join(" ")
            + `</div>`;
        } catch (e) {
          live.innerHTML = `<div style="color:var(--bad);font-size:12.5px">测速失败：${esc(e.message)}</div>`;
        } finally {
          drProbeProv.disabled = false;
          drProbeProv.textContent = "测速此服务商";
        }
      };
    }

    const drDetect = $("drDetectBtn");
    if (drDetect) {
      drDetect.onclick = async () => {
        const live = $("drLiveBox");
        drDetect.disabled = true;
        drDetect.textContent = "拉取中…";
        live.style.display = "block";
        live.innerHTML = `<div class="stage-sub">正在在线探测 ${esc(p.api_base || p.base_url)} …</div>`;
        try {
          const res = await api.detectProvider({
            api_base: p.api_base || p.base_url,
            auth_env: p.key_configured && !p.routing_groups ? p.auth_env : "",
            endpoint_kind: p.endpoint_kind,
          });
          const regSet = new Set((p.models || []).map((m) => m.name.toLowerCase()));
          const pills = (res.models || []).map((m) => {
            const isReg = regSet.has(m.toLowerCase());
            return `<span class="tag-pill ${isReg ? "ok" : ""}" title="${isReg ? "已注册" : "上游新发现 / 未注册"}">${esc(m)}${isReg ? " ✓" : ""}</span>`;
          }).join(" ");
          live.innerHTML = `
            <div class="pv-drawer-sec" style="margin-top:0">上游实时 /models（${res.model_count} 个 · ${esc(res.detected_kind)}）</div>
            <div class="stage-sub mono" style="margin-bottom:8px;font-size:11.5px">${esc(res.endpoint_url)}（绿色带 ✓ 表示已在 models.yaml 注册）</div>
            <div class="pv-tags" style="max-height:200px;overflow-y:auto">${pills || `<span class="stage-sub">无返回模型</span>`}</div>
          `;
        } catch (e) {
          live.innerHTML = `<div style="color:var(--bad);font-size:12.5px">拉取失败：${esc(e.message)}</div>`;
        } finally {
          drDetect.disabled = false;
          drDetect.textContent = "在线拉取 /models";
        }
      };
    }
  }

  async function runEndpointDetect(btn) {
    const box = $("provDetectBox");
    const orig = btn.textContent;
    btn.disabled = true;
    btn.textContent = "探测中…";
    box.style.display = "block";
    box.innerHTML = `<div class="stage-sub">正在探测 ${esc(btn.dataset.detectName)}（${esc(btn.dataset.detectBase)}）的协议与可用模型…</div>`;
    try {
      const res = await api.detectProvider({
        api_base: btn.dataset.detectBase,
        auth_env: btn.dataset.detectEnv,
        endpoint_kind: btn.dataset.detectKind,
      });
      const pills = (res.models || []).slice(0, 24).map((m) => `<span class="tag-pill">${esc(m)}</span>`).join(" ");
      box.innerHTML = `
        <div class="section-head" style="margin-bottom:10px">
          <div>
            <strong>${esc(btn.dataset.detectName)}</strong>
            <span class="tag-pill ok" style="margin-left:8px">${esc(res.detected_kind)}</span>
            <span class="tag-pill accent" style="margin-left:6px">发现 ${res.model_count} 个模型</span>
          </div>
          <button class="btn" type="button" id="closeDetectBox">收起</button>
        </div>
        <div class="stage-sub mono" style="margin-bottom:10px">${esc(res.endpoint_url)} ${res.key_used ? "· 已携带服务端环境变量密钥" : "· 无密钥探测"}</div>
        <div class="pv-tags">${pills || `<span class="stage-sub">端点可达，但未返回模型列表</span>`}</div>
      `;
      $("closeDetectBox").onclick = () => { box.style.display = "none"; };
      showToast(`探测成功：发现 ${res.model_count} 个模型`, "ok");
    } catch (e) {
      box.innerHTML = `<div style="color:var(--bad);font-size:13px">探测 ${esc(btn.dataset.detectName)} 失败：${esc(e.message)}</div>`;
    } finally {
      btn.disabled = false;
      btn.textContent = orig;
    }
  }

  function renderLedger(data) {
    const s = data.summary || {};
    $("ledgerSub").textContent =
      `仅统计经过 Bridge :4000 的请求 · ${Number(s.requests || 0).toLocaleString()} req` +
      (state.excludeProbes ? " · 已隐藏 ccp-ping" : "") +
      (s.errors ? ` · ${s.errors} err` : "");
    $("ldFresh").textContent = fmtTok(s.input_tokens);
    $("ldCacheRead").textContent = `Cache Read ${fmtTok(s.cache_read_input_tokens)}`;
    $("ldOut").textContent = fmtTok(s.output_tokens);
    $("ldThink").textContent = s.reasoning_tokens ? `含 ${fmtTok(s.reasoning_tokens)} reasoning` : "不重复计入 output";
    $("ldHit").textContent = `${Number(s.cache_hit_pct || 0).toFixed(1)}%`;
    $("ldWrite").textContent = `Cache Write ${fmtTok(s.cache_creation_input_tokens)}`;
    $("ldTot").textContent = fmtTok(s.total);
    $("ldRecNote").textContent = s.recovered ? `已补齐 ${s.recovered} 条 extra` : (s.allowance ? `alw ${s.allowance.toFixed(4)}` : "标准字段");

    charts.stackedDailyBars("ledgerChart", data.by_day || [], $("chartTooltip"));
    charts.latencySpectrum($("latencySpectrum"), s.latency || {});
    renderLedgerTable();
  }

  function sourceBadge(src) {
    if (!src || src === "unknown") return `<span class="tag-pill">unknown</span>`;
    if (src === "ccp-ping" || src === "ccp-probe") return `<span class="tag-pill warn">${esc(src)}</span>`;
    if (src === "claude-code") return `<span class="tag-pill accent">${esc(src)}</span>`;
    if (src === "hermes") return `<span class="tag-pill accent">hermes</span>`;
    if (src === "hermes:inferred") return `<span class="tag-pill accent" title="历史记录未采集调用头；按 OpenAI chat_completions 形态推断为 Hermes">hermes · 推断</span>`;
    if (src === "legacy:untracked") return `<span class="tag-pill" title="2026-12-30 调用源采集上线前的历史记录，无法还原调用方">历史未采集</span>`;
    return `<span class="tag-pill ok">${esc(src)}</span>`;
  }

  function renderLedgerTable() {
    const q = ($("ledgerSearch").value || "").trim().toLowerCase();
    const rows = (state.overview?.[state.ledgerGroupKey] || []).filter((r) => !q || String(r.key).toLowerCase().includes(q));
    const maxT = Math.max(1, ...rows.map((r) => r.total || 0));
    $("ledgerBody").innerHTML = rows.length
      ? rows.map((r) => {
          const nameHtml = state.ledgerGroupKey === "by_source" ? sourceBadge(r.key) : `<span class="mono" style="color:#fff;font-weight:500">${esc(r.key)}</span>`;
          return `
            <tr>
              <td>${nameHtml}</td>
              <td class="r mono">${r.requests}</td>
              <td class="r mono" style="color:${r.errors ? "var(--bad)" : "var(--text-4)"}">${r.errors || "—"}</td>
              <td class="r mono" style="color:${r.fallbacks ? "var(--warn)" : "var(--text-4)"}">${r.fallbacks || "—"}</td>
              <td class="r mono">${fmtTok(r.input_tokens)}</td>
              <td class="r mono" style="color:var(--text-2)">${fmtTok(r.cache_read_input_tokens)}</td>
              <td class="r mono">${fmtTok(r.output_tokens)}</td>
              <td class="r mono" style="color:var(--text-3)">${r.reasoning_tokens ? fmtTok(r.reasoning_tokens) : "—"}</td>
              <td class="r mono">${Number(r.cache_hit_pct || 0).toFixed(0)}%</td>
              <td class="r mono" style="color:${r.decode_tps_p50 != null ? "var(--accent)" : "var(--text-4)"}">${r.decode_tps_p50 != null ? r.decode_tps_p50.toFixed(0) + "/s" : "—"}</td>
              <td class="r mono" style="color:var(--text-3)">${fmtMs(r.total_ms_p50)} / ${fmtMs(r.total_ms_p95)}</td>
              <td class="r mono"><div>${fmtTok(r.total)}</div><div class="share-line"><i style="width:${Math.min(100, (100 * r.total) / maxT).toFixed(1)}%"></i></div></td>
            </tr>
          `;
        }).join("")
      : `<tr><td colspan="12" class="empty">无匹配记录</td></tr>`;
  }

  function renderHealth(data) {
    $("healthSvcStrip").innerHTML = (data.services || []).map((s) => `
      <div class="stat-cell">
        <div class="k">${esc(s.name)} · :${s.port}</div>
        <div class="v" style="font-size:22px;color:${s.up ? "var(--ok)" : "var(--bad)"}">${s.up ? "ONLINE" : "DOWN"}</div>
        <div class="s">${esc(s.role)}</div>
      </div>
    `).join("");

    const q = data.quota || {};
    const alw = state.overview7?.summary?.allowance || 0;
    const items = [];
    if (q.available && (q.windows || []).length) {
      q.windows.forEach((w) => {
        items.push(`
          <div class="quota-item">
            ${charts.quotaRing(w.remaining_pct)}
            <div>
              <div style="font-weight:600;color:#fff">${esc(w.provider)}</div>
              <div style="color:var(--text-3);font-size:13px">${esc(w.name)}</div>
            </div>
          </div>
        `);
      });
    }
    if (alw > 0) {
      items.push(`
        <div class="quota-item">
          <div>
            <div class="mono" style="font-size:24px;font-weight:600;color:var(--accent)">${alw.toFixed(4)}</div>
            <div style="color:var(--text-3);font-size:13px">OpenCode 近 7 天 reported allowance</div>
          </div>
        </div>
      `);
    }
    items.push(`
      <div class="quota-item">
        <div>
          <div style="font-weight:600;color:var(--text-2)">其他供应商未上报</div>
          <div style="color:var(--text-3);font-size:13px">bailian / trae / dell / minimax / aiweber 暂无额度 API</div>
        </div>
      </div>
    `);
    $("quotaGrid").innerHTML = items.join("");

    const doc = data.doctor || {};
    const dp = $("doctorPill");
    dp.className = "tag-pill " + (doc.ok ? "ok" : "bad");
    dp.textContent = doc.ok ? "通过" : `${doc.issue_count || 1} 项问题`;
    $("doctorOut").textContent = doc.output || "无输出";
    const trae = data.trae_adapter;
    if (trae) {
      $("doctorOut").textContent += `\n\n[trae-adapter :4100 independent ledger] recent ${trae.requests} req / ${fmtTok(trae.total)} tok (never double-counted with :4000)`;
    }
  }

  function deltaBadge(pct, higherIsBad = true) {
    if (pct === null || pct === undefined) return `<span style="color:var(--text-4)">—</span>`;
    const bad = higherIsBad ? pct >= 30 : pct <= -30;
    const good = higherIsBad ? pct <= -15 : pct >= 15;
    const cls = bad ? "bad" : (good ? "ok" : "");
    const sign = pct > 0 ? "+" : "";
    return `<span class="tag-pill ${cls}">${sign}${pct.toFixed(0)}%</span>`;
  }

  async function loadReport(key = "", period = state.reportPeriod) {
    state.reportPeriod = period;
    document.querySelectorAll("#reportPeriodTabs button").forEach((b) => b.classList.toggle("on", b.dataset.rp === period));
    try {
      const rep = await api.report(period, key, false);
      state.report = rep;
      $("reportTitle").textContent = rep.title || "质量报告";
      $("reportSub").textContent = `周期 ${rep.window}（上海 UTC+8）· 对比基线 ${rep.baseline_window} · 默认过滤探针 ccp-ping`;
      const sel = $("reportDaySelect");
      const cur = rep.key || rep.day;
      const keys = Array.from(new Set([cur, ...(rep.available_keys || rep.available_days || [])]));
      sel.innerHTML = keys.map((k) => `<option value="${esc(k)}" ${k === cur ? "selected" : ""}>${esc(k)}</option>`).join("");

      const s = rep.summary || {};
      const gradeMap = { healthy: ["健康", "var(--ok)"], watch: ["观察", "var(--warn)"], degraded: ["退化", "var(--bad)"], idle: ["无流量", "var(--text-3)"] };
      const [gTxt, gCol] = gradeMap[rep.grade] || [rep.grade, "var(--text)"];
      $("rpGrade").textContent = gTxt;
      $("rpGrade").style.color = gCol;
      $("rpBaseline").textContent = `基线 ${rep.baseline_window}`;
      $("rpOkRate").textContent = `${rep.ok_rate_pct.toFixed(1)}%`;
      $("rpOkRate").style.color = rep.ok_rate_pct < 95 ? "var(--bad)" : "var(--ok)";
      $("rpFbRate").textContent = `Fallback ${rep.fallback_rate_pct.toFixed(1)}% · ${s.errors || 0} err`;
      $("rpTps").textContent = s.decode_tps_p50 != null ? `${s.decode_tps_p50.toFixed(1)}/s` : "—";
      $("rpTpsSub").textContent = s.tps_sample_count ? `p95 ${s.decode_tps_p95.toFixed(1)} · ${s.tps_sample_count} 样本` : "本周期暂无流式解码样本";
      $("rpReq").textContent = Number(s.requests || 0).toLocaleString();
      $("rpTokSub").textContent = `${fmtTok(s.total)} tok · Cache ${s.cache_hit_pct.toFixed(1)}%`;

      const trendSec = $("rpTrendSec");
      if (period !== "day" && (rep.by_day || []).length > 0) {
        trendSec.style.display = "block";
        charts.stackedDailyBars("reportChart", rep.by_day || [], $("chartTooltip"));
      } else {
        trendSec.style.display = "none";
      }

      const finds = rep.findings || [];
      $("rpFindings").innerHTML = finds.length
        ? finds.map((f) => `<div class="prov-row"><div class="prov-info"><div class="prov-name"><span class="tag-pill ${f.severity === "error" ? "bad" : "warn"}">${f.severity === "error" ? "ERROR" : "WARN"}</span> ${esc(f.message)}</div></div></div>`).join("")
        : `<div class="empty" style="color:var(--ok);text-align:left;padding:10px 0">✔ 本周期各项指标平稳，未检测到错误或速度退化。</div>`;

      const models = rep.models || [];
      $("rpModelsBody").innerHTML = models.length
        ? models.map((m) => `
          <tr>
            <td class="mono" style="color:#fff;font-weight:500">${esc(m.key)}</td>
            <td class="r mono">${m.requests}</td>
            <td class="r mono" style="color:${m.ok_rate_pct < 95 ? "var(--bad)" : "var(--ok)"}">${m.ok_rate_pct.toFixed(1)}%</td>
            <td class="r mono">${fmtMs(m.ttft_ms_p95)}</td>
            <td class="r mono">${deltaBadge(m.ttft_p95_delta_pct, true)}</td>
            <td class="r mono" style="color:var(--accent)">${m.decode_tps_p50 != null ? m.decode_tps_p50.toFixed(1) + "/s" : "—"}</td>
            <td class="r mono">${deltaBadge(m.tps_p50_delta_pct, false)}</td>
            <td class="r mono">${m.cache_hit_pct.toFixed(0)}%</td>
            <td class="r mono">${fmtTok(m.total)}</td>
          </tr>
        `).join("")
        : `<tr><td colspan="9" class="empty">该周期无业务请求（已过滤 ccp-ping）</td></tr>`;

      if (rep.trae_adapter) {
        $("rpTraeSection").style.display = "block";
        $("rpTraeNote").textContent = `Trae 适配器 (:4100 独立账本)：本周期 ${rep.trae_adapter.requests} req / ${fmtTok(rep.trae_adapter.total)} tokens（不与 :4000 重复计数）`;
      } else {
        $("rpTraeSection").style.display = "none";
      }
    } catch (e) {
      showToast("加载报告失败：" + esc(e.message), "err");
    }
  }

  function copyReportMarkdown() {
    const rep = state.report;
    if (!rep) return;
    const s = rep.summary || {};
    const lines = [
      `# ccp ${rep.title || "质量报告"} · ${rep.key || rep.day} (上海 UTC+8)`,
      `- 周期：${rep.window} | 基线：${rep.baseline_window}`,
      `- 状态：${rep.grade} | 请求：${s.requests} | 成功率：${rep.ok_rate_pct}% | Fallback：${rep.fallback_rate_pct}%`,
      `- Token：Fresh ${fmtTok(s.input_tokens)} / Cache ${fmtTok(s.cache_read_input_tokens)} (${s.cache_hit_pct}%) / Out ${fmtTok(s.output_tokens)}`,
      `- 速度：Decode TPS p50 ${s.decode_tps_p50 ?? "—"}/s`,
      ...(rep.findings || []).map((f) => `- [${f.severity}] ${f.message}`),
    ];
    navigator.clipboard?.writeText(lines.join("\n")).then(
      () => showToast(`已复制${rep.title || "报告"} Markdown`, "ok"),
      () => showToast("复制失败，请手动查看", "err")
    );
  }

  async function loadRequests() {
    $("logsWrap").innerHTML = `<div class="empty">加载中…</div>`;
    try {
      const data = await api.requests({
        days: state.days,
        limit: 150,
        status: $("logStatus").value,
        source: $("logSource").value.trim(),
        excludeProbes: state.excludeProbes,
        q: $("logSearch").value.trim(),
      });
      state.requests = data.items || [];
      $("logsWrap").innerHTML = state.requests.length
        ? state.requests.map((r, i) => {
            const err = (r.status >= 400) || !!r.error;
            const fb = r.attempted_fallbacks > 0 ? `<span class="tag-pill warn" style="margin-left:6px">fb:${r.attempted_fallbacks}</span>` : "";
            return `
              <div class="log-row" data-i="${i}">
                <div class="mono" style="color:var(--text-3)">${esc(CCP.fmtShortDateTime(r.ts) || r.ts || "")}</div>
                <div class="ellipsis">${sourceBadge(r.source)}</div>
                <div>${r.provider ? `<span class="tag-pill">${esc(r.provider)}</span>` : "—"}</div>
                <div class="mono ellipsis" style="color:#fff">${esc(r.requested_model || r.model)}${fb}</div>
                <div class="mono ellipsis" style="color:var(--text-3)">${r.upstream_model ? "→ " + esc(r.upstream_model) : "—"}</div>
                <div class="mono" style="color:${err ? "var(--bad)" : "var(--ok)"}">● ${esc(r.status ?? "—")}</div>
                <div class="mono" style="text-align:right">${fmtTok(r.input_tokens)}</div>
                <div class="mono" style="text-align:right">${fmtTok(r.output_tokens)}</div>
                <div class="mono" style="text-align:right;color:var(--text-2)">${fmtMs(r.total_ms)}</div>
              </div>
            `;
          }).join("")
        : `<div class="empty">无符合条件的记录</div>`;
      $("logsWrap").querySelectorAll("[data-i]").forEach((row) => row.onclick = () => openDrawer(state.requests[Number(row.dataset.i)]));
    } catch (e) {
      $("logsWrap").innerHTML = `<div class="empty" style="color:var(--bad)">${esc(e.message)}</div>`;
    }
  }

  async function switchProvider(name, btn, isUndo = false, model = "") {
    const prev = (state.status?.profiles || []).find((p) => p.active)?.name || null;
    if (btn) { btn.disabled = true; btn.textContent = "…"; }
    try {
      await api.switchProvider(name, model);
      await loadStatus();
      await loadProviders();
      const label = model ? `${name} / ${model}` : name;
      if (isUndo) showToast(`已撤销，回到 <b>${esc(label)}</b>`, "ok");
      else showToast(`已切到 <b>${esc(label)}</b> · 新会话生效`, "ok", prev && prev !== name ? prev : null);
    } catch (e) {
      showToast("切换失败：" + esc(e.message), "err");
      if (btn) { btn.disabled = false; btn.textContent = model || "切换"; }
    }
  }

  async function runProbe(target, btn, outId) {
    const orig = btn.textContent;
    const box = $(outId);
    btn.disabled = true;
    btn.textContent = "测速中…";
    box.style.display = "block";
    box.innerHTML = `<div class="stage-sub">正在探测 ${esc(target || "全部主模型")}（已标记 X-CCP-Source: ccp-ping）…</div>`;
    try {
      const data = await api.probe(target || "");
      const rows = data.results || [];
      rows.forEach((x) => {
        state.probeMap[x.wire_name] = x;
        state.probeMap[x.display_name] = x;
        if (x.provider && !target) state.probeMap[x.provider] = x;
      });
      box.innerHTML = `<div class="table-wrap"><table><thead><tr><th>Provider</th><th>模型</th><th>状态</th><th class="r">TTFT</th><th class="r">速度</th><th class="r">总耗时</th><th>说明</th></tr></thead><tbody>`
        + rows.map((x) => `<tr><td><span class="tag-pill">${esc(x.provider)}</span></td><td class="mono">${esc(x.display_name || x.wire_name)}</td><td><span class="tag-pill ${x.available ? "ok" : "bad"}">${x.available ? "OK" : esc(x.status || "ERR")}</span></td><td class="r mono">${x.available ? fmtMs(x.ttft_ms) : "—"}</td><td class="r mono">${x.available ? Number(x.tps || 0).toFixed(1) + " tok/s" : "—"}</td><td class="r mono">${x.available ? fmtMs(x.total_ms) : "—"}</td><td style="color:var(--text-3);max-width:280px;overflow:hidden;text-overflow:ellipsis">${esc(x.error_msg || "")}</td></tr>`).join("")
        + `</tbody></table></div>`;
      if (state.status) {
        renderRoutes(state.status.groups || []);
        renderProviders(state.status.profiles || []);
      }
      showToast("测速完成", "ok");
    } catch (e) {
      box.innerHTML = `<div style="color:var(--bad);font-size:13px">测速失败：${esc(e.message)}</div>`;
      showToast("测速失败：" + esc(e.message), "err");
    } finally {
      btn.disabled = false;
      btn.textContent = orig;
    }
  }

  function openDrawer(r) {
    $("drawer").classList.remove("drawer-wide");
    $("drawerTitle").textContent = "请求详情";
    $("drawerBody").innerHTML = `
      <div class="kv">
        <div class="k">时间 (上海 UTC+8)</div><div class="v mono">${esc(CCP.fmtDateTime(r.ts) || r.ts)}</div>
        <div class="k">调用源</div><div class="v">${sourceBadge(r.source)}</div>
        <div class="k">协议端点</div><div class="v mono">${esc(r.endpoint || "—")}</div>
        <div class="k">来源 IP</div><div class="v mono">${esc(r.client_ip || "—")}</div>
        <div class="k">User-Agent</div><div class="v mono" style="font-size:12px;color:var(--text-2)">${esc(r.user_agent || "历史未采集")}</div>
        <div class="k">Provider</div><div class="v">${esc(r.provider || "—")}</div>
        <div class="k">请求模型</div><div class="v mono">${esc(r.requested_model || r.model)}</div>
        <div class="k">真实上游</div><div class="v mono">${esc(r.upstream_model || "—")}</div>
        <div class="k">状态 / 流式</div><div class="v mono">${esc(r.status ?? "—")} · ${r.streamed ? "stream" : "non-stream"}</div>
        <div class="k">Fallback / 重试</div><div class="v mono">${r.attempted_fallbacks ?? "—"} / ${r.attempted_retries ?? "—"}</div>
        <div class="k">数据来源</div><div class="v">${r.recovered_from_extra ? "已从 extra 自动补偿 OpenAI 计数" : "标准字段"}</div>
      </div>
      <h3 style="font-size:12px;color:var(--text-3);text-transform:uppercase;letter-spacing:.08em">Token 拆分</h3>
      <div class="kv">
        <div class="k">Fresh 输入</div><div class="v mono">${Number(r.input_tokens || 0).toLocaleString()}</div>
        <div class="k">Cache Read</div><div class="v mono">${Number(r.cache_read_input_tokens || 0).toLocaleString()}</div>
        <div class="k">Cache Write</div><div class="v mono">${Number(r.cache_creation_input_tokens || 0).toLocaleString()}</div>
        <div class="k">Output</div><div class="v mono">${Number(r.output_tokens || 0).toLocaleString()}</div>
        <div class="k">Reasoning</div><div class="v mono">${Number(r.reasoning_tokens || 0).toLocaleString()}</div>
        <div class="k">Total</div><div class="v mono" style="font-weight:700;color:#fff">${Number(r.total || 0).toLocaleString()}</div>
      </div>
      <h3 style="font-size:12px;color:var(--text-3);text-transform:uppercase;letter-spacing:.08em">延迟拆解</h3>
      <div class="kv">
        <div class="k">等待上游 (queue)</div><div class="v mono">${fmtMs(r.queue_ms)}</div>
        <div class="k">首字 (ttft)</div><div class="v mono">${fmtMs(r.ttft_ms)}</div>
        <div class="k">生成尾段 (gen)</div><div class="v mono">${fmtMs(r.duration_ms)}</div>
        <div class="k">端到端 (total)</div><div class="v mono" style="font-weight:700;color:#fff">${fmtMs(r.total_ms)}</div>
        <div class="k">Decode 速度</div><div class="v mono" style="color:var(--accent)">${r.decode_tps != null ? r.decode_tps.toFixed(1) + " tok/s" : "—"}</div>
        <div class="k">上游自报</div><div class="v mono">${fmtMs(r.upstream_ms)}</div>
        <div class="k">桥接开销</div><div class="v mono">${fmtMs(r.overhead_ms)}</div>
      </div>
      ${r.error ? `<h3 style="font-size:12px;color:var(--bad);text-transform:uppercase;letter-spacing:.08em;margin-bottom:8px">错误</h3><pre class="pre-box">${esc(r.error)}</pre>` : ""}
    `;
    $("drawerBg").classList.add("show");
    $("drawer").classList.add("show");
  }

  const closeDrawer = () => {
    $("drawerBg").classList.remove("show");
    $("drawer").classList.remove("show");
    $("drawer").classList.remove("drawer-wide");
    $("drawerTitle").textContent = "请求详情";
  };

  function syncProbeToggles() {
    document.querySelectorAll("[data-hide-probes]").forEach((el) => {
      el.classList.toggle("on", state.excludeProbes);
      const inp = el.querySelector("input");
      if (inp) inp.checked = state.excludeProbes;
    });
  }

  function cmdItems() {
    const items = [
      { label: "驾驶舱", type: "VIEW", run: () => setTab("cockpit") },
      { label: "路由拓扑", type: "VIEW", run: () => setTab("routes") },
      { label: "用量账本", type: "VIEW", run: () => setTab("ledger") },
      { label: "质量报告 · 日报 / 周报 / 月报", type: "VIEW", run: () => setTab("report") },
      { label: "查看周报", type: "VIEW", run: () => { setTab("report"); loadReport("", "week"); } },
      { label: "查看月报", type: "VIEW", run: () => { setTab("report"); loadReport("", "month"); } },
      { label: "用量账本 · 按调用源", type: "VIEW", run: () => { setTab("ledger"); state.ledgerGroupKey = "by_source"; syncLedgerGroupTabs(); renderLedgerTable(); } },
      { label: "请求流", type: "VIEW", run: () => setTab("logs") },
      { label: "服务商", type: "VIEW", run: () => setTab("providers") },
      { label: "体检与额度", type: "VIEW", run: () => setTab("health") },
      { label: state.excludeProbes ? "显示 ccp-ping 探针流量" : "隐藏 ccp-ping 探针流量", type: "FILTER", run: () => { state.excludeProbes = !state.excludeProbes; syncProbeToggles(); loadOverview(state.days, true); if (state.tab === "logs") loadRequests(); } },
      { label: "测速全部主模型", type: "ACTION", run: () => { setTab("routes"); runProbe("", $("probeAllBtn"), "routesProbeStrip"); } },
    ];
    (state.status?.profiles || []).forEach((p) => {
      items.push({ label: `切换到 ${p.name} · ${p.model}`, type: "SWITCH", run: () => switchProvider(p.name, null) });
    });
    return items;
  }

  function syncLedgerGroupTabs() {
    $("ledgerGroupTabs").querySelectorAll("button").forEach((x) => x.classList.toggle("on", x.dataset.gkey === state.ledgerGroupKey));
  }

  let curCmds = [];
  function openCmd() {
    $("cmdBg").classList.add("show");
    $("cmdModal").classList.add("show");
    $("cmdInput").value = "";
    state.cmdSel = 0;
    renderCmdList("");
    setTimeout(() => $("cmdInput").focus(), 20);
  }
  function closeCmd() { $("cmdBg").classList.remove("show"); $("cmdModal").classList.remove("show"); }
  function renderCmdList(q) {
    const lq = q.trim().toLowerCase();
    curCmds = cmdItems().filter((x) => !lq || `${x.label} ${x.type}`.toLowerCase().includes(lq));
    state.cmdSel = Math.min(state.cmdSel, Math.max(0, curCmds.length - 1));
    $("cmdList").innerHTML = curCmds.length
      ? curCmds.map((x, i) => `<button class="cmd-item ${i === state.cmdSel ? "sel" : ""}" data-ci="${i}" type="button"><span>${esc(x.label)}</span><span class="t">${esc(x.type)}</span></button>`).join("")
      : `<div class="empty">无匹配项</div>`;
    $("cmdList").querySelectorAll("[data-ci]").forEach((b) => b.onclick = () => { closeCmd(); curCmds[Number(b.dataset.ci)].run(); });
  }

  // Event bindings
  document.querySelectorAll("#navDock button").forEach((b) => b.addEventListener("click", () => setTab(b.dataset.tab)));
  $("statusClusterBtn").onclick = () => setTab("health");
  $("goAllProvidersBtn").onclick = () => setTab("providers");
  $("drawerClose").onclick = closeDrawer;
  $("drawerBg").onclick = closeDrawer;
  $("cmdOpenBtn").onclick = openCmd;
  $("cmdBg").onclick = closeCmd;
  $("cmdInput").oninput = (e) => { state.cmdSel = 0; renderCmdList(e.target.value); };
  $("cmdInput").onkeydown = (e) => {
    if (e.key === "ArrowDown") { e.preventDefault(); state.cmdSel = Math.min(curCmds.length - 1, state.cmdSel + 1); renderCmdList(e.target.value); }
    else if (e.key === "ArrowUp") { e.preventDefault(); state.cmdSel = Math.max(0, state.cmdSel - 1); renderCmdList(e.target.value); }
    else if (e.key === "Enter" && curCmds[state.cmdSel]) { e.preventDefault(); const fn = curCmds[state.cmdSel].run; closeCmd(); fn(); }
  };
  document.addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openCmd(); }
    if (e.key === "Escape") { closeCmd(); closeDrawer(); }
  });

  $("cockpitProbeBtn").onclick = () => runProbe(state.groupTab, $("cockpitProbeBtn"), "cockpitProbeOut");
  $("probeAllBtn").onclick = () => runProbe("", $("probeAllBtn"), "routesProbeStrip");
  $("reportRefreshBtn").onclick = () => loadReport($("reportDaySelect").value, state.reportPeriod);
  $("reportDaySelect").onchange = () => loadReport($("reportDaySelect").value, state.reportPeriod);
  $("reportPeriodTabs").querySelectorAll("button").forEach((b) => {
    b.onclick = () => loadReport("", b.dataset.rp);
  });
  $("reportCopyBtn").onclick = copyReportMarkdown;
  $("healthRefreshBtn").onclick = loadStatus;
  $("logReloadBtn").onclick = loadRequests;
  $("logStatus").onchange = loadRequests;
  $("logSource").onkeydown = (e) => { if (e.key === "Enter") loadRequests(); };
  $("logSearch").onkeydown = (e) => { if (e.key === "Enter") loadRequests(); };
  $("ledgerSearch").oninput = renderLedgerTable;
  $("provSearch").oninput = () => state.catalog && renderProviderCatalog(state.catalog);

  document.querySelectorAll("[data-hide-probes]").forEach((el) => {
    el.addEventListener("click", (e) => {
      e.preventDefault();
      state.excludeProbes = !state.excludeProbes;
      syncProbeToggles();
      loadOverview(state.days, true);
      if (state.tab === "logs") loadRequests();
    });
  });

  $("provFilterTabs").querySelectorAll("button").forEach((b) => b.onclick = () => {
    state.provFilter = b.dataset.pf;
    $("provFilterTabs").querySelectorAll("button").forEach((x) => x.classList.toggle("on", x === b));
    if (state.catalog) renderProviderCatalog(state.catalog);
  });

  $("liveMetricTabs").querySelectorAll("button").forEach((b) => b.onclick = () => {
    state.liveMetric = b.dataset.lm;
    $("liveMetricTabs").querySelectorAll("button").forEach((x) => x.classList.toggle("on", x === b));
    if (state.liveData) renderLive(state.liveData);
  });

  $("liveAutoToggle").addEventListener("click", (e) => {
    e.preventDefault();
    state.liveAuto = !state.liveAuto;
    $("liveAutoToggle").classList.toggle("on", state.liveAuto);
    $("liveAutoToggle").querySelector("input").checked = state.liveAuto;
    const badge = $("livePulseBadge");
    badge.classList.toggle("paused", !state.liveAuto);
    badge.innerHTML = `<i class="live-dot"></i>${state.liveAuto ? "LIVE · 5s" : "PAUSED"}`;
    startLiveLoop();
  });

  $("rankBoardTabs").querySelectorAll("button").forEach((b) => b.onclick = () => {
    state.rankBoard = b.dataset.board;
    // Pick the most honest default sub-filter per board
    const hasAa = Boolean(state.benchmarks?.has_cache);
    if (b.dataset.board === "intelligence") { state.rankSubFilter = "all"; state.rankSort = "intelligence_index"; }
    else if (b.dataset.board === "speed") { state.rankSubFilter = "local"; state.rankSort = "decode_tps_p50"; }
    else if (b.dataset.board === "local") { state.rankSubFilter = "self_hosted"; state.rankSort = "score"; }
    else if (b.dataset.board === "cloud") { state.rankSubFilter = "my_cloud"; state.rankSort = "score"; }
    renderRankingBoard();
  });
  $("aaRefreshBtn").onclick = triggerAaRefresh;

  ["ledgerDaysTabs"].forEach((id) => {
    $(id).querySelectorAll("button").forEach((b) => b.onclick = () => {
      state.days = b.dataset.days;
      $(id).querySelectorAll("button").forEach((x) => x.classList.toggle("on", x.dataset.days === state.days));
      loadOverview(state.days);
      loadLive();
      loadBenchmarks();
      if (state.tab === "logs") loadRequests();
    });
  });

  $("ledgerGroupTabs").querySelectorAll("button").forEach((b) => b.onclick = () => {
    state.ledgerGroupKey = b.dataset.gkey;
    syncLedgerGroupTabs();
    renderLedgerTable();
  });

  loadStatus();
  syncProbeToggles();
  loadOverview("7", true);
  loadLive();
  loadBenchmarks();
  startStatusLoop();
  startLiveLoop();
})();
