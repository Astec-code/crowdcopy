"""Builds the synthetic buyer-persona library from ICP data + the real prospect list."""
from .util import as_list, read_json, write_json

PERSONA_SYSTEM = (
    "You are an elite market researcher and buyer-psychology expert. You build synthetic "
    "buyer personas ('avatars') that simulate how real prospects think, react, and decide "
    "about a cold email. Each persona is a distinct, believable individual grounded in the "
    "supplied evidence - never a generic demographic label."
)

LIST_FIELDS = ("pains", "desires", "objections", "deal_breakers", "buying_triggers", "scam_detector")


def _gather_sources(cfg) -> str:
    chunks = []
    if cfg.data_dir.exists():
        for f in sorted(cfg.data_dir.rglob("*")):
            if f.is_file() and f.suffix.lower() in (".md", ".txt"):
                body = f.read_text(encoding="utf-8", errors="ignore").strip()
                if body:
                    chunks.append(f"--- SOURCE: {f.relative_to(cfg.data_dir)} ---\n{body}")
    return "\n\n".join(chunks)


def _leads_digest(leads, limit=60) -> str:
    if not leads:
        return ""
    rows = []
    for ld in leads[:limit]:
        plats = ", ".join(ld.get("platforms", [])) or "n/a"
        rows.append(f"- {ld['name']} | on: {plats} | priority: {ld.get('priority', '?')}")
    return "REAL PROSPECTS WE WILL EMAIL (segment the personas around these people):\n" + "\n".join(rows)


def build_personas(cfg, llm, leads=None, count=None):
    count = int(count or cfg.get("personas", "count", default=10))
    sources = _gather_sources(cfg)
    leads_digest = _leads_digest(leads)

    prompt = f"""Build exactly {count} distinct synthetic buyer personas for a cold-email audience.

EVIDENCE - ICP NOTES AND CUSTOMER DATA:
{sources or '(No data files found in data/. Infer carefully from the ICP notes and the prospect list.)'}

{leads_digest}

Return ONLY a JSON array of exactly {count} persona objects. Each object must have these keys:
- name: a realistic full name
- archetype: a short memorable label, for example "The Skeptical Scaler"
- weight_pct: a number - this persona's share of the audience (all weights together total about 100)
- role: their job or business
- business_stage: where their business is right now
- awareness_stage: one of unaware, problem-aware, solution-aware, product-aware, most-aware
- pains: array of specific pains
- desires: array of specific desires
- objections: array - what makes them hesitate on a cold email like ours
- deal_breakers: array - what makes them instantly delete or ignore
- buying_triggers: array - what earns their trust and a reply
- scam_detector: array - words or claims that read as hype or spam to them
- voice: one line on how they think and speak
- summary: a 2-3 sentence portrait

Make the personas meaningfully different from one another across awareness, skepticism, and priorities."""

    data = llm.json("personas", PERSONA_SYSTEM, prompt, temperature=0.8)
    if isinstance(data, dict):
        for key in ("personas", "avatars", "data"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
    if not isinstance(data, list) or not data:
        raise ValueError("Persona builder did not return a list of personas.")

    personas = [_normalize(p) for p in data]
    _rebalance_weights(personas)
    write_json(cfg.personas_path, {"count": len(personas), "personas": personas})
    return personas


def _normalize(p: dict) -> dict:
    out = {
        "name": str(p.get("name", "Unnamed Persona")).strip(),
        "archetype": str(p.get("archetype", "")).strip(),
        "role": str(p.get("role", "")).strip(),
        "business_stage": str(p.get("business_stage", "")).strip(),
        "awareness_stage": str(p.get("awareness_stage", "")).strip(),
        "voice": str(p.get("voice", "")).strip(),
        "summary": str(p.get("summary", "")).strip(),
    }
    for f in LIST_FIELDS:
        out[f] = as_list(p.get(f))
    try:
        out["weight_pct"] = float(p.get("weight_pct", 0) or 0)
    except (TypeError, ValueError):
        out["weight_pct"] = 0.0
    return out


def _rebalance_weights(personas):
    total = sum(p["weight_pct"] for p in personas)
    if total <= 0:
        equal = round(100.0 / len(personas), 1)
        for p in personas:
            p["weight_pct"] = equal
    else:
        for p in personas:
            p["weight_pct"] = round(p["weight_pct"] * 100.0 / total, 1)


def load_personas(cfg):
    data = read_json(cfg.personas_path)
    if not data:
        return None
    return data.get("personas") if isinstance(data, dict) else data
