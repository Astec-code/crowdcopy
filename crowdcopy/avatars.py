"""Runs every persona over a piece of copy and collects their reactions in parallel."""
from concurrent.futures import ThreadPoolExecutor

from .util import as_list


def _system_prompt(p: dict) -> str:
    def lst(key):
        return "; ".join(p.get(key, [])) or "-"
    return (
        f"You ARE {p['name']} - {p.get('archetype', '')}.\n\n"
        f"WHO YOU ARE\n{p.get('summary', '')}\n"
        f"Role: {p.get('role', '')}\n"
        f"Business stage: {p.get('business_stage', '')}\n"
        f"Awareness stage: {p.get('awareness_stage', '')}\n"
        f"How you think and speak: {p.get('voice', '')}\n\n"
        f"WHAT MATTERS TO YOU\n"
        f"Your pains: {lst('pains')}\n"
        f"Your desires: {lst('desires')}\n"
        f"What makes you hesitate: {lst('objections')}\n"
        f"What makes you instantly ignore an email: {lst('deal_breakers')}\n"
        f"What earns your trust: {lst('buying_triggers')}\n"
        f"What reads as hype or spam to you: {lst('scam_detector')}\n\n"
        "You just received a COLD EMAIL from a stranger. React exactly as you would in "
        "real life - honest, specific, in character. Do not be polite for its own sake. "
        "If it bores you, say so plainly. Answer only with the JSON object requested."
    )


def _review_prompt(email: dict, name: str) -> str:
    return (
        "The cold email landed in your inbox.\n\n"
        f"SUBJECT LINE: {email.get('subject', '')}\n\n"
        f"BODY:\n{email.get('body', '')}\n\n"
        f"---\nReact as yourself, {name}. Return ONLY a JSON object with these keys:\n"
        "- evaluation_lens: 1-2 sentences on the lens you are judging this through\n"
        "- first_impression: your honest gut reaction\n"
        "- relates_to_me: integer 0-10, how much this speaks to your real situation\n"
        '- would_open: "yes", "reluctant", or "no" - based ONLY on the subject line\n'
        '- would_keep_reading: "yes", "reluctant", or "no" - after the first 1-2 lines\n'
        '- would_reply: "yes", "maybe", or "no"\n'
        "- believability: integer 0-10\n"
        "- number_one_question: the one question you need answered before replying\n"
        "- what_would_make_me_reply_faster: the single change that would move you most\n"
        "- objections: array of your specific objections\n"
        "- spam_or_ai_flags: array - anything that reads as mass-mail, AI-written, or hype\n"
        "- verdict: one blunt sentence"
    )


def _review_one(llm, persona, email):
    review = llm.json(
        "avatar_review",
        _system_prompt(persona),
        _review_prompt(email, persona["name"]),
        temperature=0.85,
    )
    review = dict(review) if isinstance(review, dict) else {}
    for f in ("objections", "spam_or_ai_flags"):
        review[f] = as_list(review.get(f))
    review["persona_name"] = persona["name"]
    review["persona_archetype"] = persona.get("archetype", "")
    review["persona_weight"] = persona.get("weight_pct", 0.0)
    return review


def review_with_avatars(cfg, llm, personas, email):
    workers = max(1, int(cfg.get("review", "parallel_avatars", default=6)))
    reviews = [None] * len(personas)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_review_one, llm, p, email): i for i, p in enumerate(personas)}
        for fut, idx in futures.items():
            reviews[idx] = fut.result()
    return reviews
