const state = {
  uploadedPayload: null,
  lastScan: null,
  disputes: [],
};

const el = (id) => document.getElementById(id);

function fmtUsd(v) {
  const n = Number(v || 0);
  const sign = n < 0 ? "-" : "";
  return `${sign}$${Math.abs(n).toFixed(2)}`;
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function showAlert(msg) {
  const banner = el("alertBanner");
  if (!msg) {
    banner.classList.add("hidden");
    banner.textContent = "";
    return;
  }
  banner.textContent = msg;
  banner.classList.remove("hidden");
}

function showUmaAlert(msg) {
  const banner = el("umaAlert");
  if (!msg) {
    banner.classList.add("hidden");
    banner.textContent = "";
    return;
  }
  banner.textContent = msg;
  banner.classList.remove("hidden");
}

// ── Navigation Tabs ──────────────────────────────────────────────────────────
function switchTab(target) {
  document.querySelectorAll(".tab-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === target);
  });
  document.querySelectorAll(".tab-panel").forEach((panel) => {
    panel.classList.toggle("hidden", panel.id !== `tab-${target}`);
  });
  if (target === "disputes" && !state.disputes.length) loadDisputes();
  if (target === "fills") loadFillLogs();
  if (target === "pricing") loadSeatStatus();
}

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
});

const umaUpgradeBtn = el("umaUpgradeBtn");
if (umaUpgradeBtn) {
  umaUpgradeBtn.addEventListener("click", () => {
    switchTab("pricing");
    const input = el("shieldEmailInput");
    if (input) input.focus();
  });
}

