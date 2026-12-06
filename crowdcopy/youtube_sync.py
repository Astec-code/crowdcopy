"""YouTube sync: pulls your channel's videos, public stats, audience-retention
curves, and top comments into the shared SQLite content tables.

Auth model (read-only, your own channel):
  - One-time OAuth via a Desktop client (client_secret.json you download from
    GCP). A browser opens once; the token is cached to credentials/youtube_token.json
    so future syncs are silent.
  - Scopes: youtube.readonly (catalog/stats/comments) + yt-analytics.readonly
    (retention + watch time).

APIs used:
  - YouTube Data API v3      -> channel, videos, stats, comments
  - YouTube Analytics API v2 -> audienceWatchRatio retention curve, watch time

Nothing here is destructive and no posting scopes are requested.
"""
from __future__ import annotations

import datetime
from pathlib import Path

from . import crm

SCOPES = [
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]


# ---------------- auth ----------------

def _paths(cfg):
    creds_dir = cfg.root / "credentials"
    creds_dir.mkdir(parents=True, exist_ok=True)
    # client_secret can live under a few common names; pick the first that exists.
    secret = None
    for name in ("youtube_client_secret.json", "client_secret.json"):
        p = creds_dir / name
        if p.exists():
            secret = p
            break
    token = creds_dir / "youtube_token.json"
    return secret, token


def get_services(cfg):
    """Return (data_api, analytics_api), running the OAuth dance if needed."""
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build

    secret, token = _paths(cfg)
    creds = None
    if token.exists():
        creds = Credentials.from_authorized_user_file(str(token), SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not secret:
                raise RuntimeError(
                    "Missing OAuth client secret. Download it from GCP and save as "
                    "credentials/youtube_client_secret.json (see setup steps)."
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(secret), SCOPES)
            # Opens a browser once; falls back to console if no browser.
            creds = flow.run_local_server(port=0)
        token.write_text(creds.to_json(), encoding="utf-8")

    data = build("youtube", "v3", credentials=creds, cache_discovery=False)
    analytics = build("youtubeAnalytics", "v2", credentials=creds, cache_discovery=False)
    return data, analytics


# ---------------- helpers ----------------

def _iso_duration_to_sec(iso: str) -> int:
    """PT#H#M#S -> seconds. Cheap parser, good enough for video lengths."""
    import re
    if not iso:
        return 0
    m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso)
    if not m:
        return 0
    h, mn, s = (int(x) if x else 0 for x in m.groups())
    return h * 3600 + mn * 60 + s


def _channel_uploads_playlist(data):
    resp = data.channels().list(part="contentDetails,snippet", mine=True).execute()
    items = resp.get("items", [])
    if not items:
        raise RuntimeError("No channel found for the authorized account.")
    ch = items[0]
    return ch["contentDetails"]["relatedPlaylists"]["uploads"], ch["snippet"]["title"]


def _all_upload_video_ids(data, uploads_playlist, limit=None):
    ids, page = [], None
    while True:
        resp = data.playlistItems().list(
            part="contentDetails", playlistId=uploads_playlist,
            maxResults=50, pageToken=page,
        ).execute()
        for it in resp.get("items", []):
            ids.append(it["contentDetails"]["videoId"])
            if limit and len(ids) >= limit:
                return ids
        page = resp.get("nextPageToken")
        if not page:
            return ids


def _video_details(data, video_ids):
    """Batch fetch snippet+stats+contentDetails+status (50 ids per call)."""
    out = {}
    for i in range(0, len(video_ids), 50):
        chunk = video_ids[i:i + 50]
        resp = data.videos().list(
            part="snippet,statistics,contentDetails,status", id=",".join(chunk)
        ).execute()
        for v in resp.get("items", []):
            out[v["id"]] = v
    return out


def _is_short(video_id: str, duration_sec: int) -> bool:
    """No official Shorts flag in the API. Heuristic: <=180s AND the
    /shorts/<id> URL resolves without redirecting to /watch."""
    if duration_sec > 181:
        return False  # Shorts are capped at 3 min; anything longer is long-form
    try:
        import urllib.request
        req = urllib.request.Request(
            f"https://www.youtube.com/shorts/{video_id}",
            method="HEAD", headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=8) as r:
            final = r.geturl()
        # If it stayed on /shorts/ it's a Short; if it bounced to /watch it's not.
        return "/shorts/" in final
    except Exception:
        # Network/HEAD blocked: fall back to duration-only guess.
        return duration_sec <= 60


