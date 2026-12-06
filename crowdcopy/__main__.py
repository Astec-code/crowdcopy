"""CrowdCopy CLI.   Run:  python -m crowdcopy <command> [options]"""
import argparse
import sys
from pathlib import Path

from .config import Config
from .llm import LLM
from .util import ensure_dir, now_stamp, parse_email_file, write_json


def _make(mock=False):
    cfg = Config()
    if mock:
        cfg.raw.setdefault("llm", {})
        cfg.raw["llm"]["provider"] = "mock"
    return cfg, LLM(cfg)


def cmd_personas(args):
    from .leads import load_leads
    from .personas import build_personas
    cfg, llm = _make(args.mock)
    leads = []
    try:
        leads = load_leads(cfg.leads_csv())
    except FileNotFoundError:
        print("(no lead CSV found - building personas from ICP notes only)")
    count = cfg.get("personas", "count", default=10)
    print(f"Building {count} personas via {llm.provider}...")
    personas = build_personas(cfg, llm, leads=leads)
    print(f"\n{len(personas)} personas written to {cfg.personas_path}\n")
    for p in personas:
        print(f"  - {p['name']} ({p['archetype']}) - {p['weight_pct']}%")
    print(f"\nLLM calls: {llm.calls}   cache hits: {llm.cache_hits}")
    return 0


def cmd_review(args):
    from .avatars import review_with_avatars
    from .personas import load_personas
    from .report import render_report
    from .rewrite import rewrite_copy
    from .scorecard import build_scorecard

    cfg, llm = _make(args.mock)
    personas = load_personas(cfg)
    if not personas:
        print("No personas yet. Run first:  python -m crowdcopy personas")
        return 1
    email = parse_email_file(args.copy)
    threshold = int(cfg.get("review", "score_threshold", default=75))
    print(f"Reviewing '{args.copy}' with {len(personas)} avatars via {llm.provider}...")

    reviews = review_with_avatars(cfg, llm, personas, email)
    original_sc = build_scorecard(reviews, "original", threshold)
    print(f"  Original: {original_sc['score']}/100 - {original_sc['verdict']}")

    optimized_sc = optimized_copy = None
    feedback_reviews = reviews
    if not args.no_rewrite:
        max_iter = int(cfg.get("review", "max_rewrite_iterations", default=2))
        current = email
        scorecard_for_rewrite = original_sc
        for it in range(1, max_iter + 1):
            optimized_copy = rewrite_copy(cfg, llm, current, feedback_reviews, scorecard_for_rewrite)
            subject = optimized_copy["subject_variants"][0] if optimized_copy["subject_variants"] else current["subject"]
            current = {"subject": subject, "body": optimized_copy["body"]}
            feedback_reviews = review_with_avatars(cfg, llm, personas, current)
            optimized_sc = build_scorecard(feedback_reviews, f"optimized-v{it}", threshold)
            scorecard_for_rewrite = optimized_sc
            print(f"  Rewrite v{it}: {optimized_sc['score']}/100 - {optimized_sc['verdict']}")
            if optimized_sc["score"] >= threshold:
                break

    run_dir = ensure_dir(cfg.runs_dir / now_stamp())
    write_json(run_dir / "original_review.json",
               {"email": email, "scorecard": original_sc, "reviews": reviews})
    if optimized_sc:
        write_json(run_dir / "optimized_review.json",
                   {"copy": optimized_copy, "scorecard": optimized_sc, "reviews": feedback_reviews})
        subject = optimized_copy["subject_variants"][0] if optimized_copy["subject_variants"] else ""
        (run_dir / "optimized_email.md").write_text(
            f"Subject: {subject}\n\n{optimized_copy['body']}\n", encoding="utf-8")
    (run_dir / "REPORT.md").write_text(
        render_report(email, original_sc, optimized_sc, optimized_copy, reviews), encoding="utf-8")

    print(f"\nReport:  {run_dir / 'REPORT.md'}")
    print(f"LLM calls: {llm.calls}   cache hits: {llm.cache_hits}")
    return 0


