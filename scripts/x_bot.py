from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sys
import time
from typing import Any, Callable
from urllib.parse import quote, urlparse
import httpx

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend.storage import PolyEdgeStore


DEFAULT_APP_URL = "https://polyedge-terminal-three.vercel.app"
X_TWEETS_URL = "https://api.x.com/2/tweets"
LOCAL_STATE_PATH = ROOT_DIR / "data" / "x_bot_state.json"
_URL_RE = re.compile(r"https?://\S+")
_POLY_URL_RE = re.compile(r"https?://(?:www\.)?polymarket\.com/(?:event|market)/([A-Za-z0-9_-]+)", re.IGNORECASE)
_SLUG_HINT_RE = re.compile(r"\bslug\s*:\s*([A-Za-z0-9_-]{3,})\b", re.IGNORECASE)


def _pct_encode(val: str) -> str:
    return quote(str(val), safe="~-._")


def build_oauth1_header(
    method: str,
    url: str,
    *,
    api_key: str,
    api_secret: str,
    access_token: str,
    access_secret: str,
    query_params: dict[str, Any] | None = None,
    nonce: str | None = None,
    timestamp: str | None = None,
) -> str:
    """Build RFC 5849 OAuth 1.0a HMAC-SHA1 Authorization header for official X API v2."""
    oauth_params: dict[str, str] = {
        "oauth_consumer_key": api_key,
        "oauth_nonce": nonce or secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": timestamp or str(int(time.time())),
        "oauth_token": access_token,
        "oauth_version": "1.0",
    }

    parsed = urlparse(url)
    base_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

    sig_params: list[tuple[str, str]] = []
    for k, v in oauth_params.items():
        sig_params.append((_pct_encode(k), _pct_encode(v)))
    for k, v in (query_params or {}).items():
        if v is not None:
            sig_params.append((_pct_encode(str(k)), _pct_encode(str(v))))
    sig_params.sort()

    param_str = "&".join(f"{k}={v}" for k, v in sig_params)
    base_string = "&".join(
        [
            method.upper(),
            _pct_encode(base_url),
            _pct_encode(param_str),
        ]
    )
    signing_key = f"{_pct_encode(api_secret)}&{_pct_encode(access_secret)}"
    digest = hmac.new(signing_key.encode("utf-8"), base_string.encode("utf-8"), hashlib.sha1).digest()
    oauth_params["oauth_signature"] = base64.b64encode(digest).decode("ascii")

    header_parts = ", ".join(f'{_pct_encode(k)}="{_pct_encode(v)}"' for k, v in sorted(oauth_params.items()))
    return f"OAuth {header_parts}"


def x_weighted_len(text: str) -> int:
    """Approximate X post length counting every http(s) URL as 23 t.co characters."""
    urls = _URL_RE.findall(text or "")
    stripped = _URL_RE.sub("", text or "")
    return len(stripped) + len(urls) * 23


def _fit_within_280(parts_before_url: str, url: str) -> str:
    body = parts_before_url.strip()
    candidate = f"{body}\n{url}" if body else url
    max_body_chars = 280 - 24  # newline + 23-char t.co URL
    if x_weighted_len(candidate) <= 280:
        return candidate
    trimmed = body[: max(0, max_body_chars - 1)].rstrip() + "…"
    return f"{trimmed}\n{url}"


def extract_polymarket_slug_from_text(text: str) -> str | None:
    raw = (text or "").strip()
    if not raw:
        return None
    m = _POLY_URL_RE.search(raw)
    if m:
        return m.group(1)
    m2 = _SLUG_HINT_RE.search(raw)
    if m2:
        return m2.group(1)
    return None


