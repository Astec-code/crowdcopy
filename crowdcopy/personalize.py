"""Personalizes an approved template for each lead and writes the review queue.

Each draft now carries:
  - the day-0 email (subject + body) personalized with an opening line
  - a 5-step follow-up sequence rendered from inbox/followups.md
  - optional `leak_hint` for the day-3 value bump, grounded in the lead's
    public content (Instagram reel transcript when one exists on disk)

ONE LLM call per batch of leads (default 12). The call returns the opening
line AND a short leak_hint per lead - both reused across all follow-ups so
we don't burn extra tokens.
"""
import re
from pathlib import Path

from .bios import load_bio, load_bio_opening
from .transcripts import load_transcript
from .util import ensure_dir, slugify, write_json

PERSONALIZE_SYSTEM = (
    "You write two things for cold emails to coaches, consultants, agency owners "
    "and course creators (NOT fitness): a personalized opening line AND a short "
    "observation about a likely funnel leak. Voice: peer founder noticing "
    "something, NOT doctor delivering diagnosis. Humble, observational, "
    "operator-minded. No fluff. No flattery.\n\n"
    "CRITICAL TONE RULE: avoid 'cocky' framings like 'the leak I'd bet on first', "
    "'I'd flag', 'this kills 30-40%', 'you're losing X buyers right now'. Those "
    "read as expert lecturing stranger. Instead frame as observation + pattern: "
    "'saw that the link in bio routes to X. Common pattern at this stage is "
    "20-30% drop-off before the offer.' Two short sentences, not one declarative "
    "diagnosis. The point is to share what you noticed, not deliver a verdict.\n\n"
    "MOBILE FORMAT: opening = ONE short sentence (≤18 words, ≤2 mobile lines). "
    "Observation = TWO short sentences split into separate paragraphs (each ≤2 "
    "mobile lines). Use a period to break, not a comma + 'which usually...'. "
    "Phones wrap at ~40 chars. Long compound sentences die there.\n\n"
    "VOICE RULES (from the creator's style):\n"
    "- Operator vocabulary OK: funnel, booking, drop, leak, page, opt-in, "
    "qualifier, traffic, conversion, offer, price point, mechanic.\n"
    "- BANNED words: leverage (as verb), optimize, synergy, streamline, "
    "amazing, incredible, impressed, 'love what you're building', game-changing, "
    "10x, revolutionize, ecosystem, partnership, transform, empower, journey.\n"
    "- BANNED phrases: 'I hope this finds you well', 'I came across', 'just "
    "wanted to reach out', 'quick question' as opener, 'I was impressed by'.\n"
    "- BANNED verbs in observations: 'kills', 'destroys', 'wrecks', 'murders'. "
    "Use softer 'loses', 'drops', 'bleeds', 'usually means', 'tends to'.\n"
    "- NO em-dashes (—). Use periods, commas, or hyphens between words.\n"
    "- Use contractions (you're, isn't, doesn't, we've).\n"
    "- Hedge openers: 'Saw your...', 'Watched your...', 'Caught your...'. "
    "Avoid 'Noticed you're shipping...' (sounds like grading).\n\n"
    "HARD RULE: never invent specifics. Do NOT claim 'saw your reel about X' "
    "unless that detail appears in the data. If no transcript, reference only "
    "what's verifiable: handle, niche, platforms they ship on."
)


def _persona_hint(personas):
    if not personas:
        return "Coaches, creators and agency owners with an audience and a paid offer."
    archs = "; ".join(str(p.get("archetype") or p.get("name", "")) for p in personas[:5])
    return f"Personas in this audience include: {archs}."


def _lead_block(ld, transcript, bio=""):
    block = (
        f"- id: {ld['email'] or ld['name']}\n"
        f"  name: {ld['name']}\n"
        f"  active on: {', '.join(ld['platforms']) or 'unknown'}\n"
        f"  website: {ld.get('website') or 'n/a'}"
    )
    if transcript:
        snippet = transcript[:800].replace("\n", " ")
        block += f"\n  recent reel transcript: {snippet}"
    elif bio:
        # Fallback grounding when no transcript exists: the lead's IG bio.
        block += f"\n  instagram bio (no reel transcript available): {bio}"
    return block


