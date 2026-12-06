"""Minimal Flask dashboard for the crowdcopy CRM. Read-mostly, with
buttons to mark a lead as Opened / Replied / Dead.

Run via: python -m crowdcopy dashboard
Opens at: http://127.0.0.1:5050
"""
from __future__ import annotations

import datetime
import webbrowser
from pathlib import Path
from threading import Timer

from .config import Config
from . import crm, content as content_mod

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"


def create_app():
    try:
        from flask import Flask, render_template, request, jsonify, redirect, url_for
    except ImportError as e:
        raise RuntimeError(
            "Flask not installed. Run: pip install flask"
        ) from e

    cfg = Config()
    app = Flask(__name__, template_folder=str(TEMPLATE_DIR))
    # Pick up template edits on every browser refresh — no server restart.
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    app.jinja_env.auto_reload = True

    def get_conn():
        return crm.get_conn(cfg)

    @app.route("/")
    def index():
        conn = get_conn()
        crm.init_db(conn)
        overview = crm.get_status_overview(conn)
        analytics = crm.get_analytics(conn)
        due = crm.get_due_today(conn)
        leads = crm.list_all_leads(conn)
        kanban = {
            "new": [l for l in leads if l["status"] == "new" and l["in_active_list"]],
            "awaiting": [l for l in leads if l["status"] == "awaiting_reply"],
            "replied": [l for l in leads if l["status"] == "replied"],
            "dead": [l for l in leads if l["status"] == "dead"],
        }
        
        today_date = datetime.date.today().isoformat()
        # Count videos/reels uploaded today
        c = conn.execute(
            "SELECT platform, count(*) FROM content WHERE substr(published_at, 1, 10) = ? GROUP BY platform",
            (today_date,)
        ).fetchall()
        content_counts = {row[0]: row[1] for row in c}
        
        return render_template(
            "dashboard.html",
            overview=overview,
            analytics=analytics,
            due=due,
            kanban=kanban,
            all_leads=leads,
            yt_count=content_counts.get("youtube", 0),
            ig_count=content_counts.get("instagram", 0),
            today=today_date,
        )

    @app.route("/content")
    def content_page():
        conn = get_conn()
        crm.init_db(conn)
        overview = content_mod.content_overview(conn)
        items = content_mod.list_content(conn)
        # attach retention + insights for the detail drawer (cheap at this scale)
        for it in items:
            it["retention"] = content_mod.get_retention(conn, it["id"])
            it["insights"] = content_mod.get_insights(conn, it["id"])
            it["daily"] = content_mod.get_daily(conn, it["id"])
        return render_template(
            "content.html",
            overview=overview,
            items=items,
            today=datetime.date.today().isoformat(),
        )

    @app.route("/api/mark", methods=["POST"])
    def api_mark():
        conn = get_conn()
        data = request.get_json(force=True)
        action = data.get("action")
        email = data.get("email")
        if not email:
            return jsonify({"ok": False, "error": "email required"}), 400
        if action == "opened":
            day = int(data.get("day", 0))
            ok = crm.mark_opened(conn, email, day=day)
        elif action == "unopened":
            day = int(data.get("day", 0))
            ok = crm.mark_unopened(conn, email, day=day)
        elif action == "replied":
            ok = crm.mark_replied(conn, email)
        elif action == "dead":
            ok = crm.mark_dead(conn, email)
        elif action == "sent":
            day = int(data.get("day", 0))
            date = data.get("date") or datetime.date.today().isoformat()
            crm.mark_sent(conn, email, day, sent_date=date)
            ok = True
        else:
            return jsonify({"ok": False, "error": f"unknown action {action}"}), 400
        return jsonify({"ok": ok})

    @app.route("/api/defer", methods=["POST"])
    def api_defer():
        """Push due items to a later date. Body: {to_date?, items:[{lead_id,day}]}"""
        conn = get_conn()
        data = request.get_json(force=True)
        to_date = data.get("to_date")
        if not to_date:
            to_date = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
        n = 0
        for it in (data.get("items") or []):
            lid = (it or {}).get("lead_id")
            if lid is None:
                continue
            crm.defer_due(conn, int(lid), int((it or {}).get("day", 0) or 0), to_date)
            n += 1
        return jsonify({"ok": True, "count": n, "to_date": to_date})

    @app.route("/api/lead/update", methods=["POST"])
    def api_lead_update():
        """Edit a lead. Body: {email, name?, notes?, all_emails?, priority?, instagram?, website?}"""
        conn = get_conn()
        data = request.get_json(force=True)
        email = data.get("email")
        if not email:
            return jsonify({"ok": False, "error": "email required"}), 400
        ok = crm.update_lead(
            conn, email,
            name=data.get("name"), notes=data.get("notes"),
            all_emails=data.get("all_emails"), priority=data.get("priority"),
            instagram=data.get("instagram"), website=data.get("website"),
        )
        return jsonify({"ok": ok})

    @app.route("/api/lead/log-send", methods=["POST"])
    def api_lead_log_send():
        """Manually record a send for a lead. Body: {email, day, date?}"""
        conn = get_conn()
        data = request.get_json(force=True)
        email = data.get("email")
        if not email:
            return jsonify({"ok": False, "error": "email required"}), 400
        day = int(data.get("day", 0) or 0)
        date = data.get("date") or datetime.date.today().isoformat()
        crm.mark_sent(conn, email, day, sent_date=date)
        return jsonify({"ok": True})

    @app.route("/api/bulk", methods=["POST"])
    def api_bulk():
        """Apply one action to many leads at once.
        Body: {action, items: [{email, day}, ...]}"""
        conn = get_conn()
        data = request.get_json(force=True)
        action = data.get("action")
        items = data.get("items") or []
        today = datetime.date.today().isoformat()
        count = 0
        for it in items:
            email = (it or {}).get("email")
            if not email:
                continue
            day = int((it or {}).get("day", 0) or 0)
            if action == "sent":
                crm.mark_sent(conn, email, day, sent_date=today)
                count += 1
            elif action == "opened":
                count += 1 if crm.mark_opened(conn, email, day=day) else 0
            elif action == "unopened":
                count += 1 if crm.mark_unopened(conn, email, day=day) else 0
            elif action == "replied":
                count += 1 if crm.mark_replied(conn, email) else 0
            elif action == "dead":
                count += 1 if crm.mark_dead(conn, email) else 0
            else:
                return jsonify({"ok": False, "error": f"unknown action {action}"}), 400
        return jsonify({"ok": True, "count": count})

    return app


def serve(port: int = 5050, open_browser: bool = True):
    app = create_app()
    url = f"http://127.0.0.1:{port}/"
    print(f"Dashboard running at {url}")
    print("Ctrl+C to stop.")
    if open_browser:
        Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=port, debug=False, use_reloader=False)