def _video_analytics(analytics, video_id, published_at):
    """Per-video lifetime totals. Tries the rich metric set first (incl.
    thumbnail impressions + CTR, added to the API in Jan 2026); falls back to
    the basic set if this channel/account doesn't support them yet."""
    start = (published_at or "2005-01-01")[:10]
    end = datetime.date.today().isoformat()
    base = "estimatedMinutesWatched,averageViewDuration,averageViewPercentage,subscribersGained"
    rich = base + ",videoThumbnailImpressions,videoThumbnailImpressionsClickRate"
    for metrics in (rich, base):
        try:
            resp = analytics.reports().query(
                ids="channel==MINE", startDate=start, endDate=end,
                metrics=metrics, filters=f"video=={video_id}",
            ).execute()
        except Exception:
            continue
        rows = resp.get("rows") or []
        if not rows:
            return {}
        r = rows[0]
        try:
            out = {"watch_min": float(r[0]), "avg_view_sec": float(r[1]),
                   "avg_pct": float(r[2]), "subs_gained": int(r[3] or 0)}
            if metrics is rich and len(r) >= 6:
                out["impressions"] = int(r[4] or 0)
                # API returns the rate as a fraction; Studio shows percent.
                out["ctr"] = round(float(r[5] or 0) * 100, 1)
            return out
        except (TypeError, ValueError, IndexError):
            return {}
    return {}


def _daily_series(analytics, video_id, published_at):
    """Day-by-day views + watch minutes since publish (Studio-style graph)."""
    start = (published_at or "2005-01-01")[:10]
    end = datetime.date.today().isoformat()
    try:
        resp = analytics.reports().query(
            ids="channel==MINE", startDate=start, endDate=end,
            metrics="views,estimatedMinutesWatched",
            dimensions="day", filters=f"video=={video_id}",
            sort="day", maxResults=2000,
        ).execute()
    except Exception:
        return []
    out = []
    for row in resp.get("rows") or []:
        try:
            out.append({"date": row[0], "views": int(row[1] or 0),
                        "watch_min": float(row[2] or 0)})
        except (TypeError, ValueError, IndexError):
            continue
    return out


def _save_daily(conn, content_id, series):
    for d in series:
        conn.execute(
            "INSERT INTO content_daily (content_id, date, views, watch_min) "
            "VALUES (?,?,?,?) ON CONFLICT(content_id, date) DO UPDATE SET "
            "views=excluded.views, watch_min=excluded.watch_min",
            (content_id, d["date"], d["views"], d["watch_min"]),
        )


def _top_comments(data, video_id, limit=10):
    try:
        resp = data.commentThreads().list(
            part="snippet", videoId=video_id, maxResults=limit,
            order="relevance", textFormat="plainText",
        ).execute()
    except Exception:
        return []  # comments disabled, etc.
    out = []
    for it in resp.get("items", []):
        top = it["snippet"]["topLevelComment"]["snippet"]
        out.append({
            "author": top.get("authorDisplayName", ""),
            "text": top.get("textDisplay", ""),
            "likes": top.get("likeCount", 0),
        })
    return out


def _retention_curve(analytics, video_id, published_at):
    """Pull the 100-point audience-retention curve for one video.
    Returns list of {elapsed_pct, audience_pct}."""
    start = (published_at or "2005-01-01")[:10]
    end = datetime.date.today().isoformat()
    try:
        resp = analytics.reports().query(
            ids="channel==MINE",
            startDate=start, endDate=end,
            metrics="audienceWatchRatio",
            dimensions="elapsedVideoTimeRatio",
            filters=f"video=={video_id};audienceType==ORGANIC",
        ).execute()
    except Exception:
        return []
    pts = []
    for row in resp.get("rows", []) or []:
        # row = [elapsedVideoTimeRatio (0..1), audienceWatchRatio]
        try:
            pts.append({"elapsed_pct": round(float(row[0]) * 100, 2),
                        "audience_pct": round(float(row[1]) * 100, 2)})
        except (TypeError, ValueError, IndexError):
            continue
    return pts


# ---------------- write ----------------

