"""Content analytics layer: reads YouTube + Instagram performance from the
shared SQLite DB and shapes it for the dashboard's Content tab.

Data is written by sync jobs (youtube_sync / instagram_sync, added later) and
by Claude's analysis passes (the `insights` table). This module only READS and
shapes — no external API calls live here, so the dashboard never blocks on the
network.
"""
from __future__ import annotations

import datetime
import json


def _latest_stat(conn, content_id):
    return conn.execute(
        "SELECT * FROM content_stats WHERE content_id=? "
        "ORDER BY captured_at DESC LIMIT 1", (content_id,)
    ).fetchone()


def list_content(conn, platform: str | None = None) -> list[dict]:
    """All tracked content with their latest stat snapshot + insight count."""
    sql = "SELECT * FROM content"
    params = ()
    if platform:
        sql += " WHERE platform=?"
        params = (platform,)
    sql += " ORDER BY COALESCE(published_at, created_at) DESC"
    rows = conn.execute(sql, params).fetchall()

    out = []
    for c in rows:
        latest = _latest_stat(conn, c["id"])
        n_insights = conn.execute(
            "SELECT COUNT(*) n FROM insights WHERE content_id=?", (c["id"],)
        ).fetchone()["n"]
        n_retention = conn.execute(
            "SELECT COUNT(*) n FROM retention_points WHERE content_id=?", (c["id"],)
        ).fetchone()["n"]
        keys = c.keys()
        out.append({
            "id": c["id"], "platform": c["platform"], "external_id": c["external_id"],
            "title": c["title"] or c["caption"] or "(untitled)",
            "url": c["url"], "thumbnail": c["thumbnail"],
            "format": (c["format"] if "format" in keys else "unknown"),
            "privacy": (c["privacy"] if "privacy" in keys else "public"),
            "published_at": c["published_at"], "duration_sec": c["duration_sec"],
            "has_transcript": bool(c["transcript"]),
            "views": (latest["views"] if latest else None),
            "likes": (latest["likes"] if latest else None),
            "comments": (latest["comments"] if latest else None),
            "saves": (latest["saves"] if latest and "saves" in latest.keys() else None),
            "shares": (latest["shares"] if latest and "shares" in latest.keys() else None),
            "reach": (latest["reach"] if latest and "reach" in latest.keys() else None),
            "avg_pct_viewed": (latest["avg_pct_viewed"] if latest else None),
            "avg_watch_sec": (latest["avg_watch_sec"] if latest else None),
            "impressions": (latest["impressions"] if latest and "impressions" in latest.keys() else None),
            "ctr": (latest["ctr"] if latest and "ctr" in latest.keys() else None),
            "watch_min": (latest["watch_min"] if latest and "watch_min" in latest.keys() else None),
            "subs_gained": (latest["subs_gained"] if latest and "subs_gained" in latest.keys() else None),
            "skip_rate": (latest["skip_rate"] if latest and "skip_rate" in latest.keys() else None),
            "demographics": (json.loads(latest["demographics_json"]) if latest and "demographics_json" in latest.keys() and latest["demographics_json"] else None),
            "n_insights": n_insights,
            "has_retention": n_retention > 0,
        })
    return out


