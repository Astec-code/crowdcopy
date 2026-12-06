"""Small shared helpers."""
import datetime
import json
import re
from pathlib import Path


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s or "untitled"


def now_stamp() -> str:
    return datetime.datetime.now().strftime("%Y%m%d-%H%M%S")


def ensure_dir(path) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p


def read_json(path, default=None):
    p = Path(path)
    if not p.exists():
        return default
    return json.loads(p.read_text(encoding="utf-8"))


def write_json(path, data) -> None:
    p = Path(path)
    ensure_dir(p.parent)
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def parse_email_file(path) -> dict:
    """Read a copy file. The first 'Subject: ...' line is the subject; the rest is the body."""
    text = Path(path).read_text(encoding="utf-8")
    lines = text.splitlines()
    subject = ""
    body_lines = lines
    for i, line in enumerate(lines):
        m = re.match(r"\s*subject(?:\s*line)?\s*[:\-]\s*(.*)", line, re.IGNORECASE)
        if m:
            subject = m.group(1).strip()
            body_lines = lines[i + 1:]
            break
    body = "\n".join(body_lines).strip()
    return {"subject": subject, "body": body}


def as_list(value):
    """Normalize a model field that may arrive as a list, a string, or None."""
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return [s.strip() for s in str(value).split(",") if s.strip()]
