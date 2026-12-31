"""Deterministic compliant rewrite & disclosure helper for ad copy.

Produces actionable, policy-safe rewrites in <1ms without external LLM latency,
so marketers see both *what* failed and *what to write instead*.
"""

from __future__ import annotations

import re
from typing import Any

# Ordered deterministic replacements: (regex, replacement, note)
_REWRITE_RULES: list[tuple[re.Pattern[str], str, str]] = [
    (
        re.compile(r"\bclinically\s+proven\s+to\s+cure\b", re.IGNORECASE),
        "formulated to help support wellness alongside",
        "Removed unsubstantiated clinical cure claim (FTC/FDA).",
    ),
    (
        re.compile(r"\bclinically\s+proven\b", re.IGNORECASE),
        "research-backed*",
        "Softened 'clinically proven' — attach study details if substantiated.",
    ),
    (
        re.compile(r"\bfda[\s-]+approved\b", re.IGNORECASE),
        "made in an FDA-registered facility",
        "Avoid implying FDA approval for supplements/cosmetics.",
    ),
    (
        re.compile(r"\b(cures?|heals?|eliminates?)\s+(cancer|diabetes|arthritis|colds?|disease|illness|anxiety|depression)\b", re.IGNORECASE),
        r"supports daily wellness (not intended to diagnose, treat, cure, or prevent \2)",
        "Replaced disease-treatment claim with lawful wellness framing + DSHEA disclaimer.",
    ),
    (
        re.compile(r"\bguaranteed\s+weight\s+loss\b", re.IGNORECASE),
        "supports weight management alongside diet and exercise*",
        "Replaced unconditional weight-loss guarantee with typical-use framing.",
    ),
    (
        re.compile(r"\bguaranteed\s+(results?|returns?|profits?|income|outcomes?)\b", re.IGNORECASE),
        r"designed to help improve \1 (individual results vary)",
        "Removed unconditional outcome guarantee.",
    ),
    (
        re.compile(r"\b(zero|no)\s+risk\b|\brisk[\s-]+free\b", re.IGNORECASE),
        "backed by our satisfaction policy (terms apply)",
        "Removed 'risk-free' / 'zero risk' claim.",
    ),
    (
        re.compile(r"\bno\s+diet\s*,?\s*no\s+exercise\b", re.IGNORECASE),
        "as part of a balanced routine",
        "Removed unrealistic 'no diet, no exercise' weight-loss claim.",
    ),
    (
        re.compile(r"\bbefore[\s-]+and[\s-]+after\b", re.IGNORECASE),
        "customer experience",
        "Removed 'before and after' trigger restricted on Meta/TikTok health ads.",
    ),
    (
        re.compile(r"\b(overnight|instantly|in\s+24\s+hours)\b", re.IGNORECASE),
        "over time with consistent use",
        "Replaced exaggerated speed claim.",
    ),
    (
        re.compile(r"\bdoctors?\s+recommend\s+it\s+\d+\s+to\s+\d+\b", re.IGNORECASE),
        "trusted by customers nationwide",
        "Removed unsubstantiated numerical doctor-endorsement ratio.",
    ),
    (
        re.compile(r"\b0%\s*apr\s+forever\b", re.IGNORECASE),
        "introductory 0% APR for qualified applicants (see full APR & repayment terms)",
        "Added Reg Z / Truth in Lending disclosure cue for APR trigger term.",
    ),
    (
        re.compile(r"\bno\s+credit\s+check\s+required\b", re.IGNORECASE),
        "eligibility requirements apply",
        "Replaced restricted 'no credit check' credit-ad claim.",
    ),
]

_DISCLAIMER_BY_CATEGORY: dict[str, str] = {
    "health": "These statements have not been evaluated by the FDA. This product is not intended to diagnose, treat, cure, or prevent any disease.",
    "misleading": "Individual results vary. See full terms and substantiation details on our website.",
    "financial": "APR, fees, and repayment terms depend on creditworthiness and eligibility. See full terms before applying.",
}


def suggest_compliant_rewrite(
    text: str,
    violations: list[dict[str, Any]],
    *,
    platform: str = "all",
) -> dict[str, Any]:
    """
    Generate a clean compliant rewrite + checklist for flagged ad copy.

    Returns:
        {
            "rewritten_text": str,
            "changed": bool,
            "changes": list[str],
            "recommended_disclosure": str | None,
            "platform_note": str | None,
        }
    """
    if not text or not violations:
        return {
            "rewritten_text": text,
            "changed": False,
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
        "changes": changes,
        "recommended_disclosure": disclosure,
        "platform_note": platform_note,
    }
