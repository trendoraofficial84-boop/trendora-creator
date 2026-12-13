const $ = (s) => document.querySelector(s);
const $$ = (s) => Array.from(document.querySelectorAll(s));

let csrfToken = document.querySelector('meta[name="csrf-token"]')?.content || "";
let authState = { authenticated: false, user: null, needs_setup: false, readiness: {} };
let authMode = "login";
let schedFilterStatus = "all";
let schedFilterDate = "";
let overviewCache = null;

function esc(s = "") {
  return String(s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[c]));
}

function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.add("show");
  setTimeout(() => t.classList.remove("show"), 2600);
}

async function api(url, options = {}) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (csrfToken) headers["X-CSRF-Token"] = csrfToken;
  const res = await fetch(url, { credentials: "same-origin", ...options, headers });
  const data = await res.json().catch(() => ({}));
  if (data.csrf_token) csrfToken = data.csrf_token;
  if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
  return data;
}

function statusPill(text, tone = "") {
  return `<span class="status ${tone}">${esc(text)}</span>`;
}

function updateIstClock() {
  try {
    const now = new Date();
    const fmt = new Intl.DateTimeFormat("en-IN", {
      timeZone: "Asia/Kolkata",
      hour: "2-digit",
      minute: "2-digit",
      hour12: true,
    }).format(now);
    $("#headerIstClock").textContent = `IST ${fmt}`;
  } catch {
    $("#headerIstClock").textContent = "IST";
  }
}

function applySavedTheme() {
  const theme = localStorage.getItem("trendora_theme") || "light";
  document.documentElement.setAttribute("data-theme", theme);
}

$("#themeToggle").addEventListener("click", () => {
  const curr = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", curr);
  localStorage.setItem("trendora_theme", curr);
});

// ---------------------------------------------------------------------------
// Authentication UI
// ---------------------------------------------------------------------------

function renderAuthUI() {
  if (authState.authenticated && authState.user) {
    $("#authGate").classList.add("hidden");
    $("#appWorkspace").classList.remove("hidden");
    $("#userBadge").classList.remove("hidden");
    $("#userDisplayName").textContent = authState.user.username;
    $("#userDisplayEmail").textContent = authState.user.email;
  } else {
    $("#authGate").classList.remove("hidden");
    $("#appWorkspace").classList.add("hidden");
    $("#userBadge").classList.add("hidden");
    if (authState.needs_setup) authMode = "register";
    const isReg = authMode === "register";
    $("#authHeading").textContent = isReg
      ? "Create Creator Admin Account"
      : "Sign in to Trendora";
    $("#authSubtitle").textContent = authState.needs_setup
      ? "First-time setup: create your local Creator Admin account to enable Automation Center controls."
      : "Sign in to manage products, OAuth tokens, AI content, and scheduled publishing.";
    $("#authEmailLabel").classList.toggle("hidden", !isReg);
    $("#authEmailLabel input").required = isReg;
    $("#authUserLabel").firstChild.textContent = isReg ? "Username" : "Username or Email";
    $("#authSubmitBtn").textContent = isReg ? "Create Account & Enter" : "Sign In";
    $("#authSwitchBtn").classList.toggle("hidden", authState.needs_setup);
    $("#authSwitchBtn").textContent = isReg ? "Already have an account?" : "Register new user";
  }
}

$("#authSwitchBtn").addEventListener("click", () => {
  authMode = authMode === "login" ? "register" : "login";
  renderAuthUI();
});

$("#authForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fd = Object.fromEntries(new FormData(e.target));
  try {
    if (authMode === "register") {
      const res = await api("/api/auth/register", {
        method: "POST",
        body: JSON.stringify({
          username: fd.username,
          email: fd.email,
          password: fd.password,
        }),
      });
      authState.authenticated = true;
      authState.user = res.user;
      authState.needs_setup = false;
      toast("Creator account created.");
    } else {
      const res = await api("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ identifier: fd.username, password: fd.password }),
      });
      authState.authenticated = true;
      authState.user = res.user;
      toast("Signed in.");
    }
    e.target.reset();
    renderAuthUI();
    await loadAllDashboardData();
  } catch (err) {
    toast(err.message);
  }
});

$("#logoutBtn").addEventListener("click", async () => {
  try {
    await api("/api/auth/logout", { method: "POST" });
    window.location.href = "/login";
  } catch (err) {
    toast(err.message);
  }
});

