// Gramtics content script — lightweight on-demand page & ad-manager extractor

(() => {
  function detectPlatform() {
    const host = (window.location.hostname || "").toLowerCase();
    const path = (window.location.pathname || "").toLowerCase();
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
    return "all";
  }

  function extractEditableCopy() {
    const seen = new Set();
    const chunks = [];
    const nodes = document.querySelectorAll(
      'textarea, [contenteditable="true"], input[type="text"], input:not([type])'
    );
    for (const el of nodes) {
      const style = window.getComputedStyle(el);
      if (style.display === "none" || style.visibility === "hidden") continue;
      const raw = (el.value !== undefined ? el.value : el.innerText || "").trim();
      if (raw.length >= 12 && raw.length <= 4000 && !seen.has(raw)) {
        seen.add(raw);
        chunks.push(raw);
      }
      if (chunks.length >= 8) break;
    }
    return chunks.join("\n\n");
  }

  function extractLandingPageCopy() {
    const parts = [];
    const seen = new Set();
    const selectors = ["h1", "h2", "h3", "p", "li"];
    for (const el of document.querySelectorAll(selectors.join(","))) {
      if (el.closest("nav, footer, script, style, noscript")) continue;
      const txt = (el.innerText || "").replace(/\s+/g, " ").trim();
      if (txt.length >= 18 && txt.length <= 600 && !seen.has(txt)) {
        seen.add(txt);
        parts.push(txt);
      }
      if (parts.join("\n").length > 3500) break;
    }
    return parts.join("\n").slice(0, 4000);
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (!msg || msg.type !== "GRAMTICS_GET_CONTEXT") return false;
    const selection = (window.getSelection ? window.getSelection().toString() : "").trim();
    const adFields = extractEditableCopy();
    const pageSnippet = extractLandingPageCopy();
    sendResponse({
      platform: detectPlatform(),
      url: window.location.href,
      title: document.title || "",
      selection,
      adFields,
      pageSnippet,
    });
    return true;
  });
})();
