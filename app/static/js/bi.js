// Interactive BI dashboard (Chart.js, loaded locally – strict CSP, no inline scripts).
(function () {
  "use strict";
  const form = document.getElementById("bi-filters");
  if (!form || !window.Chart) return;

  const css = getComputedStyle(document.documentElement);
  const ACCENT = (css.getPropertyValue("--accent") || "#1d4ed8").trim();
  const C = {
    received: "#c9d6f6", signed: ACCENT, declined: "#d97706", failed: "#dc2626",
    grid: "#eef0f3", muted: "#64748b",
    status: { received: "#94a3b8", out_for_signature: "#0e7490", awaiting_signature: "#06b6d4", processing: "#a5b4fc",
              signed: "#3b82f6", deposited: ACCENT, deposit_failed: "#f59e0b", declined: "#d97706",
              expired: "#a16207", cancelled: "#9ca3af", failed: "#dc2626" },
  };
  Chart.defaults.font.family = css.getPropertyValue("--font") || "system-ui";
  Chart.defaults.font.size = 12;
  Chart.defaults.color = C.muted;
  Chart.defaults.plugins.legend.labels.boxWidth = 10;
  Chart.defaults.plugins.legend.labels.boxHeight = 10;
  Chart.defaults.plugins.tooltip.padding = 10;
  Chart.defaults.maintainAspectRatio = false;

  const docsUrl = form.dataset.documentsUrl, dataUrl = form.dataset.dataUrl, exportUrl = form.dataset.exportUrl;
  const $ = (id) => document.getElementById(id);
  const charts = {};
  let lastData = null, timer = null;

  const iso = (d) => d.toISOString().slice(0, 10);
  const params = () => {
    const p = new URLSearchParams();
    new FormData(form).forEach((v, k) => { if (v !== "" && k !== "preset") p.set(k, v); });
    return p;
  };
  const label = (s) => s.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());
  const fmtPeriod = (p, g) => {
    const d = new Date(p + "T00:00:00Z");
    if (g === "month") return d.toLocaleDateString(undefined, { month: "short", year: "numeric", timeZone: "UTC" });
    return d.toLocaleDateString(undefined, { day: "2-digit", month: "short", timeZone: "UTC" });
  };

  function drill(extra) {
    const p = new URLSearchParams();
    const f = params();
    ["org", "channel", "segment"].forEach((k) => { if (f.get(k) && k !== "segment") p.set(k === "org" ? "client" : k, f.get(k)); });
    Object.entries(extra).forEach(([k, v]) => { if (v !== "" && v != null) p.set(k, v); });
    if (!p.get("day")) {
      const from = new Date(f.get("from") + "T00:00:00Z"), to = new Date(f.get("to") + "T00:00:00Z");
      p.set("day", f.get("from"));
      p.set("span", String(Math.round((to - from) / 864e5) + 1));
    }
    window.location.href = docsUrl + "?" + p.toString();
  }

  function setFilter(name, value) {
    const el = form.elements[name];
    if (!el) return;
    el.value = el.value === value ? "" : value;  // clicking again clears the filter
    load();
  }

  function upsert(id, config) {
    if (charts[id]) {
      charts[id].data = config.data;
      charts[id].options = config.options;
      charts[id].update();
    } else {
      charts[id] = new Chart($(id), config);
    }
  }

  const hbar = (extra) => ({ indexAxis: "y", plugins: { legend: { display: false } },
    scales: { x: { beginAtZero: true, grid: { color: C.grid }, ticks: { precision: 0 } }, y: { grid: { display: false } } }, ...extra });

  function render(d) {
    lastData = d;
    const g = d.filters.granularity;
    Object.entries(d.kpis).forEach(([k, v]) => {
      document.querySelectorAll(`[data-kpi="${k}"]`).forEach((el) => { el.textContent = v == null ? "–" : Number(v).toLocaleString(); });
    });
    document.querySelectorAll("[data-seg-name]").forEach((el) => { el.textContent = d.filters.segment; });
    const sub = $("bi-subtitle");
    if (sub) sub.textContent = `${fmtPeriod(d.filters.from, "day")} – ${fmtPeriod(d.filters.to, "day")} ${new Date(d.filters.to).getUTCFullYear()}` +
      (form.elements.org && form.elements.org.value ? " · " + form.elements.org.selectedOptions[0].text : "");

    // Trend
    upsert("chart-trend", {
      type: "bar",
      data: { labels: d.trend.map((t) => fmtPeriod(t.period, g)), datasets: [
        { label: "Received", data: d.trend.map((t) => t.received), backgroundColor: C.received, borderRadius: 3, grouped: false, order: 3 },
        { label: "Signed", data: d.trend.map((t) => t.signed), backgroundColor: C.signed, borderRadius: 3, grouped: false, order: 2, barPercentage: 0.6 },
        { label: "Declined / expired", data: d.trend.map((t) => t.declined), type: "line", borderColor: C.declined, backgroundColor: C.declined, pointRadius: 2, tension: 0.3, order: 1 },
        { label: "Failed", data: d.trend.map((t) => t.failed), type: "line", borderColor: C.failed, backgroundColor: C.failed, pointRadius: 2, tension: 0.3, order: 0, hidden: !d.trend.some((t) => t.failed) },
      ] },
      options: {
        interaction: { mode: "index", intersect: false },
        plugins: { legend: { position: "bottom" },
          tooltip: { callbacks: { footer: (items) => { const t = d.trend[items[0].dataIndex];
            return t.received ? `Signed rate: ${Math.round((t.signed * 100) / t.received)}%` : ""; } } } },
        scales: { x: { grid: { display: false }, ticks: { maxRotation: 0, autoSkipPadding: 12 } },
                  y: { beginAtZero: true, grid: { color: C.grid }, ticks: { precision: 0 } } },
        onClick: (_e, els) => {
          if (!els.length) return;
          const t = d.trend[els[0].index];
          const span = g === "week" ? 7 : g === "month" ? new Date(Date.UTC(+t.period.slice(0, 4), +t.period.slice(5, 7), 0)).getUTCDate() : 1;
          drill({ day: t.period, span });
        },
        onHover: (e, els) => { e.native.target.style.cursor = els.length ? "pointer" : "default"; },
      },
    });

    // Segment rate by channel
    upsert("chart-segment", {
      type: "bar",
      data: { labels: d.channels.map((c) => label(c.channel)), datasets: [
        { label: "% signed", data: d.channels.map((c) => c.segmentRate), backgroundColor: d.channels.map((c) => form.elements.channel.value === c.channel ? C.signed : C.signed + "b3"), borderRadius: 4 }] },
      options: hbar({
        scales: { x: { beginAtZero: true, max: 100, grid: { color: C.grid }, ticks: { callback: (v) => v + "%" } }, y: { grid: { display: false } } },
        plugins: { legend: { display: false }, tooltip: { callbacks: { label: (ctx) => {
          const c = d.channels[ctx.dataIndex]; return ` ${c.segmentRate}% · ${c.segmentSigned} of ${c.segmentCustomers} customers`; } } } },
        onClick: (_e, els) => { if (els.length) setFilter("channel", d.channels[els[0].index].channel); },
        onHover: (e, els) => { e.native.target.style.cursor = els.length ? "pointer" : "default"; },
      }),
    });

    // Funnel
    const top = d.funnel[0].count || 1;
    upsert("chart-funnel", {
      type: "bar",
      data: { labels: d.funnel.map((s) => s.stage), datasets: [{ data: d.funnel.map((s) => s.count),
        backgroundColor: [C.received, "#93c5fd", C.signed, "#1e3a8a"], borderRadius: 4 }] },
      options: hbar({ plugins: { legend: { display: false }, tooltip: { callbacks: {
        label: (ctx) => { const prev = ctx.dataIndex ? d.funnel[ctx.dataIndex - 1].count : null;
          return ` ${ctx.raw.toLocaleString()} (${Math.round((ctx.raw * 100) / top)}% of received${prev ? `, ${Math.round((ctx.raw * 100) / (prev || 1))}% of previous` : ""})`; } } } } }),
    });

    // Channels
    upsert("chart-channels", {
      type: "bar",
      data: { labels: d.channels.map((c) => label(c.channel)), datasets: [
        { label: "Received", data: d.channels.map((c) => c.received), backgroundColor: C.received, borderRadius: 4 },
        { label: "Signed", data: d.channels.map((c) => c.signed), backgroundColor: C.signed, borderRadius: 4 }] },
      options: { plugins: { legend: { position: "bottom" } },
        scales: { x: { grid: { display: false } }, y: { beginAtZero: true, grid: { color: C.grid }, ticks: { precision: 0 } } },
        onClick: (_e, els) => { if (els.length) setFilter("channel", d.channels[els[0].index].channel); },
        onHover: (e, els) => { e.native.target.style.cursor = els.length ? "pointer" : "default"; } },
    });

    // Time to sign
    upsert("chart-time", {
      type: "bar",
      data: { labels: d.timeToSign.map((b) => b.bucket), datasets: [{ label: "Documents", data: d.timeToSign.map((b) => b.count), backgroundColor: C.signed + "cc", borderRadius: 4 }] },
      options: { plugins: { legend: { display: false } },
        scales: { x: { grid: { display: false } }, y: { beginAtZero: true, grid: { color: C.grid }, ticks: { precision: 0 } } } },
    });

    // Status doughnut
    upsert("chart-status", {
      type: "doughnut",
      data: { labels: d.status.map((s) => label(s.status)), datasets: [{ data: d.status.map((s) => s.count),
        backgroundColor: d.status.map((s) => C.status[s.status] || "#cbd5e1"), borderWidth: 2, borderColor: "#fff" }] },
      options: { cutout: "62%", plugins: { legend: { position: "right" } },
        onClick: (_e, els) => { if (els.length) drill({ status: d.status[els[0].index].status }); },
        onHover: (e, els) => { e.native.target.style.cursor = els.length ? "pointer" : "default"; } },
    });

    // Templates
    upsert("chart-templates", {
      type: "bar",
      data: { labels: d.templates.length ? d.templates.map((t) => t.name) : ["No template used"],
        datasets: [{ data: d.templates.length ? d.templates.map((t) => t.signed) : [0], backgroundColor: C.signed + "b3", borderRadius: 4 }] },
      options: hbar({ onClick: (_e, els) => { if (els.length && d.templates.length) setFilter("template", String(d.templates[els[0].index].templateId)); },
        onHover: (e, els) => { e.native.target.style.cursor = els.length ? "pointer" : "default"; } }),
    });

    // Organisations (super admin, all organisations)
    const orgCard = $("bi-orgs-card");
    if (orgCard) {
      orgCard.classList.toggle("hidden", !d.orgs);
      if (d.orgs) {
        const rows = d.orgs.slice(0, 12);
        upsert("chart-orgs", {
          type: "bar",
          data: { labels: rows.map((o) => o.code || o.name), datasets: [
            { label: "Signed", data: rows.map((o) => o.signed), backgroundColor: C.signed, borderRadius: 3, stack: "s" },
            { label: "Not signed", data: rows.map((o) => o.received - o.signed), backgroundColor: C.received, borderRadius: 3, stack: "s" }] },
          options: hbar({ plugins: { legend: { position: "bottom" }, tooltip: { callbacks: { title: (it) => rows[it[0].dataIndex].name } } },
            scales: { x: { stacked: true, beginAtZero: true, grid: { color: C.grid }, ticks: { precision: 0 } }, y: { stacked: true, grid: { display: false } } },
            onClick: (_e, els) => { if (els.length) setFilter("org", String(rows[els[0].index].orgId)); },
            onHover: (e, els) => { e.native.target.style.cursor = els.length ? "pointer" : "default"; } }),
        });
        const body = document.querySelector("#bi-orgs-table tbody");
        body.replaceChildren();
        d.orgs.forEach((o) => {
          const tr = document.createElement("tr");
          tr.className = "row-link";
          const cells = [o.name, o.received, o.signed, o.rate + "%", o.open, o.failed, o.quota ? `${o.quotaUsed} / ${o.quota}` : `${o.quotaUsed} / ∞`];
          cells.forEach((v, i) => { const td = document.createElement("td"); td.textContent = typeof v === "number" ? v.toLocaleString() : v; if (i) td.className = "num"; tr.append(td); });
          tr.addEventListener("click", () => setFilter("org", String(o.orgId)));
          body.append(tr);
        });
      }
    }
    renderChips();
  }

  function renderChips() {
    const box = $("bi-chips");
    box.replaceChildren();
    const names = { org: "Organisation", channel: "Channel", template: "Template" };
    let any = false;
    Object.keys(names).forEach((k) => {
      const el = form.elements[k];
      if (!el || !el.value) return;
      any = true;
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "chip";
      chip.textContent = `${names[k]}: ${el.selectedOptions ? el.selectedOptions[0].text : el.value}  ×`;
      chip.addEventListener("click", () => { el.value = ""; load(); });
      box.append(chip);
    });
    box.classList.toggle("hidden", !any);
  }

  async function load() {
    const p = params();
    history.replaceState(null, "", "?" + p.toString());
    $("bi-export").href = exportUrl + "?" + p.toString();
    document.body.classList.add("loading");
    try {
      const r = await fetch(dataUrl + "?" + p.toString(), { headers: { Accept: "application/json" }, credentials: "same-origin" });
      if (r.ok) render(await r.json());
    } finally {
      document.body.classList.remove("loading");
    }
  }

  // Presets
  form.querySelectorAll("input[name=preset]").forEach((r) => r.addEventListener("change", () => {
    if (r.value === "custom") return;
    const to = new Date(), from = new Date();
    from.setUTCDate(to.getUTCDate() - (Number(r.value) - 1));
    form.elements.from.value = iso(from);
    form.elements.to.value = iso(to);
    if (Number(r.value) >= 180) form.querySelector("input[name=granularity][value=month]").checked = true;
    else if (Number(r.value) >= 60) form.querySelector("input[name=granularity][value=week]").checked = true;
    else form.querySelector("input[name=granularity][value=day]").checked = true;
    load();
  }));
  ["from", "to"].forEach((n) => form.elements[n].addEventListener("change", () => {
    form.querySelector("input[name=preset][value=custom]").checked = true; load(); }));
  form.querySelectorAll("select, input[name=granularity]").forEach((el) => el.addEventListener("change", load));
  let t;
  form.elements.segment.addEventListener("input", () => { clearTimeout(t); t = setTimeout(load, 500); });
  form.addEventListener("submit", (e) => { e.preventDefault(); load(); });

  // KPI drill-down
  document.querySelectorAll("[data-drill-status]").forEach((el) => el.addEventListener("click", () => drill({ status: el.dataset.drillStatus })));

  // Live refresh
  const live = $("bi-live");
  if (live) live.addEventListener("change", () => {
    clearInterval(timer);
    if (live.checked) timer = setInterval(load, 60000);
  });

  // Restore URL state
  const url = new URLSearchParams(window.location.search);
  if (url.get("granularity")) { const g = form.querySelector(`input[name=granularity][value=${url.get("granularity")}]`); if (g) g.checked = true; }
  if (url.get("template") && form.elements.template) form.elements.template.value = url.get("template");
  if (url.get("from") || url.get("to")) form.querySelector("input[name=preset][value=custom]").checked = true;
  load();
})();