// ── Tab 1: Free UMA Trap Checker ─────────────────────────────────────────────
async function runUmaAudit(payload) {
  showUmaAlert(null);
  const apiKey = el("umaApiKeyInput").value.trim();
  const headers = { "Content-Type": "application/json" };
  if (apiKey) headers["Authorization"] = `Bearer ${apiKey}`;

  try {
    const res = await fetch("/api/v1/uma-check", {
      method: "POST",
      headers,
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) {
      if (res.status === 429) {
        const banner = el("umaAlert");
        banner.innerHTML = `${escapeHtml(data.detail || "Free daily limit reached.")} <button id="rateLimitUpgradeBtn" class="btn btn-primary btn-sm" style="margin-left:10px;">Claim Founding Shield ($24/mo) &rarr;</button>`;
        banner.classList.remove("hidden");
        const upgradeBtn = el("rateLimitUpgradeBtn");
        if (upgradeBtn) {
          upgradeBtn.addEventListener("click", () => {
            switchTab("pricing");
            if (el("shieldEmailInput")) el("shieldEmailInput").focus();
          });
        }
        return;
      }
      showUmaAlert(data.detail || "UMA rule audit failed.");
      return;
    }
    renderUmaResult(data);
  } catch (err) {
    showUmaAlert(`Network error: ${err.message}`);
  }
}

function renderUmaResult(data) {
  el("umaResultCard").classList.remove("hidden");
  el("umaResultTitle").textContent = data.question;
  el("umaPlainSummary").textContent = data.plain_english_summary;

  const badge = el("umaRiskBadge");
  badge.className = `badge badge-${data.resolution_risk}`;
  badge.textContent = `${data.resolution_risk} RISK (${data.risk_score}/100)`;

  el("umaResultMeta").innerHTML = `
    <span class="meta-tag mono">Mode: ${escapeHtml(data.auditor_mode)}</span>
    <span class="meta-tag mono">${data.cached ? "Cache Hit ($0 LLM)" : "Fresh Scan"}</span>
  `;

  const list = el("umaQuotesList");
  if (!data.quoted_evidence || !data.quoted_evidence.length) {
    list.innerHTML = `<div class="empty-state">No conflicting settlement clauses or void triggers found.</div>`;
    return;
  }
  list.innerHTML = data.quoted_evidence
    .map(
      (q) => `
      <div class="quote-card">
        <div class="badges">
          <span class="badge badge-type">${escapeHtml(q.rule_category)}</span>
        </div>
        <p style="margin:8px 0 4px; font-size:0.88rem;">${escapeHtml(q.plain_english_summary)}</p>
        <div class="quote-cols">
          <div class="quote-box diff-a mono">
            <span class="quote-label">Primary Market Clause</span>
            ${escapeHtml(q.market_a_quote || "—")}
          </div>
          <div class="quote-box diff-b mono">
            <span class="quote-label">Conflicting Sibling / Void Clause</span>
            ${escapeHtml(q.market_b_quote || "Single-market wording trap")}
          </div>
        </div>
      </div>`
    )
    .join("");
}

el("checkUmaBtn").addEventListener("click", () => {
  const val = el("umaUrlInput").value.trim();
  if (!val) {
    showUmaAlert("Paste a Polymarket URL or event slug, or click 'Load Live Trap Example'.");
    return;
  }
  runUmaAudit({ url_or_slug: val, use_llm: true });
});

el("loadTrapExampleBtn").addEventListener("click", () => {
  runUmaAudit({
    market: {
      id: "demo-btc-coinbase-intraday",
      question: "Will Bitcoin touch $150,000 before Jan 1?",
      resolution_source: "Coinbase BTC-USD spot feed",
      description:
        "Resolves Yes if Coinbase BTC-USD 1-minute candle touches $150,000 intraday. Resolves 50/50 if feed halts at UMA's sole discretion.",
    },
    siblings: [
      {
        id: "demo-btc-binance-close",
        question: "Will Bitcoin close above $150,000 on Dec 31?",
        resolution_source: "Binance BTC/USDT 00:00 UTC daily close",
        description: "Resolves Yes based strictly on Binance BTC/USDT 00:00 UTC daily close price.",
      },
    ],
    use_llm: false,
  });
});

// ── Tab 2: Dispute Archive ───────────────────────────────────────────────────
async function loadDisputes() {
  try {
    const res = await fetch("/api/v1/disputes");
    const data = await res.json();
    state.disputes = data.disputes || [];
    renderDisputes("all");
  } catch (err) {
    console.error("Failed to load dispute archive", err);
  }
}

function renderDisputes(cat) {
  const items = cat === "all" ? state.disputes : state.disputes.filter((d) => d.category === cat);
  const wrap = el("disputesList");
  if (!items.length) {
    wrap.innerHTML = `<div class="empty-state">No dispute cases in this category.</div>`;
    return;
  }
  wrap.innerHTML = items
    .map(
      (d) => `
      <div class="opp-card risk-${escapeHtml(d.resolution_risk)}">
        <div class="opp-top">
          <div class="opp-title">${escapeHtml(d.title)}</div>
          <div class="badges">
            <span class="badge badge-type">${escapeHtml(d.category)}</span>
            <span class="badge badge-type">${escapeHtml(d.rule_category)}</span>
            <span class="badge badge-${escapeHtml(d.resolution_risk)}">${escapeHtml(d.resolution_risk)} RISK</span>
          </div>
        </div>
        <p style="margin:0 0 8px; font-size:0.88rem;">${escapeHtml(d.plain_english_summary)}</p>
        <div class="quote-cols">
          <div class="quote-box diff-a mono"><span class="quote-label">Clause A</span>${escapeHtml(d.market_a_quote)}</div>
          <div class="quote-box diff-b mono"><span class="quote-label">Clause B</span>${escapeHtml(d.market_b_quote || "Single-market clause")}</div>
        </div>
        <div class="risk-note" style="margin-top:8px;"><strong>Takeaway:</strong> ${escapeHtml(d.lesson)}</div>
      </div>`
    )
    .join("");
}

el("disputeCatFilter").addEventListener("change", (e) => renderDisputes(e.target.value));

// ── Tab 3: Fill-Survival Logs ────────────────────────────────────────────────
async function loadFillLogs() {
  try {
    const res = await fetch("/api/v1/fill-logs");
    const data = await res.json();
    el("fillTotal").textContent = data.total_logged ?? 0;
    el("fill15s").textContent = `${data.survived_15s_pct ?? 0}%`;
    el("fill30s").textContent = `${data.survived_30s_pct ?? 0}%`;
    el("fillAvgDepth").textContent = fmtUsd(data.avg_t0_fillable_usdc || 0);

    const wrap = el("fillsTableWrap");
    if (!data.recent || !data.recent.length) {
      wrap.innerHTML = `<div class="empty-state">No live post-alert CLOB depth snapshots logged yet.</div>`;
      return;
    }
    wrap.innerHTML = `
      <table class="legs-table mono">
        <thead>
          <tr><th>Cluster</th><th>Detected (UTC)</th><th>t=0 Profit</th><th>t=0 Depth</th><th>t=15s Depth</th><th>t=30s Depth</th><th>Status</th></tr>
        </thead>
        <tbody>
          ${data.recent
            .map(
              (r) => `
              <tr>
                <td>${escapeHtml(r.cluster_label)}</td>
                <td>${escapeHtml(r.detected_at)}</td>
                <td>${fmtUsd(r.t0_profit_usdc)}</td>
                <td>${fmtUsd(r.t0_fillable_usdc)}</td>
                <td>${r.t15_fillable_usdc != null ? fmtUsd(r.t15_fillable_usdc) : "—"}</td>
                <td>${r.t30_fillable_usdc != null ? fmtUsd(r.t30_fillable_usdc) : "—"}</td>
                <td><span class="badge badge-${r.status === "SURVIVED_30S" ? "LOW" : r.status === "SURVIVED_15S" ? "MEDIUM" : "HIGH"}">${escapeHtml(r.status)}</span></td>
              </tr>`
            )
            .join("")}
        </tbody>
      </table>`;
  } catch (err) {
    console.error("Failed to load fill logs", err);
  }
}

el("refreshFillsBtn").addEventListener("click", loadFillLogs);

// ── Tab 4: Seats, Checkout & Waitlist ────────────────────────────────────────
async function loadSeatStatus() {
  try {
    const res = await fetch("/api/v1/seats");
    const s = await res.json();
    el("seatPill").textContent = `Quant Seats: ${s.quant_remaining} / ${s.quant_cap} left`;
    el("quantCapBadge").textContent = `${s.quant_remaining} / ${s.quant_cap} Seats Left`;
  } catch (err) {
    console.error("Seat check failed", err);
  }
}

async function startCheckout(tier, emailInputId) {
  const email = el(emailInputId).value.trim();
  const msg = el("billingMsg");
  if (!email || !email.includes("@")) {
    msg.textContent = "Enter a valid email address first.";
    return;
  }
  msg.textContent = "Preparing Stripe Checkout...";
  try {
    const res = await fetch("/api/billing/checkout", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        email,
        tier,
        founding: true,
        success_url: `${window.location.origin}/?checkout=success&session_id={CHECKOUT_SESSION_ID}`,
        cancel_url: `${window.location.origin}/?checkout=canceled`,
      }),
    });
    const data = await res.json();
    if (res.status === 409) {
      await fetch("/api/v1/waitlist", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email, tier }),
      });
      msg.textContent = `${data.detail} Added ${email} to priority waitlist.`;
      return;
    }
    if (!res.ok) {
      msg.textContent = data.detail || "Checkout error.";
      return;
    }
    if (data.checkout_url) {
      window.location.href = data.checkout_url;
    } else {
      msg.textContent = data.message || "Stripe env keys not yet set on this local instance.";
    }
  } catch (err) {
    msg.textContent = `Network error: ${err.message}`;
  }
}

