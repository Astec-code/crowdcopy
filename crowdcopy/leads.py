"""Reads the prospect CSV into clean lead records."""
import csv
import re

from .util import write_json

_EMAIL_RE = re.compile(r"[\w.+\-]+@[\w\-]+\.[\w.\-]+")

# CSV header column -> our field name
_PLATFORM_COLS = [
    ("Instagram", "instagram"),
    ("yOUTUBE", "youtube"),
    ("Linkedin", "linkedin"),
    ("x/Twitter", "x"),
    ("Website", "website"),
]


def _clean(v):
    return (v or "").replace("\r", " ").replace("\n", " ").strip().strip('"').strip()


def load_leads(csv_path):
    leads = []
    seen = set()
    with open(csv_path, newline="", encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            name = _clean(row.get("x"))
            if not name:
                continue
            emails = [e.strip().lower() for e in _EMAIL_RE.findall(row.get("Email") or "")]
            primary = emails[0] if emails else ""
            dedupe_key = primary or name.lower()
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)

            lead = {
                "name": name,
                "first_name": name.split()[0] if name.split() else name,
                "email": primary,
                "all_emails": emails,
                "priority": _clean(row.get("PRIORITY")) or "Unset",
                "already_contacted": bool(_clean(row.get("Follow Up1"))),
            }
            platforms = []
            for col, field in _PLATFORM_COLS:
                val = _clean(row.get(col))
                lead[field] = val
                if val:
                    platforms.append(field)
            lead["platforms"] = platforms
            leads.append(lead)
    return leads


def summarize(leads):
    by_priority = {}
    for ld in leads:
        by_priority[ld["priority"]] = by_priority.get(ld["priority"], 0) + 1
    return {
        "total": len(leads),
        "with_email": sum(1 for ld in leads if ld["email"]),
        "without_email": sum(1 for ld in leads if not ld["email"]),
        "already_contacted": sum(1 for ld in leads if ld["already_contacted"]),
        "by_priority": by_priority,
    }


def sync_leads(cfg):
    leads = load_leads(cfg.leads_csv())
    write_json(cfg.leads_json_path, {"summary": summarize(leads), "leads": leads})
    return leads
