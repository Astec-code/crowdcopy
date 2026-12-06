"""Uses Apify's instagram-scraper to auto-discover the latest reel URL per lead.

Replaces the manual 'copy reel URL from IG profile' step. ONE Apify actor run
processes every lead in a single call (batched in `directUrls`), then we
group results by profile and pick the most recent reel for each lead.

Cost (approx, May 2026): $0.001 actor start + $0.0027 per result. With
resultsLimit=3 per profile, ~$0.008/lead. 50 leads = ~$0.40.

After this step, run `python -m crowdcopy transcribe` to grab audio +
local whisper transcript. Then `python -m crowdcopy draft` produces emails
grounded in real reel content.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from .leads import load_leads
from .util import ensure_dir


# Profile URL patterns we accept in the lead CSV
_PROFILE_RE = re.compile(
    r"https?://(?:www\.)?instagram\.com/([^/?#]+)(?:/(?:reels?|tagged|saved))?/?(?:\?[^#]*)?$",
    re.IGNORECASE,
)
# Direct reel URL - if a lead already has one, no scraping needed
_REEL_RE = re.compile(
    r"https?://(?:www\.)?instagram\.com/reel/([A-Za-z0-9_\-]+)",
    re.IGNORECASE,
)


def _normalize_profile(url: str) -> str | None:
    """Reduce a profile-ish URL to https://www.instagram.com/<handle>/."""
    if not url:
        return None
    m = _PROFILE_RE.match(url.strip())
    if not m:
        return None
    handle = m.group(1).strip("/")
    if not handle or handle.lower() in {"reel", "reels", "p", "tv", "stories"}:
        return None
    return f"https://www.instagram.com/{handle}/"


def _lead_ig_urls(lead) -> list[str]:
    """A lead's IG field can be a single URL or comma-separated URLs."""
    raw = (lead.get("instagram") or "").strip()
    if not raw:
        return []
    return [u.strip() for u in raw.split(",") if u.strip()]


def _key_for(lead) -> str:
    """The key used in reel_urls.txt and to slug transcript filenames."""
    return lead.get("email") or lead.get("name") or ""


def _pick_reel(items: list[dict]) -> str | None:
    """From a list of IG post items, return the URL of the best candidate reel.
    Strong preference for /reel/ URLs (more likely to have speech) over /p/ video
    posts (often music-only). Only fall back to /p/ videos if no reels exist."""
    reel_candidates = []
    p_video_candidates = []
    for it in items:
        url = it.get("url") or ""
        is_reel_url = "/reel/" in url
        is_clip = (it.get("productType") or "").lower() == "clips"
        is_video = (it.get("type") or "").lower() == "video" and (
            it.get("videoUrl") or it.get("videoDuration"))
        if is_reel_url or is_clip:
            reel_candidates.append(it)
        elif is_video:
            p_video_candidates.append(it)

    pool = reel_candidates if reel_candidates else p_video_candidates
    if not pool:
        return None
    pool.sort(key=lambda x: x.get("timestamp") or "", reverse=True)
    top = pool[0]
    url = top.get("url") or ""
    m = _REEL_RE.match(url)
    if m:
        return f"https://www.instagram.com/reel/{m.group(1)}/"
    return url or None


