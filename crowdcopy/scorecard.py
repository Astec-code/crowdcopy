"""Aggregates avatar reactions into a scorecard. Deterministic - no LLM call."""
from collections import Counter

_CHOICE = {"yes": 1.0, "reluctant": 0.5, "maybe": 0.5, "no": 0.0}


def _choice(v):
    return _CHOICE.get(str(v).strip().lower(), 0.0)


def _num(v, hi=10.0):
    try:
        return max(0.0, min(hi, float(v))) / hi
    except (TypeError, ValueError):
        return 0.0


def _label(pct):
    if pct >= 70:
        return "Strong"
    if pct >= 45:
        return "Medium"
    return "Weak"


def _weights(reviews):
    raw = [max(0.0, float(r.get("persona_weight", 0) or 0)) for r in reviews]
    if sum(raw) <= 0:
        raw = [1.0] * len(reviews)
    total = sum(raw)
    return [w / total for w in raw]


def build_scorecard(reviews, label="copy", threshold=75):
    weights = _weights(reviews)

    def wavg(fn):
        return sum(fn(r) * w for r, w in zip(reviews, weights))

    open_rate = wavg(lambda r: _choice(r.get("would_open")))
    read_rate = wavg(lambda r: _choice(r.get("would_keep_reading")))
    reply_rate = wavg(lambda r: _choice(r.get("would_reply")))
    resonance = wavg(lambda r: _num(r.get("relates_to_me")))
    believability = wavg(lambda r: _num(r.get("believability")))
    spam_rate = sum(w for r, w in zip(reviews, weights) if r.get("spam_or_ai_flags"))

    score = round(100 * (
        0.22 * open_rate + 0.18 * read_rate + 0.30 * reply_rate
        + 0.18 * resonance + 0.12 * believability
    ))

    dimensions = {
        "Hook / subject strength": _label(open_rate * 100),
        "Holds attention": _label(read_rate * 100),
        "CTA clarity (reply intent)": _label(reply_rate * 100),
        "ICP resonance": _label(resonance * 100),
        "Believability": _label(believability * 100),
        "Spam / AI safety": _label((1 - spam_rate) * 100),
    }

    objections = Counter()
    for r in reviews:
        for o in r.get("objections", []):
            objections[str(o).strip()] += 1

    persona_rows = [{
        "persona": r.get("persona_name", "?"),
        "archetype": r.get("persona_archetype", ""),
        "weight_pct": r.get("persona_weight", 0),
        "would_open": r.get("would_open", "?"),
        "would_reply": r.get("would_reply", "?"),
        "believability": r.get("believability", "?"),
        "number_one_question": r.get("number_one_question", ""),
    } for r in reviews]

    return {
        "label": label,
        "score": score,
        "verdict": "Ready to send" if score >= threshold else "Needs revision",
        "rates": {
            "would_open": round(open_rate * 100),
            "keeps_reading": round(read_rate * 100),
            "would_reply": round(reply_rate * 100),
            "icp_resonance": round(resonance * 100),
            "believability": round(believability * 100),
            "spam_flagged": round(spam_rate * 100),
        },
        "dimensions": dimensions,
        "top_objections": [o for o, _ in objections.most_common(6)],
        "persona_rows": persona_rows,
    }
