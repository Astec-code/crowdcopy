"""Lightweight CRM for tracking the cold email pipeline.

SQLite at data/crm.db. Tracks every lead, every email sent, opens, replies.
Survives across CSV churn - leads removed from the CSV stay in the DB so
their follow-up cadence keeps running.
"""
from __future__ import annotations

import datetime
import sqlite3
from pathlib import Path

from .util import ensure_dir

# Follow-up cadence (days after Day 0)
FOLLOWUP_DAYS = [3, 7, 12, 18, 25]

# Pipeline status values
STATUS_NEW = "new"
STATUS_AWAITING = "awaiting_reply"
STATUS_REPLIED = "replied"
STATUS_DEAD = "dead"
STATUS_OPTED_OUT = "opted_out"
TERMINAL_STATUSES = {STATUS_REPLIED, STATUS_DEAD, STATUS_OPTED_OUT}


def db_path(cfg) -> Path:
    return cfg.root / "data" / "crm.db"


def get_conn(cfg) -> sqlite3.Connection:
    p = db_path(cfg)
    ensure_dir(p.parent)
    conn = sqlite3.connect(p, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL + busy timeout so the dashboard server and CLI/other connections
    # don't trip "database is locked" on concurrent access.
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS leads (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        email TEXT UNIQUE NOT NULL,
        all_emails TEXT,
        priority TEXT,
        instagram TEXT,
        website TEXT,
        in_active_list INTEGER DEFAULT 1,
        status TEXT DEFAULT 'new',
        notes TEXT,
        created_at TEXT DEFAULT (datetime('now')),
        updated_at TEXT DEFAULT (datetime('now'))
    );

    CREATE TABLE IF NOT EXISTS sends (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        lead_id INTEGER NOT NULL,
        day INTEGER NOT NULL,
        sent_at TEXT NOT NULL,
        opened_at TEXT,
        replied_at TEXT,
        subject TEXT,
        channel TEXT DEFAULT 'gmail',
        FOREIGN KEY (lead_id) REFERENCES leads(id),
        UNIQUE(lead_id, day)
    );

    CREATE TABLE IF NOT EXISTS due_defer (
        lead_id INTEGER NOT NULL,
        day INTEGER NOT NULL,
        due_date TEXT NOT NULL,
        PRIMARY KEY (lead_id, day),
        FOREIGN KEY (lead_id) REFERENCES leads(id)
    );

    -- ============ Content analytics (YouTube + Instagram) ============
    CREATE TABLE IF NOT EXISTS content (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        platform TEXT NOT NULL,            -- 'youtube' | 'instagram'
        external_id TEXT NOT NULL,         -- video id / reel id
        title TEXT,
        caption TEXT,
        url TEXT,
        thumbnail TEXT,
        published_at TEXT,
        duration_sec INTEGER,
        transcript TEXT,                   -- pulled from the existing whisper pipeline
        created_at TEXT DEFAULT (datetime('now')),
        updated_at TEXT DEFAULT (datetime('now')),
        UNIQUE(platform, external_id)
    );

    -- One snapshot row per content per sync, so we can chart growth over time.
    CREATE TABLE IF NOT EXISTS content_stats (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        content_id INTEGER NOT NULL,
        captured_at TEXT NOT NULL,
        views INTEGER, likes INTEGER, comments INTEGER, shares INTEGER, saves INTEGER,
        reach INTEGER, avg_watch_sec REAL, avg_pct_viewed REAL,
        FOREIGN KEY (content_id) REFERENCES content(id),
        UNIQUE(content_id, captured_at)
    );

    -- Day-by-day series per video since publish (powers Studio-style charts).
    CREATE TABLE IF NOT EXISTS content_daily (
        content_id INTEGER NOT NULL,
        date TEXT NOT NULL,
        views INTEGER DEFAULT 0,
        watch_min REAL DEFAULT 0,
        PRIMARY KEY (content_id, date),
        FOREIGN KEY (content_id) REFERENCES content(id)
    );

    -- Audience-retention curve points (YouTube via API; IG via screenshot read).
    CREATE TABLE IF NOT EXISTS retention_points (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        content_id INTEGER NOT NULL,
        elapsed_pct REAL NOT NULL,         -- 0..100 through the video
        elapsed_sec REAL,                  -- absolute seconds (when known)
        audience_pct REAL NOT NULL,        -- % of viewers still watching
        FOREIGN KEY (content_id) REFERENCES content(id),
        UNIQUE(content_id, elapsed_pct)
    );

    -- Claude's written analysis ("why retention fell at 0:08"), shown in the UI.
    CREATE TABLE IF NOT EXISTS insights (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        content_id INTEGER NOT NULL,
        kind TEXT DEFAULT 'analysis',      -- analysis | hook | retention | cta | idea
        headline TEXT,
        body TEXT,
        at_timestamp TEXT,                 -- e.g. '0:08' the insight refers to
        source TEXT DEFAULT 'claude',
        created_at TEXT DEFAULT (datetime('now')),
        FOREIGN KEY (content_id) REFERENCES content(id)
    );

    CREATE INDEX IF NOT EXISTS idx_sends_lead ON sends(lead_id);
    CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status);
    CREATE INDEX IF NOT EXISTS idx_stats_content ON content_stats(content_id);
    CREATE INDEX IF NOT EXISTS idx_retention_content ON retention_points(content_id);
    CREATE INDEX IF NOT EXISTS idx_insights_content ON insights(content_id);
    """)
    # --- lightweight migrations for columns added after first release ---
    cols = {r[1] for r in conn.execute("PRAGMA table_info(content)")}
    if "format" not in cols:
        conn.execute("ALTER TABLE content ADD COLUMN format TEXT DEFAULT 'unknown'")  # short|long|unknown
    if "privacy" not in cols:
        conn.execute("ALTER TABLE content ADD COLUMN privacy TEXT DEFAULT 'public'")  # public|unlisted|private
    scols = {r[1] for r in conn.execute("PRAGMA table_info(content_stats)")}
    if "impressions" not in scols:
        conn.execute("ALTER TABLE content_stats ADD COLUMN impressions INTEGER")
    if "ctr" not in scols:
        conn.execute("ALTER TABLE content_stats ADD COLUMN ctr REAL")  # thumbnail CTR %
    if "watch_min" not in scols:
        conn.execute("ALTER TABLE content_stats ADD COLUMN watch_min REAL")  # total minutes watched
    if "subs_gained" not in scols:
        conn.execute("ALTER TABLE content_stats ADD COLUMN subs_gained INTEGER")
    conn.commit()


def sync_from_csv(cfg, conn: sqlite3.Connection) -> dict:
    """Upsert all CSV leads into the DB. Existing leads not in CSV are
    flagged in_active_list=0 (still tracked for follow-up, but not in active
    outreach)."""
    from .leads import load_leads

    csv_leads = load_leads(cfg.leads_csv())
    csv_emails = {ld["email"] for ld in csv_leads if ld["email"]}
    added = 0
    updated = 0

    for ld in csv_leads:
        if not ld["email"]:
            continue
        row = conn.execute("SELECT id FROM leads WHERE email = ?", (ld["email"],)).fetchone()
        all_emails = ",".join(ld.get("all_emails") or [])
        if row:
            conn.execute(
                "UPDATE leads SET name=?, priority=?, instagram=?, website=?, "
                "all_emails=?, in_active_list=1, updated_at=datetime('now') WHERE id=?",
                (ld["name"], ld["priority"], ld.get("instagram"), ld.get("website"),
                 all_emails, row["id"]),
            )
            updated += 1
        else:
            conn.execute(
                "INSERT INTO leads (name, email, all_emails, priority, instagram, website) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (ld["name"], ld["email"], all_emails, ld["priority"],
                 ld.get("instagram"), ld.get("website")),
            )
            added += 1

    db_emails = {r["email"] for r in conn.execute("SELECT email FROM leads")}
    removed_from_csv = db_emails - csv_emails
    for em in removed_from_csv:
        conn.execute("UPDATE leads SET in_active_list=0 WHERE email=?", (em,))

    conn.commit()
    return {"added": added, "updated": updated, "removed_from_active": len(removed_from_csv)}


def find_or_create_lead(conn, email: str, name: str | None = None,
                       priority: str | None = None, in_active: bool = True) -> int:
    row = conn.execute("SELECT id FROM leads WHERE email=?", (email,)).fetchone()
    if row:
        return row["id"]
    derived_name = name or email.split("@")[0]
    conn.execute(
        "INSERT INTO leads (name, email, priority, in_active_list, status) "
        "VALUES (?, ?, ?, ?, 'new')",
        (derived_name, email, priority or "Unknown", 1 if in_active else 0),
    )
    conn.commit()
    return conn.execute("SELECT id FROM leads WHERE email=?", (email,)).fetchone()["id"]


def mark_sent(conn, email: str, day: int, sent_date: str | None = None,
              subject: str | None = None) -> int:
    sent_date = sent_date or datetime.date.today().isoformat()
    lead_id = find_or_create_lead(conn, email)
    existing = conn.execute(
        "SELECT id FROM sends WHERE lead_id=? AND day=?", (lead_id, day)
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE sends SET sent_at=?, subject=COALESCE(?, subject) WHERE id=?",
            (sent_date, subject, existing["id"]),
        )
    else:
        conn.execute(
            "INSERT INTO sends (lead_id, day, sent_at, subject) VALUES (?, ?, ?, ?)",
            (lead_id, day, sent_date, subject),
        )
    # Day-0 send moves lead to awaiting_reply
    if day == 0:
        current = conn.execute("SELECT status FROM leads WHERE id=?", (lead_id,)).fetchone()
        if current and current["status"] not in TERMINAL_STATUSES:
            conn.execute(
                "UPDATE leads SET status=?, updated_at=datetime('now') WHERE id=?",
                (STATUS_AWAITING, lead_id),
            )
    conn.commit()
    return lead_id


def mark_opened(conn, email: str, day: int = 0) -> bool:
    row = conn.execute(
        "SELECT s.id FROM sends s JOIN leads l ON l.id=s.lead_id "
        "WHERE l.email=? AND s.day=?", (email, day)
    ).fetchone()
    if not row:
        return False
    conn.execute(
        "UPDATE sends SET opened_at=COALESCE(opened_at, datetime('now')) WHERE id=?",
        (row["id"],),
    )
    conn.commit()
    return True


def mark_unopened(conn, email: str, day: int = 0) -> bool:
    """Clear the opened flag for a given send (undo a 'Seen' mark)."""
    row = conn.execute(
        "SELECT s.id FROM sends s JOIN leads l ON l.id=s.lead_id "
        "WHERE l.email=? AND s.day=?", (email, day)
    ).fetchone()
    if not row:
        return False
    conn.execute("UPDATE sends SET opened_at=NULL WHERE id=?", (row["id"],))
    conn.commit()
    return True


def mark_replied(conn, email: str, when: str | None = None) -> bool:
    when = when or datetime.date.today().isoformat()
    lead = conn.execute("SELECT id FROM leads WHERE email=?", (email,)).fetchone()
    if not lead:
        return False
    conn.execute(
        "UPDATE leads SET status=?, updated_at=datetime('now') WHERE id=?",
        (STATUS_REPLIED, lead["id"]),
    )
    # Mark the most recent send as replied
    conn.execute(
        "UPDATE sends SET replied_at=? WHERE lead_id=? AND id=("
        "  SELECT id FROM sends WHERE lead_id=? ORDER BY day DESC LIMIT 1)",
        (when, lead["id"], lead["id"]),
    )
    conn.commit()
    return True


def mark_dead(conn, email: str) -> bool:
    lead = conn.execute("SELECT id FROM leads WHERE email=?", (email,)).fetchone()
    if not lead:
        return False
    conn.execute(
        "UPDATE leads SET status=?, updated_at=datetime('now') WHERE id=?",
        (STATUS_DEAD, lead["id"]),
    )
    conn.commit()
    return True


def defer_due(conn, lead_id: int, day: int, to_date: str) -> bool:
    """Push a due item (Day-0 backlog or a follow-up) to a later date."""
    conn.execute(
        "INSERT INTO due_defer (lead_id, day, due_date) VALUES (?, ?, ?) "
        "ON CONFLICT(lead_id, day) DO UPDATE SET due_date=excluded.due_date",
        (lead_id, day, to_date),
    )
    conn.commit()
    return True


def get_due_today(conn, today: datetime.date | None = None) -> list[dict]:
    today = today or datetime.date.today()
    today_s = today.isoformat()
    due = []

    # Deferrals: {(lead_id, day): due_date}. An item deferred to a future date
    # is hidden until that date arrives.
    defers = {
        (r["lead_id"], r["day"]): r["due_date"]
        for r in conn.execute("SELECT lead_id, day, due_date FROM due_defer")
    }

    def deferred_away(lead_id, day):
        d = defers.get((lead_id, day))
        return d is not None and d > today_s

    # Day-0 backlog: active leads with no Day-0 sent yet
    day0_pending = conn.execute("""
        SELECT l.id, l.name, l.email, l.priority
        FROM leads l
        WHERE l.in_active_list=1
          AND l.status='new'
          AND NOT EXISTS (SELECT 1 FROM sends s WHERE s.lead_id=l.id AND s.day=0)
        ORDER BY CASE l.priority
            WHEN 'High' THEN 1 WHEN 'Medium' THEN 2 ELSE 3 END,
            l.id
    """).fetchall()
    for ld in day0_pending:
        if deferred_away(ld["id"], 0):
            continue
        due.append({
            "lead_id": ld["id"], "name": ld["name"], "email": ld["email"],
            "priority": ld["priority"], "day": 0, "type": "day_0_backlog",
            "day0_date": None,
        })

    # Follow-ups due today: for each lead with Day-0 sent and not replied/dead
    leads_with_day0 = conn.execute("""
        SELECT l.id, l.name, l.email, l.priority, l.status, s.sent_at
        FROM leads l JOIN sends s ON s.lead_id=l.id AND s.day=0
        WHERE l.status NOT IN ('replied', 'dead', 'opted_out')
    """).fetchall()

    for ld in leads_with_day0:
        try:
            day0 = datetime.date.fromisoformat(ld["sent_at"][:10])
        except (TypeError, ValueError):
            continue
        for fday in FOLLOWUP_DAYS:
            target = day0 + datetime.timedelta(days=fday)
            if target == today:
                if deferred_away(ld["id"], fday):
                    break
                already = conn.execute(
                    "SELECT id FROM sends WHERE lead_id=? AND day=?", (ld["id"], fday)
                ).fetchone()
                if not already:
                    due.append({
                        "lead_id": ld["id"], "name": ld["name"], "email": ld["email"],
                        "priority": ld["priority"], "day": fday, "type": "followup",
                        "day0_date": day0.isoformat(),
                    })
                break
    return due


def get_status_overview(conn) -> dict:
    def n(sql, *params):
        return conn.execute(sql, params).fetchone()["n"]
    return {
        "total_active": n("SELECT COUNT(*) as n FROM leads WHERE in_active_list=1"),
        "total_tracked": n("SELECT COUNT(*) as n FROM leads"),
        "day0_sent": n("SELECT COUNT(DISTINCT lead_id) as n FROM sends WHERE day=0"),
        "awaiting": n("SELECT COUNT(*) as n FROM leads WHERE status='awaiting_reply'"),
        "replied": n("SELECT COUNT(*) as n FROM leads WHERE status='replied'"),
        "dead": n("SELECT COUNT(*) as n FROM leads WHERE status='dead'"),
        "opens": n("SELECT COUNT(*) as n FROM sends WHERE opened_at IS NOT NULL"),
    }


def get_analytics(conn) -> dict:
    """Live funnel + timing analytics computed from the sends table."""
    sends = conn.execute(
        "SELECT lead_id, day, sent_at, opened_at, replied_at FROM sends"
    ).fetchall()

    total_sent = len(sends)
    day0_leads = {s["lead_id"] for s in sends if s["day"] == 0}
    opened_leads = {s["lead_id"] for s in sends if s["opened_at"]}
    followups = sum(1 for s in sends if s["day"] != 0)

    replied = conn.execute(
        "SELECT COUNT(*) n FROM leads WHERE status='replied'"
    ).fetchone()["n"]
    opens = len(opened_leads)

    total_leads = conn.execute("SELECT COUNT(*) n FROM leads").fetchone()["n"]
    contacted = len(day0_leads)
    open_rate = round(100 * opens / contacted) if contacted else 0
    reply_rate = round(100 * replied / contacted) if contacted else 0

    # Per-day breakdown split into 3 series so the chart distinguishes
    # initial sends vs follow-ups vs opens.
    by_date: dict[str, dict] = {}
    by_hour = [0] * 24
    has_times = False

    def _bucket(d):
        return by_date.setdefault(d, {"day0": 0, "followup": 0, "opened": 0})

    for s in sends:
        sa = s["sent_at"] or ""
        d = sa[:10]
        if d:
            b = _bucket(d)
            b["day0" if s["day"] == 0 else "followup"] += 1
        if s["opened_at"]:
            od = s["opened_at"][:10]
            if od:
                _bucket(od)["opened"] += 1
        if "T" in sa:
            try:
                hr = int(sa[11:13])
                if 0 <= hr <= 23:
                    by_hour[hr] += 1
                    has_times = True
            except (ValueError, IndexError):
                pass

    peak_hour = None
    if has_times:
        peak_hour = max(range(24), key=lambda h: by_hour[h])

    timeline = [
        {"date": d, "day0": v["day0"], "followup": v["followup"], "opened": v["opened"]}
        for d, v in sorted(by_date.items())
    ]

    # Recent activity feed (newest send events first)
    recent_rows = conn.execute("""
        SELECT l.name, l.email, s.day, s.sent_at, s.opened_at, s.replied_at
        FROM sends s JOIN leads l ON l.id = s.lead_id
        ORDER BY s.sent_at DESC LIMIT 10
    """).fetchall()
    recent = []
    for r in recent_rows:
        if r["replied_at"]:
            kind, when = "replied", r["replied_at"]
        elif r["opened_at"]:
            kind, when = "opened", r["opened_at"]
        else:
            kind, when = "sent", r["sent_at"]
        recent.append({
            "name": r["name"], "email": r["email"], "day": r["day"],
            "kind": kind, "when": when, "sent_at": r["sent_at"],
        })

    return {
        "total_sent": total_sent,
        "total_leads": total_leads,
        "contacted": contacted,
        "followups": followups,
        "opens": opens,
        "replied": replied,
        "open_rate": open_rate,
        "reply_rate": reply_rate,
        "funnel": {"contacted": contacted, "opened": opens, "replied": replied},
        "by_hour": by_hour,
        "has_times": has_times,
        "peak_hour": peak_hour,
        "timeline": timeline,
        "recent": recent,
    }


def list_all_leads(conn) -> list[dict]:
    """Return all leads with their send history for the dashboard."""
    # Group by status (so 'new' and 'awaiting_reply' aren't interleaved),
    # then by priority within each group.
    leads = conn.execute(
        "SELECT * FROM leads ORDER BY in_active_list DESC, "
        "CASE status "
        "  WHEN 'awaiting_reply' THEN 1 WHEN 'new' THEN 2 "
        "  WHEN 'replied' THEN 3 WHEN 'dead' THEN 4 ELSE 5 END, "
        "CASE priority WHEN 'High' THEN 1 WHEN 'Medium' THEN 2 ELSE 3 END, id"
    ).fetchall()
    out = []
    for ld in leads:
        sends = conn.execute(
            "SELECT day, sent_at, opened_at, replied_at, subject FROM sends "
            "WHERE lead_id=? ORDER BY day", (ld["id"],)
        ).fetchall()
        day0 = next((s for s in sends if s["day"] == 0), None)
        out.append({
            "id": ld["id"], "name": ld["name"], "email": ld["email"],
            "all_emails": ld["all_emails"] or "",
            "priority": ld["priority"], "status": ld["status"],
            "in_active_list": bool(ld["in_active_list"]),
            "instagram": ld["instagram"], "website": ld["website"],
            "notes": ld["notes"] or "",
            "day0_date": (day0["sent_at"][:10] if day0 and day0["sent_at"] else ""),
            "sends": [dict(s) for s in sends],
        })
    return out


def update_lead(conn, email: str, *, name=None, notes=None,
                all_emails=None, priority=None, instagram=None, website=None) -> bool:
    """Edit a lead's editable fields (CRM-style). Only provided fields change."""
    lead = conn.execute("SELECT id FROM leads WHERE email=?", (email,)).fetchone()
    if not lead:
        return False
    fields, params = [], []
    for col, val in (("name", name), ("notes", notes), ("all_emails", all_emails),
                     ("priority", priority), ("instagram", instagram), ("website", website)):
        if val is not None:
            fields.append(f"{col}=?")
            params.append(val)
    if not fields:
        return True
    params.append(lead["id"])
    conn.execute(f"UPDATE leads SET {', '.join(fields)}, updated_at=datetime('now') WHERE id=?", params)
    conn.commit()
    return True
