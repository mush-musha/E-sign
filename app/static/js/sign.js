// CATICS-SIGN guided signing (Zoho Sign style): Start → each field in turn → Finish.
(function () {
  "use strict";
  const I18N = (() => { try { return JSON.parse(document.body.dataset.i18n || "{}"); } catch (_) { return {}; } })();
  const T = (s) => I18N[s] || s;
  const form = document.getElementById("guided-form");
  if (!form) return;
  const $ = (id) => document.getElementById(id);
  const fields = Array.from(form.querySelectorAll(".gs-field"));

  // Place each field over its page image.
  fields.forEach((el) => {
    el.style.left = Number(el.dataset.x) * 100 + "%";
    el.style.top = Number(el.dataset.y) * 100 + "%";
    el.style.width = Number(el.dataset.w) * 100 + "%";
    el.style.height = Number(el.dataset.h) * 100 + "%";
  });

  let signature = null; // {kind, text|dataUrl}
  let initials = null;  // {text} | {dataUrl}

  const isDone = (el) => {
    const t = el.dataset.type;
    if (t === "signature") return !!signature;
    if (t === "initials") return !!initials;
    if (["date", "name", "email"].includes(t)) return true;
    const input = el.querySelector("input");
    if (!input) return true;
    return input.type === "checkbox" ? input.checked : input.value.trim() !== "";
  };
  const required = () => fields.filter((el) => el.dataset.required);
  const refresh = () => {
    fields.forEach((el) => el.classList.toggle("done", isDone(el)));
    const req = required();
    const done = req.filter(isDone).length;
    $("gs-count").textContent = done + " " + T("of") + " " + req.length + " " + (req.length === 1 ? T("required field") : T("required fields"));
    $("gs-meter").style.width = (req.length ? (done / req.length) * 100 : 100) + "%";
    $("gs-finish").disabled = done < req.length || !$("gs-consent").checked;
    $("gs-next").disabled = done === req.length;
  };

  // Start / Next: go to the next field that still needs something.
  let cursor = -1;
  const goNext = () => {
    const todo = fields.filter((el) => el.dataset.required && !isDone(el));
    const list = todo.length ? todo : fields.filter((el) => !isDone(el));
    if (!list.length) { $("gs-consent").focus(); refresh(); return; }
    const next = list.find((el) => fields.indexOf(el) > cursor) || list[0];
    cursor = fields.indexOf(next);
    fields.forEach((el) => el.classList.remove("current"));
    next.classList.add("current");
    next.scrollIntoView({ behavior: "smooth", block: "center" });
    const target = next.querySelector("input, button");
    if (target) setTimeout(() => target.focus({ preventScroll: true }), 350);
  };
  $("gs-start").addEventListener("click", goNext);
  $("gs-next").addEventListener("click", goNext);
  form.addEventListener("input", refresh);
  form.addEventListener("change", refresh);

  // ------------------------------------------------------------------ drawing pads
  const pad = (canvas) => {
    if (!canvas) return null;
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
    return { fit, isDirty: () => dirty, url: () => canvas.toDataURL("image/png") };
  };
  const sigPad = pad($("sig-canvas")), iniPad = pad($("ini-canvas"));
  document.querySelectorAll("[data-clear]").forEach((b) => b.addEventListener("click", () => {
    (b.dataset.clear === "sig-canvas" ? sigPad : iniPad).fit();
  }));

  // ------------------------------------------------------------------ dialogs
  const dlgSig = $("dlg-signature"), dlgIni = $("dlg-initials");
  document.querySelectorAll("[data-close]").forEach((b) => b.addEventListener("click", () => b.closest("dialog").close()));
  const sigMode = () => (form.querySelector("input[name=sigmode]:checked") || {}).value || "typed";
  const iniMode = () => (form.querySelector("input[name=inimode]:checked") || {}).value || "typed";
  const syncSig = () => {
    dlgSig.querySelectorAll("[data-mode]").forEach((el) => el.classList.toggle("hidden", el.dataset.mode !== sigMode()));
    if (sigMode() === "drawn" && sigPad) setTimeout(sigPad.fit, 0);
  };
  const syncIni = () => {
    dlgIni.querySelectorAll("[data-imode]").forEach((el) => el.classList.toggle("hidden", el.dataset.imode !== iniMode()));
    if (iniMode() === "drawn" && iniPad) setTimeout(iniPad.fit, 0);
  };
  form.querySelectorAll("input[name=sigmode]").forEach((r) => r.addEventListener("change", syncSig));
  form.querySelectorAll("input[name=inimode]").forEach((r) => r.addEventListener("change", syncIni));

  const sigName = $("sig-name"), sigPrev = $("sig-typed-preview");
  if (sigName && sigPrev) sigName.addEventListener("input", () => { sigPrev.textContent = sigName.value; });
  const iniText = $("ini-text"), iniPrev = $("ini-preview");
  if (iniText && iniPrev) iniText.addEventListener("input", () => { iniPrev.textContent = iniText.value; });

  let uploadUrl = null;
  const upload = $("upload");
  if (upload) upload.addEventListener("change", () => {
    const file = upload.files[0];
    uploadUrl = null;
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      uploadUrl = reader.result;
      const img = $("upload-preview");
      img.src = uploadUrl;
      img.classList.remove("hidden");
    };
    reader.readAsDataURL(file);
  });

  const paint = (type, value) => {
    fields.filter((el) => el.dataset.type === type).forEach((el) => {
      const prev = el.querySelector(".gs-preview");
      prev.replaceChildren();
      if (value.dataUrl) {
        const img = document.createElement("img");
        img.src = value.dataUrl;
        img.alt = type;
        prev.append(img);
      } else {
        prev.textContent = value.text;
      }
      el.classList.add("filled");
    });
  };

  form.addEventListener("click", (e) => {
    const b = e.target.closest("[data-open]");
    if (!b) return;
    cursor = fields.indexOf(b.closest(".gs-field"));
    if (b.dataset.open === "signature") {
      if (signature) { // already adopted: one click signs this field
        b.closest(".gs-field").classList.add("filled");
        if (!b.closest(".gs-field").classList.contains("clicked")) { b.closest(".gs-field").classList.add("clicked"); refresh(); goNext(); return; }
      }
      dlgSig.showModal(); syncSig();
    } else {
      if (initials && !b.closest(".gs-field").classList.contains("clicked")) { b.closest(".gs-field").classList.add("clicked"); refresh(); goNext(); return; }
      dlgIni.showModal(); syncIni();
    }
  });

  $("adopt-signature").addEventListener("click", () => {
    const mode = sigMode();
    if (mode === "typed") {
      const text = (sigName ? sigName.value : form.dataset.name).trim();
      if (text.length < 2) { window.alert(T("Type your full name.")); return; }
      signature = { kind: "typed", text };
      $("gs-typed").value = text;
    } else if (mode === "drawn") {
      if (!sigPad.isDirty()) { window.alert(T("Please draw your signature first.")); return; }
      signature = { kind: "drawn", dataUrl: sigPad.url() };
      $("gs-drawn").value = signature.dataUrl;
    } else {
      if (!uploadUrl) { window.alert(T("Choose an image of your signature.")); return; }
      signature = { kind: "uploaded", dataUrl: uploadUrl };
    }
    $("gs-kind").value = signature.kind;
    paint("signature", signature);
    fields.filter((el) => el.dataset.type === "signature").forEach((el) => el.classList.add("clicked"));
    dlgSig.close();
    refresh();
    goNext();
  });

  $("adopt-initials").addEventListener("click", () => {
    if (iniMode() === "typed") {
      const text = iniText.value.trim();
      if (!text) { window.alert(T("Type your initials.")); return; }
      initials = { text };
      $("gs-initials").value = text;
    } else {
      if (!iniPad.isDirty()) { window.alert(T("Please draw your initials first.")); return; }
      initials = { dataUrl: iniPad.url() };
      $("gs-initials").value = initials.dataUrl;
    }
    paint("initials", initials);
    fields.filter((el) => el.dataset.type === "initials").forEach((el) => el.classList.add("clicked"));
    dlgIni.close();
    refresh();
    goNext();
  });

  $("gs-consent").addEventListener("change", refresh);
  form.addEventListener("submit", (e) => {
    if ($("gs-finish").disabled) { e.preventDefault(); goNext(); return; }
    $("gs-finish").disabled = true;
    $("gs-finish").textContent = T("Signing…");
  });
  refresh();
})();
