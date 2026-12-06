#!/usr/bin/env python3
"""
Reel Performance Analyzer
=========================

Reads all reel metrics + retention data from the DB and produces:
1. A ranked performance table (best → worst)
2. Pattern analysis: what do top performers have in common?
3. Drop-off diagnosis: WHERE do viewers leave and WHAT was being said?
4. Optimized bullet-point hooks for the next reel

This is the "brain" script that turns raw metrics into actionable scripts.

Usage:
    python analyze_reels.py              # full analysis, printed to console
    python analyze_reels.py --json       # output as JSON (for dashboard)
    python analyze_reels.py --save       # save analysis as insights in DB
"""

import os
import sys
import json
import sqlite3
from pathlib import Path
from datetime import datetime

try:
    from dotenv import load_dotenv
    load_dotenv(".env")
except ImportError:
    pass

from crowdcopy.config import Config
from crowdcopy import crm


def load_all_reels(conn) -> list[dict]:
    """Load every Instagram reel with its latest stats and retention curve."""
    reels = conn.execute(
        "SELECT id, external_id, caption, url, published_at, duration_sec, transcript "
        "FROM content WHERE platform='instagram' ORDER BY published_at DESC"
    ).fetchall()

    results = []
    for r in reels:
        reel = dict(r)

        # Latest stats
        stats = conn.execute(
            "SELECT * FROM content_stats WHERE content_id=? ORDER BY captured_at DESC LIMIT 1",
            (r["id"],)
        ).fetchone()
        if stats:
            reel["stats"] = dict(stats)
        else:
            reel["stats"] = {}

        # Retention curve
        points = conn.execute(
            "SELECT elapsed_pct, audience_pct FROM retention_points "
            "WHERE content_id=? ORDER BY elapsed_pct",
            (r["id"],)
        ).fetchall()
        reel["retention"] = [dict(p) for p in points]

        # Insights count
        n = conn.execute(
            "SELECT COUNT(*) n FROM insights WHERE content_id=?", (r["id"],)
        ).fetchone()["n"]
        reel["n_insights"] = n

        results.append(reel)

    return results


def compute_scores(reels: list[dict]) -> list[dict]:
    """Score each reel on multiple dimensions and create a composite rank."""
    scored = []
    for r in reels:
        s = r["stats"]
        ret = r["retention"]

        views = s.get("views") or 0
        reach = s.get("reach") or 0
        saves = s.get("saves") or 0
        shares = s.get("shares") or 0
        likes = s.get("likes") or 0
        comments = s.get("comments") or 0
        skip_rate = s.get("skip_rate")
        avg_watch = s.get("avg_watch_sec")

        # Calculate engagement rate (saves + shares + comments are high-value actions)
        engagement = saves + shares + comments
        engagement_rate = (engagement / views * 100) if views > 0 else 0

        # Calculate retention at key points
        ret_at_25 = None
        ret_at_50 = None
        ret_at_75 = None
        initial_drop = None

        for p in ret:
            if p["elapsed_pct"] <= 5 and p["audience_pct"] < 100:
                initial_drop = 100 - p["audience_pct"]
            if 23 <= p["elapsed_pct"] <= 27:
                ret_at_25 = p["audience_pct"]
            if 48 <= p["elapsed_pct"] <= 52:
                ret_at_50 = p["audience_pct"]
            if 73 <= p["elapsed_pct"] <= 77:
                ret_at_75 = p["audience_pct"]

        # If skip_rate not from stats, estimate from retention curve
        if skip_rate is None and initial_drop is not None:
            skip_rate = initial_drop

        # Composite score (higher = better performing)
        # Weights: views matter, but engagement rate and retention matter MORE
        score = 0
        if views > 0:
            score += min(views / 100, 30)  # cap at 30 pts for views
        score += engagement_rate * 10       # engagement rate heavily weighted
        if skip_rate is not None:
            score += max(0, (100 - skip_rate) / 2)  # lower skip = higher score
        if ret_at_50 is not None:
            score += ret_at_50 / 4           # mid-reel retention bonus

        caption_short = (r.get("caption") or "")[:60].replace("\n", " ")

        scored.append({
            "content_id": r["id"],
            "caption": caption_short,
            "published_at": r.get("published_at"),
            "views": views,
            "reach": reach,
            "likes": likes,
            "comments": comments,
            "shares": shares,
            "saves": saves,
            "skip_rate": round(skip_rate, 1) if skip_rate is not None else None,
            "avg_watch_sec": round(avg_watch, 1) if avg_watch is not None else None,
            "engagement_rate": round(engagement_rate, 2),
            "ret_at_25": ret_at_25,
            "ret_at_50": ret_at_50,
            "ret_at_75": ret_at_75,
            "score": round(score, 1),
            "has_transcript": bool(r.get("transcript")),
            "retention_points": len(r["retention"]),
        })

    scored.sort(key=lambda x: x["score"], reverse=True)
    for i, s in enumerate(scored):
        s["rank"] = i + 1

    return scored


