from pathlib import Path
import httpx

from backend.storage import PolyEdgeStore
from scripts.x_bot import (
    build_oauth1_header,
    extract_polymarket_slug_from_text,
    format_live_trap_tweet,
    format_mention_reply,
    run_daily_post,
    run_mentions_reply,
    x_weighted_len,
)


def test_oauth1_header_is_deterministic_with_fixed_nonce_and_ts():
    h1 = build_oauth1_header(
        "POST",
        "https://api.x.com/2/tweets",
        api_key="ck",
        api_secret="cs",
        access_token="tk",
        access_secret="ts",
        nonce="abc123",
        timestamp="1700000000",
    )
    h2 = build_oauth1_header(
        "POST",
        "https://api.x.com/2/tweets",
        api_key="ck",
        api_secret="cs",
        access_token="tk",
        access_secret="ts",
        nonce="abc123",
        timestamp="1700000000",
    )
    assert h1 == h2
    assert h1.startswith("OAuth ")
    assert 'oauth_consumer_key="ck"' in h1
    assert 'oauth_signature_method="HMAC-SHA1"' in h1
    assert 'oauth_signature="' in h1


def test_x_weighted_len_and_formatters_stay_under_280():
    trap = {
        "slug": "very-long-market-slug-name",
        "title": "Very Long Polymarket Election Title That Exceeds Normal Character Limits Easily",
        "resolution_risk": "HIGH",
        "risk_score": 90,
        "volume_24hr": 1_250_000,
        "quoted_evidence": [
            {
                "market_a_quote": "This market resolves based on consensus of credible reporting and otherwise splits 50/50 at sole discretion of UMA."
            }
        ],
    }
    tweet = format_live_trap_tweet(trap)
    assert x_weighted_len(tweet) <= 280
    assert "https://polyedge-terminal-three.vercel.app" in tweet

    reply = format_mention_reply(
        {
            "resolution_risk": "MEDIUM",
            "risk_score": 60,
            "quoted_evidence": [{"market_a_quote": "However, a consensus of credible reporting may also be used."}],
        },
        slug="next-french-presidential-election",
    )
    assert x_weighted_len(reply) <= 280
    assert "MEDIUM (60/100)" in reply


def test_extract_polymarket_slug_from_text():
    assert (
        extract_polymarket_slug_from_text("Hey @nexusjely check https://polymarket.com/event/fed-decision-in-december")
        == "fed-decision-in-december"
    )
    assert (
        extract_polymarket_slug_from_text("audit https://www.polymarket.com/market/btc-100k-dec please")
        == "btc-100k-dec"
    )
    assert extract_polymarket_slug_from_text("@nexusjely slug:nba-2027-champion") == "nba-2027-champion"
    assert extract_polymarket_slug_from_text("Hey @nexusjely nice thread!") is None


def test_run_daily_post_skips_already_posted_slugs(tmp_path: Path):
    state_file = tmp_path / "x_state.json"
    store = PolyEdgeStore(tmp_path / "poly.db")

    traps_payload = {
        "traps": [
            {"slug": "slug-one", "title": "First Event", "resolution_risk": "HIGH", "risk_score": 85, "volume_24hr": 500000, "quoted_evidence": []},
            {"slug": "slug-two", "title": "Second Event", "resolution_risk": "MEDIUM", "risk_score": 60, "volume_24hr": 400000, "quoted_evidence": []},
        ]
    }
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=traps_payload))
    client = httpx.Client(transport=transport)

    posted: list[str] = []

    def fake_post(text: str, slug: str):
        posted.append(slug)
        return {"data": {"id": f"tweet_{len(posted)}"}}

    r1 = run_daily_post(live=True, store=store, fallback_path=state_file, http_client=client, post_fn=fake_post)
    r2 = run_daily_post(live=True, store=store, fallback_path=state_file, http_client=client, post_fn=fake_post)
    assert r1["slug"] == "slug-one"
    assert r2["slug"] == "slug-two"
    assert posted == ["slug-one", "slug-two"]


def test_run_mentions_reply_audits_valid_urls_and_ignores_self_or_noise(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("X_API_KEY", "k")
    monkeypatch.setenv("X_API_SECRET", "s")
    monkeypatch.setenv("X_ACCESS_TOKEN", "at")
    monkeypatch.setenv("X_ACCESS_TOKEN_SECRET", "ats")
    monkeypatch.setenv("X_USER_ID", "self_id")

    state_file = tmp_path / "x_mentions_state.json"
    replies_sent: list[tuple[str, str]] = []

    mentions_data = {
        "data": [
            {"id": "103", "author_id": "777", "text": "@nexusjely check https://polymarket.com/event/nba-2027-champion"},
            {"id": "102", "author_id": "self_id", "text": "@nexusjely https://polymarket.com/event/ignore-self"},
            {"id": "101", "author_id": "999", "text": "@nexusjely great bot"},
        ]
    }

    res = run_mentions_reply(
        live=True,
        fallback_path=state_file,
        mentions_fetcher=lambda since_id: mentions_data,
        audit_fn=lambda slug: {
            "resolution_risk": "MEDIUM",
            "risk_score": 60,
            "quoted_evidence": [{"market_a_quote": "Resolves to Other if postponed."}],
        },
        reply_fn=lambda mid, text: replies_sent.append((mid, text)) or {"data": {"id": "r1"}},
        skip_if_unconfigured=False,
    )
    assert res["status"] == "ok"
    assert res["replies_sent"] == 1
    assert replies_sent[0][0] == "103"
    assert x_weighted_len(replies_sent[0][1]) <= 280

    # Re-running with same mentions does not double-reply
    res2 = run_mentions_reply(
        live=True,
        fallback_path=state_file,
        mentions_fetcher=lambda since_id: mentions_data,
        audit_fn=lambda slug: {"resolution_risk": "LOW", "risk_score": 10},
        reply_fn=lambda mid, text: replies_sent.append((mid, text)) or {"data": {"id": "r2"}},
        skip_if_unconfigured=False,
    )
    assert res2["replies_sent"] == 0
    assert len(replies_sent) == 1
