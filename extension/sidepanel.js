// Gramtics Chrome Extension Side Panel logic

(() => {
  const $ = (id) => document.getElementById(id);
  const DEFAULT_API_BASE = "http://127.0.0.1:8000";

  let activeUrl = "";
  let activeTitle = "";
  let currentApiBase = DEFAULT_API_BASE;

  const esc = (s) =>
    String(s || "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  function formatPlatformLabel(p) {
    const map = {
      all: "All Platforms",
      meta: "Meta Ads",
      google: "Google Ads",
      tiktok: "TikTok Ads",
      linkedin: "LinkedIn Ads",
      amazon: "Amazon Ads",
      x: "X Ads",
      snapchat: "Snapchat Ads",
      pinterest: "Pinterest Ads",
      reddit: "Reddit Ads",
      microsoft: "Microsoft Ads",
    };
    return map[p] || "All Platforms";
  }

  function setError(msg) {
    const box = $("errorBox");
    if (!msg) {
      box.hidden = true;
      box.textContent = "";
    } else {
      box.hidden = false;
      box.textContent = msg;
    }
  }

  async function loadSettings() {
    const res = await chrome.storage.local.get(["gramtics_api_base", "gramtics_api_key", "gramtics_vertical"]);
    currentApiBase = (res.gramtics_api_base || DEFAULT_API_BASE).trim().replace(/\/+$/, "");
    $("apiBaseInput").value = currentApiBase;
    $("apiKeyInput").value = res.gramtics_api_key || "";
    $("verticalInput").value = res.gramtics_vertical || "health_claims";
    $("openReviewLink").href = `${currentApiBase}/ui/reviewlens.html`;
  }

  async function getActiveTabContext() {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab || !tab.id) return null;
    activeUrl = tab.url || "";
    activeTitle = tab.title || "";
    try {
      return await chrome.tabs.sendMessage(tab.id, { type: "GRAMTICS_GET_CONTEXT" });
    } catch (_) {
      return { platform: "all", url: activeUrl, title: activeTitle, selection: "", adFields: "", pageSnippet: "" };
    }
  }

  async function syncPlatformFromTab() {
    const ctx = await getActiveTabContext();
    if (!ctx) return;
    const p = ctx.platform || "all";
    $("detectedBadge").textContent = formatPlatformLabel(p);
    if ($("platformSelect").querySelector(`option[value="${p}"]`)) {
      $("platformSelect").value = p;
    }
  }

  function renderResult(data) {
    const section = $("resultsSection");
    section.hidden = false;
    $("escalateMsg").hidden = true;

    const status = (data.compliance_status || "COMPLIANT").toUpperCase();
    const isBad = /NON_COMPLIANT|REJECT/.test(status);
    const isWarn = /REVIEW|BORDERLINE/.test(status);

    const badge = $("statusBadge");
    badge.className = "badge " + (isBad ? "bad" : isWarn ? "warn" : "ok");
    badge.textContent = isBad ? "High Risk" : isWarn ? "Review Needed" : "Compliant";

    $("resMeta").textContent = `Risk ${Math.round(data.risk_score || 0)}/100 · ${data.latency_ms || 0} ms · ${(data.platform || "all").toUpperCase()}`;

    const violations = data.violations || [];
    const list = $("findingsList");
    if (!violations.length) {
      list.innerHTML = `
        <div class="finding">
          <div class="finding-title">No policy violations matched</div>
          <div class="finding-fix">Checked ${data.packs_evaluated || 54} deterministic compliance packs.</div>
        </div>
      `;
    } else {
      list.innerHTML = violations
        .slice(0, 8)
        .map((v) => {
          const title = (v.canonical_id || v.rule_id || "Policy finding").replace(/[._]/g, " ");
          const clause = (v.clause_ids && v.clause_ids[0]) || v.rule_id || "";
          const hit = v.matched_text || v.matched_term || "";
          const fix =
            v.qualifier_classes && v.qualifier_classes.length
              ? `Add a clear disclosure (${v.qualifier_classes.join(", ").replace(/_/g, " ")}).`
              : "Remove or substantiate this claim before publishing.";
          return `
            <div class="finding">
              <div class="finding-head">
                <span class="finding-title">${esc(title)}</span>
                <span class="finding-clause">${esc(clause)}</span>
              </div>
              ${hit ? `<div class="finding-hit">Triggered by: “${esc(hit)}”</div>` : ""}
              <div class="finding-fix">${esc(fix)}</div>
            </div>
          `;
        })
        .join("");
    }

    const rwBox = $("rewriteBox");
    const rw = data.suggested_rewrite;
    if (rw && violations.length && rw.rewritten_text) {
      rwBox.hidden = false;
      rwBox.innerHTML = `
        <div class="rewrite-head">
          <strong>Suggested Compliant Rewrite</strong>
          <button type="button" class="copy-btn" id="copyRwBtn">Copy</button>
        </div>
        <div class="rewrite-text">${esc(rw.rewritten_text)}</div>
        ${rw.recommended_disclosure ? `<div class="rewrite-disc"><strong>Disclosure:</strong> ${esc(rw.recommended_disclosure)}</div>` : ""}
      `;
      const copyBtn = $("copyRwBtn");
      if (copyBtn) {
        copyBtn.onclick = () => {
          const full = rw.recommended_disclosure
            ? `${rw.rewritten_text}\n\n${rw.recommended_disclosure}`
            : rw.rewritten_text;
          navigator.clipboard && navigator.clipboard.writeText(full);
          copyBtn.textContent = "Copied ✓";
          setTimeout(() => { copyBtn.textContent = "Copy"; }, 1400);
        };
      }
    } else {
      rwBox.hidden = true;
    }

    const vBox = $("viralityBox");
    if (data.virality_index) {
      const v = data.virality_index;
      vBox.hidden = false;
      const tip = (v.suggestions && v.suggestions[0]) || "Advisory creative score only.";
      vBox.innerHTML = `<strong>Virality Read: ${esc((v.band || "moderate").toUpperCase())} (${v.virality_index}/100)</strong><br/>${esc(tip)}`;
    } else {
      vBox.hidden = true;
    }
  }

  async function runCheck() {
    const text = $("adText").value.trim();
    if (!text) {
      setError("Paste ad copy or click 'Scan Ad / Page' first.");
      return;
    }
    setError("");
    const btn = $("runCheckBtn");
    btn.disabled = true;
    btn.textContent = "Checking…";

    const platform = $("platformSelect").value || "all";
    const includeVirality = $("includeVirality").checked;

    chrome.runtime.sendMessage(
      {
        type: "GRAMTICS_INSTANT_CHECK",
        text,
        platform,
        sourceUrl: activeUrl,
        includeVirality,
      },
      (resp) => {
        btn.disabled = false;
        btn.textContent = "Check Ad";
        if (chrome.runtime.lastError || !resp || !resp.ok) {
          const msg = (resp && resp.error) || (chrome.runtime.lastError && chrome.runtime.lastError.message) || "Failed to reach Gramtics API.";
          setError(`${msg} — check your API URL in settings (⚙).`);
          return;
        }
        if (resp.apiBase) {
          currentApiBase = resp.apiBase;
          $("openReviewLink").href = `${currentApiBase}/ui/reviewlens.html`;
        }
        renderResult(resp.data);
      }
    );
  }

  // Event wiring
  $("settingsToggle").addEventListener("click", () => {
    $("settingsPanel").hidden = !$("settingsPanel").hidden;
  });

  $("saveSettingsBtn").addEventListener("click", async () => {
    const apiBase = $("apiBaseInput").value.trim().replace(/\/+$/, "") || DEFAULT_API_BASE;
    const apiKey = $("apiKeyInput").value.trim();
    const vertical = $("verticalInput").value || "health_claims";
    await chrome.storage.local.set({
      gramtics_api_base: apiBase,
      gramtics_api_key: apiKey,
      gramtics_vertical: vertical,
    });
    currentApiBase = apiBase;
    $("openReviewLink").href = `${currentApiBase}/ui/reviewlens.html`;
    $("connStatus").textContent = "Saved";
  });

  $("testConnBtn").addEventListener("click", () => {
    const apiBase = $("apiBaseInput").value.trim().replace(/\/+$/, "") || DEFAULT_API_BASE;
    $("connStatus").textContent = "Testing…";
    chrome.runtime.sendMessage({ type: "GRAMTICS_HEALTH_CHECK", apiBase }, (resp) => {
      if (resp && resp.ok) {
        $("connStatus").textContent = "Connected ✓";
      } else {
        $("connStatus").textContent = `Failed (${(resp && resp.error) || "offline"})`;
      }
    });
  });

  $("scanDraftBtn").addEventListener("click", async () => {
    setError("");
    const ctx = await getActiveTabContext();
    if (!ctx) {
      setError("Could not inspect the active tab.");
      return;
    }
    const p = ctx.platform || "all";
    $("detectedBadge").textContent = formatPlatformLabel(p);
    if ($("platformSelect").querySelector(`option[value="${p}"]`)) $("platformSelect").value = p;
    const extracted = (ctx.adFields || ctx.selection || ctx.pageSnippet || "").trim();
    if (!extracted) {
      setError("No ad copy or readable page text found on this tab.");
      return;
    }
    $("adText").value = extracted;
    runCheck();
  });

  $("scanSelBtn").addEventListener("click", async () => {
    setError("");
    const ctx = await getActiveTabContext();
    if (!ctx || !ctx.selection) {
      setError("Highlight some text on the page first, then click Check Selection.");
      return;
    }
    $("adText").value = ctx.selection;
    runCheck();
  });

  $("runCheckBtn").addEventListener("click", runCheck);

  $("escalateBtn").addEventListener("click", () => {
    const text = $("adText").value.trim();
    if (!text) return;
    const btn = $("escalateBtn");
    btn.disabled = true;
    btn.textContent = "Sending…";

    chrome.runtime.sendMessage(
      {
        type: "GRAMTICS_ESCALATE_REVIEW",
        text,
        platform: $("platformSelect").value || "all",
        sourceUrl: activeUrl,
        pageTitle: activeTitle,
      },
      (resp) => {
        btn.disabled = false;
        btn.textContent = "Send to ReviewLens";
        if (!resp || !resp.ok) {
          setError(`Escalation failed: ${(resp && resp.error) || "unknown error"}`);
          return;
        }
        const msg = $("escalateMsg");
        msg.hidden = false;
        msg.textContent = `Submitted to ReviewLens (Asset ${(resp.data && resp.data.asset_id || "").slice(0, 8)}…).`;
      }
    );
  });

  async function consumePendingCheck() {
    const res = await chrome.storage.local.get("gramtics_pending_check");
    const pending = res.gramtics_pending_check;
    if (!pending || !pending.text) return;
    await chrome.storage.local.remove("gramtics_pending_check");
    activeUrl = pending.url || activeUrl;
    if (pending.platform && $("platformSelect").querySelector(`option[value="${pending.platform}"]`)) {
      $("platformSelect").value = pending.platform;
      $("detectedBadge").textContent = formatPlatformLabel(pending.platform);
    }
    $("adText").value = pending.text;
    runCheck();
  }

  chrome.runtime.onMessage.addListener((msg) => {
    if (msg && msg.type === "GRAMTICS_PENDING_UPDATED") {
      consumePendingCheck();
    }
  });

  (async () => {
    await loadSettings();
    await syncPlatformFromTab();
    await consumePendingCheck();
  })();
})();
