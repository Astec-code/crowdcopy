"""Find NEW leads via Apify Instagram hashtag scraper, ranked + de-duped against existing list.

ICP (from memory): coaches, consultants, agency owners, course creators with an audience
AND a paid offer. NOT fitness coaches. Funnel audit potential.

Flow:
  1. Scrape posts under target hashtags via apify/instagram-hashtag-scraper
  2. Extract unique profile handles from post owners
  3. Dedupe against the existing leads CSV (skip anyone we already have)
  4. Enrich each new candidate via apify/instagram-profile-scraper (bio, followers, link in bio)
  5. Score lightly (follower band, has-website-in-bio, bio-keyword match)
  6. Save to leads/new_candidates_<ts>.csv ready for review

Output CSV columns match the existing fitness_list.csv format so the new candidates
can be appended to the main list after review.
"""
from __future__ import annotations

import csv
import datetime
import os
import re
from pathlib import Path

from .leads import load_leads
from .util import ensure_dir


_EMAIL_RE = re.compile(r"[\w.+\-]+@[\w\-]+\.[\w.\-]+")
_FITNESS_TELLS = (
    "fitness", "personal trainer", "weight loss", "bodybuilding", "macros",
    "gym ", "calisthenics", "powerlifting", "trainer", "nutrition",
    "muscle", "shred", "transformation coach", "weightloss",
)
_ICP_TELLS = (
    "coach", "consultant", "agency", "founder", "creator", "course",
    "funnel", "mentor", "advisor", "speaker", "strategist", "operator",
)

# Sensible ICP defaults - per user's memory, NOT fitness
DEFAULT_HASHTAGS = [
    "agencyowner",
    "onlinecoach",
    "coachingbusiness",
    "consultantlife",
    "businesscoach",
    "courselauncher",
]


def _dataset_id(run):
    if isinstance(run, dict):
        return run.get("defaultDatasetId") or run.get("default_dataset_id")
    return getattr(run, "default_dataset_id", None) or getattr(run, "defaultDatasetId", None)


def _existing_handles(cfg) -> set[str]:
    """Pull every IG handle already in the main leads CSV so we don't re-scrape them."""
    handles = set()
    try:
        leads = load_leads(cfg.leads_csv())
    except Exception:
        return handles
    for ld in leads:
        for url in (ld.get("instagram") or "").split(","):
            m = re.search(r"instagram\.com/([^/?#]+)", url)
            if m:
                handles.add(m.group(1).lower())
    return handles


def _score_candidate(bio: str, followers: int) -> tuple[int, str]:
    """Light scoring so the top results bubble up first. Returns (score, priority)."""
    bio_lower = (bio or "").lower()
    score = 0
    if any(t in bio_lower for t in _FITNESS_TELLS):
        score -= 50  # ICP says NOT fitness - hard demote
    if any(t in bio_lower for t in _ICP_TELLS):
        score += 15
    if _EMAIL_RE.search(bio or ""):
        score += 10
    # follower sweet spot: 5k - 250k (big enough to be real, small enough to reply)
    if 5_000 <= followers <= 250_000:
        score += 10
    elif 1_000 <= followers <= 5_000:
        score += 3
    elif followers > 250_000:
        score -= 3  # too big to reply to cold
    priority = "High" if score >= 20 else ("Medium" if score >= 10 else "Low")
    return score, priority