def get_daily(conn, content_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT date, views, watch_min FROM content_daily "
        "WHERE content_id=? ORDER BY date", (content_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def get_retention(conn, content_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT elapsed_pct, elapsed_sec, audience_pct FROM retention_points "
        "WHERE content_id=? ORDER BY elapsed_pct", (content_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def get_insights(conn, content_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT kind, headline, body, at_timestamp, source, created_at "
        "FROM insights WHERE content_id=? ORDER BY created_at DESC", (content_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def content_overview(conn) -> dict:
    """Top-line numbers for the Content tab header cards."""
    def n(sql, *p):
        return conn.execute(sql, p).fetchone()["n"]

    yt = n("SELECT COUNT(*) n FROM content WHERE platform='youtube'")
    ig = n("SELECT COUNT(*) n FROM content WHERE platform='instagram'")

    # Total views = sum of each content's latest snapshot.
    total_views = conn.execute("""
        SELECT COALESCE(SUM(s.views),0) n FROM content c
        JOIN content_stats s ON s.id = (
            SELECT id FROM content_stats WHERE content_id=c.id
            ORDER BY captured_at DESC LIMIT 1)
    """).fetchone()["n"]

    best = conn.execute("""
        SELECT c.title, c.platform, s.views FROM content c
        JOIN content_stats s ON s.id = (
            SELECT id FROM content_stats WHERE content_id=c.id
            ORDER BY captured_at DESC LIMIT 1)
        ORDER BY s.views DESC LIMIT 1
    """).fetchone()

    return {
        "youtube_count": yt,
        "instagram_count": ig,
        "total_count": yt + ig,
        "total_views": total_views,
        "best_title": (best["title"] if best else None),
        "best_platform": (best["platform"] if best else None),
        "best_views": (best["views"] if best else None),
        "connected": (yt + ig) > 0,
    }


def recommend_next(conn, fmt: str = "all") -> dict:
    """Data-driven 'what to make next' from PUBLIC YouTube videos with
    retention data. Compares avg % viewed across videos, splits shorts vs
    long-form, and surfaces concrete takeaways."""
    rows = conn.execute("""
        SELECT c.title, c.format, c.duration_sec,
               s.views, s.avg_pct_viewed
        FROM content c
        JOIN content_stats s ON s.id = (
            SELECT id FROM content_stats WHERE content_id=c.id
            ORDER BY captured_at DESC LIMIT 1)
        WHERE c.platform='youtube' AND COALESCE(c.privacy,'public')='public'
              AND s.avg_pct_viewed IS NOT NULL
    """).fetchall()

    vids = [dict(r) for r in rows]
    if fmt in ("short", "long"):
        vids = [v for v in vids if (v["format"] or "long") == fmt]

    if len(vids) < 2:
        return {"ok": False, "message":
                "Need at least 2 public videos with retention data. "
                "Run `sync-youtube` first, or unlisted videos won't count."}

    for v in vids:
        v["avg_pct"] = round(v["avg_pct_viewed"])
        v["views"] = v["views"] or 0
    ranked = sorted(vids, key=lambda v: v["avg_pct"], reverse=True)
    avg_pct = round(sum(v["avg_pct"] for v in vids) / len(vids))

    # shorts-vs-long comparison (only meaningful in 'all' mode)
    shorts = [v for v in vids if (v["format"] or "long") == "short"]
    longs = [v for v in vids if (v["format"] or "long") == "long"]
    takeaways = []
    if fmt == "all" and shorts and longs:
        s_avg = round(sum(v["avg_pct"] for v in shorts) / len(shorts))
        l_avg = round(sum(v["avg_pct"] for v in longs) / len(longs))
        better = "Shorts" if s_avg > l_avg else "Long-form"
        takeaways.append(
            f"{better} retain better for you ({s_avg}% shorts vs {l_avg}% long-form). "
            f"Lean into {better.lower()} next.")
    best = ranked[0]
    takeaways.append(
        f"Your best video keeps {best['avg_pct']}% of viewers - "
        f"'{best['title'][:50]}'. Make a follow-up in that lane.")
    worst = ranked[-1]
    if worst["avg_pct"] < avg_pct - 8:
        takeaways.append(
            f"'{worst['title'][:46]}' underperforms ({worst['avg_pct']}%). "
            f"Check its retention curve for where viewers leave.")
    takeaways.append(
        "Ask me 'why did retention drop on <title>' and I'll read the curve "
        "against the transcript for a fix.")

    return {
        "ok": True, "scope": fmt, "n": len(vids), "avg_pct": avg_pct,
        "top": ranked[:3], "bottom": ranked[-3:][::-1],
        "takeaways": takeaways,
    }


def add_insight(conn, content_id: int, headline: str, body: str,
                kind: str = "analysis", at_timestamp: str | None = None,
                source: str = "claude") -> int:
    """Write one analysis note. This is what Claude calls after reading a
    retention curve + transcript to explain a drop-off."""
    cur = conn.execute(
        "INSERT INTO insights (content_id, kind, headline, body, at_timestamp, source) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (content_id, kind, headline, body, at_timestamp, source),
    )
    conn.commit()
    return cur.lastrowid
