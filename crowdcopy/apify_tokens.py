"""Apify token pool with rotation.

You can configure up to 5 tokens in .env:
    APIFY_API_TOKEN=apify_api_...
    APIFY_API_TOKEN_2=apify_api_...
    APIFY_API_TOKEN_3=apify_api_...
    APIFY_API_TOKEN_4=apify_api_...
    APIFY_API_TOKEN_5=apify_api_...

The legacy `APIFY_TOKEN` name is honored for backward compatibility.

`get_apify_client()` returns a working client using the first token that
authenticates successfully. Tokens that error on auth or are out of credit
are skipped automatically.

`balances()` returns best-effort usage/limit info per token.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

# Ensure .env is loaded before anyone reads tokens.
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:
    pass

# Cross-project spend ledger. Both crowdcopy and the leadgen/funnel-audit
# project should write here so total spend per token is visible from one place.
LEDGER_PATH = Path.home() / ".apify_spend.jsonl"

# Approximate prices per actor (USD).
ACTOR_COSTS = {
    # name: (actor_start_usd, per_result_usd)
    "apify/instagram-scraper": (0.001, 0.0027),
    "apify/instagram-hashtag-scraper": (0.001, 0.0015),
    "apify/instagram-profile-scraper": (0.001, 0.0023),
    "apify/google-search-scraper": (0.001, 0.0045),
}
_DEFAULT_COST = (0.001, 0.003)


def _token_id(token: str) -> str:
    """Stable short id for a token (last 8 chars). Used in the ledger so we
    don't store the whole secret."""
    return token[-8:] if len(token) >= 8 else token


def estimate_cost(actor_name: str, run_input: dict, item_count: int | None = None) -> float:
    """Estimate USD cost of an actor run. If item_count is known (after the run),
    use it; otherwise infer from the input shape."""
    start_cost, per_result = ACTOR_COSTS.get(actor_name, _DEFAULT_COST)
    if item_count is not None:
        return start_cost + per_result * max(0, item_count)
    n_targets = 1
    if isinstance(run_input.get("directUrls"), list):
        n_targets = max(1, len(run_input["directUrls"]))
    elif isinstance(run_input.get("hashtags"), list):
        n_targets = max(1, len(run_input["hashtags"]))
    elif isinstance(run_input.get("usernames"), list):
        n_targets = max(1, len(run_input["usernames"]))
    limit = int(run_input.get("resultsLimit") or 1)
    return start_cost + per_result * n_targets * limit


def log_spend(token: str, actor_name: str, cost_usd: float, project: str,
              n_items: int | None = None) -> None:
    """Append a spend entry to the cross-project ledger."""
    LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "project": project,
        "token_id": _token_id(token),
        "actor": actor_name,
        "estimated_cost_usd": round(float(cost_usd), 4),
        "n_items": n_items,
    }
    with LEDGER_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def read_ledger() -> list[dict]:
    """Read all entries from the cross-project ledger."""
    if not LEDGER_PATH.exists():
        return []
    out = []
    for line in LEDGER_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out

# Order matters: tokens are tried in this order.
TOKEN_VARS = [
    "APIFY_API_TOKEN",
    "APIFY_API_TOKEN_2",
    "APIFY_API_TOKEN_3",
    "APIFY_API_TOKEN_4",
    "APIFY_API_TOKEN_5",
    "APIFY_TOKEN",  # legacy, backward compat
]

_CREDIT_ERROR_MARKERS = (
    "insufficient", "monthly usage", "platform usage", "monthly limit",
    "credit", "exceeded", "quota", "usage limit",
    # resource limits (concurrent run / memory cap) — same recovery: try next token
    "memory limit", "concurrent", "exceed the memory",
)


def configured_tokens() -> list[tuple[str, str]]:
    """Return [(var_name, token)] for every non-empty, unique token in env."""
    out = []
    seen = set()
    for var in TOKEN_VARS:
        tok = (os.getenv(var) or "").strip()
        # ignore placeholder values
        if not tok or tok.upper() in {"PASTE_HERE", "X", ""}:
            continue
        if tok in seen:
            continue
        seen.add(tok)
        out.append((var, tok))
    return out


def get_apify_client():
    """Return an ApifyClient using the first usable token. Raises if all fail."""
    try:
        from apify_client import ApifyClient
    except ImportError as e:
        raise RuntimeError("apify-client not installed. Run: pip install apify-client") from e

    tokens = configured_tokens()
    if not tokens:
        raise RuntimeError(
            "No Apify tokens set. Add APIFY_API_TOKEN (and optionally _2..._5) to .env"
        )

    last_err = None
    for var, tok in tokens:
        try:
            client = ApifyClient(tok)
            # Cheap validation: hit /v2/users/me (no actor usage cost)
            client.user("me").get()
            print(f"[apify] using {var}")
            return client
        except Exception as e:  # noqa: BLE001
            msg = str(e).lower()
            if any(k in msg for k in _CREDIT_ERROR_MARKERS) or "401" in msg or "403" in msg or "unauthorized" in msg or "invalid" in msg:
                print(f"[apify] {var} unusable ({type(e).__name__}: {e})")
                last_err = e
                continue
            # unrelated failure - bubble up
            raise
    raise RuntimeError(
        f"All {len(tokens)} Apify token(s) failed or out of credit. "
        "Top up an account and update .env."
    ) from last_err