el("buyShieldBtn").addEventListener("click", () => startCheckout("shield", "shieldEmailInput"));
el("buyQuantBtn").addEventListener("click", () => startCheckout("quant", "quantEmailInput"));
el("portalBtn").addEventListener("click", async () => {
  const email = (el("quantEmailInput").value || el("shieldEmailInput").value).trim();
  const msg = el("billingMsg");
  if (!email) {
    msg.textContent = "Enter your subscriber email in either field above to open Stripe Customer Portal.";
    return;
  }
  const res = await fetch("/api/billing/portal", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      email,
      return_url: `${window.location.origin}/`,
    }),
  });
  const data = await res.json();
  if (res.ok && data.portal_url) {
    window.location.href = data.portal_url;
  } else {
    msg.textContent = data.detail || data.message || "Customer portal unavailable.";
  }
});

// ── Tab 5: Existing Polytope Lab Scanner & Paper Trader ──────────────────────
async function initSnapshots() {
  try {
    const res = await fetch("/api/snapshots");
    const data = await res.json();
    const sel = el("snapshotSelect");
    if (data.snapshots && data.snapshots.length) {
      sel.innerHTML = data.snapshots
        .map((s) => `<option value="${s}">${s}</option>`)
        .join("");
    }
  } catch (err) {
    console.error("Failed to list snapshots", err);
  }
}

el("sourceSelect").addEventListener("change", (e) => {
  const v = e.target.value;
  el("snapshotGroup").classList.toggle("hidden", v !== "snapshot");
  el("uploadGroup").classList.toggle("hidden", v !== "upload");
});

