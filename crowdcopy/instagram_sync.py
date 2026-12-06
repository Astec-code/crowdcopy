"""Instagram sync: pulls your account's Reels, public stats,
and insights into the shared SQLite content tables.

Auth model (read-only):
  - Long-lived User Access Token from Meta Developer Portal.
  - Requires scopes: instagram_basic, instagram_manage_insights
"""
from __future__ import annotations

import os
import requests
from datetime import datetime

from . import crm
from .config import Config

def get_instagram_token(cfg: Config) -> str:
    """Retrieve the Instagram Access Token from the environment or .env file."""
    token = os.environ.get("INSTAGRAM_ACCESS_TOKEN")
    if not token:
        print("ERROR: INSTAGRAM_ACCESS_TOKEN not found in environment.")
        print("Please follow the setup guide to generate a Long-Lived Access Token.")
        return ""
    return token

def fetch_recent_media(token: str, ig_user_id: str):
    """Fetch the latest media (Reels/Posts) for the Instagram account."""
    url = f"https://graph.facebook.com/v19.0/{ig_user_id}/media"
    params = {
        "fields": "id,caption,media_type,media_url,thumbnail_url,permalink,timestamp",
        "access_token": token,
        "limit": 50
    }
    resp = requests.get(url, params=params)
    if resp.status_code != 200:
        print(f"Error fetching media: {resp.text}")
        return []
    return resp.json().get("data", [])

def fetch_media_insights(token: str, media_id: str):
    """Fetch insights like reach, saves, plays for a specific media object."""
    url = f"https://graph.facebook.com/v19.0/{media_id}/insights"
    params = {
        "metric": "views,reach,saved,shares,total_interactions,ig_reels_avg_watch_time,ig_reels_video_view_total_time",
        "access_token": token
    }
    try:
        r = requests.get(url, params=params).json()
        if "error" in r:
            print(f"Error fetching insights for {media_id}: {json.dumps(r)}")
            return {}
            
        insights = {}
        for x in r.get("data", []):
            name = x.get("name")
            val = x.get("values", [{}])[0].get("value", 0)
            if name == "views":
                insights["plays"] = val
            else:
                insights[name] = val
        return insights
    except Exception as e:
        print(f"Error fetching insights for {media_id}: {e}")
        return {}

def sync_instagram_data(cfg: Config):
    """Main synchronization loop."""
    token = get_instagram_token(cfg)
    if not token:
        return
    
    ig_user_id = os.environ.get("INSTAGRAM_USER_ID")
    if not ig_user_id:
        print("ERROR: INSTAGRAM_USER_ID not found in environment.")
        return

    print("Fetching recent Instagram media...")
    media_items = fetch_recent_media(token, ig_user_id)
    
    with crm.get_conn(cfg) as conn:
        for item in media_items:
            ext_id = item.get("id")
            url = item.get("permalink", "")
            media_type = item.get("media_type", "")
            
            # The user explicitly stated: "I only care about reel"
            if media_type != "VIDEO":
                continue
                
            fmt = "reel"
            published_at = item.get("timestamp", "")
            caption = item.get("caption", "")
            thumb = item.get("thumbnail_url") or item.get("media_url", "")
            
            # Upsert content
            row = conn.execute("SELECT id FROM content WHERE platform='instagram' AND external_id=?", (ext_id,)).fetchone()
            if row:
                cid = row["id"]
                conn.execute(
                    "UPDATE content SET caption=?, url=?, thumbnail=?, published_at=?, format=?, updated_at=datetime('now') WHERE id=?",
                    (caption, url, thumb, published_at, fmt, cid)
                )
            else:
                cur = conn.execute(
                    "INSERT INTO content (platform, external_id, caption, url, thumbnail, published_at, format, privacy) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    ("instagram", ext_id, caption, url, thumb, published_at, fmt, "public")
                )
                cid = cur.lastrowid
            
            # Fetch insights
            insights = fetch_media_insights(token, ext_id)
            views = insights.get("plays", 0)
            reach = insights.get("reach", 0)
            shares = insights.get("shares", 0)
            saves = insights.get("saved", 0)
            
            avg_watch_sec = insights.get("ig_reels_avg_watch_time", 0) / 1000.0
            watch_min = insights.get("ig_reels_video_view_total_time", 0) / 60000.0
            
            # Save stats
            now = datetime.now().isoformat()
            conn.execute(
                "INSERT INTO content_stats (content_id, captured_at, views, reach, shares, saves, avg_watch_sec, watch_min) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (cid, now, views, reach, shares, saves, avg_watch_sec, watch_min)
            )
            print(f"Synced {fmt} {ext_id} - Views: {views}")
            
    print("Instagram sync complete!")

if __name__ == "__main__":
    sync_instagram_data(Config())