// ---------------------------------------------------------------------------
// Automation Overview
// ---------------------------------------------------------------------------

function renderReadinessHints(r = {}) {
  $("#aiReadinessBadge").textContent = r.gemini?.configured
    ? `Gemini AI (${r.gemini.model})`
    : "Local Compliance Template (Set GEMINI_API_KEY for live Gemini)";
  $("#igReadinessNote").innerHTML = r.instagram?.configured
    ? `Instagram OAuth configured (API ${esc(r.instagram.api_version)}). Redirect URI: <code>${esc(r.instagram.redirect_uri)}</code>`
    : `Missing env vars for live Instagram OAuth: <code>${esc((r.instagram?.required_env || []).join(", "))}</code>. Use Test Sandbox below for testing.`;
  $("#fbReadinessNote").innerHTML = r.facebook?.configured
    ? `Facebook OAuth configured (API ${esc(r.facebook.api_version)}). Redirect URI: <code>${esc(r.facebook.redirect_uri)}</code>`
    : `Missing env vars for live Facebook OAuth: <code>${esc((r.facebook?.required_env || []).join(", "))}</code>. Use Test Sandbox below for testing.`;
}

async function loadAutomationOverview() {
  const data = await api("/api/automation/overview");
  overviewCache = data;
  const s = data.settings;
  const an = data.analytics;
  const igAcct = data.social_accounts.find((a) => a.platform === "instagram" && a.connection_status === "connected");
  const fbAcct = data.social_accounts.find((a) => a.platform === "facebook" && a.connection_status === "connected");

  const enabled = Boolean(s.is_enabled);
  const testMode = Boolean(s.test_mode);

  $("#headerAutoPill").textContent = `AUTOMATION: ${enabled ? "ON" : "OFF"}`;
  $("#headerModePill").textContent = testMode ? "● TEST MODE (SAFE)" : "● LIVE MODE";
  $("#toggleAutomationBtn").textContent = enabled ? "Pause Automation" : "Enable Automation";
  $("#toggleTestModeBtn").textContent = `Test Mode: ${testMode ? "ON" : "OFF"}`;
  $("#workerStatusBadge").textContent = data.worker.running ? "Worker: Active" : "Worker: Cron / Manual";
  $("#workerStatusBadge").className = `status ${data.worker.running ? "ok" : "warn"}`;

  $("#kpiAutoStatus").textContent = enabled ? "ON" : "OFF";
  $("#kpiModeLabel").textContent = testMode ? "Test Mode (No live Meta calls)" : "Live Mode (Meta v27.0)";
  $("#kpiTodayScheduled").textContent = `${an.today_scheduled} / ${s.daily_target}`;
  $("#kpiTodayDate").textContent = `IST Date: ${an.today_date_ist}`;
  $("#kpiPublished").textContent = an.overall.published;
  $("#kpiFailedPending").textContent = `${an.overall.failed} / ${an.overall.pending}`;
  $("#kpiIgConn").textContent = igAcct ? (igAcct.test_mode_only ? "Sandbox" : "Connected") : "Disconnected";
  $("#kpiIgStats").textContent = `${an.instagram.published} pub · ${an.instagram.failed} fail`;
  $("#kpiFbConn").textContent = fbAcct ? (fbAcct.test_mode_only ? "Sandbox" : "Connected") : "Disconnected";
  $("#kpiFbStats").textContent = `${an.facebook.published} pub · ${an.facebook.failed} fail`;

  const slots = s.slot_times || ["09:00", "12:00", "15:00", "18:00", "21:00"];
  const byTime = {};
  (data.today_posts || []).forEach((p) => { byTime[p.slot_time_ist] = p; });
  $("#istSlotsGrid").innerHTML = slots
    .map((slot) => {
      const p = byTime[slot];
      if (!p) {
        return `<div class="slot-card"><b>${esc(slot)} IST</b>${statusPill("Available")}<small>Ready for approved content</small></div>`;
      }
      const tone = p.overall_status === "published" ? "ok" : p.overall_status === "failed" || p.overall_status === "uncertain" ? "err" : "warn";
      return `<div class="slot-card"><b>${esc(slot)} IST</b>${statusPill(p.overall_status, tone)}<small>${esc(p.product_name)}</small><small>IG: ${esc(p.ig_status)} · FB: ${esc(p.fb_status)}</small></div>`;
    })
    .join("");

  renderReadinessHints(data.readiness || {});
}