def format_live_trap_tweet(trap: dict[str, Any], app_url: str = DEFAULT_APP_URL) -> str:
    title = str(trap.get("title") or trap.get("slug") or "Polymarket contract").strip()
    if len(title) > 58:
        title = title[:55].rstrip() + "..."
    risk = str(trap.get("resolution_risk") or "MEDIUM").upper()
    score = int(trap.get("risk_score") or 60)
    vol = float(trap.get("volume_24hr") or 0.0)
    vol_str = f"${vol / 1_000_000:.2f}M" if vol >= 1_000_000 else (f"${vol / 1_000:.0f}K" if vol >= 1_000 else f"${vol:.0f}")

    quotes = trap.get("quoted_evidence") or []
    quote_txt = ""
    if quotes and isinstance(quotes[0], dict):
        q = str(quotes[0].get("market_a_quote") or "").strip().replace('"', "'")
        if len(q) > 92:
            q = q[:89].rstrip() + "..."
        if q:
            quote_txt = f'Clause: "{q}"'

    header = f'Live Polymarket UMA audit: {title} ({vol_str} 24h vol) — {risk} {score}/100'
    body = f"{header}\n\n{quote_txt}\n\nAudit any URL free:" if quote_txt else f"{header}\n\nAudit any URL free:"
    return _fit_within_280(body, app_url)


def format_mention_reply(audit: dict[str, Any], slug: str, app_url: str = DEFAULT_APP_URL) -> str:
    risk = str(audit.get("resolution_risk") or "LOW").upper()
    score = int(audit.get("risk_score") or 10)
    summary = str(audit.get("plain_english_summary") or "").strip()
    quotes = audit.get("quoted_evidence") or []
    snippet = ""
    if quotes and isinstance(quotes[0], dict):
        raw_q = str(quotes[0].get("market_a_quote") or "").strip().replace('"', "'")
        if raw_q:
            if len(raw_q) > 85:
                raw_q = raw_q[:82].rstrip() + "..."
            snippet = f'Clause: "{raw_q}"'
    if not snippet and summary:
        snippet = summary[:105].rstrip() + ("..." if len(summary) > 105 else "")

    short_slug = slug[:42]
    body = f"UMA audit for `{short_slug}`: {risk} ({score}/100).\n{snippet}\nCheck any contract:" if snippet else f"UMA audit for `{short_slug}`: {risk} ({score}/100).\nCheck any contract:"
    return _fit_within_280(body, app_url)