def cmd_leads(args):
    from .leads import summarize, sync_leads
    cfg, _ = _make()
    leads = sync_leads(cfg)
    s = summarize(leads)
    print(f"{s['total']} leads - {s['with_email']} with email, {s['without_email']} without")
    print(f"By priority: {s['by_priority']}")
    print(f"Already contacted: {s['already_contacted']}")
    print(f"Written to {cfg.leads_json_path}")
    return 0


def cmd_draft(args):
    from .leads import load_leads
    from .personalize import personalize, write_review_queue
    from .personas import load_personas
    cfg, llm = _make(args.mock)
    template = parse_email_file(args.template)
    leads = load_leads(cfg.leads_csv())
    if args.priority:
        leads = [ld for ld in leads if ld["priority"].lower() == args.priority.lower()]
    if args.limit:
        leads = leads[:args.limit]
    personas = load_personas(cfg)
    print(f"Personalizing for {len(leads)} leads via {llm.provider}...")
    drafts = personalize(cfg, llm, template, leads, personas, followups_path=args.followups)
    write_review_queue(cfg, drafts)
    approved = sum(1 for d in drafts if d["approved"])
    print(f"{len(drafts)} drafts written to {cfg.outbox_dir / 'review_queue'}")
    print(f"{approved} pre-approved (auto_send={cfg.get('send', 'auto_send', default=False)})")
    print("Review them, then:  python -m crowdcopy approve --all")
    return 0


def cmd_approve(args):
    from .sender import set_approval
    cfg, _ = _make()
    n = set_approval(cfg, approved=not args.revoke, only_id=args.id)
    print(f"{'Revoked' if args.revoke else 'Approved'} {n} draft(s).")
    return 0


def cmd_harvest(args):
    from .harvest import harvest_csv
    cfg, _ = _make()
    csv_path = Path(args.csv) if args.csv else None
    if not csv_path:
        # default: newest new_candidates_*.csv
        cands = sorted((cfg.root / "leads").glob("new_candidates_*.csv"))
        if not cands:
            print("No new_candidates_*.csv found. Run `find-leads` first or pass --csv")
            return 1
        csv_path = cands[-1]
    print(f"Harvesting emails for {csv_path.name}...")
    report = harvest_csv(csv_path, only_missing=not args.all, sleep_between=args.sleep)
    print(f"\nTotal rows: {report['total']}   Checked: {report['checked']}   "
          f"Found new: {report['found']}   Skipped: {report['skipped']}")
    return 0


def cmd_find_leads(args):
    from .leadgen import find_leads, DEFAULT_HASHTAGS
    cfg, _ = _make()
    hashtags = [h.strip().lstrip("#") for h in (args.hashtags or "").split(",") if h.strip()] or DEFAULT_HASHTAGS
    print(f"Hashtags: {', '.join('#' + h for h in hashtags)}")
    report = find_leads(cfg, hashtags=hashtags,
                        posts_per_hashtag=args.posts_per_hashtag,
                        enrich_limit=args.enrich_limit)
    print(f"\nPosts scraped: {report['posts']}   New handles: {report['new_handles']}   "
          f"Enriched: {report['enriched']}")
    if report.get("output_path"):
        print(f"Saved to: {report['output_path']}")
        print(f"\nTop 10 candidates by score:")
        for c in report["candidates"][:10]:
            email_tag = f"[{c['email']}]" if c["email"] else "[no email]"
            print(f"  [{c['priority']}/{c['score']:>3}] {c['name'][:30]:<30}  "
                  f"@{c['handle'][:22]:<22}  {c['followers']:>7,} followers  {email_tag}")
    return 0