def _opening_prompt(rows, persona_hint):
    return (
        f"Audience context: {persona_hint}\n\n"
        "You are writing two pieces of a cold email for the creator, a funnel "
        "consultant. The email follows this fixed structure (you only fill the "
        "two blanks marked <<opening>> and <<observation>>):\n\n"
        "  <<opening>>\n"
        "  So I went and looked at your funnel.\n"
        "  I duplicated it and made a few tweaks. And guess what, <<observation>>\n"
        "  It's a really common problem. I've already done a quick audit on it for you, no charge.\n"
        "  Want me to send it over?\n"
        "  P.S. ...\n\n"
        "For each prospect below, return:\n"
        "  1. opening - ONE sentence. Format EXACTLY: 'Name, I saw your "
        "<their reel/content> and I completely agree with <their point/stance>.' "
        "RULES: reference the reel by its actual TOPIC or stance, do NOT re-narrate "
        "the plot. AGREE with the point they made. If a transcript is given, name "
        "the real idea/mantra from it. If NO transcript, reference their niche or "
        "what they ship, and agree with their general approach. Examples:\n"
        "    With transcript: 'Steph, I saw your Thailand villa reel and I "
        "completely agree with your this-or-something-better mindset.'\n"
        "    Without: 'Steph, I saw your recent reels on scaling lean and I "
        "completely agree with keeping the offer simple.'\n"
        "  2. observation - the back half of the sentence 'And guess what, "
        "<observation>' so it must flow naturally after that comma. Name the "
        "SPECIFIC leak you 'spotted'. STRICTLY ONE sentence, ≤22 words, ending "
        "with a period. Do NOT write a second sentence or add a follow-up "
        "explanation line - exactly one sentence. Do NOT use the word 'common' "
        "(the template already says 'a really common problem' right after, so "
        "repeating it is redundant). Example values for this field:\n"
        "    'I spotted the exact spot where you're losing leads before they even book a call.'\n"
        "    'I found where your content sends people in circles instead of to one clear next step.'\n"
        "    'your opt-in page is splitting attention across a few competing buttons.'\n"
        "  Use SOFT framing (losing, leaking, slipping), never 'kills/destroys'. "
        "Be specific to their funnel, not generic. Keep it tight: no comma-spliced "
        "second clause like '..., meaning you're losing...'. One clean idea, then stop.\n"
        "  NEVER use the word 'free' anywhere (spam-trigger). Say 'no charge' or "
        "'on me' if needed. This applies to the opening too, even if their own "
        "content uses 'free' - reword it.\n"
        "  3. leak_hint - ONE short phrase (≤12 words) naming the leak as a "
        "compact tag for follow-ups. Examples: 'booking page asking too much "
        "upfront', 'no nurture between opt-in and call'.\n\n"
        + "\n".join(rows)
        + "\n\nReturn ONLY a JSON object with one key 'openings': an array of objects, each "
        "with 'id' (matching the id above), 'opening', 'observation', and 'leak_hint'."
    )


def _clean_observation(obs: str) -> str:
    """Polish the observation. It flows AFTER 'And guess what,' so it should read
    naturally there: keep it to ONE sentence, lowercase the first letter (it's
    mid-sentence), ensure a terminal period, strip stray quotes. If the model
    returned 2+ sentences anyway, keep only the first (the template wants one)."""
    s = (obs or "").strip().strip('"').strip("'")
    if not s:
        return "i spotted the exact spot where you're losing leads before they even book a call."
    # Safety net: if the model added a 2nd sentence, keep only the first.
    parts = re.split(r"(?<=[.!?])\s+", s)
    if len(parts) > 1 and len(parts[0].split()) >= 6:
        s = parts[0].strip()
    # Strip comma-spliced run-on tails ("..., meaning/which means/so you...")
    # that make the line dense on mobile. Cut at the splice if the head still
    # stands on its own (>=6 words).
    m = re.search(r",\s+(meaning|which means|so that|so you|which is why)\b", s, re.I)
    if m and len(s[:m.start()].split()) >= 6:
        s = s[:m.start()].strip()
    # mid-sentence after a comma -> lowercase the first letter (unless it's "I")
    if len(s) > 1 and s[0].isupper() and not s.startswith("I "):
        s = s[0].lower() + s[1:]
    if s and s[-1] not in ".!?":
        s = s + "."
    return s


_DEFAULT_POSITIONING = "I build the backend systems that turn an audience into booked calls."


def _render(text, lead, opening, leak_hint="", observation="", positioning=""):
    out = text or ""
    out = out.replace("{first_name}", lead["first_name"])
    out = out.replace("{name}", lead["name"])
    out = out.replace("{opening}", opening)
    out = out.replace("{opening_line}", opening)
    out = out.replace("{observation}", _clean_observation(observation))
    out = out.replace("{positioning}", (positioning or "").strip() or _DEFAULT_POSITIONING)
    out = out.replace("{leak_hint}", leak_hint or "the step right before the booking call")
    return out.strip()


# ---------- follow-up parsing ----------

_SUBJECT_RE = re.compile(r"^\s*subject\s*[:\-]\s*(.*)$", re.IGNORECASE | re.MULTILINE)
_DAY_RE = re.compile(r"day\s*(\d+)", re.IGNORECASE)