def _load_state(store: PolyEdgeStore | None, state_key: str, fallback_path: Path) -> dict[str, Any]:
    if store is not None:
        return store.get_bot_state(state_key) or {}
    if fallback_path.exists():
        try:
            all_data = json.loads(fallback_path.read_text(encoding="utf-8"))
            if isinstance(all_data, dict):
                val = all_data.get(state_key)
                return val if isinstance(val, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _save_state(store: PolyEdgeStore | None, state_key: str, value: dict[str, Any], fallback_path: Path) -> None:
    if store is not None:
        store.set_bot_state(state_key, value)
        return
    fallback_path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, Any] = {}
    if fallback_path.exists():
        try:
            loaded = json.loads(fallback_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except json.JSONDecodeError:
            existing = {}
    existing[state_key] = value
    fallback_path.write_text(json.dumps(existing, indent=2), encoding="utf-8")


def _load_x_creds() -> dict[str, str]:
    return {
        "api_key": os.environ.get("X_API_KEY", "").strip(),
        "api_secret": os.environ.get("X_API_SECRET", "").strip(),
        "access_token": os.environ.get("X_ACCESS_TOKEN", "").strip(),
        "access_secret": os.environ.get("X_ACCESS_TOKEN_SECRET", "").strip(),
        "user_id": os.environ.get("X_USER_ID", "").strip(),
    }


def _has_write_creds(creds: dict[str, str]) -> bool:
    return all(creds.get(k) for k in ("api_key", "api_secret", "access_token", "access_secret"))


def run_daily_post(
    *,
    live: bool = False,
    app_url: str = DEFAULT_APP_URL,
    store: PolyEdgeStore | None = None,
    fallback_path: Path = LOCAL_STATE_PATH,
    http_client: httpx.Client | None = None,
    post_fn: Callable[[str, str], dict[str, Any]] | None = None,
    skip_if_unconfigured: bool = False,
) -> dict[str, Any]:
    client = http_client or httpx.Client(timeout=25.0)
    close_client = http_client is None
    try:
        resp = client.get(f"{app_url.rstrip('/')}/api/v1/live-traps", params={"limit": 50, "max_results": 12})
        resp.raise_for_status()
        traps = resp.json().get("traps") or []
    finally:
        if close_client:
            client.close()

    state = _load_state(store, "x_daily_post", fallback_path)
    posted_slugs = list(state.get("posted_slugs") or [])
    chosen = next((t for t in traps if t.get("slug") and t["slug"] not in posted_slugs), traps[0] if traps else None)
    if not chosen:
        return {"status": "no_traps_available"}

    tweet_text = format_live_trap_tweet(chosen, app_url=app_url)
    if not live:
        return {
            "status": "dry_run",
            "slug": chosen["slug"],
            "weighted_len": x_weighted_len(tweet_text),
            "text": tweet_text,
        }

    creds = _load_x_creds()
    if post_fn is None and not _has_write_creds(creds):
        msg = "Missing X OAuth credentials (X_API_KEY, X_API_SECRET, X_ACCESS_TOKEN, X_ACCESS_TOKEN_SECRET)."
        if skip_if_unconfigured:
            return {"status": "unconfigured_skipped", "message": msg, "preview": tweet_text}
        raise RuntimeError(msg)

    if post_fn is not None:
        posted = post_fn(tweet_text, chosen["slug"])
    else:
        auth_header = build_oauth1_header(
            "POST",
            X_TWEETS_URL,
            api_key=creds["api_key"],
            api_secret=creds["api_secret"],
            access_token=creds["access_token"],
            access_secret=creds["access_secret"],
        )
        with httpx.Client(timeout=20.0) as x_client:
            xr = x_client.post(
                X_TWEETS_URL,
                headers={"Authorization": auth_header, "Content-Type": "application/json"},
                json={"text": tweet_text},
            )
            xr.raise_for_status()
            posted = xr.json()

    if chosen["slug"] not in posted_slugs:
        posted_slugs.append(chosen["slug"])
    _save_state(store, "x_daily_post", {"posted_slugs": posted_slugs[-100:]}, fallback_path)
    tweet_id = (posted.get("data") or {}).get("id")
    return {"status": "posted", "slug": chosen["slug"], "tweet_id": tweet_id, "text": tweet_text}


def run_mentions_reply(
    *,
    live: bool = False,
    max_replies: int = 5,
    app_url: str = DEFAULT_APP_URL,
    store: PolyEdgeStore | None = None,
    fallback_path: Path = LOCAL_STATE_PATH,
    mentions_fetcher: Callable[[str | None], dict[str, Any]] | None = None,
    audit_fn: Callable[[str], dict[str, Any]] | None = None,
    reply_fn: Callable[[str, str], dict[str, Any]] | None = None,
    skip_if_unconfigured: bool = False,
) -> dict[str, Any]:
    creds = _load_x_creds()
    if (mentions_fetcher is None or reply_fn is None) and (not _has_write_creds(creds) or not creds.get("user_id")):
        msg = "Missing X OAuth credentials or X_USER_ID for mentions auto-reply."
        if skip_if_unconfigured or not live:
            return {"status": "unconfigured_skipped", "message": msg, "replies_sent": 0}
        raise RuntimeError(msg)

    state = _load_state(store, "x_mentions", fallback_path)
    last_id = state.get("last_mention_id")
    replied_ids = list(state.get("replied_ids") or [])

    if mentions_fetcher is not None:
        raw_mentions = mentions_fetcher(last_id)
    else:
        url = f"https://api.x.com/2/users/{creds['user_id']}/mentions"
        params: dict[str, Any] = {"max_results": "10", "tweet.fields": "author_id,created_at"}
        if last_id:
            params["since_id"] = str(last_id)
        auth_header = build_oauth1_header(
            "GET",
            url,
            api_key=creds["api_key"],
            api_secret=creds["api_secret"],
            access_token=creds["access_token"],
            access_secret=creds["access_secret"],
            query_params=params,
        )
        with httpx.Client(timeout=20.0) as x_client:
            mr = x_client.get(url, params=params, headers={"Authorization": auth_header})
            mr.raise_for_status()
            raw_mentions = mr.json()

    mentions = list(raw_mentions.get("data") or [])
    if not mentions:
        return {"status": "ok", "mentions_seen": 0, "replies_sent": 0}

    newest_id = last_id
    sent: list[dict[str, Any]] = []
    poly_api_key = os.environ.get("POLYEDGE_API_KEY", "").strip()

    for m in reversed(mentions):
        mid = str(m.get("id") or "")
        author_id = str(m.get("author_id") or "")
        text = str(m.get("text") or "")
        if not mid:
            continue
        if newest_id is None or int(mid) > int(newest_id):
            newest_id = mid
        if creds.get("user_id") and author_id == creds["user_id"]:
            continue
        if mid in replied_ids or len(sent) >= max_replies:
            continue

        slug = extract_polymarket_slug_from_text(text)
        if not slug:
            continue

        if audit_fn is not None:
            audit = audit_fn(slug)
        else:
            headers = {"Content-Type": "application/json"}
            if poly_api_key:
                headers["Authorization"] = f"Bearer {poly_api_key}"
            with httpx.Client(timeout=30.0) as p_client:
                ar = p_client.post(
                    f"{app_url.rstrip('/')}/api/v1/uma-check",
                    headers=headers,
                    json={"url_or_slug": slug, "use_llm": True},
                )
                if ar.status_code != 200:
                    continue
                audit = ar.json()

        reply_text = format_mention_reply(audit, slug, app_url=app_url)
        if not live:
            sent.append({"in_reply_to": mid, "slug": slug, "text": reply_text, "dry_run": True})
            continue

        if reply_fn is not None:
            reply_fn(mid, reply_text)
        else:
            auth_header = build_oauth1_header(
                "POST",
                X_TWEETS_URL,
                api_key=creds["api_key"],
                api_secret=creds["api_secret"],
                access_token=creds["access_token"],
                access_secret=creds["access_secret"],
            )
            with httpx.Client(timeout=20.0) as x_client:
                xr = x_client.post(
                    X_TWEETS_URL,
                    headers={"Authorization": auth_header, "Content-Type": "application/json"},
                    json={"text": reply_text, "reply": {"in_reply_to_tweet_id": mid}},
                )
                xr.raise_for_status()

        replied_ids.append(mid)
        sent.append({"in_reply_to": mid, "slug": slug, "text": reply_text})

    if live:
        _save_state(
            store,
            "x_mentions",
            {"last_mention_id": newest_id, "replied_ids": replied_ids[-200:]},
            fallback_path,
        )

    return {"status": "ok" if live else "dry_run", "mentions_seen": len(mentions), "replies_sent": len(sent), "replies": sent}


def main() -> None:
    parser = argparse.ArgumentParser(description="PolyEdge official X API v2 daily poster & opt-in @mention bot")
    parser.add_argument("--mode", choices=["daily-post", "mentions"], required=True)
    parser.add_argument("--live", action="store_true", help="Publish to X using OAuth 1.0a env credentials")
    parser.add_argument("--dry-run", action="store_true", help="Preview without posting (default when --live is omitted)")
    parser.add_argument("--skip-if-unconfigured", action="store_true", help="Exit 0 cleanly when X credentials are unset")
    parser.add_argument("--app-url", default=os.environ.get("POLYEDGE_API_URL", DEFAULT_APP_URL))
    args = parser.parse_args()

    live = bool(args.live and not args.dry_run)
    store = PolyEdgeStore() if (os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")) else None

    if args.mode == "daily-post":
        out = run_daily_post(live=live, app_url=args.app_url, store=store, skip_if_unconfigured=args.skip_if_unconfigured)
    else:
        out = run_mentions_reply(live=live, app_url=args.app_url, store=store, skip_if_unconfigured=args.skip_if_unconfigured)

    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
