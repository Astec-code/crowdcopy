"""LLM access: Gemini primary, OpenRouter fallback, content-hash cache, mock mode."""
import hashlib
import json
import re
import threading
import time


class LLMError(Exception):
    pass


def _hash(*parts) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(repr(p).encode("utf-8"))
    return h.hexdigest()[:24]


def extract_json(text: str):
    """Parse JSON out of a model response, tolerating code fences and surrounding prose."""
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        i, j = text.find(opener), text.rfind(closer)
        if 0 <= i < j:
            try:
                return json.loads(text[i:j + 1])
            except Exception:
                continue
    raise LLMError("Model did not return valid JSON:\n" + text[:600])


class LLM:
    def __init__(self, cfg):
        self.cfg = cfg
        self.provider = (cfg.get("llm", "provider", default="gemini") or "gemini").lower()
        self.model = cfg.get("llm", "gemini_model", default="gemini-3.1-pro-preview")
        self.model_fast = cfg.get("llm", "gemini_model_fast", default="gemini-3.5-flash")
        self.fallback_model = cfg.get("llm", "fallback_model", default="anthropic/claude-sonnet-4.5")
        self.max_retries = int(cfg.get("llm", "max_retries", default=1))
        self.use_cache = bool(cfg.get("llm", "cache", default=True))
        # --- Vertex + generation settings ("go wild": top model, deep thinking, long output) ---
        # Force Vertex AI so usage bills the GCP trial credit, not an AI Studio API key.
        self.use_vertex = bool(cfg.get("llm", "use_vertex", default=True))
        _lvl = (cfg.get("llm", "thinking_level", default="high") or "").strip().lower()
        self.thinking_level = _lvl or None          # Gemini 3.x: minimal | low | high
        self.max_output_tokens = cfg.get("llm", "max_output_tokens", default=None)
        self.default_temperature = float(cfg.get("llm", "temperature", default=1.0))
        self.calls = 0
        self.cache_hits = 0
        self._client = None
        self._lock = threading.Lock()

    def json(self, task, system, prompt, *, temperature=None, fast=False):
        return extract_json(self._complete(task, system, prompt, temperature, fast, True))

    def text(self, task, system, prompt, *, temperature=None, fast=False):
        return self._complete(task, system, prompt, temperature, fast, False)

    def _complete(self, task, system, prompt, temperature, fast, json_out):
        model = self.model_fast if fast else self.model
        if temperature is None:
            temperature = self.default_temperature
        # Fold generation settings into the cache key: bumping thinking_level or
        # max_output_tokens yields fresh, deeper output instead of stale cache hits.
        gen_sig = (self.thinking_level, self.max_output_tokens)
        cache_key = _hash(self.provider, model, system, prompt, temperature, json_out, gen_sig)
        cached = self._cache_get(cache_key)
        if cached is not None:
            self.cache_hits += 1
            return cached
        if self.provider == "mock":
            out = _mock(task, json_out)
        else:
            out = self._gemini_with_fallback(model, system, prompt, temperature, json_out)
        self._cache_put(cache_key, out)
        return out

    def _gemini_with_fallback(self, model, system, prompt, temperature, json_out):
        last_err = None
        for attempt in range(self.max_retries + 1):
            try:
                with self._lock:
                    self.calls += 1
                return self._gemini(model, system, prompt, temperature, json_out)
            except Exception as e:  # noqa: BLE001
                last_err = e
                time.sleep(1.5 * (attempt + 1))
        if self.cfg.openrouter_key:
            try:
                with self._lock:
                    self.calls += 1
                return self._openrouter(system, prompt, temperature, json_out)
            except Exception as e:  # noqa: BLE001
                last_err = e
        raise LLMError(f"All LLM providers failed. Last error: {last_err}")

    def _get_client(self):
        with self._lock:
            if self._client is not None:
                return self._client
            try:
                from google import genai
            except ImportError as e:
                raise LLMError("google-genai is not installed. Run: pip install -r requirements.txt") from e
            has_vertex = bool(self.cfg.google_project or self.cfg.google_credentials)
            if self.use_vertex and has_vertex:
                # Force Vertex so usage draws down the GCP trial credit.
                self._client = genai.Client(
                    vertexai=True,
                    project=self.cfg.google_project or None,
                    location=self.cfg.google_location or "us-central1",
                )
            elif self.cfg.gemini_api_key:
                self._client = genai.Client(api_key=self.cfg.gemini_api_key)
            elif has_vertex:
                self._client = genai.Client(
                    vertexai=True,
                    project=self.cfg.google_project or None,
                    location=self.cfg.google_location or "us-central1",
                )
            else:
                raise LLMError(
                    "No Gemini credentials found. Set GEMINI_API_KEY, or "
                    "GOOGLE_APPLICATION_CREDENTIALS + GOOGLE_CLOUD_PROJECT, in .env"
                )
            return self._client

    def _gemini(self, model, system, prompt, temperature, json_out):
        from google.genai import types
        client = self._get_client()
        gen = dict(
            system_instruction=system,
            temperature=temperature,
            response_mime_type="application/json" if json_out else "text/plain",
        )
        if self.max_output_tokens:
            gen["max_output_tokens"] = int(self.max_output_tokens)
        # Deep reasoning on Gemini 3.x (thinking_level). Guarded so a model that
        # doesn't accept it still runs.
        if self.thinking_level:
            try:
                gen["thinking_config"] = types.ThinkingConfig(thinking_level=self.thinking_level)
            except Exception:  # noqa: BLE001
                pass
        try:
            config = types.GenerateContentConfig(**gen)
            resp = client.models.generate_content(model=model, contents=prompt, config=config)
        except Exception as e:  # noqa: BLE001
            # If thinking_config is rejected by this model/SDK, retry without it.
            if "thinking" in str(e).lower() and "thinking_config" in gen:
                gen.pop("thinking_config", None)
                config = types.GenerateContentConfig(**gen)
                resp = client.models.generate_content(model=model, contents=prompt, config=config)
            else:
                raise
        text = (getattr(resp, "text", "") or "").strip()
        if not text:
            raise LLMError("Empty response from Gemini")
        return text

    def _openrouter(self, system, prompt, temperature, json_out):
        import requests
        payload = {
            "model": self.fallback_model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "temperature": temperature,
        }
        if json_out:
            payload["response_format"] = {"type": "json_object"}
        resp = requests.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {self.cfg.openrouter_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=150,
        )
        resp.raise_for_status()
        return (resp.json()["choices"][0]["message"]["content"] or "").strip()

    def _cache_get(self, key):
        if not self.use_cache:
            return None
        p = self.cfg.cache_dir / f"{key}.txt"
        return p.read_text(encoding="utf-8") if p.exists() else None

    def _cache_put(self, key, value):
        if not self.use_cache:
            return
        self.cfg.cache_dir.mkdir(parents=True, exist_ok=True)
        (self.cfg.cache_dir / f"{key}.txt").write_text(value, encoding="utf-8")