def find_leads(cfg, hashtags=None, posts_per_hashtag=30, enrich_limit=80,
               output_path=None) -> dict:
    """Scrape hashtags -> profiles -> enrich -> save CSV. Returns report dict."""
    from .apify_tokens import run_actor
    hashtags = hashtags or DEFAULT_HASHTAGS
    existing = _existing_handles(cfg)

    # --- 1. Hashtag scrape ---
    print(f"Apify: scraping {len(hashtags)} hashtag(s) x {posts_per_hashtag} posts each "
          f"(~${0.001 + 0.0015 * len(hashtags) * posts_per_hashtag:.2f} est)...")
    client, run = run_actor("apify/instagram-hashtag-scraper", {
        "hashtags": hashtags,
        "resultsLimit": posts_per_hashtag,
    })
    ds_id = _dataset_id(run)
    if not ds_id:
        raise RuntimeError(f"Hashtag run returned no dataset id (run={run!r})")
    posts = list(client.dataset(ds_id).iterate_items())

    # --- 2. Unique handles, skipping ones we already have ---
    seen_handles: dict[str, dict] = {}
    for p in posts:
        h = (p.get("ownerUsername") or "").lower()
        if not h or h in existing or h in seen_handles:
            continue
        seen_handles[h] = {
            "first_caption": (p.get("caption") or "")[:200],
            "from_hashtag": (p.get("hashtags") or [None])[0] if p.get("hashtags") else None,
        }
    print(f"  Found {len(posts)} posts -> {len(seen_handles)} new unique handles "
          f"(skipped {sum(1 for p in posts if (p.get('ownerUsername') or '').lower() in existing)} already-known)")

    if not seen_handles:
        return {"posts": len(posts), "new_handles": 0, "enriched": 0, "candidates": [],
                "output_path": None}

    # --- 3. Enrich top N profiles (bio, followers, link in bio) ---
    handles_to_enrich = list(seen_handles.keys())[:enrich_limit]
    profile_urls = [f"https://www.instagram.com/{h}/" for h in handles_to_enrich]
    print(f"Apify: enriching {len(profile_urls)} profiles "
          f"(~${0.001 + 0.0023 * len(profile_urls):.2f} est)...")
    client2, run2 = run_actor("apify/instagram-profile-scraper", {
        "usernames": handles_to_enrich,
    })
    ds_id2 = _dataset_id(run2)
    profiles = list(client2.dataset(ds_id2).iterate_items()) if ds_id2 else []
    by_handle = {(p.get("username") or "").lower(): p for p in profiles}

    # --- 4. Score & build candidate rows ---
    candidates = []
    for h in handles_to_enrich:
        prof = by_handle.get(h, {})
        bio = prof.get("biography") or ""
        followers = prof.get("followersCount") or 0
        external_url = prof.get("externalUrl") or ""
        full_name = prof.get("fullName") or h
        bio_email = _EMAIL_RE.search(bio)

        score, priority = _score_candidate(bio, followers)
        candidates.append({
            "score": score,
            "priority": priority,
            "name": full_name.strip() or h,
            "handle": h,
            "instagram_url": f"https://www.instagram.com/{h}/",
            "website": external_url,
            "followers": followers,
            "bio": bio.replace("\n", " ").strip(),
            "email": bio_email.group(0) if bio_email else "",
            "from_hashtag": seen_handles[h].get("from_hashtag", ""),
        })

    candidates.sort(key=lambda c: c["score"], reverse=True)

    # --- 5. Save to CSV (matches main list column order) ---
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = Path(output_path) if output_path else (cfg.root / "leads" / f"new_candidates_{ts}.csv")
    ensure_dir(out.parent)
    with out.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        # match main CSV header so this can be appended directly
        w.writerow(["x", "Instagram", "yOUTUBE", "Linkedin", "x/Twitter", "Website",
                    "Email", "PRIORITY", "Follow Up1", "Follow Up 2", "Follow Up 3",
                    "Follow Up 4", "Follow Up 5", "Recoded Loom", "Sent Loom",
                    "Follow Up 6", "_score", "_bio", "_followers", "_from_hashtag"])
        for c in candidates:
            w.writerow([c["name"], c["instagram_url"], "", "", "", c["website"],
                        c["email"], c["priority"], "", "", "", "", "", "", "", "",
                        c["score"], c["bio"], c["followers"], c["from_hashtag"]])

    return {
        "posts": len(posts),
        "new_handles": len(seen_handles),
        "enriched": len(profiles),
        "candidates": candidates,
        "output_path": str(out),
    }
