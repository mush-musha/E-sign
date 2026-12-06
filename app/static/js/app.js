// CATICS-SIGN console behaviour. Loaded as an external file (strict CSP, no inline scripts).
(function () {
  "use strict";
  const I18N = (() => { try { return JSON.parse(document.body.dataset.i18n || "{}"); } catch (_) { return {}; } })();
  const T = (s) => I18N[s] || s;
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  // Filters submit on change.
  $$("form[data-autosubmit]").forEach((form) => {
    $$("select, input[type=date]", form).forEach((el) => el.addEventListener("change", () => form.submit()));
  });

  // Confirmation before destructive actions.
  $$("form[data-confirm]").forEach((form) => {
    form.addEventListener("submit", (e) => { if (!window.confirm(form.dataset.confirm)) e.preventDefault(); });
  });

  // Bulk send: "same person for every row" switches a role from columns to fixed values.
  $$("[data-fixed-toggle]").forEach((box) => {
    const key = box.dataset.fixedToggle;
    const sync = () => {
      $$(`[data-fixed-for="${key}"]`).forEach((el) => { el.hidden = !box.checked; });
      $$(`[data-mapped-for="${key}"]`).forEach((el) => { el.hidden = box.checked; });
    };
    box.addEventListener("change", sync); sync();
  });
  $$("button[data-confirm-click]").forEach((btn) => {
    btn.addEventListener("click", (e) => { if (!window.confirm(btn.dataset.confirmClick)) e.preventDefault(); });
  });
  // Sample file follows the chosen template.
  const sample = document.querySelector("[data-sample-link]");
  const tplSel = document.querySelector("[data-bulk-template]");
  if (sample && tplSel) {
    const base = sample.getAttribute("href").split("?")[0];
    tplSel.addEventListener("change", () => { sample.setAttribute("href", tplSel.value ? `${base}?template=${tplSel.value}` : base); });
  }
  // Live progress while a bulk send runs.
  const poll = document.querySelector("[data-bulk-poll]");
  if (poll) {
    const tick = async () => {
      try {
        const r = await fetch(poll.dataset.bulkPoll, { headers: { Accept: "application/json" } });
        const c = await r.json();
        Object.keys(c).forEach((k) => { const el = poll.querySelector(`[data-bulk="${k}"]`); if (el) el.textContent = k === "invalid" ? c.invalid + c.skipped : c[k]; });
        const total = c.sent + c.failed + c.skipped + c.pending;
        const bar = poll.querySelector("[data-bulk-bar]");
        if (bar && total) bar.setAttribute("width", String(Math.round(100 * (c.sent + c.failed) / total)));
        if (c.status !== "sending") { window.location.reload(); return; }
      } catch (_) { /* try again */ }
      setTimeout(tick, 2000);
    };
    setTimeout(tick, 1500);
  }

  // Eye button on every password field: show / hide what was typed.
  const EYE = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>';
  const EYE_OFF = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 3l18 18"/><path d="M10.6 5.1A10.4 10.4 0 0 1 12 5c6.5 0 10 7 10 7a17.6 17.6 0 0 1-3.2 4.2M6.6 6.6C3.8 8.4 2 12 2 12s3.5 7 10 7a9.7 9.7 0 0 0 5.4-1.6"/><path d="M9.9 9.9a3 3 0 0 0 4.2 4.2"/></svg>';
  $$('input[type="password"]').forEach((input) => {
    if (input.hidden || input.closest(".pw-wrap")) return;
    const wrap = document.createElement("span");
    wrap.className = "pw-wrap";
    input.parentNode.insertBefore(wrap, input);
    wrap.appendChild(input);
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "pw-eye";
    const show = T("Show password"), hide = T("Hide password");
    const sync = () => {
      const visible = input.type === "text";
      btn.innerHTML = visible ? EYE_OFF : EYE;
      btn.setAttribute("aria-label", visible ? hide : show);
      btn.title = visible ? hide : show;
      btn.setAttribute("aria-pressed", visible ? "true" : "false");
    };
    btn.addEventListener("click", () => {
      input.type = input.type === "password" ? "text" : "password";
      sync();
      input.focus();
    });
    // never submit a form with the password left visible in the field type
    input.form?.addEventListener("submit", () => { input.type = "password"; });
    sync();
    wrap.appendChild(btn);
  });

  // "Number of days…" option reveals its input.
  $$("select[data-toggle-custom]").forEach((sel) => {
    const box = sel.closest("form").querySelector("[data-custom-days]");
    const sync = () => { if (box) box.hidden = sel.value !== "custom"; };
    sel.addEventListener("change", sync); sync();
  });

  // Copy-to-clipboard buttons.
  $$("[data-copy]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try { await navigator.clipboard.writeText(btn.dataset.copy); btn.textContent = T("Copied"); }
      catch (_) { btn.textContent = "Select and copy"; }
      setTimeout(() => { btn.textContent = T("Copy"); }, 1600);
    });
  });

  // Sign page: switch between upload and template, and build template field inputs.
  const signForm = document.getElementById("sign-form");
  if (signForm) {
    const sections = $$("[data-source]", signForm);
    const fileInput = document.getElementById("pdf") || document.createElement("input");
    const tplSelect = document.getElementById("template");
    const fieldsBox = document.getElementById("template-fields");
    const pretty = (name) => name.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());

    const renderFields = () => {
      if (!fieldsBox) return;
      fieldsBox.replaceChildren();
      if (!tplSelect) return;
      const opt = tplSelect.selectedOptions[0];
      const names = opt && opt.dataset.fields ? opt.dataset.fields.split(",").filter(Boolean) : [];
      names.forEach((name) => {
        const wrap = document.createElement("div");
        wrap.className = "field";
        const label = document.createElement("label");
        label.htmlFor = "f_" + name;
        label.textContent = pretty(name);
        const input = document.createElement("input");
        input.type = "text"; input.id = "f_" + name; input.name = "field_" + name;
        wrap.append(label, input);
        fieldsBox.append(wrap);
      });
    };
    const sync = () => {
      const mode = (signForm.querySelector("input[name=source]:checked") || {}).value || "upload";
      sections.forEach((s) => s.classList.toggle("hidden", s.dataset.source !== mode));
      fileInput.required = mode === "upload";
      if (tplSelect) tplSelect.required = mode === "template";
    };
    $$("input[name=source]", signForm).forEach((r) => r.addEventListener("change", sync));
    if (tplSelect) tplSelect.addEventListener("change", renderFields);
    sync(); if (tplSelect) renderFields();
  }

  // Deposit target form: show only the fields that apply to the chosen type.
  const kind = document.querySelector("[data-kind-select]");
  if (kind) {
    const sync = () => {
      $$("[data-remote]").forEach((el) => el.classList.toggle("hidden", kind.value === "directory"));
      $$("[data-ftp-only]").forEach((el) => el.classList.toggle("hidden", kind.value !== "ftp"));
    };
    kind.addEventListener("change", sync);
    sync();
  }

  // Colour swatches (CSSOM is allowed by the CSP; style attributes are not).
  $$(".swatch[data-color]").forEach((el) => { el.style.background = el.dataset.color; });

  // Request signatures: recipient rows (new rows from a <template>, existing rows from the server).
  const list = document.getElementById("recipients");
  const tpl = document.getElementById("recipient-template");
  if (list && tpl) {
    const rows = () => $$(".recipient-row", list);
    const renumber = () => rows().forEach((row, i) => {
      row.querySelector("[data-num]").textContent = String(i + 1);
      row.querySelector("[data-remove]").disabled = rows().length === 1;
    });
    const wire = (row) => {
      const auth = row.querySelector("[data-auth]"), code = row.querySelector("[data-code]");
      auth.addEventListener("change", () => {
        code.disabled = auth.value !== "access_code";
        code.required = auth.value === "access_code";
        code.placeholder = code.disabled ? "—" : "e.g. 4821";
      });
      row.querySelector("[data-remove]").addEventListener("click", () => { row.remove(); renumber(); });
      // Contacts: picking an e-mail fills the name, and picking a name fills the e-mail.
      const nameIn = row.querySelector("input[name=r_name]"), emailIn = row.querySelector("input[name=r_email]");
      const lookup = (listId, value, attr) => {
        const dl = document.getElementById(listId);
        if (!dl || !value) return null;
        const opt = Array.from(dl.options).find((o) => o.value.toLowerCase() === value.toLowerCase());
        return opt ? opt.dataset[attr] : null;
      };
      emailIn.addEventListener("change", () => {
        const n = lookup("contact-emails", emailIn.value, "name");
        if (n && !nameIn.value) nameIn.value = n;
      });
      nameIn.addEventListener("change", () => {
        const e = lookup("contact-names", nameIn.value, "email");
        if (e && !emailIn.value) emailIn.value = e;
      });
      // Drag to reorder (signing order).
      row.addEventListener("dragstart", (e) => {
        if (["INPUT", "SELECT"].includes(e.target.tagName)) return;
        row.classList.add("dragging");
      });
      row.addEventListener("dragend", () => { row.classList.remove("dragging"); renumber(); });
    };
    list.addEventListener("dragover", (e) => {
      const dragging = list.querySelector(".dragging");
      if (!dragging) return;
      e.preventDefault();
      const after = rows().find((r) => r !== dragging && e.clientY < r.getBoundingClientRect().top + r.offsetHeight / 2);
      if (after) list.insertBefore(dragging, after); else list.append(dragging);
    });
    const add = (focus) => {
      const row = tpl.content.firstElementChild.cloneNode(true);
      wire(row);
      list.append(row);
      renumber();
      if (focus) row.querySelector("input[name=r_name]").focus();
      return row;
    };
    rows().forEach(wire);
    if (!rows().length) add(false);
    renumber();
    document.getElementById("add-recipient").addEventListener("click", () => add(true));
    const me = document.getElementById("add-me");
    if (me) me.addEventListener("click", () => {
      let row = rows().find((r) => !r.querySelector("input[name=r_name]").value &&
                                   !r.querySelector("input[name=r_email]").value);
      if (!row) row = add(false);
      row.querySelector("input[name=r_name]").value = me.dataset.name;
      row.querySelector("input[name=r_email]").value = me.dataset.email;
    });
    const toggle = document.getElementById("order-toggle"), routing = document.getElementById("routing");
    if (toggle && routing) {
      const sync = () => { routing.value = toggle.checked ? "sequential" : "parallel"; list.dataset.ordered = toggle.checked ? "1" : ""; };
      toggle.addEventListener("change", sync); sync();
    }
  }

  // Request signatures: send now or schedule.
  const whenRadios = $$("input[name=when]");
  if (whenRadios.length) {
    const tz = document.getElementById("tz_offset");
    if (tz) tz.value = String(new Date().getTimezoneOffset());
    const label = document.querySelector("#send-button span");
    const at = document.getElementById("send_at");
    const syncWhen = () => {
      const later = (document.querySelector("input[name=when]:checked") || {}).value === "later";
      $$("[data-when]").forEach((el) => el.classList.toggle("hidden", !later));
      if (at) at.required = later;
      if (label) label.textContent = later ? T("Schedule sending") : T("Send for signature");
    };
    whenRadios.forEach((r) => r.addEventListener("change", syncWhen));
    syncWhen();
  }

  // Request signatures: choose a PDF from Google Drive.
  const picker = document.getElementById("drive-picker");
  if (picker) {
    const out = document.getElementById("drive-list");
    const hidden = document.getElementById("drive_file_id");
    const q = document.getElementById("drive-q");
    const title = document.getElementById("title");
    const fmtSize = (n) => (n > 1048576 ? (n / 1048576).toFixed(1) + " MB" : Math.max(1, Math.round(n / 1024)) + " KB");
    const load = async () => {
      out.replaceChildren(Object.assign(document.createElement("p"), { className: "muted small", textContent: T("Loading…") }));
      try {
        const res = await fetch(picker.dataset.url + "?q=" + encodeURIComponent(q.value || ""), { credentials: "same-origin" });
        const data = await res.json();
        out.replaceChildren();
        if (data.error) { out.append(Object.assign(document.createElement("p"), { className: "flash error", textContent: data.error })); return; }
        if (!data.files.length) { out.append(Object.assign(document.createElement("p"), { className: "muted small", textContent: T("No PDF found.") })); return; }
        data.files.forEach((f) => {
          const lab = document.createElement("label");
          lab.className = "drive-file";
          const radio = Object.assign(document.createElement("input"), { type: "radio", name: "drive_pick", value: f.id, checked: f.id === hidden.value });
          radio.addEventListener("change", () => {
            hidden.value = f.id;
            if (title && !title.value) title.value = (f.name || "").replace(/\.pdf$/i, "");
          });
          const name = Object.assign(document.createElement("span"), { className: "drive-name", textContent: f.name });
          const meta = Object.assign(document.createElement("span"), { className: "muted small",
            textContent: [f.owner, f.modified ? new Date(f.modified).toLocaleDateString() : "", f.size ? fmtSize(f.size) : ""].filter(Boolean).join(" · ") });
          lab.append(radio, name, meta);
          out.append(lab);
        });
      } catch (_) {
        out.replaceChildren(Object.assign(document.createElement("p"), { className: "flash error", textContent: T("Could not reach Google Drive.") }));
      }
    };
    document.getElementById("drive-search").addEventListener("click", load);
    q.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); load(); } });
    if (signForm) signForm.addEventListener("submit", (e) => {
      const mode = (signForm.querySelector("input[name=source]:checked") || {}).value;
      if (mode === "drive" && !hidden.value) { e.preventDefault(); window.alert(T("Choose a PDF from Google Drive first.")); }
    });
  }

  // Branding: live preview of colour, sender name and footer.
  const colorIn = document.querySelector("[data-preview-color]");
  if (colorIn) {
    const apply = () => document.documentElement.style.setProperty("--preview-brand", colorIn.value);
    colorIn.addEventListener("input", apply); apply();
    const pairs = [["[data-preview-sender]", "[data-preview-sender-out]"], ["[data-preview-footer]", "[data-preview-footer-out]"]];
    pairs.forEach(([src, dst]) => {
      const a = document.querySelector(src), b = document.querySelector(dst);
      if (a && b) a.addEventListener("input", () => { b.textContent = a.value || a.placeholder; });
    });
  }

  // Signing ceremony: type / draw / upload a signature.
  const sigForm = document.getElementById("signature-form");
  if (sigForm) {
    const panes = $$("[data-kind]", sigForm);
    const kindRadios = $$("input[name=kind]", sigForm);
    const syncKind = () => {
      const k = (sigForm.querySelector("input[name=kind]:checked") || {}).value || "typed";
      panes.forEach((p) => p.classList.toggle("hidden", p.dataset.kind !== k));
    };
    kindRadios.forEach((r) => r.addEventListener("change", syncKind));
    syncKind();

    const typed = document.getElementById("typed_name");
    const preview = document.getElementById("typed-preview");
    if (typed && preview) typed.addEventListener("input", () => { preview.textContent = typed.value; });

    const canvas = document.getElementById("sig-canvas");
    if (canvas) {
      const ctx = canvas.getContext("2d");
      let drawing = false, dirty = false, last = null;
      const fit = () => {
        const ratio = window.devicePixelRatio || 1;
        const w = canvas.clientWidth, h = canvas.clientHeight;
        if (!w) return;
        canvas.width = w * ratio; canvas.height = h * ratio;
        ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
        ctx.lineWidth = 2.4; ctx.lineCap = "round"; ctx.lineJoin = "round"; ctx.strokeStyle = "#0f172a";
        dirty = false;
      };
      const pos = (e) => { const r = canvas.getBoundingClientRect(); return { x: e.clientX - r.left, y: e.clientY - r.top }; };
      canvas.addEventListener("pointerdown", (e) => { drawing = true; last = pos(e); canvas.setPointerCapture(e.pointerId); });
      canvas.addEventListener("pointermove", (e) => {
        if (!drawing) return;
        const p = pos(e);
        ctx.beginPath(); ctx.moveTo(last.x, last.y); ctx.lineTo(p.x, p.y); ctx.stroke();
        last = p; dirty = true;
      });
      ["pointerup", "pointerleave", "pointercancel"].forEach((ev) => canvas.addEventListener(ev, () => { drawing = false; }));
      document.getElementById("sig-clear").addEventListener("click", fit);
      kindRadios.forEach((r) => r.addEventListener("change", () => { if (r.value === "drawn" && r.checked) setTimeout(fit, 0); }));
      if ((sigForm.querySelector("input[name=kind]:checked") || {}).value === "drawn") setTimeout(fit, 0);
      sigForm.addEventListener("submit", (e) => {
        const k = (sigForm.querySelector("input[name=kind]:checked") || {}).value;
        if (k === "drawn") {
          if (!dirty) { e.preventDefault(); window.alert("Please draw your signature first."); return; }
          document.getElementById("drawn").value = canvas.toDataURL("image/png");
        }
      });
    }
  }

  // Template roles: add / remove rows.
  const roles = document.getElementById("roles"), roleTpl = document.getElementById("role-template");
  if (roles && roleTpl) {
    const wireRole = (row) => row.querySelector("[data-remove-role]").addEventListener("click", () => {
      if (roles.querySelectorAll(".role-row").length > 1) row.remove();
    });
    roles.querySelectorAll(".role-row").forEach(wireRole);
    document.getElementById("add-role").addEventListener("click", () => {
      const row = roleTpl.content.firstElementChild.cloneNode(true);
      wireRole(row);
      roles.append(row);
      row.querySelector("input[name=role_name]").focus();
    });
  }

  // Add documents: show the chosen file names.
  const pdfIn = document.getElementById("pdf"), dzFiles = document.getElementById("dz-files");
  if (pdfIn && dzFiles) pdfIn.addEventListener("change", () => {
    dzFiles.textContent = Array.from(pdfIn.files).map((f) => f.name).join(" + ");
  });

  // Documents list: select all.
  const all = document.getElementById("select-all");
  if (all) all.addEventListener("change", () => {
    document.querySelectorAll("input[name=doc]").forEach((c) => { c.checked = all.checked; });
  });

  // Copy a code sample.
  $$("[data-copy-from]").forEach((btn) => btn.addEventListener("click", async () => {
    const src = document.getElementById(btn.dataset.copyFrom);
    try { await navigator.clipboard.writeText(src.textContent); btn.textContent = T("Copied"); } catch (_) { /* ignore */ }
    setTimeout(() => { btn.textContent = T("Copy"); }, 1500);
  }));

  // E-mail settings: provider presets and the "use our own server" switch.
  $$("[data-preset]").forEach((b) => b.addEventListener("click", () => {
    document.getElementById("host").value = b.dataset.host;
    document.getElementById("port").value = b.dataset.port;
    document.getElementById("security").value = b.dataset.security;
    document.getElementById("username").focus();
  }));
  const useOwn = document.getElementById("use-own"), smtpFields = document.getElementById("smtp-fields");
  if (useOwn && smtpFields) useOwn.addEventListener("change", () => {
    smtpFields.classList.toggle("hidden", !useOwn.checked);
    useOwn.nextElementSibling.nextSibling.textContent = " " + (useOwn.checked ? T("On") : T("Off"));
  });
  const sec = document.getElementById("security"), port = document.getElementById("port");
  if (sec && port) sec.addEventListener("change", () => {
    if (sec.value === "ssl" && port.value === "587") port.value = "465";
    if (sec.value === "starttls" && port.value === "465") port.value = "587";
  });

  // Close the "New" menu (and other menus) when clicking elsewhere.
  document.addEventListener("click", (e) => {
    $$("details.new-menu[open], details.menu[open]").forEach((d) => { if (!d.contains(e.target)) d.removeAttribute("open"); });
  });

  // Logo uploads: show the chosen image before saving.
  $$("input[type=file][data-preview]").forEach((input) => input.addEventListener("change", () => {
    const img = document.getElementById(input.dataset.preview);
    const empty = input.dataset.empty && document.getElementById(input.dataset.empty);
    const file = input.files[0];
    if (!img || !file) return;
    const reader = new FileReader();
    reader.onload = () => {
      img.src = reader.result;
      img.classList.remove("hidden");
      if (empty) empty.classList.add("hidden");
      const remove = input.closest(".logo-drop").querySelector("input[name^=remove_]");
      if (remove) remove.checked = false;
    };
    reader.readAsDataURL(file);
  }));

  // SMS settings: show only the fields of the chosen provider.
  const prov = document.querySelector("[data-provider]");
  if (prov) {
    const syncProv = () => $$("[data-for]").forEach((el) => el.classList.toggle("hidden", !el.dataset.for.split(" ").includes(prov.value)));
    prov.addEventListener("change", syncProv); syncProv();
  }
})();