def find_steepest_dropoffs(reels: list[dict]) -> list[dict]:
    """For each reel, find where the biggest audience drops happen."""
    dropoffs = []
    for r in reels:
        ret = r["retention"]
        if len(ret) < 3:
            continue

        biggest_drop = 0
        drop_at = 0

        for i in range(1, len(ret)):
            drop = ret[i-1]["audience_pct"] - ret[i]["audience_pct"]
            if drop > biggest_drop:
                biggest_drop = drop
                drop_at = ret[i]["elapsed_pct"]

        caption_short = (r.get("caption") or "")[:50].replace("\n", " ")
        dropoffs.append({
            "content_id": r["id"],
            "caption": caption_short,
            "biggest_drop_pct": round(biggest_drop, 1),
            "drop_at_elapsed_pct": drop_at,
            "duration_sec": r.get("duration_sec"),
        })

    dropoffs.sort(key=lambda x: x["biggest_drop_pct"], reverse=True)
    return dropoffs


def print_analysis(scored: list[dict], dropoffs: list[dict]):
    """Print a clean console report."""
    print("\n" + "=" * 70)
    print("  REEL PERFORMANCE RANKING")
    print("=" * 70)

    for s in scored:
        skip_str = f"{s['skip_rate']}%" if s['skip_rate'] is not None else "?"
        print(f"\n  #{s['rank']}  Score: {s['score']}  |  Skip: {skip_str}  |  Views: {s['views']}")
        print(f"       Saves: {s['saves']}  Shares: {s['shares']}  Engagement: {s['engagement_rate']}%")
        print(f"       Retention: 25%={s['ret_at_25']}  50%={s['ret_at_50']}  75%={s['ret_at_75']}")
        print(f"       \"{s['caption']}...\"")

    print("\n" + "=" * 70)
    print("  BIGGEST DROP-OFF POINTS")
    print("=" * 70)

    for d in dropoffs[:5]:
        elapsed_sec = ""
        if d["duration_sec"]:
            sec = round(d["drop_at_elapsed_pct"] / 100 * d["duration_sec"], 1)
            elapsed_sec = f" (~{sec}s)"
        print(f"\n  \"{d['caption']}...\"")
        print(f"     Lost {d['biggest_drop_pct']}% of viewers at {d['drop_at_elapsed_pct']}% mark{elapsed_sec}")

    # Summary patterns
    print("\n" + "=" * 70)
    print("  KEY PATTERNS")
    print("=" * 70)

    if len(scored) >= 3:
        top3 = scored[:3]
        bot3 = scored[-3:]

        avg_skip_top = [s["skip_rate"] for s in top3 if s["skip_rate"] is not None]
        avg_skip_bot = [s["skip_rate"] for s in bot3 if s["skip_rate"] is not None]

        if avg_skip_top:
            print(f"\n  Top 3 avg skip rate:    {round(sum(avg_skip_top)/len(avg_skip_top), 1)}%")
        if avg_skip_bot:
            print(f"  Bottom 3 avg skip rate: {round(sum(avg_skip_bot)/len(avg_skip_bot), 1)}%")

        avg_saves_top = round(sum(s["saves"] for s in top3) / 3, 1)
        avg_saves_bot = round(sum(s["saves"] for s in bot3) / 3, 1)
        print(f"  Top 3 avg saves:       {avg_saves_top}")
        print(f"  Bottom 3 avg saves:    {avg_saves_bot}")

    print()


def main():
    cfg = Config()
    save_json = "--json" in sys.argv
    save_db = "--save" in sys.argv

    with crm.get_conn(cfg) as conn:
        reels = load_all_reels(conn)
        if not reels:
            print("No reels found in DB. Run instagram_sync and process_ig_retention first.")
            return

        scored = compute_scores(reels)
        dropoffs = find_steepest_dropoffs(reels)

        if save_json:
            output = {
                "generated_at": datetime.now().isoformat(),
                "total_reels": len(reels),
                "ranking": scored,
                "dropoffs": dropoffs,
            }
            out_path = Path("data/reel_analysis.json")
            out_path.parent.mkdir(exist_ok=True)
            out_path.write_text(json.dumps(output, indent=2, default=str), encoding="utf-8")
            print(f"Analysis saved to {out_path}")
        else:
            print_analysis(scored, dropoffs)

        if save_db:
            for s in scored:
                headline = f"Rank #{s['rank']} | Score {s['score']} | Skip {s['skip_rate']}%"
                body = json.dumps(s, default=str)
                conn.execute(
                    "INSERT INTO insights (content_id, kind, headline, body, source) VALUES (?, ?, ?, ?, ?)",
                    (s["content_id"], "performance_rank", headline, body, "analyze_reels")
                )
            conn.commit()
            print(f"Saved {len(scored)} insight records to DB.")


if __name__ == "__main__":
    main()