def cmd_crm_init(args):
    import datetime as _dt
    from . import crm
    cfg, _ = _make()
    conn = crm.get_conn(cfg)
    crm.init_db(conn)
    report = crm.sync_from_csv(cfg, conn)
    print(f"CRM init: +{report['added']} new, {report['updated']} updated, "
          f"{report['removed_from_active']} kept-but-removed-from-CSV")
    if args.backfill_yesterday:
        sent = (_dt.date.today() - _dt.timedelta(days=1)).isoformat()
        backfill: list[tuple[str, str]] = []  # (email, name) pairs
        for email, name in backfill:
            crm.find_or_create_lead(conn, email, name=name, in_active=True)
            crm.mark_sent(conn, email, day=0, sent_date=sent,
                          subject="Funnel workflow review for the new quarter")
        print(f"Backfilled {len(backfill)} Day-0 sends as of {sent}")
    return 0


def cmd_crm_status(args):
    from . import crm
    cfg, _ = _make()
    conn = crm.get_conn(cfg)
    crm.init_db(conn)
    overview = crm.get_status_overview(conn)
    due = crm.get_due_today(conn)
    print("=== CRM status ===")
    print(f"  Active leads in CSV : {overview['total_active']}")
    print(f"  Total tracked       : {overview['total_tracked']}")
    print(f"  Day-0 sent          : {overview['day0_sent']}")
    print(f"  Awaiting reply      : {overview['awaiting']}")
    print(f"  Opens               : {overview['opens']}")
    print(f"  Replied             : {overview['replied']}")
    print(f"  Dead/opted out      : {overview['dead']}")
    print()
    print(f"=== Due today ({len(due)}) ===")
    if not due:
        print("  Nothing due. Quiet day.")
        return 0
    backlog = [d for d in due if d["type"] == "day_0_backlog"]
    follow = [d for d in due if d["type"] == "followup"]
    if backlog:
        print(f"  Day-0 backlog ({len(backlog)}):")
        for d in backlog:
            print(f"    [{d['priority']:6}] {d['name']:30}  {d['email']}")
    if follow:
        print(f"  Scheduled follow-ups ({len(follow)}):")
        for d in follow:
            print(f"    Day {d['day']:>2} [{d['priority']:6}] {d['name']:25}  "
                  f"(Day-0 was {d['day0_date']})")
    return 0


def cmd_crm_mark_sent(args):
    from . import crm
    cfg, _ = _make()
    conn = crm.get_conn(cfg)
    crm.init_db(conn)
    crm.mark_sent(conn, args.email, day=args.day, sent_date=args.date)
    print(f"Marked {args.email} as sent (Day {args.day}, {args.date or 'today'})")
    return 0


def cmd_crm_mark_replied(args):
    from . import crm
    cfg, _ = _make()
    conn = crm.get_conn(cfg)
    crm.init_db(conn)
    ok = crm.mark_replied(conn, args.email)
    print("Marked replied." if ok else f"No lead with email {args.email}")
    return 0


def cmd_crm_mark_opened(args):
    from . import crm
    cfg, _ = _make()
    conn = crm.get_conn(cfg)
    crm.init_db(conn)
    ok = crm.mark_opened(conn, args.email, day=args.day)
    print("Marked opened." if ok else f"No send found for {args.email} Day {args.day}")
    return 0