def _mock(task, json_out):
    """Deterministic fake responses so the whole pipeline can run with no API calls."""
    if task == "personas":
        archetypes = ["The Skeptical Scaler", "The Busy Operator", "The Proof-Hungry Buyer"]
        return json.dumps([
            {
                "name": f"Mock Persona {i}",
                "archetype": archetypes[i - 1],
                "weight_pct": 33.3,
                "role": "Online business coach",
                "business_stage": "scaling past six figures",
                "awareness_stage": "problem-aware",
                "pains": ["leads don't convert to calls", "the funnel feels leaky"],
                "desires": ["predictable booked calls"],
                "objections": ["sounds like every other agency pitch"],
                "deal_breakers": ["vague offer", "no proof"],
                "buying_triggers": ["specific, relevant proof"],
                "scam_detector": ["overhyped revenue claims"],
                "voice": "blunt, time-poor, skeptical",
                "summary": "Mock persona generated in dry-run mode for plumbing tests.",
            }
            for i in (1, 2, 3)
        ])
    if task == "avatar_review":
        return json.dumps({
            "evaluation_lens": "Mock evaluation lens for dry-run.",
            "first_impression": "Reads like a cold pitch, but the funnel angle is mildly interesting.",
            "relates_to_me": 6,
            "would_open": "reluctant",
            "would_keep_reading": "yes",
            "would_reply": "maybe",
            "believability": 6,
            "number_one_question": "Is this actually tailored to me or a mass send?",
            "what_would_make_me_reply_faster": "One concrete, specific observation about my funnel.",
            "objections": ["feels templated", "the offer is a little vague"],
            "spam_or_ai_flags": ["generic opening line"],
            "verdict": "Mildly interested but not convinced - dry-run mock verdict.",
        })
    if task == "rewrite":
        return json.dumps({
            "subject_variants": [
                "Quick note on your booking flow",
                "Where your funnel is leaking calls",
                "Funnel review - 2-min read",
            ],
            "body": "Mock optimized email body, line one.\n\nMock optimized email body, line two.\n\nWorth a quick reply?",
            "changes": ["Sharpened the hook", "Made the CTA a single clear ask", "Cut hype words"],
        })
    if task == "personalize":
        return json.dumps({"openings": []})
    return json.dumps({}) if json_out else "Mock response."
