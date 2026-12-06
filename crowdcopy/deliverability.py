"""Deliverability linter. Scores a cold email against 2026 spam/inbox-placement
rules BEFORE it gets sent, so nothing lands in spam or Promotions silently.

Based on 2026 deliverability research (Mailshake, Clay, Amplemarket):
- plain text, minimal/no links (1 max), under ~90 words
- no spam-trigger words, no ALL CAPS, no multiple exclamation marks
- natural language, no "marketing blast" signals

Usage in pipeline: `python -m crowdcopy lint` scores every draft in the queue.
Also importable: deliverability.score_email(subject, body) -> dict
"""
from __future__ import annotations

import re

# Spam-trigger words/phrases (2026 lists from Mailshake/Clay/Amplemarket).
# Matched case-insensitively as whole words/phrases.
SPAM_TRIGGERS = [
    "free", "100%", "guarantee", "guaranteed", "act now", "buy now",
    "click here", "limited time", "lowest price", "best price", "discount",
    "cash", "earn money", "extra income", "make money", "passive income",
    "risk-free", "no obligation", "winner", "congratulations", "urgent",
    "apply now", "order now", "exclusive deal", "this won't last",
    "double your", "increase sales", "amazing", "incredible", "miracle",
    "cheap", "bonus", "prize", "offer expires", "while supplies last",
    "no catch", "once in a lifetime", "instant", "billion", "million dollars",
]

# Words that are fine in normal speech but stack risk if several appear.
SOFT_RISK = ["deal", "offer", "save", "opportunity", "income", "revenue"]

URL_RE = re.compile(r"https?://\S+|www\.\S+|\b\S+\.(?:com|net|io|co|ai|org)\b", re.I)
ALLCAPS_RE = re.compile(r"\b[A-Z]{3,}\b")
EXCLAIM_RE = re.compile(r"!")


def _word_count(text: str) -> int:
    return len(re.findall(r"\b\w+\b", text or ""))


def _mobile_readability(body: str) -> dict:
    """Score how the email reads on a phone. The killer isn't total length,
    it's dense paragraphs and long sentences. Returns issues + penalty."""
    issues = []
    penalty = 0
    paras = [p.strip() for p in re.split(r"\n\s*\n", body or "") if p.strip()]

    # Dense paragraphs: any single paragraph over ~30 words is a mobile wall.
    dense = [p for p in paras if _word_count(p) > 30]
    if dense:
        penalty += min(15, 6 * len(dense))
        issues.append(f"{len(dense)} dense paragraph(s) (>30 words). Split one idea per line for mobile.")

    # Long sentences: any sentence over ~22 words reads heavy on a phone.
    sentences = re.split(r"(?<=[.!?])\s+", body or "")
    long_sents = [s for s in sentences if _word_count(s) > 22]
    if long_sents:
        penalty += min(10, 4 * len(long_sents))
        issues.append(f"{len(long_sents)} long sentence(s) (>22 words). Shorten to 8-14 words.")

    return {"penalty": penalty, "issues": issues,
            "paragraphs": len(paras),
            "longest_para_words": max((_word_count(p) for p in paras), default=0)}


# --- Hemingway-style prose checks (clarity, not spam) ---------------------
# Hemingway flags: long sentences (yellow 20+, red 30+), -ly adverbs (weak
# verbs), passive voice ("to be" + past participle), and wordy/complex phrases.
# We adapt the spirit for cold email: punchy, active, plain. Cold email wants
# even shorter sentences than prose, so we flag at lower thresholds.

# Common wordy phrases -> simpler swaps (the "purple" complex-phrase check).
WORDY_PHRASES = {
    "in order to": "to",
    "in order for": "for",
    "due to the fact that": "because",
    "at this point in time": "now",
    "a number of": "several",
    "the majority of": "most",
    "in the event that": "if",
    "with regard to": "about",
    "in terms of": "in",
    "for the purpose of": "to",
    "utilize": "use",
    "leverage": "use",
    "facilitate": "help",
    "endeavor": "try",
    "subsequently": "then",
    "additionally": "also",
    "however,": "but",
    "therefore": "so",
    "prior to": "before",
    "in addition to": "besides",
    "as a result of": "from",
}

