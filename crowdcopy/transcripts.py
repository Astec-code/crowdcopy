"""Loads per-lead transcript snippets if they exist on disk.

Transcripts are dropped into `leads/transcripts/` as plain .txt files,
named by either the lead email slug or the lead name slug. The personalize
step uses them when present to ground the opening line in real reel content,
and silently skips them when they don't exist. NO scrapers are triggered
from here - keep Apify usage manual.
"""
from pathlib import Path

from .util import slugify

MAX_CHARS = 1500   # cap per transcript so prompts stay cheap
MIN_CHARS = 80     # below this we treat the transcript as failed (yt-dlp got a non-speech clip)


def _candidate_paths(root: Path, lead) -> list:
    names = []
    if lead.get("email"):
        names.append(slugify(lead["email"].split("@")[0]))
        names.append(slugify(lead["email"]))
    if lead.get("name"):
        names.append(slugify(lead["name"]))
    seen, paths = set(), []
    for n in names:
        if n in seen:
            continue
        seen.add(n)
        paths.append(root / f"{n}.txt")
    return paths


def load_transcript(cfg, lead) -> str:
    root = Path(cfg.raw.get("leads", {}).get("transcripts_dir", "leads/transcripts"))
    if not root.is_absolute():
        root = Path.cwd() / root
    if not root.exists():
        return ""
    for p in _candidate_paths(root, lead):
        if p.exists():
            txt = p.read_text(encoding="utf-8", errors="ignore").strip()
            if len(txt) >= MIN_CHARS:
                return txt[:MAX_CHARS]
    return ""