def _upsert_content(conn, v, fmt, privacy, analytics_row, transcript=""):
    sn, st, cd = v["snippet"], v.get("statistics", {}), v.get("contentDetails", {})
    vid = v["id"]
    url = (f"https://youtube.com/shorts/{vid}" if fmt == "short"
           else f"https://youtube.com/watch?v={vid}")
    thumb = (sn.get("thumbnails", {}).get("medium") or sn.get("thumbnails", {}).get("default") or {}).get("url", "")
    dur = _iso_duration_to_sec(cd.get("duration", ""))
    row = conn.execute(
        "SELECT id FROM content WHERE platform='youtube' AND external_id=?", (vid,)
    ).fetchone()
    if row:
        cid = row["id"]
        conn.execute(
            "UPDATE content SET title=?, caption=?, url=?, thumbnail=?, published_at=?, "
            "duration_sec=?, format=?, privacy=?, updated_at=datetime('now') WHERE id=?",
            (sn.get("title"), sn.get("description", "")[:2000], url, thumb,
             sn.get("publishedAt"), dur, fmt, privacy, cid),
        )
    else:
        cur = conn.execute(
            "INSERT INTO content (platform, external_id, title, caption, url, thumbnail, "
            "published_at, duration_sec, format, privacy, transcript) "
            "VALUES ('youtube',?,?,?,?,?,?,?,?,?,?)",
            (vid, sn.get("title"), sn.get("description", "")[:2000], url, thumb,
             sn.get("publishedAt"), dur, fmt, privacy, transcript),
        )
        cid = cur.lastrowid
    # snapshot stats (one per day), including per-video watch-time analytics
    today = datetime.date.today().isoformat()
    conn.execute(
        "INSERT INTO content_stats (content_id, captured_at, views, likes, comments, "
        "avg_watch_sec, avg_pct_viewed, impressions, ctr, watch_min, subs_gained) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(content_id, captured_at) DO UPDATE SET "
        "views=excluded.views, likes=excluded.likes, comments=excluded.comments, "
        "avg_watch_sec=excluded.avg_watch_sec, avg_pct_viewed=excluded.avg_pct_viewed, "
        "impressions=excluded.impressions, ctr=excluded.ctr, "
        "watch_min=excluded.watch_min, subs_gained=excluded.subs_gained",
        (cid, today, int(st.get("viewCount", 0) or 0),
         int(st.get("likeCount", 0) or 0), int(st.get("commentCount", 0) or 0),
         analytics_row.get("avg_view_sec"), analytics_row.get("avg_pct"),
         analytics_row.get("impressions"), analytics_row.get("ctr"),
         analytics_row.get("watch_min"), analytics_row.get("subs_gained")),
    )
    return cid


def _save_retention(conn, content_id, points):
    if not points:
        return
    for p in points:
        conn.execute(
            "INSERT INTO retention_points (content_id, elapsed_pct, audience_pct) "
            "VALUES (?,?,?) ON CONFLICT(content_id, elapsed_pct) DO UPDATE SET "
            "audience_pct=excluded.audience_pct",
            (content_id, p["elapsed_pct"], p["audience_pct"]),
        )


def _save_comments(conn, content_id, comments):
    """Store top comments in the content row's caption sidecar? No — keep them
    as a compact insight so they show in the drawer without a new table."""
    if not comments:
        return
    # de-dupe: remove prior comment-dump insight for this video
    conn.execute("DELETE FROM insights WHERE content_id=? AND kind='comments'", (content_id,))
    body = "\n".join(f"• {c['text']}  ({c['likes']}♥ — {c['author']})" for c in comments[:10])
    conn.execute(
        "INSERT INTO insights (content_id, kind, headline, body, source) "
        "VALUES (?, 'comments', ?, ?, 'youtube')",
        (content_id, f"Top {len(comments[:10])} comments", body),
    )


# ---------------- entrypoint ----------------

def sync(cfg, conn, limit=None, with_comments=True, with_retention=True) -> dict:
    data, analytics = get_services(cfg)
    uploads, channel_title = _channel_uploads_playlist(data)
    video_ids = _all_upload_video_ids(data, uploads, limit=limit)
    details = _video_details(data, video_ids)

    report = {"channel": channel_title, "videos": 0, "retention": 0,
              "comments": 0, "shorts": 0, "long": 0, "unlisted": 0}
    for vid in video_ids:
        v = details.get(vid)
        if not v:
            continue
        dur = _iso_duration_to_sec(v.get("contentDetails", {}).get("duration", ""))
        privacy = v.get("status", {}).get("privacyStatus", "public")
        fmt = "short" if _is_short(vid, dur) else "long"
        arow = _video_analytics(analytics, vid, v["snippet"].get("publishedAt"))
        cid = _upsert_content(conn, v, fmt, privacy, arow)
        _save_daily(conn, cid, _daily_series(analytics, vid, v["snippet"].get("publishedAt")))
        report["videos"] += 1
        report["shorts" if fmt == "short" else "long"] += 1
        if privacy != "public":
            report["unlisted"] += 1
        if with_retention:
            pts = _retention_curve(analytics, vid, v["snippet"].get("publishedAt"))
            if pts:
                _save_retention(conn, cid, pts)
                report["retention"] += 1
        if with_comments:
            cs = _top_comments(data, vid, limit=10)
            if cs:
                _save_comments(conn, cid, cs)
                report["comments"] += 1
        conn.commit()
    return report