# Passive voice: "to be" + (optional adverb/being/been) + past participle.
# Participle = a regular -ed/-en/-wn word OR a common irregular one. We require
# the participle to be a real one (not "is rarely a problem", a copula+noun).
_BE = r"(?:is|are|was|were|be|been|being|am)"
_IRREGULAR_PP = (r"lost|sent|built|made|done|seen|given|taken|written|driven|"
                 r"shown|held|kept|left|told|paid|sold|won|begun|run")
_PASSIVE_RE = re.compile(
    rf"\b{_BE}\b\s+(?:\w+ly\s+|being\s+|been\s+)?"
    rf"(?:\b\w+(?:ed|en|wn|ung)\b|\b(?:{_IRREGULAR_PP})\b)", re.I)
_ADVERB_RE = re.compile(r"\b\w+ly\b", re.I)
# -ly words that aren't really weak-verb adverbs (keep these)
_ADVERB_OK = {"only", "early", "reply", "family", "really", "actually",
              "weekly", "monthly", "quarterly", "likely", "ugly", "italy"}


def _hemingway(body: str) -> dict:
    """Hemingway-style clarity check tuned for cold email. Returns penalty +
    a readable grade-ish summary. Lower hard-sentence count = punchier."""
    issues = []
    warnings = []
    penalty = 0
    text = body or ""

    sentences = [s for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    word_counts = [_word_count(s) for s in sentences]

    # Hard (red) sentences: 25+ words in cold email is a wall.
    red = [s for s, w in zip(sentences, word_counts) if w >= 25]
    if red:
        penalty += min(12, 5 * len(red))
        issues.append(f"HEMINGWAY: {len(red)} very hard sentence(s) (25+ words). Break them.")
    # Hard-ish (yellow) sentences: 18-24 words.
    yellow = [s for s, w in zip(sentences, word_counts) if 18 <= w < 25]
    if len(yellow) >= 2:
        penalty += 4
        warnings.append(f"HEMINGWAY: {len(yellow)} hard sentences (18-24 words). Shorter punches harder.")

    # Adverbs (weak verbs).
    adverbs = [w for w in _ADVERB_RE.findall(text) if w.lower() not in _ADVERB_OK]
    if len(adverbs) >= 2:
        penalty += min(6, 2 * (len(adverbs) - 1))
        warnings.append(f"HEMINGWAY: adverbs weaken verbs: {', '.join(adverbs[:4])}. Cut or use a stronger verb.")

    # Passive voice.
    passives = _PASSIVE_RE.findall(text)
    if passives:
        penalty += min(8, 4 * len(passives))
        issues.append(f"HEMINGWAY: {len(passives)} passive-voice phrase(s). Make it active (you do X, not X is done).")

    # Wordy phrases.
    low = text.lower()
    found_wordy = [(p, s) for p, s in WORDY_PHRASES.items() if p in low]
    if found_wordy:
        penalty += min(8, 3 * len(found_wordy))
        swaps = "; ".join(f"'{p}' -> '{s}'" for p, s in found_wordy[:3])
        issues.append(f"HEMINGWAY: wordy phrases. Swap {swaps}.")

    avg_words = round(sum(word_counts) / len(word_counts), 1) if word_counts else 0
    # Rough "punchiness": share of sentences <= 12 words. Higher = punchier.
    punchy = sum(1 for w in word_counts if w <= 12)
    punchy_pct = round(100 * punchy / len(word_counts)) if word_counts else 0

    return {
        "penalty": penalty,
        "issues": issues,
        "warnings": warnings,
        "avg_sentence_words": avg_words,
        "punchy_pct": punchy_pct,
        "hard_sentences": len(red),
    }


def score_email(subject: str, body: str) -> dict:
    """Return a deliverability report with a 0-100 score and specific issues.
    Higher score = safer for inbox placement."""
    issues = []
    warnings = []
    score = 100
    full = f"{subject}\n{body}".lower()

    # --- spam trigger words ---
    found_triggers = []
    for trig in SPAM_TRIGGERS:
        # word-boundary match for single words; substring for phrases
        pat = r"\b" + re.escape(trig) + r"\b" if " " not in trig else re.escape(trig)
        if re.search(pat, full):
            found_triggers.append(trig)
    if found_triggers:
        penalty = min(40, 8 * len(found_triggers))
        score -= penalty
        issues.append(f"Spam-trigger words ({penalty} pts): {', '.join(found_triggers)}")

    # --- soft risk word pile-up ---
    # These are normal business words (offer, revenue, funnel-adjacent). They
    # only matter in real pile-ups, and even then it's a warning, not a score
    # hit — penalizing them was punishing good emails for using plain language.
    soft_found = [w for w in SOFT_RISK if re.search(r"\b" + re.escape(w) + r"\b", full)]
    if len(soft_found) >= 4:
        warnings.append(f"Several business words stacked (fine, just noting): {', '.join(soft_found)}")

    # --- links ---
    links = URL_RE.findall(body or "")
    if len(links) > 1:
        score -= 15
        issues.append(f"{len(links)} links found (1 max for cold). Each extra link raises spam score.")
    elif len(links) == 1:
        warnings.append("1 link present. Fine, but zero links is safest for the first cold touch.")

    # --- word count ---
    # the creator's approved style runs ~100-115 words and flows well; that is NOT
    # a problem. Only flag genuine pitch-length (140+) as an issue, and 125-140
    # as a soft warning. Mobile readability is handled separately by paragraph
    # density, which matters far more than raw word count for his flowing voice.
    wc = _word_count(body)
    if wc > 160:
        score -= 12
        issues.append(f"Body is {wc} words. Past ~150 it reads as a pitch, trim it.")
    elif wc > 130:
        score -= 4
        warnings.append(f"Body is {wc} words. Fine if it flows, but watch for bloat past 150.")
    elif wc < 25:
        warnings.append(f"Body is only {wc} words. Might read as too thin / bot-like.")

    # --- ALL CAPS ---
    caps = [w for w in ALLCAPS_RE.findall(body or "") if w not in ("VSL", "CTA", "IG", "DM", "AI", "SEO", "UK", "US", "PS")]
    if caps:
        score -= min(12, 4 * len(caps))
        issues.append(f"ALL-CAPS words (scam signal): {', '.join(caps)}")

    # --- exclamation marks ---
    excl = len(EXCLAIM_RE.findall(body or ""))
    if excl >= 2:
        score -= 10
        issues.append(f"{excl} exclamation marks. Multiple '!' reads as spam.")
    elif excl == 1:
        warnings.append("1 exclamation mark. Cold email rarely needs even one.")

    # --- em-dash AI tell ---
    if "—" in (body or "") or "–" in (body or ""):
        score -= 5
        warnings.append("Em-dash present. Reads as AI-written; use commas or new sentences.")

    # --- mobile readability (dense paragraphs / long sentences) ---
    # Weighted heavier than spam-word nitpicks: dense blocks are the #1 reason
    # an otherwise-good email reads badly on a phone (60-70% of opens).
    mob = _mobile_readability(body)
    if mob["penalty"]:
        score -= mob["penalty"] * 2
        for i in mob["issues"]:
            issues.append("MOBILE: " + i)

    # --- Hemingway clarity (active voice, no adverbs, punchy sentences) ---
    hem = _hemingway(body)
    if hem["penalty"]:
        score -= hem["penalty"]
        issues.extend(hem["issues"])
        warnings.extend(hem["warnings"])

    # --- subject checks ---
    if subject:
        if re.search(r"\b(free|act now|guarantee|\$\$\$)\b", subject, re.I):
            score -= 12
            issues.append("Subject contains a hard spam word.")
        if EXCLAIM_RE.search(subject) or "?" in subject:
            warnings.append("Subject has ! or ? — both can dent open rate in cold.")

    score = max(0, min(100, score))
    grade = ("A - inbox-safe" if score >= 90 else
             "B - minor risk" if score >= 75 else
             "C - needs work" if score >= 60 else
             "D - likely spam/Promotions")

    return {
        "score": score,
        "grade": grade,
        "word_count": wc,
        "links": len(links),
        "paragraphs": mob["paragraphs"],
        "longest_para_words": mob["longest_para_words"],
        "avg_sentence_words": hem["avg_sentence_words"],
        "punchy_pct": hem["punchy_pct"],
        "issues": issues,
        "warnings": warnings,
    }