def cmd_sync_gmail(args):
    from . import crm, gmail_sync
    cfg, _ = _make()
    conn = crm.get_conn(cfg)
    crm.init_db(conn)
    print(f"Syncing Gmail via IMAP (last {args.days} days, "
          f"{'dry run' if args.dry_run else 'live'}) ...")
    try:
        report = gmail_sync.sync_all(cfg, conn, since_days=args.days, dry_run=args.dry_run)
    except Exception as e:
        print(f"ERROR: {e}")
        print("Check that SMTP_USERNAME and SMTP_PASSWORD are set in .env, "
              "and IMAP access is enabled in Gmail settings.")
        return 1

    s = report["sent"]
    i = report["inbox"]
    print()
    print("Sent folder:")
    print(f"  Scanned: {s['scanned']}   Matched to leads: {s['matched']}   "
          f"Skipped (warmup): {s['skipped_warmup']}   Skipped (unknown lead): {s['skipped_no_lead']}")
    for m in s["marked"][:20]:
        print(f"    + {m['email']}  Day {m['day']}  sent {m['sent_at']}")
    if len(s["marked"]) > 20:
        print(f"    (+ {len(s['marked']) - 20} more)")

    print()
    print("Inbox:")
    print(f"  Scanned: {i['scanned']}   Replies from leads: {i['matched']}   "
          f"Skipped (warmup): {i['skipped_warmup']}   Skipped (unknown sender): {i['skipped_no_lead']}")
    for m in i["marked_replied"][:20]:
        print(f"    + {m['email']}  replied (from {m['from']})")
    return 0


def cmd_dashboard(args):
    from .dashboard import serve
    serve(port=args.port, open_browser=not args.no_browser)
    return 0


def cmd_sync_youtube(args):
    from . import crm, youtube_sync
    cfg, _ = _make()
    conn = crm.get_conn(cfg)
    crm.init_db(conn)
    print("Syncing YouTube (a browser may open once for sign-in)...")
    try:
        report = youtube_sync.sync(
            cfg, conn, limit=args.limit,
            with_comments=not args.no_comments,
            with_retention=not args.no_retention,
        )
    except Exception as e:
        print(f"ERROR: {e}")
        return 1
    print(f"\nChannel: {report['channel']}")
    print(f"  Videos synced     : {report['videos']}  "
          f"({report['long']} long-form, {report['shorts']} shorts)")
    print(f"  Unlisted/private  : {report['unlisted']}")
    print(f"  Retention curves  : {report['retention']}")
    print(f"  Comment sets      : {report['comments']}")
    print("\nOpen the dashboard -> Content analytics to see them.")
    return 0


def cmd_recommend(args):
    from . import crm, content
    cfg, _ = _make()
    conn = crm.get_conn(cfg)
    crm.init_db(conn)
    rec = content.recommend_next(conn, fmt=args.format)
    if not rec.get("ok"):
        print(rec.get("message", "Not enough data yet."))
        return 0
    print(f"=== Next-video recommendation ({rec['scope']}) ===\n")
    print(f"Public videos analyzed : {rec['n']}")
    print(f"Avg retention          : {rec['avg_pct']}%")
    print()
    print("TOP performers (do more like these):")
    for v in rec["top"]:
        print(f"  [{v['format'][:5]:5}] {v['avg_pct']:>3}% kept · {v['views']:>5,} views · {v['title'][:46]}")
    print("\nWEAKEST (study the drop-off):")
    for v in rec["bottom"]:
        print(f"  [{v['format'][:5]:5}] {v['avg_pct']:>3}% kept · {v['views']:>5,} views · {v['title'][:46]}")
    print("\nTakeaways:")
    for t in rec["takeaways"]:
        print(f"  - {t}")
    return 0


def cmd_lint(args):
    import glob, json
    from .deliverability import score_email
    files = sorted(glob.glob(str(Path("outbox/review_queue/*.json"))))
    if args.email:
        files = [f for f in files if args.email.lower() in json.load(open(f, encoding="utf-8")).get("email", "").lower()]
    if not files:
        print("No drafts found in outbox/review_queue/. Run `draft` first.")
        return 1
    total = 0
    worst = []
    print(f"Deliverability lint - {len(files)} draft(s)\n" + "=" * 60)
    for f in files:
        d = json.load(open(f, encoding="utf-8"))
        rep = score_email(d.get("subject", ""), d.get("body", ""))
        total += rep["score"]
        flag = "OK " if rep["score"] >= 90 else ("!! " if rep["score"] < 75 else " . ")
        print(f"{flag}[{rep['score']:>3}] {rep['grade']:<22} {d['lead_name'][:24]:<24} "
              f"({rep['word_count']}w, avg {rep['avg_sentence_words']}w/sentence, {rep['punchy_pct']}% punchy)")
        if rep["issues"]:
            for i in rep["issues"]:
                print(f"        ISSUE: {i}")
        if args.verbose and rep["warnings"]:
            for w in rep["warnings"]:
                print(f"        warn:  {w}")
        if rep["score"] < 75:
            worst.append((rep["score"], d["lead_name"]))
    print("=" * 60)
    print(f"Average score: {total // len(files)}/100")
    if worst:
        print(f"Needs attention: {', '.join(n for _, n in sorted(worst))}")
    else:
        print("All drafts are inbox-safe (B or better).")
    return 0


