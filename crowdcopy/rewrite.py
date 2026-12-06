"""Copywriter agent - rewrites the copy using avatar feedback + scorecard."""

REWRITE_SYSTEM = (
    "You are a world-class cold-email copywriter. You rewrite cold emails so they get "
    "opened, read, and replied to - without sounding like AI, hype, or mass mail. You "
    "keep the sender's authentic voice: tight, plain-spoken, specific, no fluff words. "
    "Every line earns the next. You write for one human reading on a phone."
)


def _feedback_digest(reviews) -> str:
    blocks = []
    for r in reviews:
        blocks.append(
            f"[{r.get('persona_name', '?')} - {r.get('persona_archetype', '')}]\n"
            f"  open={r.get('would_open')}, keep_reading={r.get('would_keep_reading')}, "
            f"reply={r.get('would_reply')}, believability={r.get('believability')}/10\n"
            f"  first impression: {r.get('first_impression', '')}\n"
            f"  #1 question: {r.get('number_one_question', '')}\n"
            f"  would reply faster if: {r.get('what_would_make_me_reply_faster', '')}\n"
            f"  objections: {'; '.join(r.get('objections', [])) or 'none'}\n"
            f"  spam/AI flags: {'; '.join(r.get('spam_or_ai_flags', [])) or 'none'}"
        )
    return "\n\n".join(blocks)


def rewrite_copy(cfg, llm, email, reviews, scorecard):
    rates = scorecard["rates"]
    objections = "\n".join("- " + o for o in scorecard["top_objections"]) or "- (none surfaced)"
    prompt = f"""SENDER'S ORIGINAL COLD EMAIL - keep this voice, do not make it longer or more corporate:

SUBJECT: {email.get('subject', '')}

{email.get('body', '')}

------------------------------------------------------------
HOW {len(reviews)} SYNTHETIC PROSPECTS REACTED:

{_feedback_digest(reviews)}

------------------------------------------------------------
SCORECARD: would-open {rates['would_open']}%, keeps-reading {rates['keeps_reading']}%, \
would-reply {rates['would_reply']}%, ICP resonance {rates['icp_resonance']}%, \
believability {rates['believability']}% - overall {scorecard['score']}/100 ({scorecard['verdict']}).

TOP OBJECTIONS TO NEUTRALISE:
{objections}

------------------------------------------------------------
Rewrite the email so it fixes the leaks above. Requirements:
- Keep the sender's voice - punchy, plain, specific. Do NOT add fluff or hype.
- Open with a line that earns the second line. Kill anything that reads as templated or AI.
- One clear, low-friction call to action.
- Short enough to read on a phone in under 20 seconds.
- You may use {{first_name}} and {{opening}} as placeholders if a personalized slot helps.

Return ONLY a JSON object with these keys:
- subject_variants: array of exactly 3 subject lines, strongest first
- body: the rewritten email body as a single string (do NOT include the subject line in it)
- changes: array of the specific changes you made and the reason for each"""

    result = llm.json("rewrite", REWRITE_SYSTEM, prompt, temperature=0.7)
    variants = result.get("subject_variants") or []
    if isinstance(variants, str):
        variants = [variants]
    return {
        "subject_variants": [str(s).strip() for s in variants if str(s).strip()][:3],
        "body": str(result.get("body", "")).strip(),
        "changes": [str(c).strip() for c in (result.get("changes") or []) if str(c).strip()],
    }
