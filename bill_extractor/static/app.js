// Energy Bill Extractor UI. Kept out of index.html so the page's Content Security Policy
// can forbid inline script (see bill_extractor/security.py).
(() => {
  const $ = (id) => document.getElementById(id);
  const els = {
    file: $("file"), drop: $("drop"), preview: $("preview"), previewName: $("preview-name"),
    previewSize: $("preview-size"), previewBody: $("preview-body"), clear: $("clear"),
    extract: $("extract"), status: $("status"), fields: $("view-fields"), json: $("view-json"),
    jsonOut: $("json-out"), tabFields: $("tab-fields"), tabJson: $("tab-json"), copy: $("copy"), download: $("download"),
    engineDot: $("engine-dot"), engineModel: $("engine-model"), engineNote: $("engine-note"),
    limits: $("limits"), shortcut: $("shortcut"),
    keyGroup: $("key-group"), key: $("api-key"), keyHint: $("key-hint"),
  };
  const samples = [...document.querySelectorAll(".sample")];
  const state = { file: null, objectUrl: null, busy: false, maxBytes: 10 * 1024 * 1024, timer: null, lastResult: null, savingsBusy: false, heic: true, authRequired: false };

  const CHECK_NAMES = {
    onboarding_fields: "Fields needed for sign-up",
    billing_period: "Billing period",
    units_understood: "Rate units",
    currency_consistent: "Currency",
    rates_plausible: "Unit rates in a normal range",
    readings_match_consumption: "Meter readings match usage",
    bands_match_consumption: "Rate bands add up to usage",
    cost_reconciles: "Charges add up to the subtotal",
    total_reconciles: "Subtotal plus tax equals the total",
    meter_point_checksum: "MPAN check digit",
    input_quality: "Photo sharp and large enough",
  };
  const SYMBOLS = { GBP: "£", EUR: "€", USD: "$" };

  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const isNum = (v) => typeof v === "number" && Number.isFinite(v);
  const num = (v, dp) => isNum(v) ? v.toLocaleString("en-GB", dp === undefined ? { maximumFractionDigits: 3 } : { minimumFractionDigits: dp, maximumFractionDigits: dp }) : null;
  const money = (v, cur) => {
    if (!isNum(v)) return null;
    const sym = SYMBOLS[cur];
    const n = num(Math.abs(v), 2);
    return `${v < 0 ? "−" : ""}${sym ? sym + n : n + (cur ? " " + cur : "")}`;
  };
  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const date = (iso) => {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso || "");
    return m ? `${Number(m[3])} ${MONTHS[Number(m[2]) - 1]} ${m[1]}` : (iso || null);
  };
  const bytes = (n) => n < 1024 * 1024 ? `${Math.max(1, Math.round(n / 1024))} KB` : `${(n / 1024 / 1024).toFixed(1)} MB`;
  const ph = (w) => `<span class="ph" style="width:${w}px"></span>`;
  const val = (v, w = 90) => (v === null || v === undefined || v === "") ? ph(w) : esc(v);
  const dash = (v) => (v === null || v === undefined || v === "") ? "—" : esc(v);
  const cap = (s) => s ? s.charAt(0).toUpperCase() + s.slice(1) : s;

  // ---------- API key ----------
  // Shown only when /health says the server requires one. Kept in sessionStorage, so it is
  // gone when the tab closes; storage can be unavailable (private mode), so every access is
  // guarded and the field still works without it.
  const KEY_STORE = "billx-api-key";
  const KEY_HINT = els.keyHint.textContent;
  try { els.key.value = sessionStorage.getItem(KEY_STORE) || ""; } catch { /* no storage */ }
  els.key.addEventListener("input", () => {
    els.keyGroup.classList.remove("invalid");
    els.keyHint.textContent = KEY_HINT;
    try { sessionStorage.setItem(KEY_STORE, els.key.value.trim()); } catch { /* no storage */ }
  });
  const authHeaders = () => {
    const key = els.key.value.trim();
    return key ? { Authorization: `Bearer ${key}` } : {};
  };
  function keyProblem(message) {
    els.keyGroup.hidden = false;
    els.keyGroup.classList.add("invalid");
    els.keyHint.textContent = message;
    els.key.focus();
  }

  // ---------- server status ----------
  fetch("/health").then((r) => r.ok ? r.json() : Promise.reject(r.status)).then((h) => {
    els.engineDot.className = "dot ok";
    els.engineModel.textContent = h.model;
    els.engineNote.textContent = h.backend === "mock"
      ? "Demo mode, no model: the sample bills return their known values; any other file returns one fixed example bill. Set BILLX_BACKEND to use a real model."
      : `Backend: ${h.backend}. Chosen on the server with BILLX_BACKEND.`;
    if (h.formats) state.heic = h.formats.includes("heic");
    if (h.auth_required) { state.authRequired = true; els.keyGroup.hidden = false; }
    if (h.limits) {
      state.maxBytes = h.limits.max_upload_mb * 1024 * 1024;
      els.limits.textContent = `PDF, PNG, JPEG, WebP${state.heic ? " or HEIC" : ""}, up to ${h.limits.max_upload_mb} MB. PDFs: first ${h.limits.max_pages} pages are read.`;
    }
  }).catch(() => {
    els.engineDot.className = "dot bad";
    els.engineModel.textContent = "Server not reachable";
    els.engineNote.textContent = "Start it with: python -m bill_extractor";
  });
  if (/Mac|iPhone|iPad/.test(navigator.platform)) els.shortcut.textContent = "⌘ Enter";

  // ---------- file selection ----------
  function setFile(file, fromSample) {
    if (state.objectUrl) URL.revokeObjectURL(state.objectUrl);
    state.file = file; state.objectUrl = null;
    if (!fromSample) samples.forEach((b) => b.setAttribute("aria-pressed", "false"));
    if (!file) {
      els.preview.hidden = true; els.drop.hidden = false; els.previewBody.innerHTML = "";
      els.extract.disabled = true; return;
    }
    state.objectUrl = URL.createObjectURL(file);
    els.previewName.textContent = file.name;
    els.previewSize.textContent = bytes(file.size);
    const kind = fileKind(file);
    els.previewBody.innerHTML = kind === "pdf"
      ? `<object data="${state.objectUrl}#toolbar=0&navpanes=0" type="application/pdf"><span class="note">Preview not available. The file will still be read.</span></object>`
      : kind === "heic"
        ? `<span class="note">This browser can't preview HEIC photos. The file will still be read.</span>`
        : `<img src="${state.objectUrl}" alt="Preview of ${esc(file.name)}">`;
    els.preview.hidden = false; els.drop.hidden = true;
    els.extract.disabled = state.busy;
  }

  // Some systems report an empty or generic MIME type for dropped files, so fall back to the
  // extension. The server sniffs the real type from the file's bytes either way.
  function fileKind(file) {
    const t = (file.type || "").toLowerCase();
    const ext = (file.name.split(".").pop() || "").toLowerCase();
    if (t === "application/pdf" || ext === "pdf") return "pdf";
    if (t === "image/heic" || t === "image/heif" || ext === "heic" || ext === "heif") return "heic";
    if (/^image\/(png|jpeg|webp)$/.test(t) || ["png", "jpg", "jpeg", "webp"].includes(ext)) return "image";
    return null;
  }

  function pick(file) {
    if (!file) return;
    const kind = fileKind(file);
    if (!kind || (kind === "heic" && !state.heic)) {
      showError(`This file type isn't supported. Choose a PDF, PNG, JPEG${state.heic ? ", WebP or HEIC" : " or WebP"} file.`);
      return;
    }
    if (file.size > state.maxBytes) {
      showError(`This file is ${bytes(file.size)}. The limit is ${bytes(state.maxBytes)}.`);
      return;
    }
    setFile(file, false);
  }

  els.file.addEventListener("change", () => { pick(els.file.files[0]); els.file.value = ""; });
  els.clear.addEventListener("click", () => setFile(null));
  ["dragenter", "dragover"].forEach((t) => els.drop.addEventListener(t, (e) => { e.preventDefault(); els.drop.classList.add("over"); }));
  ["dragleave", "drop"].forEach((t) => els.drop.addEventListener(t, (e) => { e.preventDefault(); els.drop.classList.remove("over"); }));
  els.drop.addEventListener("drop", (e) => pick(e.dataTransfer.files[0]));

  samples.forEach((btn) => btn.addEventListener("click", async () => {
    if (state.busy) return;
    samples.forEach((b) => { b.setAttribute("aria-pressed", String(b === btn)); b.disabled = true; });
    try {
      const res = await fetch(btn.dataset.src);
      if (!res.ok) throw new Error(`Sample not found (${res.status}).`);
      const blob = await res.blob();
      const name = btn.dataset.src.split("/").pop();
      setFile(new File([blob], name, { type: btn.dataset.type }), true);
      await extract();
    } catch (err) {
      showError(err.message);
    } finally {
      samples.forEach((b) => { b.disabled = false; });
    }
  }));

  els.extract.addEventListener("click", () => extract());
  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter" && state.file && !state.busy) { e.preventDefault(); extract(); }
  });

  // ---------- tabs ----------
  function showTab(which) {
    const json = which === "json";
    els.tabFields.setAttribute("aria-selected", String(!json));
    els.tabJson.setAttribute("aria-selected", String(json));
    els.fields.hidden = json; els.json.hidden = !json;
  }
  els.tabFields.addEventListener("click", () => showTab("fields"));
  els.tabJson.addEventListener("click", () => showTab("json"));
  els.copy.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(els.jsonOut.textContent); els.copy.textContent = "Copied"; }
    catch { els.copy.textContent = "Copy failed"; }
    setTimeout(() => { els.copy.textContent = "Copy"; }, 1500);
  });
  els.download.addEventListener("click", () => {
    if (!state.lastResult) return;
    const blob = new Blob([JSON.stringify(state.lastResult, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    const base = (state.file?.name || "bill").replace(/\.[^.]+$/, "");
    a.href = url; a.download = `${base}.extraction.json`;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  function setJson(data) {
    state.lastResult = data;
    els.jsonOut.textContent = data ? JSON.stringify(data, null, 2) : "No result yet. Extract a bill to see the response.";
    els.copy.disabled = els.download.disabled = !data;
  }

  // ---------- status ----------
  function setStatus(kind, text) {
    els.status.className = `badge badge-${kind}`;
    els.status.textContent = text;
  }

  // ---------- extraction ----------
  async function extract() {
    if (!state.file || state.busy) return;
    if (state.authRequired && !els.key.value.trim()) {
      keyProblem("Enter the API key first. This server needs one to read bills.");
      return;
    }
    state.busy = true; els.extract.disabled = true;
    els.extract.firstElementChild.textContent = "Reading the bill…";
    setJson(null);
    setStatus("busy", "Reading the bill");
    const started = performance.now();
    render(null, "loading");
    state.timer = setInterval(() => {
      const t = document.getElementById("elapsed");
      if (t) t.textContent = `${((performance.now() - started) / 1000).toFixed(1)} s`;
    }, 100);
    const body = new FormData();
    body.append("file", state.file);
    try {
      const res = await fetch("/v1/bills/extract", { method: "POST", body, headers: authHeaders() });
      let data = null;
      try { data = await res.json(); } catch { /* non-JSON error page */ }
      if (!res.ok) {
        if (res.status === 401) keyProblem("That key wasn't accepted. Check it and try again.");
        const detail = data && typeof data.detail === "string" ? data.detail : `The server returned ${res.status}.`;
        const id = res.headers.get("x-request-id");
        throw new Error(id ? `${detail} Request ID: ${id}.` : detail);
      }
      setJson(data);
      render(data, "done");
      const failed = data.checks.filter((c) => c.status === "fail").length;
      setStatus(data.needs_review ? "warn" : "pass", data.needs_review ? `Needs review: ${failed} check${failed === 1 ? "" : "s"} failed` : "All checks passed");
    } catch (err) {
      showError(err.message || "The request failed. Check that the server is running.");
    } finally {
      clearInterval(state.timer);
      els.extract.firstElementChild.textContent = "Extract fields";
      state.busy = false; els.extract.disabled = !state.file;
    }
  }

  function showError(message) {
    setStatus("err", "Failed");
    els.fields.innerHTML = `
      <div class="callout callout-err reveal">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v6"/><path d="M12 16.5v.5"/></svg>
        <div><h3>The bill couldn't be read</h3><p>${esc(message)}</p></div>
      </div>`;
    showTab("fields");
  }

  // ---------- switching savings ----------
  function savingsDefaults(cur) {
    if (cur === "USD") return { name: "Target tariff", rate: "15", rateUnit: "c/kWh", standing: "50", standingUnit: "c/day" };
    if (cur === "EUR") return { name: "Target tariff", rate: "20", rateUnit: "c/kWh", standing: "40", standingUnit: "c/day" };
    return { name: "Target tariff", rate: "20", rateUnit: "p/kWh", standing: "40", standingUnit: "p/day" };
  }

  function savingsForm(r) {
    const d = savingsDefaults(r.derived.currency);
    return `
      <div class="block" id="savings-block">
        <div class="block-head"><span class="label">Switching savings</span><span class="count">Costs exclude tax</span></div>
        <p class="note">Compare this bill with a target tariff on the same annual usage.</p>
        <div class="savings-form">
          <div class="field field-wide"><label for="savings-name">Target tariff name</label><input id="savings-name" type="text" value="${esc(d.name)}"></div>
          <div class="field"><label for="savings-rate">Target unit rate</label><input id="savings-rate" type="number" min="0" step="any" inputmode="decimal" value="${esc(d.rate)}"></div>
          <div class="field"><label for="savings-rate-unit">Rate unit</label><input id="savings-rate-unit" type="text" value="${esc(d.rateUnit)}"></div>
          <div class="field"><label for="savings-standing">Target standing charge</label><input id="savings-standing" type="number" min="0" step="any" inputmode="decimal" value="${esc(d.standing)}"></div>
          <div class="field"><label for="savings-standing-unit">Standing charge unit</label><input id="savings-standing-unit" type="text" value="${esc(d.standingUnit)}"></div>
        </div>
        <div><button class="btn btn-secondary" type="button" id="savings-compare">Compare to target tariff</button></div>
        <div id="savings-out"></div>
      </div>`;
  }

  async function compareSavings() {
    const out = $("savings-out");
    const btn = $("savings-compare");
    if (!state.lastResult || state.savingsBusy) return;
    const rate = parseFloat($("savings-rate").value);
    const standing = parseFloat($("savings-standing").value);
    const rateUnit = $("savings-rate-unit").value.trim();
    const standingUnit = $("savings-standing-unit").value.trim();
    if (!Number.isFinite(rate) || !rateUnit) { out.innerHTML = `<p class="savings-err">Enter a target unit rate and its unit.</p>`; return; }
    if (!Number.isFinite(standing)) { out.innerHTML = `<p class="savings-err">Enter a target standing charge (0 if none).</p>`; return; }
    state.savingsBusy = true; btn.disabled = true; btn.textContent = "Comparing…";
    out.innerHTML = `<p class="note">Comparing tariffs…</p>`;
    try {
      const res = await fetch("/v1/savings", {
        method: "POST",
        headers: { "Content-Type": "application/json", ...authHeaders() },
        body: JSON.stringify({
          extraction: state.lastResult.extraction,
          derived: state.lastResult.derived,
          needs_review: state.lastResult.needs_review,
          target: {
            name: $("savings-name").value.trim() || "Target tariff",
            currency: state.lastResult.derived.currency || null,
            unit_rates: [{ rate, rate_unit: rateUnit }],
            standing_charge: standing,
            standing_charge_unit: standingUnit,
          },
        }),
      });
      let data = null;
      try { data = await res.json(); } catch { /* non-JSON error page */ }
      if (!res.ok) {
        const detail = data && typeof data.detail === "string" ? data.detail : `The server returned ${res.status}.`;
        if (res.status === 401) keyProblem("That key wasn't accepted. Check it and try again.");
        if (/no usable unit rates/i.test(detail)) {
          out.innerHTML = `<p class="savings-err">Saving cannot be estimated — no unit rates printed on this bill.</p>`;
        } else {
          out.innerHTML = `<p class="savings-err">${esc(detail)}</p>`;
        }
        return;
      }
      const cur = data.currency;
      const hero = data.saving_annual >= 0
        ? `You could save ${money(data.saving_annual, cur)} a year`
        : `This tariff would cost ${money(Math.abs(data.saving_annual), cur)} more a year`;
      const rows = data.bands.map((b) => `<tr><td>${esc(b.label || "Unit rate")}</td><td class="mono">${num(b.annual_kwh, 1)} kWh × year</td><td class="mono">${dash(money(b.current_cost, cur))} → ${dash(money(b.target_cost, cur))}</td></tr>`).join("");
      out.innerHTML = `
        <p class="savings-hero${data.saving_annual < 0 ? " negative" : ""}">${esc(hero)}</p>
        <p class="savings-sub">${money(data.saving_monthly, cur)} a month${data.saving_pct !== null ? ` · ${num(data.saving_pct, 1)}% of your current annual cost` : ""} · ${num(data.annual_kwh, 0)} kWh a year</p>
        <dl class="facts" style="margin-top:12px">
          <div><dt>Current annual cost</dt><dd class="mono">${dash(money(data.current.total, cur))}</dd></div>
          <div><dt>Target annual cost</dt><dd class="mono">${dash(money(data.target.total, cur))}</dd></div>
          <div><dt>Target tariff</dt><dd>${esc(data.target_name || "Target tariff")}</dd></div>
        </dl>
        ${rows ? `<table class="ledger" style="margin-top:12px"><tbody>${rows}</tbody></table>` : ""}
        ${data.warnings.length ? `<p class="savings-note">${data.warnings.map((w) => esc(w)).join("<br>")}</p>` : ""}
        <p class="savings-note">${data.assumptions.map((a) => esc(a)).join(" ")}</p>`;
    } catch {
      out.innerHTML = `<p class="savings-err">The comparison failed. Check that the server is running.</p>`;
    } finally {
      state.savingsBusy = false; btn.disabled = false; btn.textContent = "Compare to target tariff";
    }
  }

  // ---------- rendering ----------
  function mpanCells(id, done) {
    if (!id && done) return `<p class="not-printed">Not printed on this bill</p>`;
    if (!id) return `<div class="mpan">${[0, 1, 2, 3].map(() => `<span>${ph(28)}</span>`).join("")}</div>`;
    const digits = id.replace(/\D/g, "");
    const core = digits.length === 21 ? digits.slice(-13) : digits;
    if (core.length !== 13) return `<div class="mpan raw"><span>${esc(id)}</span></div>`;
    return `<div class="mpan" aria-label="MPAN ${core}">${[core.slice(0, 2), core.slice(2, 6), core.slice(6, 10), core.slice(10)].map((g) => `<span>${g}</span>`).join("")}</div>`;
  }

  function checkBadge(check, labels) {
    if (!check) return "";
    const [cls, text] = check.status === "pass" ? ["badge-pass", labels[0]] : check.status === "fail" ? ["badge-warn", labels[1]] : ["badge-idle", labels[2]];
    return `<span class="badge ${cls}">${text}</span>`;
  }

  const taxWord = (cur) => cur === "GBP" ? "VAT" : "Tax";
  // Mark what a failed check points at: `flag(r, "total_amount")` -> " flagged" class.
  const isFlagged = (r, ...fields) => !!r && (r.flagged_fields || []).some((f) => fields.includes(f));
  const flag = (r, ...fields) => isFlagged(r, ...fields) ? " flagged" : "";
  const flagTag = (r, ...fields) => isFlagged(r, ...fields) ? `<span class="flag-tag" title="A check on this value failed">Check</span>` : "";

  function checkNames(r) {
    const cur = r.derived.currency, other = (r.extraction.other_charges || []).length;
    return {
      ...CHECK_NAMES,
      total_reconciles: `Subtotal plus ${taxWord(cur) === "VAT" ? "VAT" : "tax"}${other ? " and other charges" : ""} equals the total`,
      meter_point_checksum: cur === "GBP" || !cur ? "MPAN check digit" : "Supply number check digit",
    };
  }

  function ledgerRows(r) {
    const x = r.extraction, d = r.derived, cur = d.currency, tax = taxWord(cur);
    const rows = [];
    const single = x.unit_rates.length === 1;
    let sum = 0, complete = true;
    x.unit_rates.forEach((rate, i) => {
      const n = d.unit_rates[i] || {};
      const kwh = rate.kwh ?? (single ? x.consumption_kwh : null);
      const amount = isNum(n.per_kwh) && isNum(kwh) ? n.per_kwh * kwh : null;
      if (amount === null) complete = false; else sum += amount;
      rows.push(`<tr class="${flag(r, "unit_rates")}"><td>${esc(rate.label || "Unit rate")}${flagTag(r, "unit_rates")}</td><td class="mono">${isNum(kwh) ? num(kwh) + " kWh × " : ""}${esc(num(rate.rate))} ${esc(rate.rate_unit)}</td><td class="mono">${dash(money(amount, cur))}</td></tr>`);
    });
    if (isNum(x.standing_charge)) {
      const amount = isNum(d.standing_charge_per_day) && d.period_days ? d.standing_charge_per_day * d.period_days : null;
      if (amount === null) complete = false; else sum += amount;
      rows.push(`<tr class="${flag(r, "standing_charge", "standing_charge_unit")}"><td>Standing charge${flagTag(r, "standing_charge", "standing_charge_unit")}</td><td class="mono">${d.period_days ? d.period_days + " days × " : ""}${esc(num(x.standing_charge))} ${esc(x.standing_charge_unit || "")}</td><td class="mono">${dash(money(amount, cur))}</td></tr>`);
    }
    if (rows.length && complete) rows.push(`<tr class="computed"><td>Calculated</td><td>From the rates above</td><td class="mono">${money(sum, cur)}</td></tr>`);
    rows.push(`<tr class="${flag(r, "subtotal_excl_tax")}"><td>Before ${tax === "VAT" ? "VAT" : "tax"}${flagTag(r, "subtotal_excl_tax")}</td><td>As printed on the bill</td><td class="mono">${dash(money(x.subtotal_excl_tax, cur))}</td></tr>`);
    rows.push(`<tr class="${flag(r, "tax_amount")}"><td>${tax}${flagTag(r, "tax_amount")}</td><td></td><td class="mono">${dash(money(x.tax_amount, cur))}</td></tr>`);
    (x.other_charges || []).forEach((c) => {
      rows.push(`<tr class="${flag(r, "other_charges")}"><td>${esc(c.label)}${flagTag(r, "other_charges")}</td><td>Other charge, as printed</td><td class="mono">${dash(money(c.amount, cur))}</td></tr>`);
    });
    rows.push(`<tr class="total${flag(r, "total_amount")}"><td>Total for this period${flagTag(r, "total_amount")}</td><td></td><td class="mono">${dash(money(x.total_amount, cur))}</td></tr>`);
    return rows.join("");
  }

  function render(r, mode) {
    const done = mode === "done";
    const x = done ? r.extraction : {};
    const d = done ? r.derived : {};
    const checks = done ? Object.fromEntries(r.checks.map((c) => [c.name, c])) : {};
    const names = done ? checkNames(r) : CHECK_NAMES;
    const gb = !done || !d.currency || d.currency === "GBP";
    const period = done && x.billing_period_start
      ? `${date(x.billing_period_start)} – ${date(x.billing_period_end) ?? "?"}` : null;

    const intro = mode === "empty"
      ? `<p class="note">Choose a bill or a sample. Its fields appear here, with every check the numbers went through.</p>`
      : mode === "loading"
        ? `<p class="note">Reading the bill and checking the numbers. <span class="mono timer" id="elapsed">0.0 s</span></p>`
        : "";

    const review = done && r.needs_review ? `
      <div class="callout callout-warn">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/><path d="M12 9v4"/><path d="M12 17v.5"/></svg>
        <div><h3>Check these before using the data</h3><ul>${r.checks.filter((c) => c.status === "fail").map((c) => `<li><strong>${esc(names[c.name] || c.name)}:</strong> ${esc(c.detail)}</li>`).join("")}</ul></div>
      </div>` : "";

    const notes = done && (r.warnings || []).length ? `
      <div class="callout callout-info">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 11v6"/><path d="M12 7.5v.5"/></svg>
        <div><h3>About this file</h3><ul>${r.warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul></div>
      </div>` : "";
    const fr = done ? r : null;
    const readings = done && (isNum(x.previous_reading) || isNum(x.current_reading))
      ? `${dash(num(x.previous_reading))} → ${dash(num(x.current_reading))}` : null;

    const counts = done ? ["pass", "fail", "skipped"].map((s) => r.checks.filter((c) => c.status === s).length) : null;
    const checkList = done
      ? r.checks.map((c) => `<li><span class="pill pill-${c.status}">${c.status === "fail" ? "Failed" : c.status === "pass" ? "Passed" : "Skipped"}</span><span class="what">${esc(names[c.name] || c.name)}</span><span class="why">${esc(c.detail)}</span></li>`).join("")
      : Object.values(CHECK_NAMES).slice(0, 4).map((name, i) => `<li><span>${ph(56)}</span><span class="what" style="color:var(--muted)">${esc(name)}</span><span>${ph(140 + i * 30)}</span></li>`).join("");

    const ledger = done ? ledgerRows(r)
      : ["Unit rate", "Standing charge", "Before tax", "Tax"].map((l) => `<tr><td style="color:var(--muted)">${l}</td><td>${ph(120)}</td><td>${ph(56)}</td></tr>`).join("")
        + `<tr class="total"><td style="color:var(--muted)">Total for this period</td><td></td><td>${ph(64)}</td></tr>`;

    const costBadge = done ? (() => {
      const a = checks.cost_reconciles, b = checks.total_reconciles;
      if (!a || !b) return "";
      if (a.status === "fail" || b.status === "fail") return `<span class="badge badge-warn">Doesn't add up</span>`;
      if (a.status === "pass" && b.status === "pass") return `<span class="badge badge-pass">Adds up</span>`;
      return `<span class="badge badge-idle">Partly checked</span>`;
    })() : "";

    const meta = done ? `
      <dl class="run">
        <div><dt>Model</dt><dd class="mono">${esc(r.meta.model)}</dd></div>
        <div><dt>Time</dt><dd class="mono">${(r.meta.latency_ms / 1000).toFixed(1)} s</dd></div>
        <div><dt>Attempts</dt><dd class="mono">${r.meta.attempts}</dd></div>
        <div><dt>Pages read</dt><dd class="mono">${r.meta.pages_sent} of ${r.meta.pages_in_file}</dd></div>
        ${r.meta.input_tokens ? `<div><dt>Tokens</dt><dd class="mono">${num(r.meta.input_tokens)} in, ${num(r.meta.output_tokens)} out</dd></div>` : ""}
        <div><dt>Request</dt><dd class="mono">${esc(r.meta.request_id)}</dd></div>
      </dl>` : "";

    const show = (v, w) => done ? dash(v) : ph(w);
    const savings = done ? savingsForm(r) : "";
    els.fields.className = `result-body${mode === "loading" ? " is-loading" : ""}${done ? " reveal" : ""}`;
    els.fields.innerHTML = `
      ${intro}
      ${review}
      ${notes}
      <div class="cells">
        <div class="cell${flag(fr, "supplier_name")}"><span class="label">Supplier${flagTag(fr, "supplier_name")}</span><div class="value">${show(x.supplier_name, 110)}</div></div>
        <div class="cell${flag(fr, "account_number")}"><span class="label">Account number${flagTag(fr, "account_number")}</span><div class="value mono">${show(x.account_number, 90)}</div></div>
        <div class="cell${flag(fr, "billing_period_start", "billing_period_end", "period_days")}"><span class="label">Billing period${flagTag(fr, "billing_period_start", "billing_period_end", "period_days")}</span><div class="value mono">${show(period, 130)}</div>${done && d.period_days ? `<div class="sub">${d.period_days} days${isNum(x.period_days) ? " as printed" : ", counted from the dates"}</div>` : ""}</div>
      </div>

      <div class="block${flag(fr, "meter_point_id")}">
        <div class="block-head"><span class="label">${gb ? "Supply number (MPAN)" : "Supply number"}</span>${done && x.meter_point_id ? checkBadge(checks.meter_point_checksum, ["Check digit valid", "Check digit wrong", "Not checked"]) : ""}</div>
        ${mpanCells(done ? x.meter_point_id : null, done)}
        <dl class="facts">
          <div class="${flag(fr, "meter_serial")}"><dt>Meter serial</dt><dd class="mono">${show(x.meter_serial, 90)}</dd></div>
          <div class="${flag(fr, "reading_type")}"><dt>Reading</dt><dd>${show(cap(x.reading_type), 60)}</dd></div>
          <div class="${flag(fr, "tariff_name")}"><dt>Tariff</dt><dd>${show(x.tariff_name, 120)}</dd></div>
        </dl>
      </div>

      <div class="block">
        <div class="block-head"><span class="label">Usage</span></div>
        <dl class="facts four">
          <div class="${flag(fr, "previous_reading", "current_reading")}"><dt>Meter readings${flagTag(fr, "previous_reading", "current_reading")}</dt><dd class="mono">${done ? dash(readings) : ph(90)}${done && !readings ? `<span class="sub">Not printed (smart or multi-register meter)</span>` : ""}</dd></div>
          <div class="${flag(fr, "consumption_kwh")}"><dt>Used this period${flagTag(fr, "consumption_kwh")}</dt><dd class="mono">${done ? dash(isNum(x.consumption_kwh) ? num(x.consumption_kwh) + " kWh" : null) : ph(70)}</dd></div>
          <div><dt>Average per day</dt><dd class="mono">${done ? dash(isNum(d.avg_daily_kwh) ? num(d.avg_daily_kwh, 1) + " kWh" : null) : ph(60)}</dd></div>
          <div><dt>Estimated per year</dt><dd class="mono">${done ? dash(isNum(d.estimated_annual_kwh) ? num(d.estimated_annual_kwh, 0) + " kWh" : null) : ph(70)}${done && isNum(d.estimated_annual_kwh) ? `<span class="sub">Daily average × 365, ignores seasons</span>` : ""}</dd></div>
        </dl>
      </div>

      <div class="block">
        <div class="block-head"><span class="label">Charges</span>${costBadge}</div>
        <table class="ledger"><tbody>${ledger}</tbody></table>
      </div>

      ${savings}

      <div class="block">
        <div class="block-head"><span class="label">Checks</span>${done ? `<span class="count">${counts[0]} passed, ${counts[1]} failed, ${counts[2]} skipped</span>` : ""}</div>
        <ul class="checks">${checkList}</ul>
      </div>
      ${meta}`;
    if (done) {
      const compareBtn = document.getElementById("savings-compare");
      if (compareBtn) compareBtn.addEventListener("click", () => compareSavings());
    }
    if (!done) showTab("fields");
  }

  render(null, "empty");
})();
