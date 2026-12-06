"""Loads .env + config.yaml and exposes resolved paths."""
import os
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


class Config:
    def __init__(self):
        load_dotenv(ROOT / ".env")
        cfg_file = ROOT / "config.yaml"
        self.raw = {}
        if cfg_file.exists():
            self.raw = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}

        # credentials (from .env)
        self.gemini_api_key = os.getenv("GEMINI_API_KEY", "").strip()
        self.google_credentials = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
        self.google_project = os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
        self.google_location = os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1").strip()
        self.openrouter_key = os.getenv("OPENROUTER_API_KEY", "").strip()
        self.smtp_username = os.getenv("SMTP_USERNAME", "").strip()
        self.smtp_password = os.getenv("SMTP_PASSWORD", "").strip()

        # paths
        self.root = ROOT
        self.data_dir = ROOT / "data"
        self.inbox_dir = ROOT / "inbox"
        self.personas_path = ROOT / "personas" / "personas.json"
        self.leads_json_path = ROOT / "leads" / "leads.json"
        self.runs_dir = ROOT / "runs"
        self.outbox_dir = ROOT / "outbox"
        self.cache_dir = ROOT / ".cache"

    def get(self, *keys, default=None):
        node = self.raw
        for k in keys:
            if not isinstance(node, dict) or k not in node:
                return default
            node = node[k]
        return node

    def leads_csv(self) -> Path:
        rel = self.get("leads", "csv_path", default="leads/fitness_list.csv")
        p = Path(rel)
        return p if p.is_absolute() else (ROOT / p)