$("#toggleAutomationBtn").addEventListener("click", async () => {
  if (!overviewCache) return;
  const next = !Boolean(overviewCache.settings.is_enabled);
  try {
    await api("/api/automation/settings", {
      method: "POST",
      body: JSON.stringify({ is_enabled: next }),
    });
    toast(next ? "Automation enabled." : "Automation paused.");
    await loadAutomationOverview();
  } catch (err) {
    toast(err.message);
  }
});

$("#toggleTestModeBtn").addEventListener("click", async () => {
  if (!overviewCache) return;
  const next = !Boolean(overviewCache.settings.test_mode);
  try {
    await api("/api/automation/settings", {
      method: "POST",
      body: JSON.stringify({ test_mode: next }),
    });
    toast(next ? "Switched to safe Test Mode." : "Live Publishing Mode activated.");
    await loadAutomationOverview();
  } catch (err) {
    toast(err.message);
  }
});

$("#runCycleBtn").addEventListener("click", async () => {
  try {
    const res = await api("/api/automation/run-cycle", {
      method: "POST",
      body: JSON.stringify({ process_due: true }),
    });
    const sm = res.summary;
    toast(`Cycle done: ${sm.eligible_products} eligible, ${sm.generated_count} AI generated, ${sm.scheduled_count} scheduled.`);
    await loadAllAutomationSections();
  } catch (err) {
    toast(err.message);
  }
});

$("#processDueBtn").addEventListener("click", async () => {
  try {
    const res = await api("/api/automation/process-due", { method: "POST", body: JSON.stringify({}) });
    toast(res.message);
    await loadAllAutomationSections();
  } catch (err) {
    toast(err.message);
  }
});

// ---------------------------------------------------------------------------
// Product Discovery & Compliance
// ---------------------------------------------------------------------------

async function loadAutomationProducts() {
  const rows = await api("/api/products");
  $("#autoProductTableBody").innerHTML = rows.length
    ? rows
        .map((p) => {
          const valid = p.verification_status === "verified";
          const errs = (p.validation_errors_list || []).join("; ");
          const appTone = p.approval_status === "approved" ? "ok" : p.approval_status === "paused" || p.approval_status === "rejected" ? "err" : "warn";
          const priceTxt = p.price ? `${esc(p.currency || "INR")} ${Number(p.price).toLocaleString("en-IN")}` : "Not set";
          const tracked = p.short_code ? `/go/${esc(p.short_code)}` : "—";
          return `<tr>
            <td>
              <div class="prod-cell">
                ${p.image_url ? `<img class="thumb" src="${esc(p.image_url)}" alt="">` : ""}
                <div>
                  <b>${esc(p.name)}</b><br>
                  <small class="muted">${esc(p.category)} · ${esc(p.source_type || "manual")}</small>
                </div>
              </div>
            </td>
            <td>${priceTxt}<br><small class="muted">${esc(p.availability_status || "unknown")}</small></td>
            <td>${statusPill(valid ? "Valid" : "Needs review", valid ? "ok" : "warn")}${errs ? `<br><small class="muted">${esc(errs)}</small>` : ""}</td>
            <td>${statusPill(p.approval_status || "pending", appTone)}</td>
            <td><small>${tracked}</small><br><small class="muted">${Number(p.click_count || 0)} clicks</small></td>
            <td>
              <div class="actions">
                ${p.approval_status !== "approved" ? `<button class="small approve" type="button" onclick="setProductApproval(${p.id},'approved')">Approve</button>` : `<button class="small" type="button" onclick="setProductApproval(${p.id},'paused')">Pause</button>`}
                <button class="small" type="button" onclick="quickGenerateForProduct(${p.id})">✦ AI Draft</button>
              </div>
            </td>
          </tr>`;
        })
        .join("")
    : `<tr><td colspan="6" class="muted">No products yet. Add a product or import an authorized feed above.</td></tr>`;

  $("#aiProductSelect").innerHTML = '<option value="">Choose a product...</option>' +
    rows.map((p) => `<option value="${p.id}">${esc(p.name)} (${esc(p.approval_status || "pending")})</option>`).join("");

  // Also refresh legacy Studio product list & dropdown
  $("#productList").innerHTML = rows.length
    ? rows.map((p) => `<div class="item"><div><h3>${esc(p.name)}</h3><p>${esc(p.category)} · ${esc(p.verification_status)} · ${esc(p.notes || p.description || "")}</p></div><span class="status">${esc(p.approval_status || "research")}</span></div>`).join("")
    : '<p class="muted">No products yet. Add your first research item above.</p>';
  $("#productSelect").innerHTML = '<option value="">General topic / no product</option>' +
    rows.map((p) => `<option value="${p.id}">${esc(p.name)}</option>`).join("");
}

