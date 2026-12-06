#!/usr/bin/env python3
"""
Process Instagram Reel Dashboard Screenshots -> DB
===================================================

Reads from screenshots/
Moves to screenshots/processed/
Matches the 11 `reelX` folders 1-to-1 with the 11 main IG reels in the database (ordered by date).
Extracts metrics and retention curves.
"""
import os
import re
import json
import sqlite3
import shutil
from collections import defaultdict
from google import genai
from google.genai import types

def main():
    if not os.path.exists("screenshots"):
        os.makedirs("screenshots")
        return

    processed_dir = "screenshots/processed"
    os.makedirs(processed_dir, exist_ok=True)

    db_path = "data/crm.db"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    # Fetch exactly the 11 IG reels currently in the DB (since trial ones were deleted)
    rows = conn.execute("SELECT id, caption, published_at FROM content WHERE platform='instagram' ORDER BY published_at ASC").fetchall()
    
    # Create mapping array
    # unique_reels[0] corresponds to reel1
    # unique_reels[10] corresponds to reel11
    unique_reels = [dict(r) for r in rows]
    print(f"Found {len(unique_reels)} main IG reels in the DB.")
    
    # Group files by prefix (e.g. reel1_1.jpeg -> reel1)
    groups = defaultdict(list)
    for f in os.listdir("screenshots"):
        if not f.lower().endswith(('.png', '.jpg', '.jpeg', '.webp')):
            continue
        match = re.match(r"(reel\d+)", f, re.IGNORECASE)
        if match:
            group = match.group(1).lower()
            groups[group].append(os.path.join("screenshots", f))

    if not groups:
        print("No grouped screenshots found in screenshots/ folder.")
        return

    client = genai.Client(vertexai=True, project='funnel-audit-492008', location='us-central1')

    prompt = """
    You are an Instagram Insights extraction bot.
    I am giving you multiple screenshots from the SAME Instagram Reel's insights dashboard.
    Extract the following metrics exactly as shown:
    1. Plays (Views)
    2. Reach
    3. Likes
    4. Comments
    5. Shares
    6. Saves
    7. Average watch time (in seconds, convert e.g., '0:03' to 3)
    8. Skip rate (percentage number only, e.g. 77.2 for 77.2%)
    9. Initial impressions (if visible)

    ALSO, you must carefully read the Audience Retention graph if present.
    (Note: If the screenshots do NOT contain an Audience Retention graph, just output an empty array for retention_curve).
    Extract EVERY point on the curve as a pair of [percentage_of_video_elapsed, percentage_of_audience_retained].
    For example, if the video is 15s long, and at 3s it's 80%, that's [20, 80].
    
    ALSO, extract ANY Demographic data you can find in the screenshots (e.g., Follower vs Non-follower reach, Top age ranges, Top Genders, Top Cities/Countries).
    Structure this neatly inside the "demographics" object. If none are visible, leave it empty.
    
    Output ONLY a valid JSON object matching this exact structure, with no markdown formatting or extra text:
    {
      "metrics": {
        "plays": 1234,
        "reach": 1000,
        "likes": 50,
        "comments": 5,
        "shares": 10,
        "saves": 20,
        "avg_watch_time_sec": 3,
        "skip_rate_pct": 77.2,
        "impressions": 1500
      },
      "retention_curve": [
        [0, 100],
        [10, 85],
        [20, 70]
      ],
      "demographics": {
        "followers_reached": 1500,
        "non_followers_reached": 8500,
        "top_age_ranges": {"18-24": "30%", "25-34": "50%"},
        "top_genders": {"Men": "80%", "Women": "20%"},
        "top_locations": {"New York": "5%", "Los Angeles": "4%"}
      }
    }
    If a metric is not visible, use null.
    """

    for group_name, files in sorted(groups.items(), key=lambda x: int(x[0].replace('reel', ''))):
        idx = int(group_name.replace('reel', '')) - 1
        
        if idx >= len(unique_reels) or idx < 0:
            print(f"Error: {group_name} asks for index {idx}, but we only have {len(unique_reels)} reels in DB. Skipping.")
            continue
            
        content_id = unique_reels[idx]['id']
        caption = (unique_reels[idx]['caption'] or "")[:30]
            
        print(f"--- Processing {group_name} ({len(files)} images) -> Content ID: {content_id} ({caption}) ---")
        
        # Prepare parts
        contents = [types.Part.from_text(text=prompt)]
        for f in sorted(files):
            try:
                with open(f, "rb") as img:
                    contents.append(
                        types.Part.from_bytes(
                            data=img.read(),
                            mime_type="image/jpeg"
                        )
                    )
            except Exception as e:
                print(f"Failed to read {f}: {e}")
                
        print("Calling Gemini 2.5 Pro on Vertex AI...")
        try:
            response = client.models.generate_content(
                model='gemini-2.5-pro',
                contents=contents,
                config=types.GenerateContentConfig(
                    temperature=0.0,
                    response_mime_type="application/json",
                )
            )
            
            data = json.loads(response.text.strip("```json\n").strip("```"))
            metrics = data.get("metrics", {})
            retention = data.get("retention_curve", [])
            demographics = data.get("demographics", {})
            demographics_json_str = json.dumps(demographics) if demographics else None
            
            # Save metrics
            from datetime import datetime
            today = datetime.now().strftime("%Y-%m-%d")
            existing = conn.execute(
                "SELECT id FROM content_stats WHERE content_id=? AND captured_at LIKE ?",
                (content_id, today + "%")
            ).fetchone()
            
            field_map = {
                "plays": "views",
                "reach": "reach",
                "likes": "likes",
                "comments": "comments",
                "shares": "shares",
                "saves": "saves",
                "avg_watch_time_sec": "avg_watch_sec",
                "skip_rate_pct": "skip_rate",
                "impressions": "impressions",
            }
            
            if existing:
                for src_key, db_col in field_map.items():
                    val = metrics.get(src_key)
                    if val is not None:
                        conn.execute(f"UPDATE content_stats SET {db_col}=? WHERE id=?", (val, existing["id"]))
                if demographics_json_str:
                    conn.execute("UPDATE content_stats SET demographics_json=? WHERE id=?", (demographics_json_str, existing["id"]))
            else:
                cols = ["content_id", "captured_at"]
                vals = [content_id, datetime.now().isoformat()]
                for src_key, db_col in field_map.items():
                    val = metrics.get(src_key)
                    if val is not None:
                        cols.append(db_col)
                        vals.append(val)
                if demographics_json_str:
                    cols.append("demographics_json")
                    vals.append(demographics_json_str)
                placeholders = ", ".join(["?"] * len(vals))
                col_str = ", ".join(cols)
                conn.execute(f"INSERT INTO content_stats ({col_str}) VALUES ({placeholders})", vals)
                
            # Save retention curve
            if retention:
                conn.execute("DELETE FROM retention_points WHERE content_id=?", (content_id,))
                for pt in retention:
                    if len(pt) >= 2:
                        conn.execute(
                            "INSERT INTO retention_points (content_id, elapsed_pct, audience_pct, elapsed_sec) VALUES (?, ?, ?, ?)",
                            (content_id, pt[0], pt[1], 0)
                        )
                print(f"Saved {len(retention)} retention curve points!")
            else:
                print("No retention curve extracted. (Likely none provided by Instagram for this reel).")
                
            conn.commit()
            
            # Move processed
            for f in files:
                shutil.move(f, os.path.join(processed_dir, os.path.basename(f)))
                
        except Exception as e:
            print(f"Error processing {group_name}: {e}")

    print("DONE! Check the dashboard.")

if __name__ == "__main__":
    main()