def cmd_budget(args):
    from .apify_tokens import balances, read_ledger, _token_id
    results = balances()
    if not results:
        print("No Apify tokens configured in .env")
        return 1

    print(f"Apify spend across {len(results)} account(s) (real numbers from Apify API):")
    print("=" * 80)
    print(f"  {'Slot':<22} {'Email / username':<28}  {'Spent':>8}  {'Limit':>7}  {'Left':>8}")
    print("-" * 80)

    total_spent = 0.0
    total_limit = 0.0
    unknown = 0
    for r in results:
        if not r["valid"]:
            err = (r.get("error") or "?")[:40]
            print(f"  {r['var']:<22} ERROR: {err}")
            continue
        email = (r.get("email") or "?")[:26]
        spent = r.get("usage")
        limit = float(r.get("limit") or 10)
        if spent is None:
            unknown += 1
            note = r.get("usage_note", "no usage data")
            print(f"  {r['var']:<22} {email:<28}  {'?':>8}  ${limit:>5.2f}  {'?':>8}  ({note})")
            continue
        left = limit - spent
        total_spent += spent
        total_limit += limit
        print(f"  {r['var']:<22} {email:<28}  ${spent:>6.2f}  ${limit:>5.2f}  ${left:>6.2f}")

    print("-" * 80)
    if total_limit:
        print(f"  {'TOTAL':<22} {'':<28}  ${total_spent:>6.2f}  ${total_limit:>5.2f}  ${total_limit - total_spent:>6.2f}")
    if unknown:
        print(f"\n  ({unknown} account(s) returned no usage data — dashboard is source of truth)")

    # Optional: per-project breakdown from the local ledger (when --details)
    if getattr(args, "details", False):
        ledger = read_ledger()
        if ledger:
            by_project: dict = {}
            for e in ledger:
                p = e.get("project", "?")
                by_project[p] = by_project.get(p, 0) + float(e.get("estimated_cost_usd", 0) or 0)
            if by_project:
                print()
                print("Local ledger (estimates only, by project):")
                for proj, cost in sorted(by_project.items(), key=lambda x: -x[1]):
                    print(f"  {proj:<20} ${cost:>7.2f}")
    return 0


def cmd_discover(args):
    from .discover import discover_reels
    cfg, _ = _make()
    report = discover_reels(cfg, limit=args.limit, priority=args.priority,
                            results_per_profile=args.results_per_profile,
                            force=args.force)
    print(f"Scrape targets: {report['scrape_targets']}   "
          f"Direct reels (no scrape): {report['direct_reels']}   "
          f"New URLs found: {report['found']}")
    for a in report["appended"]:
        print(f"  + {a['key']}  ->  {a['url']}")
    for m in report["missing"]:
        print(f"  ? {m['key']}  ({m['reason']})")
    if report["found"]:
        print("\nNext:  python -m crowdcopy transcribe")
    return 0