window.setProductApproval = async (id, status) => {
  try {
    await api(`/api/products/${id}/approval`, {
      method: "POST",
      body: JSON.stringify({ approval_status: status }),
    });
    toast(`Product marked ${status}.`);
    await loadAllAutomationSections();
  } catch (err) {
    toast(err.message);
  }
};

window.quickGenerateForProduct = async (productId) => {
  try {
    const res = await api("/api/ai/content/generate", {
      method: "POST",
      body: JSON.stringify({ product_id: productId, platform: "both", tone: "informative" }),
    });
    toast(res.message);
    await loadAiContent();
    await loadAutomationOverview();
    document.querySelector("#automation-ai")?.scrollIntoView({ behavior: "smooth" });
  } catch (err) {
    toast(err.message);
  }
};

$("#autoProductForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const d = Object.fromEntries(new FormData(e.target));
  try {
    const res = await api("/api/products", { method: "POST", body: JSON.stringify(d) });
    toast(res.compliance_valid ? "Product saved & passed compliance." : "Product saved (review warnings before approving).");
    e.target.reset();
    await loadAllAutomationSections();
  } catch (err) {
    toast(err.message);
  }
});

$("#amazonSearchForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const d = Object.fromEntries(new FormData(e.target));
  try {
    const res = await api("/api/products/amazon-search", { method: "POST", body: JSON.stringify(d) });
    const box = $("#amazonApiStatus");
    if (!res.configured) {
      box.textContent = res.message;
    } else if (res.error) {
      box.textContent = `Amazon API error: ${res.error}`;
    } else {
      box.textContent = `Fetched ${res.items.length} authorized item(s) from Amazon PA-API.`;
      if (res.items.length) {
        await api("/api/products/import", {
          method: "POST",
          body: JSON.stringify({ items: res.items, source_type: "amazon_paapi" }),
        });
        await loadAllAutomationSections();
      }
    }
  } catch (err) {
    toast(err.message);
  }
});

$("#fillSampleFeedBtn").addEventListener("click", () => {
  $("#feedImportForm textarea[name='feed_json']").value = JSON.stringify([
    {
      name: "Minimalist LED Desk Lamp",
      category: "Home & Living",
      price: 1499,
      external_asin: "B0TRENDLAMP1",
      affiliate_url: "https://www.amazon.in/dp/B0TRENDLAMP1?tag=trendora-21",
      image_url: "https://images.unsplash.com/photo-1507473885765-e6ed057f782c?auto=format&fit=crop&w=900&q=80",
      image_permission_status: "approved",
      availability_status: "available",
      description: "Adjustable LED study and desk lamp with USB-C power input and warm-to-cool lighting modes.",
    },
  ], null, 2);
});

$("#feedImportForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const raw = e.target.feed_json.value.trim();
  if (!raw) return toast("Paste a JSON array of authorized products.");
  try {
    const parsed = JSON.parse(raw);
    const res = await api("/api/products/import", {
      method: "POST",
      body: JSON.stringify({ items: parsed, source_type: "authorized_feed" }),
    });
    toast(res.message);
    e.target.reset();
    await loadAllAutomationSections();
  } catch (err) {
    toast(err.message);
  }
});

// ---------------------------------------------------------------------------
// AI Content Generator
// ---------------------------------------------------------------------------

