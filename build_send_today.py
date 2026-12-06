"""Dump drafts into a human-readable .txt for manual Gmail sending.

Usage:
    python build_send_today.py                            # first 10 by draft order
    python build_send_today.py --start 11 --count 10
    python build_send_today.py --emails a@x.com,b@y.com   # exactly these leads
    python build_send_today.py --backlog 10               # next 10 unsent per CRM
"""
import argparse
import glob
import json
import os

HONEST_PREFIXES = ("been ", "noticed ", "tracking ", "watching ",
                   "keeping ", "seeing ", "been tracking", "been following",
                   "been watching", "caught your recent", "saw your recent")


def load_drafts_by_email():
    out = {}
    for f in sorted(glob.glob("outbox/review_queue/*.json")):
        d = json.load(open(f, encoding="utf-8"))
        out[d["email"].lower()] = d
    return out


def write_file(out_path, drafts, header, day_0_only=False):
    lines = [
        f"# CrowdCopy - {header}",
        ("# Day-0 emails only (follow-ups skipped)." if day_0_only
         else "# Day-0 + 5 follow-up sequence per person."),
        "# Copy/paste each into Gmail.",
        "",
        "=" * 80,
        "",
    ]
    for d in drafts:
        opening = (d.get("opening_used") or "").lower()
        grounded = opening and not opening.startswith(HONEST_PREFIXES)
        flag = "real reel transcript" if grounded else "honest fallback (no transcript)"
        lines.append(f'### {d["id"]} - {d["lead_name"]}  [{d["priority"]}]')
        lines.append(f'TO: {d["email"]}')
        lines.append(f'OPENING SOURCE: {flag}')
        lines.append("")
        lines.append("-- DAY 0 --")
        lines.append(f'Subject: {d["subject"]}')
        lines.append("")
        lines.append(d["body"])
        lines.append("")
        if not day_0_only:
            for fu in d["followups"]:
                lines.append(f'-- DAY {fu["day"]} | {fu["label"]} --')
                lines.append(f'Subject: {fu["subject"]}')
                lines.append("")
                lines.append(fu["body"])
                lines.append("")
        lines.append("=" * 80)
        lines.append("")
    os.makedirs("outbox", exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    n_emails = len(drafts) if day_0_only else len(drafts) * 6
    print(f"Wrote {out_path}  ({len(drafts)} leads, {n_emails} emails total)")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", type=int, default=1)
    parser.add_argument("--count", type=int, default=10)
    parser.add_argument("--emails", help="comma-separated emails to include exactly")
    parser.add_argument("--backlog", type=int, help="pick the next N unsent leads from the CRM")
    parser.add_argument("--out", default=None)
    parser.add_argument("--day-0-only", action="store_true", help="skip follow-ups; Day 0 only")
    args = parser.parse_args()

    if args.backlog:
        # pull next N unsent leads from CRM, ordered by priority then by CRM id
        from crowdcopy.config import Config
        from crowdcopy import crm
        cfg = Config()
        conn = crm.get_conn(cfg)
        crm.init_db(conn)
        due = crm.get_due_today(conn)
        backlog = [d for d in due if d["type"] == "day_0_backlog"][:args.backlog]
        if not backlog:
            print("CRM backlog is empty - nothing to send.")
            return
        emails = [d["email"].lower() for d in backlog]
        drafts_by_email = load_drafts_by_email()
        drafts = []
        for em in emails:
            if em in drafts_by_email:
                drafts.append(drafts_by_email[em])
            else:
                print(f"  ! no draft for {em} - skipping (run `crowdcopy draft` first?)")
        out_path = args.out or f"outbox/SEND_TODAY_batch_{len(drafts)}.txt"
        write_file(out_path, drafts, f"Today's batch ({len(drafts)} highest-priority unsent leads)",
                   day_0_only=args.day_0_only)
        return

    if args.emails:
        emails = [e.strip().lower() for e in args.emails.split(",") if e.strip()]
        drafts_by_email = load_drafts_by_email()
        drafts = []
        missing = []
        for em in emails:
            if em in drafts_by_email:
                drafts.append(drafts_by_email[em])
            else:
                missing.append(em)
        if missing:
            print(f"  ! no draft for: {', '.join(missing)}")
        out_path = args.out or f"outbox/SEND_TODAY_custom_{len(drafts)}.txt"
        write_file(out_path, drafts, f"Custom selection ({len(drafts)} leads)",
                   day_0_only=args.day_0_only)
        return

    # Default: positional slice
    files = sorted(glob.glob("outbox/review_queue/*.json"))
    slice_files = files[args.start - 1: args.start - 1 + args.count]
    drafts = [json.load(open(f, encoding="utf-8")) for f in slice_files]
    out_path = args.out or f"outbox/SEND_TODAY_leads_{args.start}_to_{args.start + len(drafts) - 1}.txt"
    write_file(out_path, drafts, f"Leads {args.start} to {args.start + len(drafts) - 1}",
               day_0_only=args.day_0_only)


if __name__ == "__main__":
    main()
