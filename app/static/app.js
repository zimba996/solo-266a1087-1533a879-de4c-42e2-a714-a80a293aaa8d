/* 地图双 PVC 快照演练页前端（原生 JS，无外部依赖） */
"use strict";

const $ = (id) => document.getElementById(id);
const state = { data: null, selectedGid: null, expandedGid: null, liveMosaicKey: null, trialKey: null };

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}
function fmtBytes(n) {
  n = Number(n) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(2)} MB`;
}
function fmtMs(ms) {
  if (ms == null) return "—";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return `${(ms / 1000).toFixed(2)} s`;
}
function shortTime(iso) {
  if (!iso) return "—";
  const m = iso.match(/T(\d\d:\d\d:\d\d)/);
  return m ? m[1] : iso;
}
function toast(msg, kind = "info", ttl = 4200) {
  const wrap = $("toast-wrap");
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = msg;
  wrap.appendChild(el);
  setTimeout(() => { el.style.opacity = "0"; el.style.transition = "opacity .3s"; setTimeout(() => el.remove(), 320); }, ttl);
}

async function api(path, options = {}) {
  const resp = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  let body = null;
  try { body = await resp.json(); } catch (_) { /* non-json */ }
  if (!resp.ok || (body && body.ok === false)) {
    const err = new Error((body && body.error) || `HTTP ${resp.status}`);
    err.status = resp.status;
    err.code = body && body.error_code;
    err.body = body;
    throw err;
  }
  return body;
}

// ---------------------------------------------------------------------------
// 渲染：卷卡片
// ---------------------------------------------------------------------------
function renderVolumes(d) {
  const t = d.volumes.tiles, ix = d.volumes.index;
  $("tiles-path").textContent = `${t.path} （独立挂载卷）`;
  $("index-path").textContent = `${ix.path} （独立挂载卷）`;

  $("tiles-current").textContent = t.current ? t.current.version : "—";
  $("tiles-count").textContent = t.current ? `${t.current.tile_count} 张` : "—";
  $("tiles-bytes").textContent = t.current ? fmtBytes(t.current.tiles_bytes) : "—";

  $("index-current").textContent = ix.current ? ix.current.version : "—";
  $("index-count").textContent = ix.current ? `${ix.current.tile_count} 条` : "—";
  const pub = d.publishes.find((p) => p.version === (ix.current && ix.current.version));
  $("index-bytes").textContent = pub ? fmtBytes(pub.index_bytes) : "—";
  $("index-sha").textContent = ix.current && ix.current.index_sha256 ? ix.current.index_sha256.slice(0, 12) : "—";
  $("index-pointer-preview").textContent = ix.current ? JSON.stringify(ix.current, null, 2) : "尚未发布";

  // 在线瓦片马赛克：z=2 的 4×4
  const key = `live-${t.current ? t.current.version : "none"}`;
  if (state.liveMosaicKey !== key) {
    state.liveMosaicKey = key;
    const box = $("live-mosaic-tiles");
    box.innerHTML = "";
    if (!t.current) { box.innerHTML = '<span class="muted" style="grid-column:1/-1;padding:10px">暂无瓦片</span>'; return; }
    for (let x = 0; x < 4; x++) for (let y = 0; y < 4; y++) {
      const img = document.createElement("img");
      img.loading = "lazy";
      img.title = `${t.current.version} · 2/${x}/${y}.png`;
      img.src = `/api/live/tiles/2/${x}/${y}.png?v=${encodeURIComponent(t.current.version)}`;
      box.appendChild(img);
    }
  }
}

// ---------------------------------------------------------------------------
// 渲染：发布历史
// ---------------------------------------------------------------------------
function renderPublishes(d) {
  const rows = $("publish-rows");
  const pubs = [...d.publishes].reverse().slice(0, 30);
  if (!pubs.length) {
    rows.innerHTML = '<tr><td colspan="5" class="muted">尚无发布</td></tr>';
    return;
  }
  rows.innerHTML = pubs.map((p) => `
    <tr>
      <td class="mono"><b>${esc(p.version)}</b></td>
      <td class="mono muted">${esc(shortTime(p.published_at))}</td>
      <td>${p.tile_count}</td>
      <td>${fmtBytes(p.total_bytes)}</td>
      <td class="mono muted" title="${esc(p.index_sha256)}">${esc(p.index_sha256.slice(0, 12))}…</td>
    </tr>`).join("");
}

// ---------------------------------------------------------------------------
// 渲染：快照组列表
// ---------------------------------------------------------------------------
function volCell(v) {
  if (!v) return '<span class="vol-wait">等待中…</span>';
  if (v.ok) return `<span class="vol-ok">✓ ${fmtMs(v.duration_ms)} · ${fmtBytes(v.bytes)}</span>`;
  const codeLabel = {
    injected_snapshot_failure: "注入失败",
    index_summary_verification_failed: "摘要核对失败",
    tiles_copy_stopped: "已停止",
    copy_error: "复制异常",
    group_not_readable: "不可读",
  }[v.error_code] || (v.error_code || "失败");
  return `<span class="vol-fail" title="${esc(v.error || v.error_code || "")}">✗ ${esc(codeLabel)}</span>`;
}
function stopCell(g) {
  const s = g.stop || {};
  const ms = s.duration_ms != null ? s.duration_ms : s.duration_ms_live;
  if (ms == null) return '<span class="muted">—</span>';
  const cap = s.capped ? ' <span class="status-pill st-failed">到点</span>' : "";
  return `<span class="mono">${fmtMs(ms)}</span>${cap}`;
}
function durationCell(g) {
  const ms = g.duration_ms != null ? g.duration_ms : g.duration_ms_live;
  if (ms == null) return '<span class="muted">—</span>';
  const live = g.status === "running" ? ' <span class="live-dot" title="计时中"></span>' : "";
  return `<span class="mono">${fmtMs(ms)}</span>${live}`;
}
const PHASE_LABEL = {
  starting: "准备中",
  waiting_pin: "等待版本固定",
  prefetching: "提前复制中",
  waiting_index: "等索引核对",
  resuming: "核对后续拷",
  done: "瓦片已完成",
  aborted: "已中止",
};
function prefetchCell(g) {
  const p = g.prefetch_live || g.prefetch || {};
  const cap = Number(g.tiles_prefetch_bytes != null ? g.tiles_prefetch_bytes : (p.cap_bytes || 0)) || 0;
  const bytes = Number(p.early_bytes || 0);
  const files = Number(p.early_files || 0);
  const phase = PHASE_LABEL[p.phase] || (g.status === "running" ? "进行中" : "—");
  if (cap === 0) {
    return `<div class="prefetch-cell" title="额度填 0：索引摘要核对通过前不写瓦片">
      <div class="prefetch-line"><b class="mono muted">0 B</b><span class="muted">/ 0 B</span></div>
      <div class="mini-bar"><i class="bar-zero"></i></div>
      <div class="prefetch-phase">${esc(phase)} · 等索引校验</div>
    </div>`;
  }
  const pct = Math.max(0, Math.min(100, cap > 0 ? (bytes / cap) * 100 : 0));
  const barCls = p.aborted ? "bar-abort" : (p.gate_open ? "bar-open" : "bar-early");
  return `<div class="prefetch-cell" title="索引摘要核对通过前瓦片实际写入字节（含临时文件）；上限 ${cap.toLocaleString()} 字节">
    <div class="prefetch-line"><b class="mono ${p.aborted ? "vol-fail" : ""}">${fmtBytes(bytes)}</b><span class="muted">/ ${fmtBytes(cap)}</span></div>
    <div class="mini-bar"><i class="${barCls}" style="width:${pct.toFixed(1)}%"></i></div>
    <div class="prefetch-phase ${p.aborted ? "vol-fail" : ""}">${esc(phase)}${files ? ` · ${files} 文件` : ""}</div>
  </div>`;
}
function statusCell(g) {
  const pill = statusPill(g);
  const reason = g.status === "failed" && g.error
    ? `<div class="row-err" title="${esc(g.error)}">${esc(g.error)}</div>` : "";
  return pill + reason;
}
function statusPill(g) {
  if (g.status === "completed") return '<span class="status-pill st-completed">● 已完成</span>';
  if (g.status === "failed") return `<span class="status-pill st-failed" title="${esc(g.error || "")}">● 失败</span>`;
  return '<span class="status-pill st-running">● 进行中</span>';
}

function renderGroups(d) {
  const rows = $("group-rows");
  const groups = d.groups;
  if (!groups.length) {
    rows.innerHTML = '<tr><td colspan="9" class="muted">还没有快照组</td></tr>';
  } else {
    rows.innerHTML = groups.map((g) => {
      const canRead = g.status === "completed" && g.readable;
      const detailOpen = state.expandedGid === g.id;
      const row = `
        <tr>
          <td class="mono"><a href="#" data-expand="${esc(g.id)}" style="color:var(--info);text-decoration:none"><b>${esc(g.id)}</b></a><br>
              <span class="muted" style="font-size:11px">${esc(shortTime(g.created_at))}</span></td>
          <td>${statusCell(g)}</td>
          <td class="mono">${g.pinned_version ? `<b>${esc(g.pinned_version)}</b>` : `<span class="muted">目标 ${esc(g.target_version || "—")}</span>`}</td>
          <td>${stopCell(g)}</td>
          <td>${durationCell(g)}</td>
          <td>${volCell(g.volumes.tiles)}</td>
          <td>${volCell(g.volumes.index)}</td>
          <td>${prefetchCell(g)}</td>
          <td style="white-space:nowrap">
            <button class="btn btn-secondary btn-sm" data-read="${esc(g.id)}" ${canRead ? "" : "disabled"}>试读</button>
            <button class="btn btn-ghost btn-sm" data-expand="${esc(g.id)}">日志</button>
          </td>
        </tr>`;
      const detail = detailOpen ? `
        <tr class="detail-row"><td colspan="9" style="background:rgba(11,15,26,.6)">
          <div class="group-detail">${renderGroupDetail(g)}</div>
        </td></tr>` : "";
      return row + detail;
    }).join("");
  }

  // 试读下拉：仅在选项集合变化时重建，避免打断选择
  const sel = $("read-group-select");
  const sig = groups.map((g) => `${g.id}:${g.status}:${g.readable ? 1 : 0}`).join("|");
  if (sel.dataset.sig !== sig) {
    sel.dataset.sig = sig;
    sel.innerHTML = groups.map((g) => {
      const label = `${g.id} · ${g.pinned_version || g.target_version || "—"} · ${
        g.status === "completed" ? "可试读" : g.status === "failed" ? `失败(${g.error_code || ""})` : "进行中"}`;
      return `<option value="${esc(g.id)}">${esc(label)}</option>`;
    }).join("");
    if (state.selectedGid && groups.some((g) => g.id === state.selectedGid)) sel.value = state.selectedGid;
    else if (groups.length) { state.selectedGid = groups[0].id; sel.value = state.selectedGid; }
  }
  if (state.selectedGid) sel.value = state.selectedGid;

  $("stat-peak").textContent = `中间副本峰值：${fmtBytes(d.stats.peak_intermediate_bytes)}`;
  $("stat-current").textContent = `当前中间副本：${fmtBytes(d.stats.current_intermediate_bytes)}`;
}

function renderGroupDetail(g) {
  const events = (g.events || []).map((e) =>
    `<div class="event-item ${esc(e.level)}"><span class="t">${esc(shortTime(e.t))}</span><span>${esc(e.msg)}</span></div>`
  ).join("");
  let ver = "";
  if (g.verification) {
    const v = g.verification;
    ver = `<pre class="json-preview" style="max-height:180px;margin-top:8px">${esc(JSON.stringify(v, null, 2))}</pre>`;
  }
  const err = g.error ? `<div class="reason-box ${g.status === "failed" ? "reason-fail" : "reason-ok"}">${esc(g.error)}</div>` : "";
  return `${err}<div class="event-log" style="max-height:220px">${events}</div>${ver}`;
}

// ---------------------------------------------------------------------------
// 渲染：事件流 / 顶部状态
// ---------------------------------------------------------------------------
function renderEvents(d) {
  $("event-log").innerHTML = d.events.slice().reverse().map((e) => `
    <div class="event-item ${esc(e.level)}">
      <span class="t">${esc(shortTime(e.t))}</span><span>${esc(e.msg)}</span>
    </div>`).join("");
}
function renderTopStatus(d) {
  const hb = $("health-badge");
  hb.className = "badge badge-ok"; hb.textContent = "服务在线";
  const sb = $("stop-badge");
  if (d.stop && d.stop.active) {
    sb.className = "badge badge-stop";
    sb.textContent = `停写中 ${fmtMs(d.stop.duration_ms_live)} · 上限 ${d.stop.limit_s}s`;
  } else if (d.stop && d.stop.forced) {
    sb.className = "badge badge-warn";
    sb.textContent = `上次停写到点恢复（${fmtMs(d.stop.duration_ms)}）`;
  } else {
    sb.className = "badge badge-idle";
    sb.textContent = "写入正常";
  }
}

function render(d) {
  state.data = d;
  renderTopStatus(d);
  renderVolumes(d);
  renderPublishes(d);
  renderGroups(d);
  renderEvents(d);
}

async function poll() {
  try {
    const d = await api("/api/state");
    render(d);
  } catch (e) {
    const hb = $("health-badge");
    hb.className = "badge badge-err"; hb.textContent = "服务不可达";
  }
}

// ---------------------------------------------------------------------------
// 试读
// ---------------------------------------------------------------------------
async function trialRead(gid) {
  const box = $("trial-result");
  box.innerHTML = '<div class="trial-empty">正在从快照组副本读取索引与瓦片…</div>';
  try {
    const { trial_read: tr } = await api(`/api/groups/${encodeURIComponent(gid)}/trial-read`);
    state.trialKey = `${gid}:${tr.pinned_version}`;
    const v = tr.verification || {};
    const checks = [
      [v.index_present, "组副本中存在索引文件"],
      [v.index_version_match, `索引版本 = 固定版本 ${tr.pinned_version}`],
      [v.index_sha_match !== false, "索引 SHA256 与发布台账一致"],
      [v.tiles_checked === v.tiles_total && v.tiles_ok === v.tiles_total,
        `瓦片校验 ${v.tiles_ok || 0}/${v.tiles_total}（大小 + SHA256）`],
    ];
    const groupTiles = tr.tiles.map((t) =>
      `<img loading="lazy" title="${esc(t.path)}" src="${esc(t.url)}">`).join("");
    const liveTiles = tr.tiles.map((t) =>
      `<img loading="lazy" title="在线当前 ${esc(t.path)}" src="/api/live/tiles/${t.path}">`).join("");
    box.innerHTML = `
      <div class="trial-head">
        <span class="status-pill st-completed">${esc(tr.group_id)} 可试读</span>
        <span class="stat-pill">固定版本 <b class="mono">${esc(tr.pinned_version)}</b></span>
        <span class="stat-pill">停写时长 ${fmtMs(tr.stop.duration_ms)}${tr.stop.capped ? "（到点）" : ""}</span>
        <span class="stat-pill">整组耗时 <b class="mono">${fmtMs(tr.duration_ms)}</b></span>
        <span class="stat-pill">瓦片提前写入 ${fmtBytes((tr.prefetch || {}).early_bytes || 0)} / 上限 ${fmtBytes(tr.tiles_prefetch_bytes || 0)}</span>
        <span class="stat-pill">组副本 ${fmtBytes(tr.bytes.snapshot_total)}</span>
      </div>
      <div class="reason-box reason-ok">✅ 本次试读的索引与全部瓦片均只来自快照组 <b>${esc(tr.group_id)}</b> 的副本，且同属快照发起时最后一次完成的发布 <b>${esc(tr.pinned_version)}</b>。</div>
      <ul class="check-list">
        ${checks.map(([ok, label]) => `<li><span class="${ok ? "check-ok" : "check-bad"}">${ok ? "✓" : "✗"}</span><span>${esc(label)}</span></li>`).join("")}
      </ul>
      <div class="trial-cols">
        <div class="trial-col">
          <h3>快照组副本（${esc(tr.pinned_version)}，${tr.tiles.length} 张）</h3>
          <div class="trial-mosaic-wrap">${groupTiles}</div>
        </div>
        <div class="trial-col">
          <h3>在线卷当前版本（对照；若期间有新发布，颜色/内容不同）</h3>
          <div class="trial-mosaic-wrap">${liveTiles}</div>
        </div>
      </div>
      <h3 style="font-size:13px;color:var(--muted);margin:10px 0 4px">索引清单摘要</h3>
      <pre class="json-preview">${esc(JSON.stringify({
        version: tr.index.version,
        published_at: tr.index.published_at,
        tile_count: tr.index.tile_count,
        tiles_bytes: tr.index.tiles_bytes,
        max_zoom: tr.index.max_zoom,
        index_sha256: v.index_sha256,
      }, null, 2))}</pre>`;
  } catch (e) {
    box.innerHTML = `
      <div class="reason-box reason-fail">
        <b>快照组 ${esc(gid)} 不可试读</b><br>${esc(e.message)}
        <div style="margin-top:6px;color:#fecaca">旧的已完成快照组仍可在上方下拉中选择并正常试读，不受失败组影响。</div>
      </div>`;
    toast(`${gid} 不可试读：${e.message}`, "err", 6000);
  }
}

// ---------------------------------------------------------------------------
// 事件绑定
// ---------------------------------------------------------------------------
$("btn-publish").addEventListener("click", async () => {
  const btn = $("btn-publish");
  btn.disabled = true;
  try {
    const slow = Number($("publish-slow").value) || 0;
    const { publish } = await api("/api/publish", { method: "POST", body: JSON.stringify({ slow_ms: slow }) });
    toast(`已发布 ${publish.version}（${publish.tile_count} 张瓦片，${fmtBytes(publish.total_bytes)}）`, "ok");
    await poll();
  } catch (e) {
    toast(`发布被拒绝：${e.message}`, e.code === "write_stopped" ? "warn" : "err", 6000);
  } finally { btn.disabled = false; }
});

$("btn-snapshot").addEventListener("click", async () => {
  const btn = $("btn-snapshot");
  const capInput = Number($("tiles-prefetch-bytes").value);
  const cap = Number.isFinite(capInput) && capInput > 0 ? Math.floor(capInput) : 0;
  const payload = {
    stop_limit_s: Number($("stop-limit").value) || 8,
    pin_delay_s: Number($("pin-delay").value) || 0,
    tiles_prefetch_bytes: cap,
    volumes: {
      tiles: { duration_s: Number($("tiles-duration").value) || 0, fail: $("tiles-fail").checked },
      index: {
        duration_s: Number($("index-duration").value) || 0,
        fail: $("index-fail").checked,
        verify_fail: $("index-verify-fail").checked,
      },
    },
  };
  btn.disabled = true;
  try {
    const { group } = await api("/api/groups", { method: "POST", body: JSON.stringify(payload) });
    state.selectedGid = group.id;
    toast(`快照组 ${group.id} 已发起：固定目标 ${group.target_version}，提前写入上限 ${cap.toLocaleString()} 字节`, "ok");
    await poll();
  } catch (e) {
    toast(`发起快照失败：${e.message}`, "err", 6000);
  } finally { btn.disabled = false; }
});

$("btn-trial-read").addEventListener("click", () => {
  const gid = $("read-group-select").value;
  if (gid) { state.selectedGid = gid; trialRead(gid); }
});
$("read-group-select").addEventListener("change", (e) => { state.selectedGid = e.target.value; });
$("btn-refresh").addEventListener("click", poll);

document.addEventListener("click", (e) => {
  const readBtn = e.target.closest("[data-read]");
  if (readBtn) {
    const gid = readBtn.getAttribute("data-read");
    state.selectedGid = gid;
    $("read-group-select").value = gid;
    trialRead(gid);
    document.querySelector(".card:has(#trial-result)")?.scrollIntoView({ behavior: "smooth", block: "start" });
    return;
  }
  const exp = e.target.closest("[data-expand]");
  if (exp) {
    const gid = exp.getAttribute("data-expand");
    state.expandedGid = state.expandedGid === gid ? null : gid;
    poll();
  }
});

// 停写上限输入变化时同步服务端默认值（快照请求仍显式携带输入值）
let settingsTimer = null;
["stop-limit", "pin-delay"].forEach((id) => {
  $(id).addEventListener("change", () => {
    clearTimeout(settingsTimer);
    settingsTimer = setTimeout(() => {
      api("/api/settings", {
        method: "POST",
        body: JSON.stringify({
          stop_limit_s: Number($("stop-limit").value),
          pin_delay_s: Number($("pin-delay").value),
        }),
      }).catch(() => {});
    }, 300);
  });
});

// 自适应轮询：有运行中组时 250ms 高频刷新提前写入字节/整组计时，空闲 1s
let pollTimer = null;
async function pollLoop() {
  await poll();
  const running = !!(state.data && state.data.groups.some((g) => g.status === "running"));
  pollTimer = setTimeout(pollLoop, running ? 250 : 1000);
}
pollLoop();
