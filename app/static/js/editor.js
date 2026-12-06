// CATICS-SIGN field editor (Zoho Sign style): drag fields onto PDF pages for each recipient or role.
// Positions are stored as fractions of the page (0–1) from the top-left corner.
(function () {
  "use strict";
  const I18N = (() => { try { return JSON.parse(document.body.dataset.i18n || "{}"); } catch (_) { return {}; } })();
  const T = (s) => I18N[s] || s;
  const root = document.getElementById("field-editor");
  if (!root) return;
  const cfg = JSON.parse(root.dataset.config);
  const csrf = root.dataset.csrf;
  const $ = (id) => document.getElementById(id);
  const AUTO = ["date", "name", "email"];
  let uid = 0;
  let fields = cfg.fields.map((f) => ({ ...f, owner: String(f.owner), _k: ++uid }));
  let owner = cfg.owners.length ? cfg.owners[0].id : null;
  let selected = null;
  const layers = {};

  const ownerIdx = (id) => Math.max(0, cfg.owners.findIndex((o) => o.id === id)) % 6;
  const ownerName = (id) => (cfg.owners.find((o) => o.id === id) || { name: "?" }).name;
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

  // ------------------------------------------------------------------ pages
  const pagesEl = $("fe-pages");
  for (let n = 1; n <= cfg.pages; n++) {
    const page = document.createElement("div");
    page.className = "fe-page";
    const img = document.createElement("img");
    img.src = cfg.pageUrl + n + ".png";
    img.alt = "Page " + n;
    img.draggable = false;
    const layer = document.createElement("div");
    layer.className = "fe-layer";
    layer.dataset.page = String(n);
    const label = document.createElement("div");
    label.className = "fe-pageno";
    label.textContent = T("Page") + " " + n + " " + T("of") + " " + cfg.pages;
    page.append(img, layer);
    pagesEl.append(page, label);
    layers[n] = layer;
    layer.addEventListener("pointerdown", (e) => { if (e.target === layer) select(null); });
    layer.addEventListener("dragover", (e) => { if (dragType) { e.preventDefault(); layer.classList.add("drop"); } });
    layer.addEventListener("dragleave", () => layer.classList.remove("drop"));
    layer.addEventListener("drop", (e) => {
      e.preventDefault();
      layer.classList.remove("drop");
      if (!dragType) return;
      const r = layer.getBoundingClientRect();
      addField(dragType, n, (e.clientX - r.left) / r.width, (e.clientY - r.top) / r.height);
      dragType = null;
    });
  }

  // ------------------------------------------------------------------ owners
  const ownersEl = $("fe-owners");
  const renderOwners = () => {
    ownersEl.replaceChildren();
    cfg.owners.forEach((o, i) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "fe-owner c" + (i % 6) + (o.id === owner ? " active" : "");
      const dot = document.createElement("span");
      dot.className = "dot";
      const txt = document.createElement("span");
      txt.className = "fe-owner-name";
      txt.textContent = o.name || o.email || T("Recipient") + " " + (i + 1);
      const n = fields.filter((f) => f.owner === o.id).length;
      const cnt = document.createElement("span");
      cnt.className = "fe-owner-count";
      cnt.textContent = String(n);
      b.append(dot, txt, cnt);
      b.addEventListener("click", () => { owner = o.id; renderOwners(); });
      ownersEl.append(b);
    });
    const sel = $("fe-owner");
    sel.replaceChildren(...cfg.owners.map((o) => Object.assign(document.createElement("option"), { value: o.id, textContent: o.name || o.email })));
    // Warn when a signer has no signature field.
    const missing = cfg.owners.filter((o) => o.role === "signer" && !fields.some((f) => f.owner === o.id && f.type === "signature"));
    $("fe-warn").textContent = missing.length ? T("No signature field yet for:") + " " + missing.map((o) => o.name || o.email).join(", ") : "";
    $("fe-count").textContent = fields.length + " " + (fields.length === 1 ? T("field") : T("fields"));
  };

  // ------------------------------------------------------------------ fields
  const elFor = new Map();
  const position = (f, el) => {
    el.style.left = f.x * 100 + "%";
    el.style.top = f.y * 100 + "%";
    el.style.width = f.w * 100 + "%";
    el.style.height = f.h * 100 + "%";
  };
  const draw = (f) => {
    let el = elFor.get(f._k);
    if (!el) {
      el = document.createElement("div");
      el.tabIndex = 0;
      const t = document.createElement("span");
      t.className = "fe-text";
      const h = document.createElement("span");
      h.className = "fe-resize";
      el.append(t, h);
      el.addEventListener("pointerdown", (e) => startDrag(e, f, e.target === h ? "resize" : "move"));
      el.addEventListener("focus", () => select(f));
      elFor.set(f._k, el);
    }
    el.className = "fe-field c" + ownerIdx(f.owner) + " t-" + f.type + (selected === f ? " selected" : "");
    el.querySelector(".fe-text").textContent = (f.label || cfg.types[f.type]) + (f.required && !AUTO.includes(f.type) ? " *" : "");
    el.title = cfg.types[f.type] + " · " + ownerName(f.owner);
    position(f, el);
    if (el.parentNode !== layers[f.page]) layers[f.page].append(el);
  };
  const redraw = () => {
    const keys = new Set(fields.map((f) => f._k));
    elFor.forEach((el, k) => { if (!keys.has(k)) { el.remove(); elFor.delete(k); } });
    fields.forEach(draw);
    renderOwners();
  };

  const addField = (type, page, cx, cy) => {
    if (!owner) { window.alert(T("Add a recipient first.")); return; }
    const [w, h] = cfg.sizes[type] || [0.2, 0.03];
    const f = { _k: ++uid, type, page, w, h, x: clamp(cx - w / 2, 0, 1 - w), y: clamp(cy - h / 2, 0, 1 - h),
                required: true, label: "", owner };
    fields.push(f);
    select(f);
    redraw();
    queueSave();
  };

  // Palette: drag or click.
  let dragType = null;
  document.querySelectorAll(".fe-tool").forEach((b) => {
    b.addEventListener("dragstart", (e) => { dragType = b.dataset.type; e.dataTransfer.setData("text/plain", b.dataset.type); e.dataTransfer.effectAllowed = "copy"; });
    b.addEventListener("dragend", () => { dragType = null; });
    b.addEventListener("click", () => {
      // Add to the page currently in view.
      let best = 1, bestTop = Infinity;
      Object.entries(layers).forEach(([n, l]) => {
        const t = Math.abs(l.getBoundingClientRect().top - 120);
        if (t < bestTop) { bestTop = t; best = Number(n); }
      });
      const r = layers[best].getBoundingClientRect();
      const vy = clamp((window.innerHeight / 2 - r.top) / r.height, 0.1, 0.9);
      addField(b.dataset.type, best, 0.5, vy);
    });
  });

  // Move and resize with the pointer.
  const startDrag = (e, f, mode) => {
    if (e.button !== 0) return;
    e.preventDefault();
    e.stopPropagation();
    select(f);
    const layer = layers[f.page];
    const r = layer.getBoundingClientRect();
    const sx = e.clientX, sy = e.clientY, ox = f.x, oy = f.y, ow = f.w, oh = f.h;
    const el = elFor.get(f._k);
    el.setPointerCapture(e.pointerId);
    const move = (ev) => {
      const dx = (ev.clientX - sx) / r.width, dy = (ev.clientY - sy) / r.height;
      if (mode === "move") {
        f.x = clamp(ox + dx, 0, 1 - f.w);
        f.y = clamp(oy + dy, 0, 1 - f.h);
      } else {
        f.w = clamp(ow + dx, 0.015, 1 - f.x);
        f.h = clamp(oh + dy, 0.01, 1 - f.y);
      }
      position(f, el);
    };
    const up = () => {
      el.removeEventListener("pointermove", move);
      el.removeEventListener("pointerup", up);
      if (f.x !== ox || f.y !== oy || f.w !== ow || f.h !== oh) queueSave();
    };
    el.addEventListener("pointermove", move);
    el.addEventListener("pointerup", up);
  };

  // ------------------------------------------------------------------ properties panel
  const select = (f) => {
    const prev = selected;
    selected = f;
    if (prev) draw(prev);
    if (f) { draw(f); owner = f.owner; renderOwners(); }
    $("fe-empty").classList.toggle("hidden", !!f);
    $("fe-form").classList.toggle("hidden", !f);
    if (!f) return;
    $("fe-owner").value = f.owner;
    $("fe-label").value = f.label || "";
    $("fe-required").checked = !!f.required;
    const auto = AUTO.includes(f.type);
    $("fe-required").disabled = auto;
    $("fe-auto").classList.toggle("hidden", !auto);
  };
  $("fe-owner").addEventListener("change", (e) => { if (selected) { selected.owner = e.target.value; owner = selected.owner; redraw(); queueSave(); } });
  $("fe-label").addEventListener("input", (e) => { if (selected) { selected.label = e.target.value; draw(selected); queueSave(); } });
  $("fe-required").addEventListener("change", (e) => { if (selected) { selected.required = e.target.checked; draw(selected); queueSave(); } });
  const remove = () => {
    if (!selected) return;
    fields = fields.filter((f) => f !== selected);
    selected = null;
    select(null);
    redraw();
    queueSave();
  };
  $("fe-del").addEventListener("click", remove);
  $("fe-dup").addEventListener("click", () => {
    if (!selected) return;
    const f = { ...selected, _k: ++uid, y: clamp(selected.y + selected.h + 0.01, 0, 1 - selected.h) };
    fields.push(f);
    select(f);
    redraw();
    queueSave();
  });
  document.addEventListener("keydown", (e) => {
    if (!selected || ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) return;
    if (e.key === "Delete" || e.key === "Backspace") { e.preventDefault(); remove(); }
    const step = e.shiftKey ? 0.01 : 0.002;
    const moves = { ArrowLeft: [-step, 0], ArrowRight: [step, 0], ArrowUp: [0, -step], ArrowDown: [0, step] };
    if (moves[e.key]) {
      e.preventDefault();
      selected.x = clamp(selected.x + moves[e.key][0], 0, 1 - selected.w);
      selected.y = clamp(selected.y + moves[e.key][1], 0, 1 - selected.h);
      draw(selected);
      queueSave();
    }
  });

  // ------------------------------------------------------------------ saving
  let timer = null, saving = null;
  const status = $("fe-status");
  const payload = () => fields.map((f) => ({
    type: f.type, page: f.page, x: f.x, y: f.y, w: f.w, h: f.h, required: !!f.required, label: f.label || "",
    [cfg.mode === "template" ? "role" : "recipient"]: f.owner,
  }));
  const save = async () => {
    clearTimeout(timer);
    timer = null;
    status.textContent = T("Saving…");
    status.className = "fe-status";
    try {
      const res = await fetch(cfg.saveUrl, { method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
        body: JSON.stringify({ fields: payload() }) });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) throw new Error(data.error || T("Could not save"));
      status.textContent = T("All changes saved");
      return true;
    } catch (err) {
      status.textContent = err.message;
      status.className = "fe-status error";
      return false;
    }
  };
  const queueSave = () => {
    status.textContent = T("Unsaved changes");
    clearTimeout(timer);
    timer = setTimeout(() => { saving = save(); }, 700);
  };
  $("fe-next").addEventListener("click", async () => {
    if (saving) await saving;
    if (await save()) window.location.href = root.dataset.next;
  });
  window.addEventListener("beforeunload", (e) => { if (timer) { e.preventDefault(); e.returnValue = ""; } });

  redraw();
})();
