"""Instagram-bio fallback for personalization.

When a lead has no reel transcript on disk, we still want a grounded opening
line instead of a generic one. Two sources, both produced manually/offline so
NO scrapers fire from here:

  - leads/profile_bios*.json : {handle: {biography, ...}} - raw IG bios used
    as grounding context for the personalize LLM call.
  - leads/bio_openings.json  : {email: {opening, observation, leak_hint}} -
    finished openings from a previous run, reused as a free cache so we never
    re-spend tokens on a lead already done.

Both are optional; everything degrades gracefully to "" / None when missing.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

MAX_BIO_CHARS = 600


def _leads_dir(cfg) -> Path:
    root = Path(cfg.raw.get("leads", {}).get("bios_dir", "leads"))
    if not root.is_absolute():
        root = cfg.root / root
    return root


def handle_from_lead(lead) -> str:
    """Extract a bare Instagram handle (lowercase, no @) from a lead's
    instagram field. Handles full URLs, @handles, or bare handles."""
    raw = (lead.get("instagram") or "").strip()
    if not raw:
        return ""
    # strip URL chrome
    m = re.search(r"instagram\.com/([^/?#\s]+)", raw, re.IGNORECASE)
    if m:
        raw = m.group(1)
    raw = raw.lstrip("@").strip().rstrip("/")
    return raw.lower()


@lru_cache(maxsize=8)
def _load_json(path_str: str):
    p = Path(path_str)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _all_bios(cfg) -> dict:
    """Merge every leads/profile_bios*.json into one {handle_lower: biography}."""
    merged = {}
    for fp in sorted(_leads_dir(cfg).glob("profile_bios*.json")):
        data = _load_json(str(fp))
        if isinstance(data, dict):
            for handle, rec in data.items():
                bio = ""
                if isinstance(rec, dict):
                    bio = rec.get("biography") or rec.get("bio") or ""
                elif isinstance(rec, str):
                    bio = rec
                if bio:
                    merged[handle.strip().lower()] = bio
    return merged


def load_bio(cfg, lead) -> str:
    """Return the lead's IG biography text (trimmed) if we have it on disk."""
    handle = handle_from_lead(lead)
    if not handle:
        return ""
    bio = _all_bios(cfg).get(handle, "")
    return " ".join(bio.split())[:MAX_BIO_CHARS] if bio else ""


def load_bio_opening(cfg, lead) -> dict | None:
    """Return a previously-computed {opening, observation, leak_hint} for this
    lead from bio_openings.json, matched by any of the lead's emails. None if
    not present."""
    data = _load_json(str(_leads_dir(cfg) / "bio_openings.json"))
    if not isinstance(data, dict) or not data:
        return None
    candidates = []
    if lead.get("email"):
        candidates.append(lead["email"].lower())
    for em in (lead.get("all_emails") or []):
        candidates.append(str(em).lower())
    for key in candidates:
        rec = data.get(key)
        if isinstance(rec, dict) and rec.get("opening"):
            return {
                "opening": str(rec.get("opening", "")).strip(),
                "observation": str(rec.get("observation", "")).strip(),
                "leak_hint": str(rec.get("leak_hint", "")).strip(),
            }
    return None
