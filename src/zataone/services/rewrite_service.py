"""Deterministic suggested edits for flagged ad copy.

We know nothing about the advertiser's product, so an edit must never state a new fact
about it. Each rule either deletes the risky wording or leaves a [bracketed prompt] for
the advertiser to fill in with something true. The result is a draft, not a clearance.
"""

from __future__ import annotations

import re
from typing import Any

_BENEFIT = "[state a benefit you can substantiate]"
_AILMENT = r"(?:cancer|diabetes|arthritis|colds?|disease|illness|anxiety|depression)"

# Ordered replacements: (regex, replacement, note). Replacement is "" or a [prompt].
_REWRITE_RULES: list[tuple[re.Pattern[str], str, str]] = [
    (
        re.compile(rf"\b(?:clinically\s+proven\s+to\s+)?(?:cures?|heals?|eliminates?)\s+{_AILMENT}\b", re.IGNORECASE),
        _BENEFIT,
        "Removed a disease-treatment claim (FTC/FDA).",
    ),
    (
        re.compile(r"\bclinically\s+proven\s+to\s+cure\b", re.IGNORECASE),
        _BENEFIT,
        "Removed an unsubstantiated clinical cure claim (FTC/FDA).",
    ),
    (
        re.compile(r"\bclinically\s+proven\b", re.IGNORECASE),
        "",
        "Removed 'clinically proven'. Restore it only with a cited study that supports it.",
    ),
    (
        re.compile(r"\bfda[\s-]+approved\b", re.IGNORECASE),
        "",
        "Removed 'FDA approved'. Restore it only if the FDA approved this product for this use.",
    ),
    (
        re.compile(r"\bguaranteed\s+(?=(?:weight\s+loss|results?|returns?|profits?|income|outcomes?)\b)", re.IGNORECASE),
        "",
        "Removed an unconditional guarantee.",
    ),
    (
        re.compile(r"\brisk[\s-]+free\b", re.IGNORECASE),
        "",
        "Removed 'risk-free'.",
    ),
    (
        re.compile(r"\b(?:zero|no)\s+risk\b", re.IGNORECASE),
        "[describe the actual risks]",
        "Replaced a no-risk claim with a prompt.",
    ),
    (
        re.compile(r"\bno\s+diet\s*,?\s*no\s+exercise\b", re.IGNORECASE),
        "",
        "Removed 'no diet, no exercise'.",
    ),
    (
        re.compile(r"\bbefore[\s-]+and[\s-]+after\b", re.IGNORECASE),
        "",
        "Removed 'before and after', which Meta and TikTok restrict in health ads.",
    ),
    (
        re.compile(r"\b(?:overnight|instantly|in\s+24\s+hours)\b", re.IGNORECASE),
        "",
        "Removed an exaggerated speed claim.",
    ),
    (
        re.compile(r"\bdoctors?\s+recommend\s+it\s+\d+\s+to\s+\d+\b", re.IGNORECASE),
        "[cite the survey behind this endorsement]",
        "Replaced an unsupported doctor-endorsement ratio with a prompt.",
    ),
    (
        re.compile(r"\b0%\s*apr\s+forever\b", re.IGNORECASE),
        "[state the actual APR, promotional period and terms]",
        "Replaced an APR claim that triggers Reg Z disclosures.",
    ),
    (
        re.compile(r"\bno\s+credit\s+check\s+required\b", re.IGNORECASE),
        "[state your actual eligibility requirements]",
        "Replaced a restricted 'no credit check' claim.",
    ),
]

_DISCLAIMER_BY_CATEGORY: dict[str, str] = {
    "health": "These statements have not been evaluated by the FDA. This product is not intended to diagnose, treat, cure, or prevent any disease.",
    "misleading": "Individual results vary.",
    "financial": "See full terms, including rates, fees and repayment, before applying.",
}

_REVIEW_NOTE = (
    "Draft only. Fill in any [brackets], confirm every statement is true for your product, "
    "then check the new copy again."
)


def _tidy(text: str, *, capitalize: bool) -> str:
    """Repair spacing and stranded punctuation left behind by deletions."""
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\s*[—–-]\s*(?=[.!?]|$)", "", text)
    text = re.sub(r",\s*(?=[.!?]|$)", "", text)
    text = re.sub(r"^[\s,.;:!?—–-]+", "", text).strip()
    return text[:1].upper() + text[1:] if capitalize else text


def suggest_compliant_rewrite(
    text: str,
    violations: list[dict[str, Any]],
    *,
    platform: str = "all",
) -> dict[str, Any]:
    """
    Draft an edit + checklist for flagged ad copy. Not a statement that the result complies.

    Returns:
        {
            "rewritten_text": str,
            "changed": bool,
            "needs_input": bool,  # text contains [bracketed prompts]
            "review_note": str | None,
            "changes": list[str],
            "recommended_disclosure": str | None,
            "platform_note": str | None,
        }
    """
    if not text or not violations:
        return {
            "rewritten_text": text,
            "changed": False,
            "needs_input": False,
            "review_note": None,
            "changes": [],
            "recommended_disclosure": None,
            "platform_note": None,
        }

    rewritten = text.strip()
    changes: list[str] = []

    for pattern, repl, note in _REWRITE_RULES:
        new_text, count = pattern.subn(repl, rewritten)
        if count > 0 and new_text != rewritten:
            rewritten = new_text
            if note not in changes:
                changes.append(note)

    if changes:
        rewritten = _tidy(rewritten, capitalize=text.strip()[:1].isupper())

    # Determine highest-priority disclosure from matched violation categories
    cats = [
        str(v.get("category_id") or (v.get("evidence_data") or {}).get("category_id") or "").lower()
        for v in violations
    ]
    disclosure: str | None = None
    for cat in ("health", "financial", "misleading"):
        if cat in cats:
            disclosure = _DISCLAIMER_BY_CATEGORY[cat]
            break

    # If none of the targeted phrases matched verbatim, still guide cleanly
    if not changes:
        matched_terms = [
            str(v.get("matched_text") or v.get("matched_term") or "").strip()
            for v in violations
            if v.get("matched_text") or v.get("matched_term")
        ]
        if matched_terms:
            changes.append(
                f"Remove or substantiate flagged phrasing ({', '.join(dict.fromkeys(matched_terms[:3]))})."
            )
        if disclosure:
            changes.append("Append the required qualifying disclosure clearly and conspicuously.")

    platform_note: str | None = None
    p = (platform or "all").lower()
    if p == "meta":
        platform_note = "Meta Ads strictly rejects personal-attribute questions ('Are you struggling with...?') and before/after health claims."
    elif p == "google":
        platform_note = "Google Ads requires LegitScript/healthcare certification for restricted medical or pharmacy claims."
    elif p == "tiktok":
        platform_note = "TikTok Ads prohibits exaggerated weight-loss promises and unverified medical claims."

    return {
        "rewritten_text": rewritten,
        "changed": rewritten != text.strip(),
        "needs_input": any(r and r in rewritten for _, r, _ in _REWRITE_RULES),
        "review_note": _REVIEW_NOTE,
        "changes": changes,
        "recommended_disclosure": disclosure,
        "platform_note": platform_note,
    }