def load_followups(path):
    """Parse inbox/followups.md into [{day, label, subject, body}]."""
    if not path:
        return []
    p = Path(path)
    if not p.exists():
        return []
    text = p.read_text(encoding="utf-8")
    parts = re.split(r"^##\s+", text, flags=re.MULTILINE)
    blocks = []
    for chunk in parts[1:]:
        header, _, rest = chunk.partition("\n")
        header = header.strip()
        day_m = _DAY_RE.search(header)
        if not day_m:
            continue
        day = int(day_m.group(1))
        subj_m = _SUBJECT_RE.search(rest)
        subject = subj_m.group(1).strip() if subj_m else ""
        body = rest[subj_m.end():].strip() if subj_m else rest.strip()
        body = "\n".join(
            ln for ln in body.splitlines() if not ln.strip().startswith("#")
        ).strip()
        blocks.append({"day": day, "label": header, "subject": subject, "body": body})
    blocks.sort(key=lambda b: b["day"])
    return blocks


def _render_followups(followup_templates, lead, opening, leak_hint, observation="", positioning=""):
    out = []
    for f in followup_templates:
        out.append({
            "day": f["day"],
            "label": f["label"],
            "subject": _render(f["subject"], lead, opening, leak_hint, observation, positioning),
            "body": _render(f["body"], lead, opening, leak_hint, observation, positioning),
        })
    return out


# ---------- main ----------

def personalize(cfg, llm, template, leads, personas=None, followups_path=None):
    use_llm = bool(cfg.get("personalize", "llm_opening", default=True)) and llm.provider != "mock"
    openings = {}
    leak_hints = {}
    observations = {}
    positionings = {}

    # 1) Pre-seed from previously-computed bio openings (free cache: no tokens).
    for ld in leads:
        cached = load_bio_opening(cfg, ld)
        if cached:
            key = ld["email"] or ld["name"]
            openings[key] = cached["opening"]
            leak_hints[key] = cached["leak_hint"]
            observations[key] = cached["observation"]
            if cached.get("positioning"):
                positionings[key] = cached["positioning"]

    if use_llm:
        batch_size = max(1, int(cfg.get("personalize", "batch_size", default=12)))
        hint = _persona_hint(personas)
        # 2) Only call the LLM for leads we don't already have an opening for.
        pending = [ld for ld in leads
                   if not (openings.get(ld["email"]) or openings.get(ld["name"]))]
        for i in range(0, len(pending), batch_size):
            batch = pending[i:i + batch_size]
            # Ground each lead with its reel transcript, or fall back to its IG bio.
            rows = [_lead_block(ld, load_transcript(cfg, ld), load_bio(cfg, ld))
                    for ld in batch]
            result = llm.json("personalize", PERSONALIZE_SYSTEM,
                              _opening_prompt(rows, hint), temperature=0.7, fast=False)
            for item in (result.get("openings") or []):
                if isinstance(item, dict) and item.get("id"):
                    key = str(item["id"])
                    openings[key] = str(item.get("opening", "")).strip()
                    leak_hints[key] = str(item.get("leak_hint", "")).strip()
                    observations[key] = str(item.get("observation", "")).strip()
                    positionings[key] = str(item.get("positioning", "")).strip()

    followup_templates = load_followups(followups_path) if followups_path else []

    auto = bool(cfg.get("send", "auto_send", default=False))
    drafts = []
    for ld in leads:
        if not ld["email"]:
            continue
        opening = openings.get(ld["email"]) or openings.get(ld["name"], "")
        leak = leak_hints.get(ld["email"]) or leak_hints.get(ld["name"], "")
        obs = observations.get(ld["email"]) or observations.get(ld["name"], "")
        pos = positionings.get(ld["email"]) or positionings.get(ld["name"], "")
        drafts.append({
            "lead_name": ld["name"],
            "email": ld["email"],
            "priority": ld["priority"],
            "subject": _render(template["subject"], ld, opening, leak, obs, pos),
            "body": _render(template["body"], ld, opening, leak, obs, pos),
            "opening_used": opening,
            "observation": obs,
            "leak_hint": leak,
            "positioning": pos,
            "followups": _render_followups(followup_templates, ld, opening, leak, obs, pos),
            "approved": auto,
        })
    return drafts


def write_review_queue(cfg, drafts):
    queue_dir = ensure_dir(cfg.outbox_dir / "review_queue")
    for old in queue_dir.glob("*.json"):
        old.unlink()
    for idx, d in enumerate(drafts, 1):
        d["id"] = f"{idx:03d}-{slugify(d['lead_name'])}"
        write_json(queue_dir / f"{d['id']}.json", d)
    write_json(cfg.outbox_dir / "drafts.json", {"count": len(drafts), "drafts": drafts})
    return drafts