def discover_reels(cfg, limit: int | None = None, priority: str | None = None,
                   results_per_profile: int = 3, force: bool = False) -> dict:
    """Pull the latest reel URL for each lead and append to reel_urls.txt.

    Args:
        cfg: Config
        limit: cap how many leads to process (None = all)
        priority: only leads with this priority (e.g. 'High')
        results_per_profile: how many recent posts to fetch per profile (cost knob)
        force: re-discover even if a reel URL already exists in the sidecar

    Returns a report dict.
    """
    from .apify_tokens import run_actor

    leads = load_leads(cfg.leads_csv())
    if priority:
        leads = [ld for ld in leads if ld["priority"].lower() == priority.lower()]

    # Existing sidecar - skip leads we already have unless --force
    sidecar = Path(cfg.raw.get("transcribe", {}).get(
        "reel_urls_path", "leads/reel_urls.txt"))
    if not sidecar.is_absolute():
        sidecar = cfg.root / sidecar
    ensure_dir(sidecar.parent)
    existing_keys = set()
    if sidecar.exists():
        for raw in sidecar.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line and not line.startswith("#") and "|" in line:
                existing_keys.add(line.split("|", 1)[0].strip())

    # Build the work plan: profile URLs to scrape, plus any direct reel URLs
    # already present in the lead CSV (no scrape needed for those).
    pending_profiles: dict[str, str] = {}  # profile_url -> lead_key
    direct_reels: dict[str, str] = {}      # lead_key -> reel_url

    for ld in leads:
        key = _key_for(ld)
        if not key:
            continue
        if key in existing_keys and not force:
            continue
        for url in _lead_ig_urls(ld):
            # if the lead already has a direct reel URL, just keep it
            mr = _REEL_RE.search(url)
            if mr:
                direct_reels[key] = f"https://www.instagram.com/reel/{mr.group(1)}/"
                break
            prof = _normalize_profile(url)
            if prof:
                pending_profiles[prof] = key
                break

    if limit is not None:
        # apply limit across the union of scrape + direct
        all_keys = list(direct_reels.keys()) + list(pending_profiles.values())
        keep = set(all_keys[:limit])
        direct_reels = {k: v for k, v in direct_reels.items() if k in keep}
        pending_profiles = {p: k for p, k in pending_profiles.items() if k in keep}

    report = {
        "scrape_targets": len(pending_profiles),
        "direct_reels": len(direct_reels),
        "found": 0,
        "missing": [],
        "appended": [],
    }

    discovered: dict[str, str] = dict(direct_reels)

    if pending_profiles:
        run_input = {
            "directUrls": list(pending_profiles.keys()),
            "resultsType": "posts",
            "resultsLimit": results_per_profile,
            "addParentData": False,
            "searchType": "user",
        }
        print(f"Apify: scraping {len(pending_profiles)} profiles "
              f"(~${0.001 + 0.0027 * len(pending_profiles) * results_per_profile:.2f} est)...")
        client, run = run_actor("apify/instagram-scraper", run_input)
        # apify-client 1.x returns a dict; newer versions return a Run dataclass
        if isinstance(run, dict):
            dataset_id = run.get("defaultDatasetId") or run.get("default_dataset_id")
        else:
            dataset_id = getattr(run, "default_dataset_id", None) or getattr(run, "defaultDatasetId", None)
        if not dataset_id:
            raise RuntimeError(f"Apify run returned no dataset id (run={run!r})")
        items = list(client.dataset(dataset_id).iterate_items())

        # group items by ownerUsername (or by inputUrl if present)
        by_handle: dict[str, list[dict]] = {}
        for it in items:
            handle = (it.get("ownerUsername") or "").lower()
            if not handle:
                # fallback: pull handle from URL
                url = it.get("url") or it.get("inputUrl") or ""
                m = re.search(r"instagram\.com/([^/?#]+)", url)
                if m:
                    handle = m.group(1).lower()
            if handle:
                by_handle.setdefault(handle, []).append(it)

        for profile_url, key in pending_profiles.items():
            handle = profile_url.rstrip("/").rsplit("/", 1)[-1].lower()
            posts = by_handle.get(handle, [])
            reel_url = _pick_reel(posts)
            if reel_url:
                discovered[key] = reel_url
            else:
                report["missing"].append({"key": key, "profile": profile_url,
                                          "reason": "no reel found in recent posts"})

    # Append new discoveries to the sidecar
    if discovered:
        with sidecar.open("a", encoding="utf-8") as fh:
            for key, url in discovered.items():
                fh.write(f"{key} | {url}\n")
                report["appended"].append({"key": key, "url": url})
                report["found"] += 1

    return report
