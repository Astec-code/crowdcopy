"""Pulls Instagram reel audio with yt-dlp + transcribes locally with faster-whisper.

A direct port of the Colab flow (yt-dlp + whisper base model) into the pipeline.
100% free, offline after first model download. No Apify, no paid APIs.

Input: a sidecar file `leads/reel_urls.txt` with one entry per line, format:
    jane@company.com | https://www.instagram.com/reel/XXXXXXXXXXX/
    john@company.com | https://www.instagram.com/reel/ABC123/

Output: per-lead text file at `leads/transcripts/<email-slug>.txt`. The existing
`transcripts.load_transcript` picks these up automatically and the personalize
step grounds the opening line in the real reel content.

Requires:
  - yt-dlp (`pip install yt-dlp`)
  - faster-whisper (`pip install faster-whisper`)
  - Instagram cookies file (default: credentials/instagram_cookies.txt)
    Export from your browser with the "Get cookies.txt LOCALLY" extension.
"""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from .util import ensure_dir, slugify


def _parse_reel_urls(path: Path):
    """Yield (key, url) pairs from the sidecar file. `key` is email or name."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "|" not in line:
            continue
        key, url = [p.strip() for p in line.split("|", 1)]
        if key and url:
            yield key, url


def _transcript_path(transcripts_dir: Path, key: str) -> Path:
    # match what transcripts.load_transcript looks for
    slug = slugify(key.split("@")[0]) if "@" in key else slugify(key)
    return transcripts_dir / f"{slug}.txt"


def _download_audio(url: str, cookies_path: Path | None, workdir: Path) -> Path:
    """Download the reel audio with yt-dlp. Returns the audio file path."""
    try:
        import yt_dlp  # type: ignore
    except ImportError as e:
        raise RuntimeError(
            "yt-dlp not installed. Run: pip install yt-dlp"
        ) from e

    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": str(workdir / "reel.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "overwrites": True,
    }
    if cookies_path and cookies_path.exists():
        ydl_opts["cookiefile"] = str(cookies_path)

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.download([url])

    files = sorted(workdir.glob("reel.*"))
    if not files:
        raise RuntimeError(f"yt-dlp produced no audio for {url}")
    return files[0]


_MODEL = None


def _get_model(model_size: str):
    """Cache the WhisperModel across calls so we only load it once."""
    global _MODEL
    if _MODEL is not None:
        return _MODEL
    try:
        from faster_whisper import WhisperModel  # type: ignore
    except ImportError as e:
        raise RuntimeError(
            "faster-whisper not installed. Run: pip install faster-whisper"
        ) from e
    _MODEL = WhisperModel(model_size, device="cpu", compute_type="int8")
    return _MODEL


def _transcribe_audio(audio_path: Path, model_size: str) -> str:
    model = _get_model(model_size)
    segments, _info = model.transcribe(str(audio_path), beam_size=1)
    return " ".join(seg.text.strip() for seg in segments).strip()


# ---------- main ----------

def transcribe_all(cfg, force: bool = False) -> dict:
    """Process every entry in reel_urls.txt. Skips ones already on disk
    unless force=True. Returns a small report dict."""
    reel_urls_path = Path(cfg.raw.get("transcribe", {}).get(
        "reel_urls_path", "leads/reel_urls.txt"))
    if not reel_urls_path.is_absolute():
        reel_urls_path = cfg.root / reel_urls_path

    transcripts_dir = ensure_dir(cfg.root / "leads" / "transcripts")

    cookies_rel = cfg.raw.get("transcribe", {}).get(
        "cookies_path", "credentials/instagram_cookies.txt")
    cookies_path = Path(cookies_rel)
    if not cookies_path.is_absolute():
        cookies_path = cfg.root / cookies_path

    model_size = cfg.raw.get("transcribe", {}).get("model", "base")

    report = {"processed": 0, "skipped": 0, "errors": [], "saved": []}

    entries = list(_parse_reel_urls(reel_urls_path))
    if not entries:
        report["message"] = f"No entries in {reel_urls_path}"
        return report

    for key, url in entries:
        out_path = _transcript_path(transcripts_dir, key)
        if out_path.exists() and not force:
            report["skipped"] += 1
            continue

        with tempfile.TemporaryDirectory() as td:
            workdir = Path(td)
            try:
                audio = _download_audio(url, cookies_path, workdir)
                text = _transcribe_audio(audio, model_size)
                if not text:
                    raise RuntimeError("empty transcript")
                out_path.write_text(text, encoding="utf-8")
                report["processed"] += 1
                report["saved"].append({"key": key, "path": str(out_path),
                                        "chars": len(text)})
            except Exception as e:  # noqa: BLE001
                report["errors"].append({"key": key, "url": url, "error": str(e)})
            finally:
                # tempdir cleans itself; this is belt-and-suspenders
                shutil.rmtree(td, ignore_errors=True)

    return report
