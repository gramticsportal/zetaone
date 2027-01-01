// Gramtics MV3 background service worker

const DEFAULT_API_BASE = "http://127.0.0.1:8000";

chrome.runtime.onInstalled.addListener(() => {
  if (chrome.sidePanel && chrome.sidePanel.setPanelBehavior) {
    chrome.sidePanel.setPanelBehavior({ openPanelOnActionClick: true }).catch(() => {});
  }

  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({
      id: "gramtics-check-selection",
      title: "Check ad copy with Gramtics",
      contexts: ["selection"],
    });
  });
});

function detectPlatformFromUrl(rawUrl) {
  try {
    const u = new URL(rawUrl || "");
    const host = u.hostname.toLowerCase();
    const path = u.pathname.toLowerCase();
    if (host.includes("facebook.com") || host.includes("instagram.com") || host.includes("meta.com")) return "meta";
    if (host.includes("ads.google.com") || host.includes("adstransparency.google.com")) return "google";
    if (host.includes("tiktok.com")) return "tiktok";
    if (host.includes("linkedin.com") && path.includes("campaign")) return "linkedin";
    if (host.includes("advertising.amazon.com")) return "amazon";
    if (host.includes("ads.x.com") || host.includes("ads.twitter.com")) return "x";
    if (host.includes("ads.snapchat.com")) return "snapchat";
    if (host.includes("ads.pinterest.com")) return "pinterest";
    if (host.includes("ads.reddit.com")) return "reddit";
    if (host.includes("ads.microsoft.com")) return "microsoft";
  } catch (_) {}
  return "all";
}

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  if (info.menuItemId !== "gramtics-check-selection") return;
  const pending = {
    text: (info.selectionText || "").trim(),
    url: (tab && tab.url) || "",
    platform: detectPlatformFromUrl(tab && tab.url),
    ts: Date.now(),
  };
  await chrome.storage.local.set({ gramtics_pending_check: pending });
  if (tab && tab.id && chrome.sidePanel && chrome.sidePanel.open) {
    try {
      await chrome.sidePanel.open({ tabId: tab.id });
    } catch (_) {}
  }
  chrome.runtime.sendMessage({ type: "GRAMTICS_PENDING_UPDATED", payload: pending }).catch(() => {});
});

async function getConfig() {
  const res = await chrome.storage.local.get(["gramtics_api_base", "gramtics_api_key", "gramtics_vertical"]);
  return {
    apiBase: (res.gramtics_api_base || DEFAULT_API_BASE).trim().replace(/\/+$/, ""),
    apiKey: (res.gramtics_api_key || "").trim(),
    vertical: (res.gramtics_vertical || "health_claims").trim(),
  };
}

function authHeaders(apiKey, platform) {
  const headers = { "Content-Type": "application/json" };
  if (apiKey) headers["X-API-Key"] = apiKey;
  if (platform) headers["X-Platform"] = platform;
  return headers;
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || !msg.type) return false;

  if (msg.type === "GRAMTICS_INSTANT_CHECK") {
    (async () => {
      try {
        const cfg = await getConfig();
        const resp = await fetch(`${cfg.apiBase}/api/v1/check/instant`, {
          method: "POST",
          headers: authHeaders(cfg.apiKey, msg.platform || "all"),
          body: JSON.stringify({
            text: msg.text,
            platform: msg.platform || "all",
            vertical: msg.vertical || cfg.vertical || "health_claims",
            jurisdiction: msg.jurisdiction || "US",
            source_url: msg.sourceUrl || null,
            include_virality: !!msg.includeVirality,
          }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          sendResponse({ ok: false, error: data.detail || `HTTP ${resp.status}`, status: resp.status });
          return;
        }
        sendResponse({ ok: true, data, apiBase: cfg.apiBase });
      } catch (err) {
        sendResponse({ ok: false, error: err && err.message ? err.message : "Network error" });
      }
    })();
    return true;
  }

  if (msg.type === "GRAMTICS_ESCALATE_REVIEW") {
    (async () => {
      try {
        const cfg = await getConfig();
        const resp = await fetch(`${cfg.apiBase}/api/v1/assets`, {
          method: "POST",
          headers: authHeaders(cfg.apiKey, msg.platform || "all"),
          body: JSON.stringify({
            content: msg.text,
            type: "text",
            external_ref: (msg.sourceUrl || "chrome-extension").slice(0, 255),
            metadata: {
              source: "gramtics_chrome_extension",
              platform: msg.platform || "all",
              page_url: msg.sourceUrl || null,
              page_title: msg.pageTitle || null,
            },
          }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          sendResponse({ ok: false, error: data.detail || `HTTP ${resp.status}` });
          return;
        }
        sendResponse({ ok: true, data, apiBase: cfg.apiBase });
      } catch (err) {
        sendResponse({ ok: false, error: err && err.message ? err.message : "Network error" });
      }
    })();
    return true;
  }

  if (msg.type === "GRAMTICS_HEALTH_CHECK") {
    (async () => {
      try {
        const base = (msg.apiBase || DEFAULT_API_BASE).trim().replace(/\/+$/, "");
        const resp = await fetch(`${base}/health`);
        const data = await resp.json().catch(() => ({}));
        sendResponse({ ok: resp.ok, data });
      } catch (err) {
        sendResponse({ ok: false, error: err && err.message ? err.message : "Unreachable" });
      }
    })();
    return true;
  }

  return false;
});
