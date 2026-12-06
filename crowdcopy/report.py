"""Renders the human-readable review report (REPORT.md)."""


def _bar(pct, width=20):
    fill = int(round(max(0, min(100, pct)) / 100 * width))
    return "#" * fill + "-" * (width - fill)


def render_report(email, original_sc, optimized_sc, optimized_copy, reviews):
    lines = []
    add = lines.append

    add("# CrowdCopy - Cold Email Review\n")

    add("## Verdict\n")
    add(f"- **Original copy:** {original_sc['score']}/100 - {original_sc['verdict']}")
    if optimized_sc:
        delta = optimized_sc["score"] - original_sc["score"]
        add(f"- **Optimized copy:** {optimized_sc['score']}/100 - {optimized_sc['verdict']}")
        add(f"- **Lift:** {'+' if delta >= 0 else ''}{delta} points")
    add("")

    add("## Scorecard\n")
    add("| Dimension | Original | Optimized |")
    add("|---|---|---|")
    for d in original_sc["dimensions"]:
        o = original_sc["dimensions"][d]
        n = optimized_sc["dimensions"][d] if optimized_sc else "-"
        add(f"| {d} | {o} | {n} |")
    add("")

    add("### Original - predicted rates\n")
    for k, v in original_sc["rates"].items():
        add(f"- {k.replace('_', ' ').title()}: `{_bar(v)}` {v}%")
    add("")

    add("## Top objections to fix\n")
    for o in original_sc["top_objections"]:
        add(f"- {o}")
    if not original_sc["top_objections"]:
        add("- (none surfaced)")
    add("")

    add("## Persona scorecard\n")
    add("| Persona | Weight | Would open | Would reply | Believability | #1 question |")
    add("|---|---|---|---|---|---|")
    for row in original_sc["persona_rows"]:
        add(f"| {row['persona']} ({row['archetype']}) | {row['weight_pct']}% "
            f"| {row['would_open']} | {row['would_reply']} | {row['believability']}/10 "
            f"| {row['number_one_question']} |")
    add("")

    if optimized_copy:
        add("## Optimized copy\n")
        add("**Subject options:**\n")
        for s in optimized_copy["subject_variants"]:
            add(f"- {s}")
        add("\n**Body:**\n")
        add("```")
        add(optimized_copy["body"])
        add("```\n")
        add("**What changed:**\n")
        for c in optimized_copy["changes"]:
            add(f"- {c}")
        add("")

    add("## Full avatar reactions\n")
    for r in reviews:
        add(f"### {r.get('persona_name')} - {r.get('persona_archetype')}\n")
        add(f"- Evaluation lens: {r.get('evaluation_lens', '')}")
        add(f"- First impression: {r.get('first_impression', '')}")
        add(f"- Would open: **{r.get('would_open')}** | keep reading: **{r.get('would_keep_reading')}** "
            f"| would reply: **{r.get('would_reply')}**")
        add(f"- Relates to me: {r.get('relates_to_me')}/10 | Believability: {r.get('believability')}/10")
        add(f"- #1 question: {r.get('number_one_question', '')}")
        add(f"- Would reply faster if: {r.get('what_would_make_me_reply_faster', '')}")
        if r.get("objections"):
            add(f"- Objections: {'; '.join(r['objections'])}")
        if r.get("spam_or_ai_flags"):
            add(f"- Spam/AI flags: {'; '.join(r['spam_or_ai_flags'])}")
        add(f"- Verdict: {r.get('verdict', '')}")
        add("")

    return "\n".join(lines)