el("jsonUpload").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  try {
    const txt = await file.text();
    state.uploadedPayload = JSON.parse(txt);
    showAlert(null);
  } catch (err) {
    showAlert(`Invalid JSON file: ${err.message}`);
  }
});

async function runScan() {
  const btn = el("scanBtn");
  btn.disabled = true;
  btn.textContent = "Solving Polytope...";
  showAlert(null);

  const source = el("sourceSelect").value;
  const body = {
    source,
    snapshot_name: el("snapshotSelect").value,
    payload: source === "upload" ? state.uploadedPayload : null,
    execution_mode: el("modeSelect").value,
    use_llm: el("llmToggle").checked,
    budget_usdc: Number(el("budgetInput").value || 250),
    min_roi_pct: 0.1,
  };

  try {
    const res = await fetch("/api/scan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok) {
      showAlert(data.detail || "Scan failed");
      return;
    }
    state.lastScan = data;
    renderScan(data);
  } catch (err) {
    showAlert(`Network error: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "Run Polytope Scan";
  }
}

function renderScan(data) {
  const s = data.summary;
  el("kpiMarkets").textContent = `${s.markets_scanned} / ${s.clusters_analyzed}`;
  el("kpiConstraints").textContent = s.constraints_extracted;
  el("kpiArbs").textContent = s.executable_opportunities;
  el("kpiProfit").textContent = fmtUsd(s.total_locked_profit_usdc);
  el("kpiBlocked").textContent = s.high_risk_traps_blocked;
  el("llmStatusTag").textContent = `LLM: ${s.llm_status}`;

  const oppList = el("opportunitiesList");
  if (!data.opportunities.length) {
    oppList.innerHTML = `<div class="empty-state">No clusters found.</div>`;
  } else {
    oppList.innerHTML = data.opportunities.map((opp, idx) => renderOppCard(opp, idx)).join("");
    data.opportunities.forEach((opp, idx) => {
      const btn = document.getElementById(`exec-btn-${idx}`);
      if (btn) btn.addEventListener("click", () => executePaperTrade(opp, false));
      const simTrapBtn = document.getElementById(`trap-btn-${idx}`);
      if (simTrapBtn) simTrapBtn.addEventListener("click", () => executePaperTrade(opp, true));
    });
  }

  const cList = el("constraintsList");
  if (!data.constraints.length) {
    cList.innerHTML = `<div class="empty-state">No constraints extracted.</div>`;
  } else {
    cList.innerHTML = data.constraints
      .map(
        (c) => `
      <div class="const-item">
        <div class="badges" style="margin-bottom:4px;">
          <span class="badge badge-type">${c.constraint_type}</span>
          <span class="badge badge-${c.resolution_risk}">${c.resolution_risk} RISK</span>
          <span class="meta-tag">${c.source}</span>
        </div>
        <div>${c.rationale}</div>
      </div>`
      )
      .join("");
  }
}

function renderOppCard(opp, idx) {
  const isProfitable = opp.guaranteed_profit > 0;
  const cls = opp.blocked_from_auto_exec ? "blocked risk-HIGH" : isProfitable ? "profitable" : "";

  const legsHtml = opp.legs.length
    ? `
      <table class="legs-table">
        <thead>
          <tr><th>Market</th><th>Side</th><th>Shares</th><th>VWAP</th><th>Fee</th><th>Fair p*</th><th>Mkt Mid</th></tr>
        </thead>
        <tbody>
          ${opp.legs
            .map(
              (l) => `
            <tr>
              <td>${l.market_id}</td>
              <td><strong>${l.side}</strong></td>
              <td>${l.shares.toFixed(2)}</td>
              <td>$${l.vwap_price.toFixed(4)}</td>
              <td>$${l.fee_paid.toFixed(2)}</td>
              <td>${l.fair_probability != null ? (l.fair_probability * 100).toFixed(1) + "%" : "-"}</td>
              <td>${l.market_mid != null ? (l.market_mid * 100).toFixed(1) + "%" : "-"}</td>
            </tr>`
            )
            .join("")}
        </tbody>
      </table>`
    : `<div class="risk-note">Market prices sit within the arbitrage-free marginal polytope (no positive-EV trade after fees).</div>`;

  let actionBtn = "";
  if (isProfitable && !opp.blocked_from_auto_exec) {
    actionBtn = `<button id="exec-btn-${idx}" class="btn btn-success btn-sm">Execute Paper Trade</button>`;
  } else if (opp.blocked_from_auto_exec) {
    actionBtn = `
      <button class="btn btn-danger btn-sm" disabled>Blocked (HIGH Risk)</button>
      <button id="trap-btn-${idx}" class="btn btn-ghost btn-sm">Simulate Trap Anyway</button>
    `;
  }

  return `
    <div class="opp-card ${cls}">
      <div class="opp-top">
        <div class="opp-title">${opp.title}</div>
        <div class="badges">
          <span class="badge badge-type">${opp.arb_type}</span>
          <span class="badge badge-${opp.resolution_risk}">${opp.resolution_risk} RISK</span>
        </div>
      </div>

      <div class="metrics-row">
        <div class="metric-item"><span>Total Cost (incl. fees)</span><strong>${fmtUsd(opp.total_cost)}</strong></div>
        <div class="metric-item"><span>Min Guaranteed Payout</span><strong>${fmtUsd(opp.guaranteed_min_payout)}</strong></div>
        <div class="metric-item"><span>Locked Profit / ROI</span><strong class="${isProfitable ? "accent-green" : ""}">${fmtUsd(opp.guaranteed_profit)} (${opp.guaranteed_roi_pct.toFixed(2)}%)</strong></div>
        <div class="metric-item"><span>Bregman KL Divergence</span><strong>${opp.kl_divergence_to_polytope.toFixed(5)}</strong></div>
      </div>

      <div class="risk-note ${opp.resolution_risk === "HIGH" ? "high" : ""}">
        <strong>Rule Audit:</strong> ${opp.risk_notes}
      </div>

      ${legsHtml}

      <div class="opp-footer">
        <span class="proof-text">
          Verification: <strong>${opp.verification.method}</strong>
          (${opp.verification.num_markets} markets, ${opp.verification.cutting_plane_iterations} cutting-plane iters)
        </span>
        <div class="pos-actions">${actionBtn}</div>
      </div>
    </div>`;
}

async function refreshPortfolio() {
  try {
    const res = await fetch("/api/paper/portfolio");
    const pf = await res.json();
    el("kpiEquity").textContent = fmtUsd(pf.total_equity_usdc);

    el("portfolioStats").innerHTML = `
      <div class="stat-box"><span>Available Cash</span><strong>${fmtUsd(pf.cash_usdc)}</strong></div>
      <div class="stat-box"><span>Locked Capital</span><strong>${fmtUsd(pf.locked_cost_usdc)}</strong></div>
      <div class="stat-box"><span>Realized P&amp;L</span><strong class="${pf.realized_pnl_usdc >= 0 ? "accent-green" : "accent-red"}">${fmtUsd(pf.realized_pnl_usdc)}</strong></div>
      <div class="stat-box"><span>Total Positions</span><strong>${pf.positions.length}</strong></div>
    `;

    const pList = el("positionsList");
    if (!pf.positions.length) {
      pList.innerHTML = `<div class="empty-state">No paper positions yet.</div>`;
      return;
    }

    pList.innerHTML = pf.positions
      .map(
        (p) => `
      <div class="pos-item">
        <div style="display:flex; justify-content:space-between; gap:8px;">
          <strong>${p.title}</strong>
          <span class="badge badge-${p.status === "OPEN" ? "MEDIUM" : (p.realized_pnl >= 0 ? "LOW" : "HIGH")}">${p.status}</span>
        </div>
        <div style="color:var(--muted); margin-top:4px;">
          Cost: ${fmtUsd(p.total_cost)} &bull; Min Payout: ${fmtUsd(p.expected_min_payout)}
          ${p.status === "SETTLED" ? ` &bull; Realized P&amp;L: <strong class="${p.realized_pnl >= 0 ? "accent-green" : "accent-red"}">${fmtUsd(p.realized_pnl)}</strong>` : ""}
        </div>
        ${
          p.status === "OPEN"
            ? `<div class="pos-actions">
                <button class="btn btn-success btn-sm" onclick="settlePaper('${p.position_id}', 'worst_case')">Settle (Worst-Case)</button>
                <button class="btn btn-ghost btn-sm" onclick="settlePaper('${p.position_id}', 'best_case')">Settle (Best-Case)</button>
                ${
                  p.resolution_risk === "HIGH"
                    ? `<button class="btn btn-danger btn-sm" onclick="settlePaper('${p.position_id}', 'adversarial_mismatch')">Simulate Oracle Trap</button>`
                    : ""
                }
               </div>`
            : ""
        }
      </div>`
      )
      .join("");
  } catch (err) {
    console.error("Portfolio load error", err);
  }
}

async function executePaperTrade(opportunity, allowHighRisk) {
  showAlert(null);
  const res = await fetch("/api/paper/execute", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ opportunity, allow_high_risk: allowHighRisk }),
  });
  const data = await res.json();
  if (!res.ok) {
    showAlert(data.detail || "Execution failed");
    return;
  }
  await refreshPortfolio();
}

window.settlePaper = async function (positionId, mode) {
  showAlert(null);
  const res = await fetch("/api/paper/settle", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ position_id: positionId, mode }),
  });
  const data = await res.json();
  if (!res.ok) {
    showAlert(data.detail || "Settlement failed");
    return;
  }
  await refreshPortfolio();
};

el("resetPaperBtn").addEventListener("click", async () => {
  await fetch("/api/paper/reset", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ starting_cash: 10000 }),
  });
  await refreshPortfolio();
});

el("scanBtn").addEventListener("click", runScan);

initSnapshots();
refreshPortfolio();
loadSeatStatus();

async function handleCheckoutReturn() {
  const params = new URLSearchParams(window.location.search);
  const status = params.get("checkout");
  const sessionId = params.get("session_id");
  const banner = el("checkoutBanner");
  if (!banner || !status) return;

  if (status === "canceled") {
    banner.innerHTML = `
      <div class="panel-header">
        <strong>Checkout Canceled</strong>
        <button id="dismissCheckoutBtn" class="btn btn-ghost btn-sm">Dismiss</button>
      </div>
      <p class="hero-sub">No card was charged. Founding 25 cohort pricing remains open in the Pricing tab.</p>
    `;
    banner.classList.remove("hidden");
    el("dismissCheckoutBtn").addEventListener("click", () => banner.classList.add("hidden"));
    window.history.replaceState({}, "", "/");
    return;
  }

  if (status === "success" && sessionId) {
    window.history.replaceState({}, "", "/?checkout=complete");
    banner.innerHTML = `<div class="hero-sub">Verifying your Stripe payment and provisioning your API key...</div>`;
    banner.classList.remove("hidden");
    try {
      const res = await fetch("/api/billing/claim-key", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: sessionId }),
      });
      const data = await res.json();
      if (!res.ok) {
        banner.innerHTML = `
          <div class="panel-header">
            <strong>Key Provisioning Notice</strong>
            <button id="dismissCheckoutBtn" class="btn btn-ghost btn-sm">Dismiss</button>
          </div>
          <p class="hero-sub">${escapeHtml(data.detail || "Unable to reveal key automatically.")}</p>
        `;
        el("dismissCheckoutBtn").addEventListener("click", () => banner.classList.add("hidden"));
        return;
      }
      el("umaApiKeyInput").value = data.api_key;
      banner.innerHTML = `
        <div class="panel-header">
          <div>
            <h2>Welcome to PolyEdge ${escapeHtml(String(data.tier || "").toUpperCase())}${data.founding ? " (Founding 25)" : ""}</h2>
            <p class="hero-sub">Save this API key now — for security, it is shown only once. Auto-filled into your Rule-Trap Checker above.</p>
          </div>
          <span class="badge badge-LOW">Active</span>
        </div>
        <div class="checker-form" style="margin-top:10px;">
          <input id="claimedKeyDisplay" type="text" readonly class="mono" value="${escapeHtml(data.api_key)}" />
          <button id="copyClaimedKeyBtn" class="btn btn-success">Copy API Key</button>
          <button id="dismissCheckoutBtn" class="btn btn-ghost btn-sm">Dismiss</button>
        </div>
      `;
      el("copyClaimedKeyBtn").addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(data.api_key);
          el("copyClaimedKeyBtn").textContent = "Copied!";
        } catch {
          el("claimedKeyDisplay").select();
        }
      });
      el("dismissCheckoutBtn").addEventListener("click", () => banner.classList.add("hidden"));
      loadSeatStatus();
    } catch (err) {
      banner.innerHTML = `<p class="hero-sub">Network error claiming API key: ${escapeHtml(err.message)}</p>`;
    }
  }
}

handleCheckoutReturn();
