"""Read-only Gmail sync via IMAP. Uses the existing SMTP App Password — no
OAuth, no GCP project setup, no account-mismatch issues.

Workflow:
  1. Connect to imap.gmail.com:993 using SMTP_USERNAME + SMTP_PASSWORD
  2. Scan [Gmail]/Sent Mail for recent outgoing emails whose subject matches
     the cold-outreach campaign — if the recipient matches a known lead in the
     CRM, mark that lead as sent (day inferred from "Re:" depth or explicit Day
     marker if present).
  3. Scan INBOX for incoming emails — if the sender matches a known lead in the
     CRM, mark that lead as replied.

Warmup emails get filtered automatically: their recipients/senders don't match
any lead in the CRM, so they're ignored.
"""
from __future__ import annotations

import email
import imaplib
import re
from datetime import datetime, timedelta
from email.utils import parseaddr, parsedate_to_datetime
from typing import Iterable

from . import crm

IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993

# Subjects that match our cold-outreach campaign. The "Re:" variant catches
# follow-ups we sent ourselves.
CAMPAIGN_SUBJECT_PATTERNS = [
    re.compile(r"^(re:\s*)*funnel workflow review for the new quarter", re.I),
]

# Common warmup-tool senders/recipients to ignore. Anything not matching a
# known lead is already skipped; this list is just defense-in-depth.
WARMUP_DOMAIN_HINTS = ("warmup", "lemwarm", "mailwarm", "warmupinbox", "mailreach")


def _matches_campaign(subject: str) -> bool:
    s = (subject or "").strip()
    return any(p.match(s) for p in CAMPAIGN_SUBJECT_PATTERNS)


def _is_warmup(addr: str) -> bool:
    a = (addr or "").lower()
    return any(h in a for h in WARMUP_DOMAIN_HINTS)


def _connect(username: str, app_password: str) -> imaplib.IMAP4_SSL:
    if not username or not app_password:
        raise RuntimeError(
            "Set SMTP_USERNAME and SMTP_PASSWORD in .env first "
            "(SMTP_PASSWORD must be a Gmail App Password)."
        )
    M = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
    M.login(username, app_password)
    return M


def _imap_date(d: datetime) -> str:
    return d.strftime("%d-%b-%Y")


def _iter_messages(M: imaplib.IMAP4_SSL, search: str, fetch_spec: str = "(RFC822.HEADER)"):
    status, ids = M.search(None, search)
    if status != "OK" or not ids or not ids[0]:
        return
    for msg_id in ids[0].split():
        status, data = M.fetch(msg_id, fetch_spec)
        if status != "OK" or not data or not data[0]:
            continue
        raw = data[0][1] if isinstance(data[0], tuple) else data[0]
        if isinstance(raw, bytes):
            yield email.message_from_bytes(raw)


FOLLOWUP_DAYS = [3, 7, 12, 18, 25]


def _infer_send_day(subject: str, email_date, day0_row, existing_days: list[int]) -> int:
    """Map an email to a cadence day.

    Non-'Re:' subject -> Day 0. A 'Re:' follow-up is mapped by the *actual*
    elapsed days since the lead's Day-0 send, snapped to the nearest cadence
    slot. This is deterministic, so re-running the sync never invents new
    follow-up rows (the old 'next unsent slot' logic was not idempotent).
    """
    s = (subject or "").strip().lower()
    if not s.startswith("re:"):
        return 0

    if day0_row and day0_row["sent_at"] and email_date is not None:
        try:
            day0_date = datetime.fromisoformat(day0_row["sent_at"][:10]).date()
            delta = (email_date - day0_date).days
            return min(FOLLOWUP_DAYS, key=lambda d: abs(d - delta))
        except (ValueError, TypeError):
            pass

    # Fallback (no Day-0 on record): first unsent cadence slot.
    for d in FOLLOWUP_DAYS:
        if d not in existing_days:
            return d
    return FOLLOWUP_DAYS[-1]