async function loadAiContent() {
  const rows = await api("/api/ai/content");
  $("#aiContentList").innerHTML = rows.length
    ? rows
        .map((c) => {
          const valTone = c.validation_status === "valid" ? "ok" : "err";
          const appTone = c.approval_status === "approved" ? "ok" : c.approval_status === "paused" || c.approval_status === "rejected" ? "err" : "warn";
          const errs = (c.validation_errors_list || []).join("; ");
          return `<div class="item">
            <div style="flex:1">
              <h3>${esc(c.title)}</h3>
              <p><b>${esc(c.platform.toUpperCase())}</b> · ${esc(c.product_name)} · AI: ${esc(c.ai_provider)} (${esc(c.ai_model)})</p>
              <div class="actions" style="margin:6px 0">
                ${statusPill(c.validation_status, valTone)}
                ${statusPill(c.approval_status, appTone)}
              </div>
              ${errs ? `<p style="color:var(--err-ink)">Validation paused: ${esc(errs)}</p>` : ""}
              <textarea id="cap_${c.id}" style="margin-top:8px">${esc(c.caption)}</textarea>
              <small class="muted">Creative concept: ${esc(c.creative_concept)}</small>
            </div>
            <div class="actions">
              <button class="small approve" type="button" onclick="saveAiContent(${c.id},'approved')">Save &amp; Approve</button>
              <button class="small" type="button" onclick="saveAiContent(${c.id},'paused')">Pause</button>
              ${c.approval_status === "approved" && c.validation_status === "valid" ? `<button class="small primary" type="button" onclick="scheduleNextSlot(${c.id})">Schedule IST Slot</button>` : ""}
            </div>
          </div>`;
        })
        .join("")
    : '<p class="muted">No AI marketing assets yet. Select a product above and generate one.</p>';

  const ready = rows.filter((c) => c.approval_status === "approved" && c.validation_status === "valid");
  $("#autoScheduleContentSelect").innerHTML = '<option value="">Choose approved &amp; valid content...</option>' +
    ready.map((c) => `<option value="${c.id}">${esc(c.title)}</option>`).join("");
}

window.saveAiContent = async (id, approvalStatus) => {
  const caption = $(`#cap_${id}`)?.value || "";
  try {
    await api(`/api/ai/content/${id}`, {
      method: "PUT",
      body: JSON.stringify({ caption, approval_status: approvalStatus }),
    });
    toast(`Content updated (${approvalStatus}).`);
    await loadAllAutomationSections();
  } catch (err) {
    toast(err.message);
  }
};

window.scheduleNextSlot = async (contentId) => {
  try {
    const res = await api("/api/automation/schedules", {
      method: "POST",
      body: JSON.stringify({ generated_content_id: contentId }),
    });
    toast(res.message);
    await loadAllAutomationSections();
  } catch (err) {
    toast(err.message);
  }
};

$("#aiGenForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  try {
    const res = await api("/api/ai/content/generate", {
      method: "POST",
      body: JSON.stringify({
        product_id: Number(fd.get("product_id")),
        platform: fd.get("platform"),
        tone: fd.get("tone"),
        auto_approve: Boolean(fd.get("auto_approve")),
      }),
    });
    toast(res.message);
    await loadAllAutomationSections();
  } catch (err) {
    toast(err.message);
  }
});

// ---------------------------------------------------------------------------
// Publishing Scheduler
// ---------------------------------------------------------------------------

async function loadAutomationSchedules() {
  const params = new URLSearchParams();
  if (schedFilterStatus && schedFilterStatus !== "all") params.set("status", schedFilterStatus);
  if (schedFilterDate) params.set("date", schedFilterDate);
  const rows = await api(`/api/automation/schedules?${params.toString()}`);

  const toneFor = (st) => (st === "published" ? "ok" : st === "failed" || st === "uncertain" || st === "cancelled" ? "err" : "warn");

  $("#autoScheduleTableBody").innerHTML = rows.length
    ? rows
        .map((s) => `<tr>
          <td><b>${esc(s.slot_date)}</b><br><small class="muted">${esc(s.slot_time_ist)} IST</small></td>
          <td><b>${esc(s.content_title)}</b><br><small class="muted">${esc(s.product_name)}</small></td>
          <td>${statusPill(s.ig_status, toneFor(s.ig_status))}${s.ig_media_id ? `<br><small class="muted">${esc(s.ig_media_id)}</small>` : ""}${s.ig_error ? `<br><small style="color:var(--err-ink)">${esc(s.ig_error)}</small>` : ""}</td>
          <td>${statusPill(s.fb_status, toneFor(s.fb_status))}${s.fb_post_id ? `<br><small class="muted">${esc(s.fb_post_id)}</small>` : ""}${s.fb_error ? `<br><small style="color:var(--err-ink)">${esc(s.fb_error)}</small>` : ""}</td>
          <td>${statusPill(s.overall_status, toneFor(s.overall_status))}<br><small class="muted">Retries: ${s.retry_count}/${s.max_retries}</small></td>
          <td>
            <div class="actions">
              ${s.overall_status !== "published" && s.overall_status !== "cancelled" ? `<button class="small approve" type="button" onclick="retryScheduledPost(${s.id})">▶ Execute / Retry</button>` : ""}
              ${s.overall_status === "scheduled" && overviewCache?.settings?.test_mode ? `<button class="small" type="button" onclick="simulatePartialFailure(${s.id})">Test FB Fail</button>` : ""}
              ${s.overall_status !== "published" && s.overall_status !== "cancelled" ? `<button class="small reject" type="button" onclick="cancelScheduledPost(${s.id})">Cancel</button>` : ""}
            </div>
          </td>
        </tr>`)
        .join("")
    : `<tr><td colspan="6" class="muted">No scheduled posts matching the current filter.</td></tr>`;
}

