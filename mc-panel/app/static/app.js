(() => {
  "use strict";

  const state = {
    tab: "overview",
    overview: null,
    logs: [],
    logArchives: [],
    eventSource: null,
    cmdHistory: [],
    cmdHistIdx: -1,
    propsOriginal: {},
    propsCurrent: {},
    propsFields: [],
    modsCache: null,
    pollTimer: null,
    onlinePlayersCount: 0,
  };

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  // ---------- Helpers ----------
  function fmtBytes(bytes) {
    if (!bytes || bytes <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    const i = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)));
    return `${(bytes / 1024 ** i).toFixed(i >= 2 ? 1 : 0)} ${units[i]}`;
  }

  function fmtUptime(s) {
    if (!s || s <= 0) return "—";
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (d > 0) return `${d}d ${h}h ${m}m`;
    if (h > 0) return `${h}h ${m}m`;
    return `${m}m ${s % 60}s`;
  }

  function fmtIso(iso) {
    if (!iso) return "—";
    try {
      return new Date(iso).toLocaleString();
    } catch {
      return iso;
    }
  }

  function escapeHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function toast(msg, kind = "ok") {
    const el = document.createElement("div");
    el.className = `toast${kind === "error" ? " error" : ""}`;
    el.textContent = msg;
    $("#toasts").appendChild(el);
    setTimeout(() => el.remove(), 3800);
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const data = await res.json();
        detail = data.detail || detail;
      } catch {}
      throw new Error(detail);
    }
    const ct = res.headers.get("content-type") || "";
    return ct.includes("application/json") ? res.json() : res.text();
  }

  function confirmModal(title, body, confirmLabel = "Confirm", danger = true) {
    return new Promise((resolve) => {
      const backdrop = $("#modal-backdrop");
      $("#modal-title").textContent = title;
      $("#modal-body").textContent = body;
      const btnOk = $("#modal-confirm");
      btnOk.textContent = confirmLabel;
      btnOk.className = `btn ${danger ? "btn-danger" : "btn-emerald"}`;
      backdrop.hidden = false;

      const cleanup = (val) => {
        backdrop.hidden = true;
        btnOk.onclick = null;
        $("#modal-cancel").onclick = null;
        backdrop.onclick = null;
        resolve(val);
      };
      btnOk.onclick = () => cleanup(true);
      $("#modal-cancel").onclick = () => cleanup(false);
      backdrop.onclick = (e) => { if (e.target === backdrop) cleanup(false); };
    });
  }

  // ---------- Theme ----------
  function initTheme() {
    const params = new URLSearchParams(location.search);
    const embedTheme = params.get("theme");
    const saved =
      embedTheme === "light" || embedTheme === "dark"
        ? embedTheme
        : localStorage.getItem("mc-panel-theme") || "dark";
    setTheme(saved, !(embedTheme === "light" || embedTheme === "dark"));
    $("#btn-theme").onclick = () => {
      const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
      setTheme(next, true);
    };
  }
  function setTheme(theme, persist = true) {
    document.documentElement.dataset.theme = theme;
    if (persist) localStorage.setItem("mc-panel-theme", theme);
    $("#icon-sun").hidden = theme !== "dark";
    $("#icon-moon").hidden = theme === "dark";
  }

  // ---------- Embedded Mode (Homelees XP Window) ----------
  function isAllowedParentOrigin(origin) {
    try {
      const u = new URL(origin);
      const h = location.hostname;
      if (u.port === "3000" && u.hostname === h) return true;
      if (h.startsWith("mc.") && u.hostname === `home.${h.slice(3)}`) return true;
      return false;
    } catch {
      return false;
    }
  }

  function initEmbed() {
    const params = new URLSearchParams(location.search);
    if (params.get("embed") === "1") {
      document.documentElement.dataset.embed = "1";
    }
    window.addEventListener("message", (ev) => {
      if (!isAllowedParentOrigin(ev.origin)) return;
      const msg = ev.data;
      if (msg && msg.type === "homelees-theme" && (msg.theme === "light" || msg.theme === "dark")) {
        setTheme(msg.theme, false);
      }
    });
  }

  // ---------- Copy chips ----------
  $$(".addr-chip").forEach((chip) => {
    chip.onclick = async () => {
      try {
        await navigator.clipboard.writeText(chip.dataset.copy);
        toast(`Copied ${chip.dataset.copy}`);
      } catch {
        toast(chip.dataset.copy);
      }
    };
  });

  // ---------- Tabs ----------
  function switchTab(tab) {
    state.tab = tab;
    $$(".tab").forEach((b) => {
      const active = b.dataset.tab === tab;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", active ? "true" : "false");
    });
    $$(".panel").forEach((p) => p.classList.toggle("active", p.id === `panel-${tab}`));

    if (tab === "overview") { loadOverview(); loadTelemetry(); }
    if (tab === "console") { loadLogs(); connectSSE(); }
    if (tab === "players") loadPlayers();
    if (tab === "backups") loadBackups();
    if (tab === "settings") loadProperties();
    if (tab === "mods") loadMods();
  }
  $$(".tab").forEach((btn) => { btn.onclick = () => switchTab(btn.dataset.tab); });

  // ---------- Power Controls ----------
  async function runPower(action) {
    const pc = state.onlinePlayersCount;
    if (action === "stop" || action === "restart") {
      const note = pc > 0
        ? `Warning: ${pc} player${pc === 1 ? " is" : "s are"} currently online! ${action === "stop" ? "Stopping" : "Restarting"} will disconnect them (graceful save up to 90s).`
        : `Gracefully ${action} the Featherforge Minecraft server?`;
      const ok = await confirmModal(
        action === "stop" ? "Stop Server" : "Restart Server",
        note,
        action === "stop" ? "Stop Server" : "Restart Server",
        action === "stop"
      );
      if (!ok) return;
    }
    try {
      toast(`Sending ${action} request…`);
      await api("/api/power", { method: "POST", body: JSON.stringify({ action }) });
      toast(`Server ${action} triggered`);
      setTimeout(loadOverview, 1200);
    } catch (err) {
      toast(err.message, "error");
    }
  }
  $("#btn-start").onclick = () => runPower("start");
  $("#btn-restart").onclick = () => runPower("restart");
  $("#btn-stop").onclick = () => runPower("stop");
  $("#btn-props-restart").onclick = () => runPower("restart");

  // ---------- Overview ----------
  async function loadOverview() {
    try {
      const d = await api("/api/overview");
      state.overview = d;
      const ctr = d.container || {};
      const mc = d.minecraft || {};
      const st = d.stats || {};
      const gc = d.gc || {};
      const env = ctr.env || {};

      state.onlinePlayersCount = mc.online ? mc.players_online : 0;

      // Address chips
      if (d.endpoints) {
        $("#chip-lan").dataset.copy = d.endpoints.lan;
        $("#chip-lan").textContent = `LAN: ${d.endpoints.lan}`;
        $("#chip-nb").dataset.copy = d.endpoints.netbird;
        $("#chip-nb").textContent = `NetBird: ${d.endpoints.netbird}`;
      }
      $("#hdr-pack").textContent = d.pack === "project-oneblock" ? "Project OneBlock 0.1.6" : d.pack;
      $("#tab-players-badge").textContent = mc.online ? `${mc.players_online}` : "0";
      $("#tab-mods-badge").textContent = d.mod_count || 0;

      // Status pill & power buttons
      const pill = $("#hdr-status");
      pill.className = "status-pill";
      if (!ctr.running) {
        pill.classList.add("offline");
        $("#hdr-status-text").textContent = ctr.reachable ? "Stopped" : "Unreachable";
        $("#btn-start").hidden = false;
        $("#btn-restart").hidden = true;
        $("#btn-stop").hidden = true;
        $("#kpi-state").textContent = "Stopped";
      } else if (!mc.online) {
        pill.classList.add("starting");
        $("#hdr-status-text").textContent = "Starting…";
        $("#btn-start").hidden = true;
        $("#btn-restart").hidden = false;
        $("#btn-stop").hidden = false;
        $("#kpi-state").textContent = "Starting…";
      } else {
        pill.classList.add("online");
        const idleTxt = mc.players_online === 0 ? "Online (Idle)" : `Online · ${mc.players_online}/${mc.players_max}`;
        $("#hdr-status-text").textContent = idleTxt;
        $("#btn-start").hidden = true;
        $("#btn-restart").hidden = false;
        $("#btn-stop").hidden = false;
        $("#kpi-state").textContent = mc.players_online === 0 ? "Online · Idle" : "Online";
      }

      $("#kpi-uptime").textContent = ctr.running
        ? `Uptime: ${fmtUptime(ctr.uptime_s)} · Restarts: ${ctr.restart_count || 0}`
        : `Exit code: ${ctr.exit_code ?? "—"}`;

      $("#kpi-players").textContent = mc.online
        ? `${mc.players_online} / ${mc.players_max}`
        : `0 / ${d.properties_summary?.max_players || 8}`;
      const pnames = (mc.players || []).map((p) => p.name);
      $("#kpi-player-names").textContent = pnames.length
        ? pnames.join(", ")
        : (mc.online ? "Zero players (4 Hz hibernation active)" : "Server offline");

      // Memory
      const memUsed = st.mem_used_mib || 0;
      const memLim = st.mem_limit_mib || 5120;
      const pct = memLim > 0 ? Math.min(100, (memUsed / memLim) * 100) : 0;
      $("#kpi-mem").textContent = ctr.running ? `${(memUsed / 1024).toFixed(2)} / ${(memLim / 1024).toFixed(1)} GiB` : "—";
      const bar = $("#kpi-mem-bar");
      bar.style.width = `${pct.toFixed(1)}%`;
      bar.style.background = pct > 88 ? "var(--danger)" : pct > 72 ? "var(--amber)" : "var(--emerald)";
      $("#kpi-heap").textContent = gc.heap_after_mib != null
        ? `Heap: ${gc.heap_after_mib}M live / ${gc.heap_committed_mib}M comm (${env.max_ram || "3584M"} max)`
        : `JVM max: ${env.max_ram || "3584M"}`;

      // CPU & Ping
      $("#kpi-cpu").textContent = ctr.running && st.cpu_pct != null ? `${st.cpu_pct.toFixed(1)}%` : "—";
      $("#kpi-ping").textContent = mc.latency_ms != null
        ? `Ping: ${mc.latency_ms} ms · PIDs: ${st.pids || "—"}`
        : "Ping: offline";

      // Runtime info
      $("#ov-version").textContent = mc.version || "Minecraft 1.21.1";
      $("#ov-world-size").textContent = fmtBytes(d.disk?.world_bytes);
      $("#ov-backups").textContent = `${d.backup_count} (${fmtBytes(d.disk?.backups_bytes)})`;
      $("#ov-mods").textContent = `${d.mod_count} jars (${fmtBytes(d.disk?.mods_bytes)})`;
      $("#ov-ssd-free").textContent = `${d.disk?.ssd_free_gb ?? "—"} / ${d.disk?.ssd_total_gb ?? "—"} GiB`;
      $("#ov-profile").textContent = env.profile || "balanced";
      $("#ov-ram-range").textContent = `${env.min_ram || "1G"} .. ${env.max_ram || "3584M"}`;
      $("#ov-idle").textContent = `${env.idle_delay || 60}s -> 4 Hz`;
      $("#ov-zlib").textContent = `Level ${env.zlib_level || 6} (native)`;
      const ps = d.properties_summary || {};
      $("#ov-auth").textContent = `${ps.white_list ? "Whitelist ON" : "Open"} · ${ps.online_mode ? "Mojang Auth" : "Offline"}`;
      $("#ov-restarts").textContent = `${ctr.restart_count || 0} / OOM: ${ctr.oom_killed ? "YES" : "No"}`;
    } catch (err) {
      console.error("overview error:", err);
    }
  }

  // ---------- Telemetry SVG Charts ----------
  function renderLineChart(container, series, { unit = "", fixedMax = null } = {}) {
    const valid = series.filter((s) => s.values.length >= 2);
    if (!valid.length) {
      container.innerHTML = `<div class="chart-empty">Waiting for telemetry samples…</div>`;
      return;
    }
    const W = 520, H = 170, padL = 44, padR = 10, padT = 12, padB = 20;
    const allVals = valid.flatMap((s) => s.values);
    const maxVal = fixedMax ?? Math.max(1, Math.max(...allVals) * 1.12);
    const minVal = 0;

    const grid = [];
    for (let i = 0; i <= 3; i++) {
      const y = padT + ((H - padT - padB) * i) / 3;
      const v = maxVal - ((maxVal - minVal) * i) / 3;
      const lbl = unit === "GiB" ? (v / 1024).toFixed(1) : Math.round(v);
      grid.push(`<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="currentColor" stroke-opacity="0.1"/>`);
      grid.push(`<text x="${padL - 6}" y="${y + 4}" text-anchor="end" font-size="10" fill="currentColor" fill-opacity="0.5">${lbl}</text>`);
    }

    const paths = valid.map((s) => {
      const n = s.values.length;
      const pts = s.values.map((v, i) => {
        const x = padL + (i / (n - 1)) * (W - padL - padR);
        const y = padT + (1 - (v - minVal) / (maxVal - minVal)) * (H - padT - padB);
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      });
      const area = `M ${padL},${H - padB} L ${pts.join(" L ")} L ${W - padR},${H - padB} Z`;
      return `
        <path d="${area}" fill="${s.color}" fill-opacity="0.12"/>
        <polyline points="${pts.join(" ")}" fill="none" stroke="${s.color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>
      `;
    });

    container.innerHTML = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" style="color:var(--text)">${grid.join("")}${paths.join("")}</svg>`;
  }

  function renderBarChart(container, values, color = "var(--emerald)") {
    if (!values.length) {
      container.innerHTML = `<div class="chart-empty">No GC pause data yet</div>`;
      return;
    }
    const W = 520, H = 120, padL = 36, padR = 8, padT = 10, padB = 14;
    const maxVal = Math.max(20, Math.max(...values) * 1.15);
    const barW = (W - padL - padR) / values.length;
    const bars = values.map((v, i) => {
      const h = Math.max(2, (v / maxVal) * (H - padT - padB));
      const x = padL + i * barW + 1;
      const y = H - padB - h;
      const fill = v > 100 ? "var(--danger)" : v > 50 ? "var(--amber)" : color;
      return `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${Math.max(2, barW - 2).toFixed(1)}" height="${h.toFixed(1)}" rx="2" fill="${fill}" fill-opacity="0.88"><title>${v.toFixed(1)} ms</title></rect>`;
    });
    const labels = `
      <text x="${padL - 5}" y="${padT + 8}" text-anchor="end" font-size="9.5" fill="currentColor" fill-opacity="0.5">${Math.round(maxVal)}ms</text>
      <text x="${padL - 5}" y="${H - padB}" text-anchor="end" font-size="9.5" fill="currentColor" fill-opacity="0.5">0</text>
    `;
    container.innerHTML = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" style="color:var(--text)">${labels}${bars.join("")}</svg>`;
  }

  async function loadTelemetry() {
    try {
      const d = await api("/api/telemetry");
      const samples = d.samples || [];
      if (samples.length) {
        const last = samples[samples.length - 1];
        $("#chart-mem-meta").textContent = `RSS ${(last.rss_mib / 1024).toFixed(2)} GiB · Host free ${(last.host_avail_mib / 1024).toFixed(2)} GiB`;
        $("#chart-cpu-meta").textContent = `Latest ${last.cpu_pct.toFixed(1)}%`;
      }
      renderLineChart(
        $("#chart-mem"),
        [
          { values: samples.map((s) => s.rss_mib), color: "var(--emerald)" },
          { values: samples.map((s) => s.host_avail_mib), color: "var(--cyan)" },
        ],
        { unit: "GiB" }
      );
      renderLineChart(
        $("#chart-cpu"),
        [{ values: samples.map((s) => s.cpu_pct), color: "var(--amber)" }],
        {}
      );

      const gc = d.gc || {};
      $("#gc-count").textContent = `${gc.total_pauses || 0} pauses total`;
      $("#gc-avg").textContent = gc.recent_count ? `${gc.avg_ms} ms` : "—";
      $("#gc-p95").textContent = gc.recent_count ? `${gc.p95_ms} ms` : "—";
      $("#gc-max").textContent = gc.recent_count ? `${gc.max_ms} ms` : "—";
      $("#gc-meta").textContent = gc.metaspace_mib ? `${gc.metaspace_mib}M` : "—";
      renderBarChart($("#chart-gc"), (gc.recent_pauses || []).map((p) => p.ms));
    } catch (err) {
      console.error("telemetry error:", err);
    }
  }

  // ---------- Quick actions ----------
  $$("[data-cmd]").forEach((btn) => {
    btn.onclick = async () => {
      try {
        await api("/api/console/command", {
          method: "POST",
          body: JSON.stringify({ command: btn.dataset.cmd }),
        });
        toast(`Sent: ${btn.dataset.cmd}`);
      } catch (err) {
        toast(err.message, "error");
      }
    };
  });

  $("#qa-backup").onclick = () => triggerBackup();

  $("#form-say").onsubmit = async (e) => {
    e.preventDefault();
    const input = $("#input-say");
    const text = input.value.trim();
    if (!text) return;
    try {
      await api("/api/console/command", {
        method: "POST",
        body: JSON.stringify({ command: `say ${text}` }),
      });
      input.value = "";
      toast("Broadcast sent");
    } catch (err) {
      toast(err.message, "error");
    }
  };

  // ---------- Console ----------
  function formatLogEntry(entry) {
    const cls = `log-line log-${escapeHtml(entry.level || "INFO")}`;
    if (!entry.ts) {
      return `<div class="${cls}">${escapeHtml(entry.raw)}</div>`;
    }
    const shortTs = entry.ts.split(" ").pop() || entry.ts;
    let body = escapeHtml(entry.message);
    if (entry.level === "CHAT" && entry.player) {
      body = `<span class="log-player">&lt;${escapeHtml(entry.player)}&gt;</span> ${escapeHtml(entry.chat_text)}`;
    }
    return `<div class="${cls}"><span class="log-ts">${escapeHtml(shortTs)}</span><span class="log-lvl">${escapeHtml(entry.level)}</span>${body}</div>`;
  }

  function renderLogs() {
    const lvl = $("#log-level").value;
    const q = $("#log-search").value.trim().toLowerCase();
    const filtered = state.logs.filter((l) => {
      if (lvl !== "ALL" && l.level !== lvl) return false;
      if (q && !l.raw.toLowerCase().includes(q)) return false;
      return true;
    });
    const out = $("#console-output");
    out.innerHTML = filtered.map(formatLogEntry).join("") || `<div class="muted">No matching log lines.</div>`;
    if ($("#log-autoscroll").checked) out.scrollTop = out.scrollHeight;
  }

  async function loadLogs() {
    try {
      const d = await api("/api/logs?tail=350");
      state.logs = d.lines || [];
      state.logArchives = d.archives || [];
      renderLogs();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function connectSSE() {
    if (state.eventSource) return;
    const pill = $("#sse-status");
    const es = new EventSource("/api/logs/stream");
    state.eventSource = es;
    es.onopen = () => {
      pill.classList.remove("disconnected");
      pill.innerHTML = `<span class="dot"></span>Live`;
    };
    es.addEventListener("log", (ev) => {
      try {
        const entry = JSON.parse(ev.data);
        state.logs.push(entry);
        if (state.logs.length > 1000) state.logs.shift();
        if (state.tab === "console") {
          const lvl = $("#log-level").value;
          const q = $("#log-search").value.trim().toLowerCase();
          if ((lvl === "ALL" || entry.level === lvl) && (!q || entry.raw.toLowerCase().includes(q))) {
            const out = $("#console-output");
            out.insertAdjacentHTML("beforeend", formatLogEntry(entry));
            if ($("#log-autoscroll").checked) out.scrollTop = out.scrollHeight;
          }
        }
      } catch {}
    });
    es.onerror = () => {
      pill.classList.add("disconnected");
      pill.innerHTML = `<span class="dot"></span>Reconnecting`;
    };
  }

  $("#log-level").onchange = renderLogs;
  $("#log-search").oninput = renderLogs;
  $("#btn-log-refresh").onclick = loadLogs;

  $("#form-console").onsubmit = async (e) => {
    e.preventDefault();
    const input = $("#input-console");
    const cmd = input.value.trim();
    if (!cmd) return;
    try {
      await api("/api/console/command", {
        method: "POST",
        body: JSON.stringify({ command: cmd }),
      });
      state.cmdHistory.unshift(cmd);
      if (state.cmdHistory.length > 50) state.cmdHistory.pop();
      state.cmdHistIdx = -1;
      input.value = "";
      toast(`Sent: ${cmd}`);
    } catch (err) {
      toast(err.message, "error");
    }
  };

  $("#input-console").addEventListener("keydown", (e) => {
    if (e.key === "ArrowUp" && state.cmdHistory.length) {
      e.preventDefault();
      state.cmdHistIdx = Math.min(state.cmdHistory.length - 1, state.cmdHistIdx + 1);
      e.target.value = state.cmdHistory[state.cmdHistIdx];
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      state.cmdHistIdx = Math.max(-1, state.cmdHistIdx - 1);
      e.target.value = state.cmdHistIdx >= 0 ? state.cmdHistory[state.cmdHistIdx] : "";
    }
  });

  $$("[data-fill]").forEach((chip) => {
    chip.onclick = () => {
      const input = $("#input-console");
      input.value = chip.dataset.fill;
      input.focus();
    };
  });

  // Log archives modal
  $("#btn-log-archives").onclick = async () => {
    await loadLogs();
    const list = $("#archive-list");
    const viewer = $("#archive-viewer");
    viewer.hidden = true;
    list.innerHTML = state.logArchives.map((a) =>
      `<button class="btn btn-sm btn-ghost" data-archive="${escapeHtml(a.name)}" type="button">${escapeHtml(a.name)} <span class="muted">(${fmtBytes(a.size_bytes)})</span></button>`
    ).join("") || `<span class="muted small">No archived logs found.</span>`;
    list.querySelectorAll("[data-archive]").forEach((btn) => {
      btn.onclick = async () => {
        try {
          const text = await api(`/api/logs/archive/${encodeURIComponent(btn.dataset.archive)}`);
          viewer.textContent = text;
          viewer.hidden = false;
        } catch (err) {
          toast(err.message, "error");
        }
      };
    });
    $("#archive-backdrop").hidden = false;
  };
  $("#archive-close").onclick = () => { $("#archive-backdrop").hidden = true; };
  $("#archive-backdrop").onclick = (e) => { if (e.target === $("#archive-backdrop")) $("#archive-backdrop").hidden = true; };

  // ---------- Players ----------
  async function loadPlayers() {
    try {
      const d = await api("/api/players");
      $("#toggle-whitelist").checked = !!d.whitelist_enabled;
      $("#players-summary").textContent = `${d.online_count} / ${d.max_players} online · ${d.players.length} known`;
      const tbody = $("#players-tbody");
      if (!d.players.length) {
        tbody.innerHTML = `<tr><td colspan="5" class="muted">No players have joined yet.</td></tr>`;
        return;
      }
      tbody.innerHTML = d.players.map((p) => {
        const roles = [];
        if (p.is_op) roles.push(`<span class="badge badge-amber">OP ${p.op_level || 4}</span>`);
        if (p.whitelisted) roles.push(`<span class="badge badge-green">Whitelisted</span>`);
        if (p.banned) roles.push(`<span class="badge badge-red">Banned</span>`);
        if (!roles.length) roles.push(`<span class="badge badge-slate">Player</span>`);
        const n = escapeHtml(p.name);
        return `
          <tr>
            <td><strong>${n}</strong></td>
            <td>${p.online ? `<span class="badge badge-green">Online</span>` : `<span class="badge badge-slate">Offline</span>`}</td>
            <td>${roles.join("")}</td>
            <td class="mono muted">${escapeHtml(p.uuid)}</td>
            <td class="right">
              <div class="btn-row" style="justify-content:flex-end">
                <button class="btn btn-sm btn-ghost" data-pa="${p.is_op ? "deop" : "op"}" data-pn="${n}" type="button">${p.is_op ? "De-OP" : "OP"}</button>
                ${p.online ? `<button class="btn btn-sm btn-ghost" data-pa="kick" data-pn="${n}" type="button">Kick</button>` : ""}
                <button class="btn btn-sm ${p.banned ? "btn-soft" : "btn-danger-ghost"}" data-pa="${p.banned ? "pardon" : "ban"}" data-pn="${n}" type="button">${p.banned ? "Pardon" : "Ban"}</button>
              </div>
            </td>
          </tr>
        `;
      }).join("");

      tbody.querySelectorAll("[data-pa]").forEach((btn) => {
        btn.onclick = async () => {
          const action = btn.dataset.pa;
          const player = btn.dataset.pn;
          if (action === "ban" || action === "kick") {
            const ok = await confirmModal(
              `${action === "ban" ? "Ban" : "Kick"} ${player}`,
              `Are you sure you want to ${action} ${player}?`,
              action === "ban" ? "Ban Player" : "Kick Player",
              true
            );
            if (!ok) return;
          }
          try {
            await api("/api/players/action", {
              method: "POST",
              body: JSON.stringify({ action, player }),
            });
            toast(`Ran ${action} for ${player}`);
            setTimeout(loadPlayers, 800);
          } catch (err) {
            toast(err.message, "error");
          }
        };
      });
    } catch (err) {
      toast(err.message, "error");
    }
  }

  $("#toggle-whitelist").onchange = async (e) => {
    try {
      await api("/api/players/whitelist", {
        method: "POST",
        body: JSON.stringify({ enabled: e.target.checked }),
      });
      toast(`Whitelist ${e.target.checked ? "enabled" : "disabled"}`);
    } catch (err) {
      toast(err.message, "error");
      e.target.checked = !e.target.checked;
    }
  };

  $("#form-player-quick").onsubmit = async (e) => {
    e.preventDefault();
    const player = $("#input-player-name").value.trim();
    const action = $("#select-player-action").value;
    const value = $("#input-player-reason").value.trim();
    try {
      await api("/api/players/action", {
        method: "POST",
        body: JSON.stringify({ action, player, value: value || null }),
      });
      toast(`Executed ${action} on ${player}`);
      $("#input-player-name").value = "";
      $("#input-player-reason").value = "";
      setTimeout(loadPlayers, 800);
    } catch (err) {
      toast(err.message, "error");
    }
  };

  // ---------- Backups ----------
  async function loadBackups() {
    try {
      const d = await api("/api/backups");
      const cfg = d.config || {};
      $("#backups-schedule").textContent = `${cfg.enabled ? "Auto ON" : "Auto OFF"} · Every ${cfg.timer} min · Keep ${cfg.backupsToKeep} · Max ${cfg.maxDiskSize} · Total ${fmtBytes(d.total_bytes)}`;
      const banner = $("#backup-job-banner");
      if (d.job?.last_message) {
        banner.textContent = d.job.last_message;
        banner.hidden = false;
      } else {
        banner.hidden = true;
      }
      const tbody = $("#backups-tbody");
      if (!d.backups.length) {
        tbody.innerHTML = `<tr><td colspan="4" class="muted">No backups yet.</td></tr>`;
        return;
      }
      tbody.innerHTML = d.backups.map((b) => `
        <tr>
          <td class="mono">${escapeHtml(b.name)}</td>
          <td class="muted">${fmtIso(b.mtime)}</td>
          <td>${fmtBytes(b.size_bytes)}</td>
          <td class="right">
            <div class="btn-row" style="justify-content:flex-end">
              <a class="btn btn-sm btn-ghost" href="/api/backups/download/${encodeURIComponent(b.name)}" download>Download</a>
              <button class="btn btn-sm btn-danger-ghost" data-del-bak="${escapeHtml(b.name)}" type="button">Delete</button>
            </div>
          </td>
        </tr>
      `).join("");

      tbody.querySelectorAll("[data-del-bak]").forEach((btn) => {
        btn.onclick = async () => {
          const name = btn.dataset.delBak;
          const ok = await confirmModal("Delete Backup", `Permanently delete ${name}?`, "Delete", true);
          if (!ok) return;
          try {
            await api(`/api/backups/${encodeURIComponent(name)}`, { method: "DELETE" });
            toast(`Deleted ${name}`);
            loadBackups();
          } catch (err) {
            toast(err.message, "error");
          }
        };
      });
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function triggerBackup() {
    try {
      const r = await api("/api/backups/create", { method: "POST" });
      toast(r.message || "Backup started");
      if (state.tab === "backups") setTimeout(loadBackups, 1500);
    } catch (err) {
      toast(err.message, "error");
    }
  }
  $("#btn-backup-create").onclick = triggerBackup;
  $("#btn-backup-pause").onclick = async () => {
    try {
      await api("/api/backups/pause", { method: "POST", body: JSON.stringify({ paused: true }) });
      toast("Auto-backups paused");
    } catch (err) { toast(err.message, "error"); }
  };
  $("#btn-backup-unpause").onclick = async () => {
    try {
      await api("/api/backups/pause", { method: "POST", body: JSON.stringify({ paused: false }) });
      toast("Auto-backups resumed");
    } catch (err) { toast(err.message, "error"); }
  };

  // ---------- Settings (server.properties) ----------
  function updateDirtyState() {
    const dirty = Object.keys(state.propsCurrent).some((k) => state.propsCurrent[k] !== state.propsOriginal[k]);
    $("#props-dirty").hidden = !dirty;
    $("#btn-props-save").disabled = !dirty;
  }

  function renderProperties() {
    const groups = {};
    for (const f of state.propsFields) {
      (groups[f.group] ||= []).push(f);
    }
    const root = $("#props-groups");
    root.innerHTML = Object.entries(groups).map(([g, fields]) => `
      <div class="prop-group">
        <h3>${escapeHtml(g)}</h3>
        <div class="prop-grid">
          ${fields.map((f) => {
            const val = state.propsCurrent[f.key] ?? f.value ?? "";
            let control = "";
            if (f.type === "bool") {
              control = `<select class="select" data-prop="${escapeHtml(f.key)}">
                <option value="true" ${val === "true" ? "selected" : ""}>true</option>
                <option value="false" ${val === "false" ? "selected" : ""}>false</option>
              </select>`;
            } else if (f.type === "select") {
              control = `<select class="select" data-prop="${escapeHtml(f.key)}">
                ${f.options.map((o) => `<option value="${escapeHtml(o)}" ${val === o ? "selected" : ""}>${escapeHtml(o)}</option>`).join("")}
              </select>`;
            } else if (f.type === "int") {
              control = `<input class="input" type="number" data-prop="${escapeHtml(f.key)}" value="${escapeHtml(val)}" min="${f.min}" max="${f.max}">`;
            } else {
              control = `<input class="input" type="text" data-prop="${escapeHtml(f.key)}" value="${escapeHtml(val)}">`;
            }
            return `
              <div class="prop-item">
                <label>${escapeHtml(f.label)} <span class="prop-key">${escapeHtml(f.key)}</span></label>
                ${control}
                ${f.desc ? `<span class="prop-desc">${escapeHtml(f.desc)}</span>` : ""}
              </div>
            `;
          }).join("")}
        </div>
      </div>
    `).join("");

    root.querySelectorAll("[data-prop]").forEach((el) => {
      el.addEventListener("input", () => {
        state.propsCurrent[el.dataset.prop] = el.value;
        updateDirtyState();
      });
      el.addEventListener("change", () => {
        state.propsCurrent[el.dataset.prop] = el.value;
        updateDirtyState();
      });
    });
    updateDirtyState();
  }

  async function loadProperties() {
    try {
      const d = await api("/api/properties");
      state.propsFields = d.fields || [];
      state.propsOriginal = {};
      state.propsCurrent = {};
      for (const f of state.propsFields) {
        state.propsOriginal[f.key] = f.value;
        state.propsCurrent[f.key] = f.value;
      }
      renderProperties();
      $("#props-readonly").innerHTML = Object.entries(d.readonly || {})
        .map(([k, v]) => `<dt>${escapeHtml(k)}</dt><dd>${escapeHtml(v || "(empty)")}</dd>`)
        .join("");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  $("#btn-props-reset").onclick = () => {
    state.propsCurrent = { ...state.propsOriginal };
    renderProperties();
  };

  $("#btn-props-save").onclick = async () => {
    const updates = {};
    for (const k of Object.keys(state.propsCurrent)) {
      if (state.propsCurrent[k] !== state.propsOriginal[k]) {
        updates[k] = state.propsCurrent[k];
      }
    }
    try {
      await api("/api/properties", { method: "PUT", body: JSON.stringify({ updates }) });
      state.propsOriginal = { ...state.propsCurrent };
      updateDirtyState();
      $("#props-restart-banner").hidden = false;
      toast("server.properties saved");
    } catch (err) {
      toast(err.message, "error");
    }
  };

  // ---------- Mods ----------
  function renderMods() {
    const q = $("#mods-search").value.trim().toLowerCase();
    const list = (state.modsCache?.mods || []).filter((m) => !q || m.name.toLowerCase().includes(q));
    $("#mods-summary").textContent = `${list.length} shown of ${state.modsCache?.count || 0} mods · ${fmtBytes(state.modsCache?.total_bytes)}`;
    $("#mods-tbody").innerHTML = list.map((m) => `
      <tr>
        <td class="mono">${escapeHtml(m.name)}</td>
        <td class="right muted">${fmtBytes(m.size_bytes)}</td>
      </tr>
    `).join("") || `<tr><td colspan="2" class="muted">No matching mods.</td></tr>`;
  }

  async function loadMods() {
    try {
      if (!state.modsCache) {
        state.modsCache = await api("/api/mods");
      }
      renderMods();
    } catch (err) {
      toast(err.message, "error");
    }
  }
  $("#mods-search").oninput = renderMods;

  // ---------- Boot ----------
  initEmbed();
  initTheme();
  loadOverview();
  loadTelemetry();
  state.pollTimer = setInterval(() => {
    loadOverview();
    if (state.tab === "overview") loadTelemetry();
  }, 5000);
})();
