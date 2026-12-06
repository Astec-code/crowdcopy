"""Email harvester. Reads a candidate CSV and fills in missing emails by
fetching each row's website + a few contact-page guesses, then regex.

Free - just `requests`. No Apify, no LLM. Run per CSV.

Prefers personal addresses over generic ones (e.g. 'jane@company.com' beats
'info@company.com' beats 'noreply@company.com').
"""
from __future__ import annotations

import csv
import re
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_GENERIC = ("noreply", "no-reply", "do-not-reply", "donotreply", "postmaster",
            "abuse", "privacy", "legal", "press", "wordpress", "wix", "sentry",
            "example.com", "sentry.io", "godaddy", "yourdomain",
            # placeholder text on template sites:
            "@company.com", "@yoursite", "@yourdomain", "@domain.com",
            "@example", "name@", "you@", "user@", "email@",
            # SaaS tool footers that aren't the person's email:
            "@thrivecart", "@skool.com", "@calendly", "@gumroad", "@kajabi",
            "@stripe.com", "@shopify", "@squarespace", "@wix.com",
            "@mailchimp", "@convertkit", "@activecampaign")
_LOW_PRIORITY = ("info@", "contact@", "hello@", "support@", "team@", "admin@",
                 "help@", "office@", "mail@")
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml",
}
_TIMEOUT = 12
_MAX_PAGES_PER_SITE = 4


def _is_generic(email: str) -> bool:
    e = email.lower()
    return any(g in e for g in _GENERIC)


def _is_low_priority(email: str) -> bool:
    return any(email.lower().startswith(p) for p in _LOW_PRIORITY)


def _pick_best(emails: set[str]) -> str:
    """Return the best email from a set: prefer personal over generic."""
    candidates = [e for e in emails if not _is_generic(e)]
    if not candidates:
        return ""
    personal = [e for e in candidates if not _is_low_priority(e)]
    return sorted(personal)[0] if personal else sorted(candidates)[0]


def _fetch(url: str) -> str:
    try:
        r = requests.get(url, headers=_HEADERS, timeout=_TIMEOUT, allow_redirects=True)
        if r.status_code != 200:
            return ""
        ctype = r.headers.get("content-type", "").lower()
        if "html" not in ctype and "text" not in ctype:
            return ""
        return r.text
    except Exception:
        return ""


def _candidate_pages(base_url: str) -> list[str]:
    """Homepage + a few common contact-page guesses on the same domain."""
    out = [base_url]
    try:
        parsed = urlparse(base_url)
        root = f"{parsed.scheme}://{parsed.netloc}"
    except Exception:
        return out
    for path in ("/contact", "/contact-us", "/about", "/about-us", "/connect"):
        out.append(urljoin(root, path))
    return out[:_MAX_PAGES_PER_SITE + 1]  # +1 for the original


def harvest_one(website: str) -> str:
    """Return the best email found across the homepage + contact-page guesses,
    or empty string if nothing usable."""
    if not website:
        return ""
    if not website.startswith(("http://", "https://")):
        website = "http://" + website
    found: set[str] = set()
    for url in _candidate_pages(website):
        html = _fetch(url)
        if not html:
            continue
        for m in _EMAIL_RE.findall(html):
            # de-junk: skip super-long matches (often base64 noise)
            if 5 < len(m) < 80 and "." in m.split("@")[-1]:
                # extra guard: skip anything that looks like a filename
                if not m.lower().endswith((".png", ".jpg", ".gif", ".svg", ".webp")):
                    found.add(m)
        if found and not all(_is_generic(e) for e in found):
            # we already have something personal - stop early to save time
            break
    return _pick_best(found)


def harvest_csv(csv_path: Path, only_missing: bool = True, sleep_between: float = 0.5) -> dict:
    """Read the candidate CSV, fetch emails for rows without one, write back in place."""
    rows = []
    with csv_path.open("r", newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        fieldnames = reader.fieldnames or []
        for r in reader:
            rows.append(r)

    report = {"total": len(rows), "checked": 0, "found": 0, "skipped": 0, "filled": []}

    for r in rows:
        if r.get("Email") and only_missing:
            report["skipped"] += 1
            continue
        website = (r.get("Website") or "").strip()
        if not website:
            report["skipped"] += 1
            continue
        report["checked"] += 1
        email = harvest_one(website)
        if email:
            r["Email"] = email
            report["found"] += 1
            report["filled"].append({"name": r.get("x"), "email": email, "site": website})
            print(f"  + {r.get('x', '')[:30]:<30}  ->  {email}")
        else:
            print(f"  - {r.get('x', '')[:30]:<30}  (nothing on {website[:40]})")
        time.sleep(sleep_between)

    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    return report