def cmd_transcribe(args):
    from .transcribe import transcribe_all
    cfg, _ = _make()
    print(f"Transcribing reels from {cfg.get('transcribe', 'reel_urls_path', default='leads/reel_urls.txt')}...")
    report = transcribe_all(cfg, force=args.force)
    if report.get("message"):
        print(report["message"])
        return 0
    print(f"Processed: {report['processed']}   Skipped (already done): {report['skipped']}   Errors: {len(report['errors'])}")
    for s in report["saved"]:
        print(f"  + {s['key']}  ({s['chars']} chars) -> {s['path']}")
    for e in report["errors"]:
        print(f"  ! {e['key']}: {e['error']}")
    return 0


def cmd_send(args):
    from .sender import send_drafts
    cfg, _ = _make()
    report = send_drafts(cfg, live=args.live)
    if report.get("dry_run"):
        print(f"DRY RUN - {report['approved']} approved draft(s) would be sent "
              f"({report['skipped_unapproved']} not approved).")
        for e in report["would_send_to"]:
            print(f"  -> {e}")
        print("\nAdd --live to actually send.")
    elif report["approved"] == 0:
        print("Nothing to send - no approved drafts. Run:  python -m crowdcopy approve --all")
    else:
        print(f"Sent {report['sent']}/{report['approved']} approved "
              f"({report['skipped_unapproved']} unapproved skipped).")
        for err in report["errors"]:
            print(f"  ERROR {err['email']}: {err['error']}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="crowdcopy", description="CrowdCopy - synthetic-audience cold email optimizer")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("personas", help="build the synthetic persona library")
    p.add_argument("--mock", action="store_true", help="dry-run with no API calls")
    p.set_defaults(func=cmd_personas)

    p = sub.add_parser("review", help="avatar-review and optimize a piece of copy")
    p.add_argument("--copy", required=True, help="path to the email file (Subject: line + body)")
    p.add_argument("--no-rewrite", action="store_true", help="review only, skip the rewrite")
    p.add_argument("--mock", action="store_true", help="dry-run with no API calls")
    p.set_defaults(func=cmd_review)

    p = sub.add_parser("leads", help="parse the prospect CSV into clean records")
    p.set_defaults(func=cmd_leads)

    p = sub.add_parser("draft", help="personalize an approved template across all leads")
    p.add_argument("--template", required=True, help="path to the approved email template")
    p.add_argument("--followups", default="inbox/followups.md",
                   help="path to the follow-up sequence markdown (default: inbox/followups.md)")
    p.add_argument("--priority", help="only leads with this priority (High/Medium/Low)")
    p.add_argument("--limit", type=int, help="cap the number of leads")
    p.add_argument("--mock", action="store_true", help="dry-run with no API calls")
    p.set_defaults(func=cmd_draft)

    p = sub.add_parser("approve", help="approve drafts in the review queue")
    p.add_argument("--all", action="store_true", help="approve every draft (default)")
    p.add_argument("--id", help="approve a single draft by id")
    p.add_argument("--revoke", action="store_true", help="revoke approval instead")
    p.set_defaults(func=cmd_approve)

    p = sub.add_parser("harvest", help="fill in missing emails by scraping websites in a candidate CSV")
    p.add_argument("--csv", help="path to candidate CSV (default: newest new_candidates_*.csv)")
    p.add_argument("--all", action="store_true", help="re-fetch even for rows that already have an email")
    p.add_argument("--sleep", type=float, default=0.5, help="seconds between requests (default 0.5)")
    p.set_defaults(func=cmd_harvest)

    p = sub.add_parser("crm-init", help="initialize the SQLite CRM from the current CSV")
    p.add_argument("--backfill-yesterday", action="store_true",
                   help="mark the 10 leads you sent yesterday as Day-0 sent")
    p.set_defaults(func=cmd_crm_init)

    p = sub.add_parser("status", help="pipeline overview + what's due today")
    p.set_defaults(func=cmd_crm_status)

    p = sub.add_parser("mark-sent", help="mark a lead as sent on a given day")
    p.add_argument("--email", required=True)
    p.add_argument("--day", type=int, default=0, help="0 for Day-0, or 3/7/12/18/25")
    p.add_argument("--date", help="YYYY-MM-DD, defaults to today")
    p.set_defaults(func=cmd_crm_mark_sent)

    p = sub.add_parser("mark-opened", help="mark an email as opened (Mailsuite told you)")
    p.add_argument("--email", required=True)
    p.add_argument("--day", type=int, default=0)
    p.set_defaults(func=cmd_crm_mark_opened)

    p = sub.add_parser("mark-replied", help="lead replied, stop the sequence")
    p.add_argument("--email", required=True)
    p.set_defaults(func=cmd_crm_mark_replied)

    p = sub.add_parser("sync-gmail", help="read-only Gmail sync via IMAP (uses SMTP app password)")
    p.add_argument("--days", type=int, default=30, help="how far back to scan (default 30)")
    p.add_argument("--dry-run", action="store_true", help="report matches without writing to CRM")
    p.set_defaults(func=cmd_sync_gmail)

    p = sub.add_parser("dashboard", help="open the local CRM dashboard in your browser")
    p.add_argument("--port", type=int, default=5050)
    p.add_argument("--no-browser", action="store_true")
    p.set_defaults(func=cmd_dashboard)

    p = sub.add_parser("sync-youtube", help="pull your YouTube videos, stats, retention & comments")
    p.add_argument("--limit", type=int, help="cap number of videos (default: all)")
    p.add_argument("--no-comments", action="store_true", help="skip fetching top comments")
    p.add_argument("--no-retention", action="store_true", help="skip retention curves")
    p.set_defaults(func=cmd_sync_youtube)

    p = sub.add_parser("recommend", help="data-driven next-video recommendation from your YouTube analytics")
    p.add_argument("--format", choices=["all", "short", "long"], default="all",
                   help="analyze only shorts, only long-form, or both (default)")
    p.set_defaults(func=cmd_recommend)

    p = sub.add_parser("lint", help="score drafts for deliverability (spam triggers, links, length)")
    p.add_argument("--email", help="lint only the draft for this email")
    p.add_argument("--verbose", action="store_true", help="also show warnings, not just issues")
    p.set_defaults(func=cmd_lint)

    p = sub.add_parser("budget", help="show Apify usage / remaining credit per configured token")
    p.add_argument("--details", action="store_true",
                   help="also show per-project breakdown from the local ledger")
    p.set_defaults(func=cmd_budget)

    p = sub.add_parser("find-leads", help="discover NEW leads matching the ICP via IG hashtag scrape")
    p.add_argument("--hashtags", help="comma-separated list (no #). Default: ICP-aligned set")
    p.add_argument("--posts-per-hashtag", type=int, default=30,
                   help="posts to pull per hashtag (default 30)")
    p.add_argument("--enrich-limit", type=int, default=80,
                   help="how many unique profiles to enrich with bio/followers (default 80)")
    p.set_defaults(func=cmd_find_leads)

    p = sub.add_parser("discover", help="auto-find latest IG reel URL per lead via Apify")
    p.add_argument("--limit", type=int, help="cap the number of leads")
    p.add_argument("--priority", help="only leads with this priority (High/Medium/Low)")
    p.add_argument("--results-per-profile", type=int, default=3,
                   help="how many recent posts to fetch per profile (cost knob, default 3)")
    p.add_argument("--force", action="store_true", help="re-discover even if already in reel_urls.txt")
    p.set_defaults(func=cmd_discover)

    p = sub.add_parser("transcribe", help="pull IG reel audio + transcribe locally (free)")
    p.add_argument("--force", action="store_true", help="re-transcribe even if a file already exists")
    p.set_defaults(func=cmd_transcribe)

    p = sub.add_parser("send", help="send approved drafts (dry run unless --live)")
    p.add_argument("--live", action="store_true", help="actually send the emails")
    p.set_defaults(func=cmd_send)

    args = parser.parse_args(argv)
    return args.func(args) or 0


if __name__ == "__main__":
    sys.exit(main())