window.retryScheduledPost = async (id) => {
  try {
    const res = await api(`/api/automation/schedules/${id}/retry`, { method: "POST", body: JSON.stringify({}) });
    toast(res.message);
    await loadAllAutomationSections();
  } catch (err) {
    toast(err.message);
  }
};

window.simulatePartialFailure = async (id) => {
  try {
    await api(`/api/automation/schedules/${id}/retry`, {
      method: "POST",
      body: JSON.stringify({ simulate_fb_fail: true }),
    });
    toast("Simulated IG success + FB failure for retry testing.");
    await loadAllAutomationSections();
  } catch (err) {
    toast(err.message);
  }
};

window.cancelScheduledPost = async (id) => {
  try {
    await api(`/api/automation/schedules/${id}/cancel`, { method: "POST", body: JSON.stringify({}) });
    toast("Scheduled post cancelled.");
    await loadAllAutomationSections();
  } catch (err) {
    toast(err.message);
  }
};

$("#autoScheduleForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const d = Object.fromEntries(new FormData(e.target));
  try {
    const res = await api("/api/automation/schedules", {
      method: "POST",
      body: JSON.stringify({
        generated_content_id: Number(d.generated_content_id),
        slot_date: d.slot_date || undefined,
        slot_time_ist: d.slot_time_ist || undefined,
        allow_past_for_immediate: true,
      }),
    });
    toast(res.message);
    await loadAllAutomationSections();
  } catch (err) {
    toast(err.message);
  }
});

$("#scheduleStatusFilters").addEventListener("click", async (e) => {
  const btn = e.target.closest("[data-sched-status]");
  if (!btn) return;
  schedFilterStatus = btn.dataset.schedStatus;
  $$("#scheduleStatusFilters .filter").forEach((b) => b.classList.toggle("active", b === btn));
  await loadAutomationSchedules();
});

$("#calendarFilterDate").addEventListener("change", async (e) => {
  schedFilterDate = e.target.value;
  await loadAutomationSchedules();
});

// ---------------------------------------------------------------------------
// Social Media Connections
// ---------------------------------------------------------------------------

async function loadSocialAccounts() {
  const data = await api("/api/social/accounts");
  if (data.readiness) renderReadinessHints(data.readiness);
  const rows = data.accounts || [];
  $("#socialAccountsList").innerHTML = rows.length
    ? rows
        .map((a) => `<div class="item">
          <div>
            <h3>${esc(a.platform.toUpperCase())} · ${esc(a.account_name)}</h3>
            <p>ID: ${esc(a.account_id)}${a.username ? ` · ${esc(a.username)}` : ""} · Scopes: ${esc(a.scopes || "—")} · Expires: ${esc(a.token_expires_at || (a.test_mode_only ? "Sandbox" : "Pending OAuth"))}</p>
            ${a.last_error ? `<p style="color:${a.connection_status === "pending_oauth" ? "var(--warn-ink)" : "var(--err-ink)"}">${esc(a.last_error)}</p>` : ""}
          </div>
          <div class="actions">
            ${statusPill(a.test_mode_only ? "Sandbox" : a.connection_status, a.connection_status === "connected" ? "ok" : a.connection_status === "pending_oauth" ? "warn" : "err")}
            <button class="small" type="button" onclick="verifySocial(${a.id})">Verify</button>
            <button class="small reject" type="button" onclick="disconnectSocial(${a.id})">Disconnect</button>
          </div>
        </div>`)
        .join("")
    : '<p class="muted">No social accounts connected yet. Connect Instagram or Facebook above.</p>';
}

$("#fbTargetForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const d = Object.fromEntries(new FormData(e.target));
  try {
    const res = await api("/api/social/facebook/target", {
      method: "POST",
      body: JSON.stringify(d),
    });
    toast(res.message);
    e.target.reset();
    await loadAllAutomationSections();
  } catch (err) {
    toast(err.message);
  }
});