def run_actor(actor_name: str, run_input: dict, project: str = "crowdcopy"):
    """Run an Apify actor, rotating tokens on credit/quota failure.
    Logs spend to the cross-project ledger after each successful run.

    Returns (client, run) so the caller can fetch the dataset using the same client.
    """
    try:
        from apify_client import ApifyClient
    except ImportError as e:
        raise RuntimeError("apify-client not installed. Run: pip install apify-client") from e

    tokens = configured_tokens()
    if not tokens:
        raise RuntimeError(
            "No Apify tokens set. Add APIFY_API_TOKEN (and optionally _2..._5) to .env"
        )

    last_err = None
    for var, tok in tokens:
        try:
            client = ApifyClient(tok)
            print(f"[apify] using {var}")
            run = client.actor(actor_name).call(run_input=run_input)
            # Best-effort spend log. We don't know the actual item count yet,
            # but the estimate is the best we have at this point.
            try:
                cost = estimate_cost(actor_name, run_input)
                log_spend(tok, actor_name, cost, project=project)
            except Exception:
                pass
            return client, run
        except Exception as e:  # noqa: BLE001
            msg = str(e).lower()
            is_credit_err = any(k in msg for k in _CREDIT_ERROR_MARKERS)
            is_auth_err = "401" in msg or "403" in msg or "unauthorized" in msg or "invalid token" in msg
            if is_credit_err or is_auth_err:
                why = "out of credit" if is_credit_err else "auth failed"
                print(f"[apify] {var} {why} - rotating to next token")
                last_err = e
                continue
            raise
    raise RuntimeError(
        f"All {len(tokens)} Apify tokens failed (last error: {last_err}). "
        "Top up an account and update .env."
    ) from last_err


_APIFY_BASE = "https://api.apify.com/v2"
_API_TIMEOUT = 12


def balances() -> list[dict]:
    """Real spend per token. Hits Apify's REST API directly because the SDK's
    user().get() doesn't reliably populate usage fields. The numbers returned
    here match what you see at console.apify.com/billing in each account.

    Returns list of dicts: var, valid, email, plan, usage, limit, error.
    """
    try:
        import requests
    except ImportError:
        return [{"var": "(missing requests)", "valid": False,
                 "error": "requests not installed"}]

    out = []
    for var, tok in configured_tokens():
        info = {"var": var, "token_tail": tok[-6:], "valid": False,
                "email": None, "plan": None, "usage": None, "limit": None,
                "error": None}

        # 1. Account info: email + monthly limit (includes coupons)
        try:
            r = requests.get(
                f"{_APIFY_BASE}/users/me",
                params={"token": tok},
                timeout=_API_TIMEOUT,
            )
            if r.status_code != 200:
                info["error"] = f"users/me HTTP {r.status_code}"
                out.append(info)
                continue
            data = r.json().get("data", {})
            info["valid"] = True
            info["email"] = data.get("email") or data.get("username")
            plan = data.get("plan") or {}
            info["plan"] = plan.get("id") or plan.get("planId") or "FREE"
            # maxMonthlyUsageUsd is the real cap (reflects coupons like SATIS5
            # that bumped the free $5 plan to $10). monthlyUsageCreditsUsd is
            # just the base credit without coupons.
            info["limit"] = float(
                plan.get("maxMonthlyUsageUsd")
                or plan.get("monthlyUsageCreditsUsd")
                or 10
            )
        except Exception as e:  # noqa: BLE001
            info["error"] = f"users/me request failed: {e}"
            out.append(info)
            continue

        # 2. Real spend this month
        try:
            r2 = requests.get(
                f"{_APIFY_BASE}/users/me/usage/monthly",
                params={"token": tok},
                timeout=_API_TIMEOUT,
            )
            if r2.status_code == 200:
                ud = r2.json().get("data", {})
                # The post-volume-discount total is what Apify shows in the UI
                spent = (ud.get("totalUsageCreditsUsdAfterVolumeDiscount")
                         or ud.get("totalUsageCreditsUsdBeforeVolumeDiscount"))
                if spent is not None:
                    info["usage"] = float(spent)
            else:
                info["usage_note"] = f"usage/monthly HTTP {r2.status_code}"
        except Exception as e:  # noqa: BLE001
            info["usage_note"] = f"usage/monthly failed: {e}"

        out.append(info)
    return out