def sync_sent(cfg, conn, since_days: int = 30, dry_run: bool = False) -> dict:
    """Find outbound cold emails in Sent, mark matched recipients as sent in CRM."""
    import os
    username = os.getenv("SMTP_USERNAME", "").strip()
    password = os.getenv("SMTP_PASSWORD", "").strip()
    M = _connect(username, password)
    try:
        # Gmail's Sent folder has a localized path. Both work on most accounts.
        for folder in ('"[Gmail]/Sent Mail"', '"[Google Mail]/Sent Mail"', "Sent"):
            status, _ = M.select(folder, readonly=True)
            if status == "OK":
                break
        else:
            raise RuntimeError("Could not find Sent folder via IMAP")

        since = _imap_date(datetime.now() - timedelta(days=since_days))
        # cheap pre-filter by subject keyword, then validate per-message
        search = f'(SINCE "{since}" SUBJECT "Funnel workflow review")'
        report = {"scanned": 0, "matched": 0, "skipped_warmup": 0,
                  "skipped_no_lead": 0, "marked": []}

        for msg in _iter_messages(M, search, fetch_spec="(RFC822.HEADER)"):
            report["scanned"] += 1
            subject = msg.get("Subject", "")
            if not _matches_campaign(subject):
                continue
            to_addr = parseaddr(msg.get("To", ""))[1].lower()
            if not to_addr:
                continue
            if _is_warmup(to_addr):
                report["skipped_warmup"] += 1
                continue
            # only count it if we know this lead
            lead = conn.execute("SELECT id FROM leads WHERE email=?", (to_addr,)).fetchone()
            if not lead:
                report["skipped_no_lead"] += 1
                continue

            # Keep the full timestamp (date + time + tz) so the dashboard can
            # show "sent at what time". The date portion (first 10 chars) is
            # still what the follow-up scheduler reads.
            try:
                _dt = parsedate_to_datetime(msg.get("Date"))
                sent_dt = _dt.isoformat()
                email_date = _dt.date()
            except Exception:
                _dt = datetime.now()
                sent_dt = _dt.isoformat()
                email_date = _dt.date()

            existing = conn.execute(
                "SELECT day, sent_at FROM sends WHERE lead_id=?", (lead["id"],)
            ).fetchall()
            existing_days = [r["day"] for r in existing]
            day0_row = next((r for r in existing if r["day"] == 0), None)
            day = _infer_send_day(subject, email_date, day0_row, existing_days)
            already = day in existing_days

            if not dry_run:
                # New match -> insert. Already tracked but stored as date-only
                # (no 'T') -> refresh with the precise timestamp. Otherwise skip.
                prior = next((r for r in existing if r["day"] == day), None)
                if not already or (prior and "T" not in (prior["sent_at"] or "")):
                    crm.mark_sent(conn, to_addr, day=day, sent_date=sent_dt, subject=subject)

            if not already:
                report["matched"] += 1
                report["marked"].append({"email": to_addr, "day": day, "sent_at": sent_dt})
    finally:
        try:
            M.close()
        except Exception:
            pass
        M.logout()
    return report


def sync_inbox(cfg, conn, since_days: int = 30, dry_run: bool = False) -> dict:
    """Find inbound emails from known leads — mark them as replied."""
    import os
    username = os.getenv("SMTP_USERNAME", "").strip()
    password = os.getenv("SMTP_PASSWORD", "").strip()
    M = _connect(username, password)
    try:
        status, _ = M.select("INBOX", readonly=True)
        if status != "OK":
            raise RuntimeError("Could not open INBOX")
        since = _imap_date(datetime.now() - timedelta(days=since_days))
        # No subject filter — we want any reply from a known lead's address.
        search = f'(SINCE "{since}")'
        report = {"scanned": 0, "matched": 0, "skipped_warmup": 0,
                  "skipped_no_lead": 0, "marked_replied": []}

        # Build lookup of known lead emails (incl. all_emails secondary addresses)
        known = set()
        for r in conn.execute("SELECT email, all_emails FROM leads"):
            if r["email"]:
                known.add(r["email"].lower())
            if r["all_emails"]:
                for em in r["all_emails"].split(","):
                    em = em.strip().lower()
                    if em:
                        known.add(em)

        for msg in _iter_messages(M, search, fetch_spec="(RFC822.HEADER)"):
            report["scanned"] += 1
            from_addr = parseaddr(msg.get("From", ""))[1].lower()
            if not from_addr:
                continue
            if _is_warmup(from_addr):
                report["skipped_warmup"] += 1
                continue
            if from_addr not in known:
                report["skipped_no_lead"] += 1
                continue
            # Match to primary email if this was a secondary address
            lead = conn.execute(
                "SELECT email, status FROM leads WHERE email=? OR all_emails LIKE ?",
                (from_addr, f"%{from_addr}%"),
            ).fetchone()
            if not lead:
                continue
            if lead["status"] == "replied":
                continue  # already marked
            if not dry_run:
                crm.mark_replied(conn, lead["email"])
            report["matched"] += 1
            report["marked_replied"].append({"email": lead["email"], "from": from_addr})
    finally:
        try:
            M.close()
        except Exception:
            pass
        M.logout()
    return report


def sync_all(cfg, conn, since_days: int = 30, dry_run: bool = False) -> dict:
    sent = sync_sent(cfg, conn, since_days=since_days, dry_run=dry_run)
    inbox = sync_inbox(cfg, conn, since_days=since_days, dry_run=dry_run)
    return {"sent": sent, "inbox": inbox}