$("#fbTokenForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const d = Object.fromEntries(new FormData(e.target));
  try {
    const res = await api("/api/social/facebook/authorize-token", {
      method: "POST",
      body: JSON.stringify(d),
    });
    toast(res.message);
    e.target.reset();
    await loadAllAutomationSections();
  } catch (err) {
    toast(err.message);
  }
});

window.connectSandbox = async (platform) => {
  const label = platform === "instagram" ? "Trendora IG Sandbox" : "Trendora FB Page Sandbox";
  try {
    await api("/api/social/sandbox", {
      method: "POST",
      body: JSON.stringify({ platform, account_name: label }),
    });
    toast(`${platform} sandbox account connected.`);
    await loadAllAutomationSections();
  } catch (err) {
    toast(err.message);
  }
};

window.verifySocial = async (id) => {
  try {
    const res = await api(`/api/social/accounts/${id}/verify`, { method: "POST", body: JSON.stringify({}) });
    toast(res.ok ? "Connection verified." : `Verification failed: ${res.error}`);
    await loadSocialAccounts();
  } catch (err) {
    toast(err.message);
  }
};

window.disconnectSocial = async (id) => {
  try {
    await api(`/api/social/accounts/${id}/disconnect`, { method: "POST", body: JSON.stringify({}) });
    toast("Account disconnected.");
    await loadAllAutomationSections();
  } catch (err) {
    toast(err.message);
  }
};

// ---------------------------------------------------------------------------
// Analytics & Publishing Logs
// ---------------------------------------------------------------------------

async function loadAnalytics() {
  const an = await api("/api/automation/analytics");
  $("#anProducts").textContent = an.total_products;
  $("#anApprovedProducts").textContent = `${an.approved_products} approved`;
  $("#anGenerated").textContent = an.total_generated;
  $("#anValidGenerated").textContent = `${an.valid_generated} valid`;
  $("#anSuccessRate").textContent = `${an.overall.success_rate}%`;
  $("#anFailureRate").textContent = `${an.overall.failure_rate}%`;

  const igTotal = Math.max(1, an.instagram.published + an.instagram.failed);
  const fbTotal = Math.max(1, an.facebook.published + an.facebook.failed);
  $("#platformChartBox").innerHTML = `
    <div class="bar-row">
      <div class="bar-label"><span>Instagram</span><span>${an.instagram.published} published / ${an.instagram.failed} failed</span></div>
      <div class="bar-track"><div class="bar-ok" style="width:${(an.instagram.published / igTotal) * 100}%"></div><div class="bar-fail" style="width:${(an.instagram.failed / igTotal) * 100}%"></div></div>
    </div>
    <div class="bar-row">
      <div class="bar-label"><span>Facebook</span><span>${an.facebook.published} published / ${an.facebook.failed} failed</span></div>
      <div class="bar-track"><div class="bar-ok" style="width:${(an.facebook.published / fbTotal) * 100}%"></div><div class="bar-fail" style="width:${(an.facebook.failed / fbTotal) * 100}%"></div></div>
    </div>
  `;

  $("#productClicksTableBody").innerHTML = an.product_clicks.length
    ? an.product_clicks
        .map((c) => `<tr>
          <td>${esc(c.name)}</td>
          <td>${c.published_posts}</td>
          <td><b>${c.click_count}</b></td>
          <td>${c.short_code ? `<a href="/go/${esc(c.short_code)}" target="_blank">/go/${esc(c.short_code)}</a>` : "—"}</td>
        </tr>`)
        .join("")
    : '<tr><td colspan="4" class="muted">No products tracked yet.</td></tr>';

  $("#publishingLogsTableBody").innerHTML = an.recent_logs.length
    ? an.recent_logs
        .map((l) => `<tr>
          <td><small>${esc(l.executed_at)}</small></td>
          <td>${esc(l.product_name)}<br><small class="muted">${esc(l.slot_date)} ${esc(l.slot_time_ist)} IST</small></td>
          <td>${esc(l.platform)}</td>
          <td>${esc(l.mode)}</td>
          <td>${statusPill(l.status, l.status === "success" ? "ok" : "err")}</td>
          <td><small>${esc(l.external_post_id || l.error_message || l.response_excerpt || "—")}</small></td>
        </tr>`)
        .join("")
    : '<tr><td colspan="6" class="muted">No publishing attempts recorded yet.</td></tr>';
}

// ---------------------------------------------------------------------------
// Legacy Creator Studio Handlers (Preserved)
// ---------------------------------------------------------------------------

