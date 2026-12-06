"""Review gate + SMTP sending."""
import random
import smtplib
import time
from email.mime.text import MIMEText
from email.utils import formataddr

from .util import read_json, write_json


def load_drafts(cfg):
    queue_dir = cfg.outbox_dir / "review_queue"
    drafts = []
    if queue_dir.exists():
        for f in sorted(queue_dir.glob("*.json")):
            d = read_json(f)
            if d:
                d["_file"] = str(f)
                drafts.append(d)
    return drafts


def set_approval(cfg, approved, only_id=None):
    changed = 0
    for d in load_drafts(cfg):
        if only_id and d.get("id") != only_id:
            continue
        d["approved"] = approved
        path = d.pop("_file")
        write_json(path, d)
        changed += 1
    return changed


def _footer(cfg):
    sig = str(cfg.get("send", "signature", default="") or "").strip()
    unsub = str(cfg.get("send", "unsubscribe_line", default="") or "").strip()
    addr = str(cfg.get("send", "physical_address", default="") or "").strip()
    out = ""
    if sig:
        out += "\n\n" + sig
    legal = [x for x in (unsub, addr) if x]
    if legal:
        out += "\n\n--\n" + "\n".join(legal)
    return out


def send_drafts(cfg, live=False):
    auto = bool(cfg.get("send", "auto_send", default=False))
    drafts = load_drafts(cfg)
    queue = [d for d in drafts if d.get("approved") or auto]
    cap = int(cfg.get("send", "daily_cap", default=30))
    queue = queue[:cap]
    report = {
        "approved": len(queue),
        "skipped_unapproved": len(drafts) - len([d for d in drafts if d.get("approved") or auto]),
        "sent": 0,
        "errors": [],
    }
    if not queue:
        return report
    if not live:
        report["dry_run"] = True
        report["would_send_to"] = [d["email"] for d in queue]
        return report

    if not cfg.smtp_username or not cfg.smtp_password:
        raise RuntimeError("SMTP_USERNAME / SMTP_PASSWORD are not set in .env")

    host = cfg.get("send", "smtp_host", default="smtp.gmail.com")
    port = int(cfg.get("send", "smtp_port", default=587))
    from_name = cfg.get("send", "from_name", default="")
    from_email = cfg.get("send", "from_email", default=cfg.smtp_username)
    footer = _footer(cfg)
    lo = float(cfg.get("send", "min_delay_seconds", default=45))
    hi = float(cfg.get("send", "max_delay_seconds", default=120))

    sent_log = []
    with smtplib.SMTP(host, port, timeout=60) as server:
        server.starttls()
        server.login(cfg.smtp_username, cfg.smtp_password)
        for i, d in enumerate(queue):
            try:
                msg = MIMEText(d["body"] + footer, "plain", "utf-8")
                msg["Subject"] = d["subject"]
                msg["From"] = formataddr((from_name, from_email))
                msg["To"] = d["email"]
                server.sendmail(from_email, [d["email"]], msg.as_string())
                report["sent"] += 1
                sent_log.append({"email": d["email"], "subject": d["subject"]})
            except Exception as e:  # noqa: BLE001
                report["errors"].append({"email": d.get("email"), "error": str(e)})
            if i < len(queue) - 1:
                time.sleep(random.uniform(lo, hi))

    write_json(cfg.outbox_dir / "sent_log.json", {"sent": sent_log, "errors": report["errors"]})
    return report
