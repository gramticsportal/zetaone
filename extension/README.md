# Gramtics Chrome Extension (Manifest V3)

Run instant ad compliance checks right inside **Meta Ads Manager**, **Google Ads**, **TikTok Ads Manager**, **LinkedIn Campaign Manager**, or any landing page — powered by the Gramtics / ZataOne deterministic engine.

## Features
- **Auto-detected platform scope:** Automatically sets `X-Platform` (`meta`, `google`, `tiktok`, `linkedin`, `amazon`, `x`, etc.) from the active tab URL.
- **Instant inline checks:** Calls `POST /api/v1/check/instant` (<20 ms deterministic check) on selected text, active ad-copy form fields, or landing page copy.
- **Right-click context menu:** Highlight any claim on any webpage → **Check ad copy with Gramtics**.
- **1-click ReviewLens escalation:** Submits flagged creatives to `POST /api/v1/assets` with page URL lineage so compliance leads can review and approve in ReviewLens.

## Load in Chrome (Local / Dev)

1. Start the Gramtics API locally (or have your Cloud Run URL ready):
   ```bash
   uvicorn zataone.main:app --reload --port 8000
   ```
2. Open Chrome and navigate to `chrome://extensions`.
3. Enable **Developer mode** (top right).
4. Click **Load unpacked** and select this `extension/` folder.
5. Pin **Gramtics** to your toolbar and click it to open the side panel.
6. Click the gear icon (**⚙**) to verify your API URL (`http://127.0.0.1:8000` by default, or your Cloud Run URL) and optional `X-API-Key`.

## CORS Note
The FastAPI server in `src/zataone/main.py` allows `chrome-extension://<id>` origins by default (`CORS_ALLOW_CHROME_EXTENSION=true`). For tighter production lockdown, set `CORS_ORIGIN_REGEX=^chrome-extension://<your-published-extension-id>$`.