async function loadLegacyContent() {
  const rows = await api("/api/content");
  $("#contentList").innerHTML = rows.length
    ? rows
        .map((c) => `<div class="item"><div><h3>${esc(c.title)}</h3><p>${esc(c.platform)} · ${esc(c.content_type)} · ${esc(c.product_name || "General topic")}</p><span class="status">${esc(c.status)}</span></div><div class="actions">${c.status === "draft" ? `<button class="small approve" onclick="decision(${c.id},'approved')">Approve</button><button class="small reject" onclick="decision(${c.id},'rejected')">Reject</button>` : `<button class="small" onclick="viewDraft(${c.id})">View draft</button>`}</div></div>`)
        .join("")
    : '<p class="muted">No drafts yet. Create one in the content studio.</p>';
  const approved = rows.filter((c) => c.status === "approved");
  $("#approvedSelect").innerHTML = '<option value="">Choose approved content</option>' +
    approved.map((c) => `<option value="${c.id}">${esc(c.title)}</option>`).join("");
}

window.decision = async (id, dec) => {
  try {
    await api(`/api/content/${id}/decision`, {
      method: "POST",
      body: JSON.stringify({ decision: dec, note: "Reviewed in Trendora dashboard" }),
    });
    toast("Content " + dec);
    await loadLegacyContent();
  } catch (e) {
    toast(e.message);
  }
};

window.viewDraft = async (id) => {
  const rows = await api("/api/content");
  const c = rows.find((x) => x.id === id);
  if (c) {
    const box = $("#draftResult");
    box.textContent = c.body;
    box.classList.remove("hidden");
    box.scrollIntoView({ behavior: "smooth" });
  }
};

async function loadLegacySchedules() {
  const rows = await api("/api/schedules");
  $("#scheduleList").innerHTML = rows.length
    ? rows.map((s) => `<div class="item"><div><h3>${esc(s.title)}</h3><p>${esc(s.channel)} · ${esc(s.publish_at)}</p></div><span class="status">${esc(s.status)}</span></div>`).join("")
    : '<p class="muted">No planned posts yet.</p>';
}

$("#productForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const d = Object.fromEntries(new FormData(e.target));
  try {
    await api("/api/products", { method: "POST", body: JSON.stringify(d) });
    e.target.reset();
    toast("Product saved");
    await loadAllAutomationSections();
  } catch (err) {
    toast(err.message);
  }
});

$("#contentForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const d = Object.fromEntries(new FormData(e.target));
  try {
    const result = await api("/api/content/generate", { method: "POST", body: JSON.stringify(d) });
    $("#draftResult").textContent = result.body;
    $("#draftResult").classList.remove("hidden");
    e.target.reset();
    toast("Draft created — review it");
    await loadLegacyContent();
  } catch (err) {
    toast(err.message);
  }
});

$("#scheduleForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const d = Object.fromEntries(new FormData(e.target));
  try {
    const result = await api("/api/schedules", { method: "POST", body: JSON.stringify(d) });
    toast(result.message);
    e.target.reset();
    await loadLegacySchedules();
  } catch (err) {
    toast(err.message);
  }
});

// ---------------------------------------------------------------------------
// Bootstrap
// ---------------------------------------------------------------------------

async function loadAllAutomationSections() {
  const results = await Promise.allSettled([
    loadAutomationOverview(),
    loadAutomationProducts(),
    loadAiContent(),
    loadAutomationSchedules(),
    loadSocialAccounts(),
    loadAnalytics(),
  ]);
  const failed = results.find((r) => r.status === "rejected");
  if (failed) toast(failed.reason?.message || "Some dashboard sections failed to load.");
}

async function loadAllDashboardData() {
  await Promise.allSettled([
    loadAllAutomationSections(),
    loadLegacyContent(),
    loadLegacySchedules(),
  ]);
}

(async () => {
  applySavedTheme();
  updateIstClock();
  setInterval(updateIstClock, 30000);

  const params = new URLSearchParams(window.location.search);
  if (params.get("oauth_success")) toast(params.get("oauth_success"));
  if (params.get("oauth_error")) toast("OAuth error: " + params.get("oauth_error"));

  try {
    authState = await api("/api/auth/session");
    if (!authState.authenticated) {
      window.location.href = "/login";
      return;
    }
    renderAuthUI();
    await loadAllDashboardData();
  } catch (err) {
    toast(err.message);
  }
})();
