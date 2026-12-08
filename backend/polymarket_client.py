from __future__ import annotations

import json
from pathlib import Path
from typing import Any
import httpx

from backend.models import Market, OrderBook, OrderLevel


GAMMA_EVENTS_URL = "https://gamma-api.polymarket.com/events"
CLOB_BOOK_URL = "https://clob.polymarket.com/book"
SNAPSHOTS_DIR = Path(__file__).resolve().parent.parent / "data" / "snapshots"


def _parse_json_or_list(val: Any) -> list[Any]:
    if val is None:
        return []
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        try:
            parsed = json.loads(val)
            return parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []
    return []


def _synthesize_book_from_price(mid_price: float, default_size: float = 250.0) -> OrderBook:
    p = min(0.98, max(0.02, float(mid_price)))
    bid_p = max(0.01, round(p - 0.01, 4))
    ask_p = min(0.99, round(p + 0.01, 4))
    return OrderBook(
        bids=[OrderLevel(price=bid_p, size=default_size)],
        asks=[OrderLevel(price=ask_p, size=default_size)],
    )


def _parse_clob_book(raw: dict[str, Any] | None, fallback_price: float) -> OrderBook:
    if not raw or not isinstance(raw, dict):
        return _synthesize_book_from_price(fallback_price)
    bids = [
        OrderLevel(price=float(lvl["price"]), size=float(lvl["size"]))
        for lvl in raw.get("bids", [])
        if 0.0 < float(lvl.get("price", 0)) < 1.0 and float(lvl.get("size", 0)) > 0.0
    ]
    asks = [
        OrderLevel(price=float(lvl["price"]), size=float(lvl["size"]))
        for lvl in raw.get("asks", [])
        if 0.0 < float(lvl.get("price", 0)) < 1.0 and float(lvl.get("size", 0)) > 0.0
    ]
    if not bids and not asks:
        return _synthesize_book_from_price(fallback_price)
    return OrderBook(bids=bids, asks=asks)


def list_snapshots() -> list[str]:
    if not SNAPSHOTS_DIR.exists():
        return []
    return sorted(p.name for p in SNAPSHOTS_DIR.glob("*.json"))


def load_snapshot(snapshot_name: str) -> list[Market]:
    safe_name = Path(snapshot_name).name
    path = SNAPSHOTS_DIR / safe_name
    if not path.exists():
        raise FileNotFoundError(f"Snapshot '{safe_name}' not found in {SNAPSHOTS_DIR}.")
    raw = json.loads(path.read_text(encoding="utf-8"))
    return parse_polymarket_payload(raw)


def parse_polymarket_payload(data: dict[str, Any] | list[Any]) -> list[Market]:
    """Normalize either local snapshot JSON or raw Polymarket Gamma events array into Market models."""
    if isinstance(data, dict) and "markets" in data and isinstance(data["markets"], list):
        return [Market.model_validate(item) for item in data["markets"]]

    events = data if isinstance(data, list) else data.get("events", [])
    markets: list[Market] = []
    for evt in events:
        if not isinstance(evt, dict):
            continue
        evt_id = str(evt.get("id") or evt.get("slug") or "")
        evt_neg_risk = bool(evt.get("negRisk", evt.get("neg_risk", False)))
        evt_cat = str(evt.get("category") or evt.get("tag") or "general").lower()

        for m in evt.get("markets", []):
            outcomes = [str(o) for o in _parse_json_or_list(m.get("outcomes"))] or ["Yes", "No"]
            raw_prices = _parse_json_or_list(m.get("outcomePrices") or m.get("outcome_prices"))
            prices = [float(p) for p in raw_prices] if raw_prices else [0.5, 0.5]
            token_ids = [str(t) for t in _parse_json_or_list(m.get("clobTokenIds") or m.get("clob_token_ids"))]

            yes_p = prices[0] if len(prices) >= 1 else 0.5
            no_p = prices[1] if len(prices) >= 2 else max(0.01, min(0.99, 1.0 - yes_p))

            yes_book = _parse_clob_book(m.get("yes_book"), yes_p)
            no_book = _parse_clob_book(m.get("no_book"), no_p)

            markets.append(
                Market(
                    id=str(m.get("id") or m.get("conditionId") or m.get("slug")),
                    question=str(m.get("question") or m.get("title") or "Untitled Market"),
                    event_id=evt_id or None,
                    neg_risk=bool(m.get("negRisk", evt_neg_risk)),
                    neg_risk_market_id=m.get("negRiskMarketID") or m.get("neg_risk_market_id"),
                    category=str(m.get("category") or evt_cat).lower(),
                    end_date=m.get("endDate") or m.get("end_date"),
                    resolution_source=m.get("resolutionSource") or m.get("resolution_source"),
                    description=m.get("description"),
                    outcomes=outcomes,
                    outcome_prices=[yes_p, no_p],
                    yes_book=yes_book,
                    no_book=no_book,
                    clob_token_ids=token_ids,
                )
            )
    return markets


def fetch_live_markets(limit: int = 20, max_books: int = 16) -> list[Market]:
    """Fetch active Polymarket events and CLOB books using strict TLS verification."""
    try:
        with httpx.Client(verify=True, timeout=6.0, headers={"User-Agent": "PolymarketArbScanner/1.0"}) as client:
            resp = client.get(
                GAMMA_EVENTS_URL,
                params={"active": "true", "closed": "false", "limit": limit, "order": "volume24hr", "ascending": "false"},
            )
            resp.raise_for_status()
            events = resp.json()

            # Attach live CLOB order books for up to max_books markets to stay well within serverless timeouts
            books_fetched = 0
            for evt in events:
                for m in evt.get("markets", []):
                    if books_fetched >= max_books:
                        break
                    tids = _parse_json_or_list(m.get("clobTokenIds"))
                    if len(tids) >= 2:
                        try:
                            yb = client.get(CLOB_BOOK_URL, params={"token_id": tids[0]})
                            nb = client.get(CLOB_BOOK_URL, params={"token_id": tids[1]})
                            if yb.status_code == 200:
                                m["yes_book"] = yb.json()
                            if nb.status_code == 200:
                                m["no_book"] = nb.json()
                            books_fetched += 1
                        except httpx.HTTPError:
                            pass
                if books_fetched >= max_books:
                    break
            return parse_polymarket_payload(events)
    except httpx.ConnectError as exc:
        raise RuntimeError(
            f"Live Polymarket API unreachable or TLS/DNS blocked by local ISP/network ({exc}). "
            "Use 'Snapshot' or 'Upload JSON' mode on this network."
        ) from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f"Live Polymarket API request failed: {exc}") from exc


def fetch_event_by_slug(slug: str) -> list[Market]:
    """Fetch a single Polymarket event (or fallback market) by slug from Gamma API."""
    clean_slug = (slug or "").strip()
    if not clean_slug:
        raise ValueError("Event or market slug is required.")
    try:
        with httpx.Client(verify=True, timeout=10.0, headers={"User-Agent": "PolyEdgeTerminal/1.0"}) as client:
            resp = client.get(GAMMA_EVENTS_URL, params={"slug": clean_slug})
            resp.raise_for_status()
            events = resp.json()
            if isinstance(events, list) and events:
                return parse_polymarket_payload(events)

            m_resp = client.get("https://gamma-api.polymarket.com/markets", params={"slug": clean_slug})
            m_resp.raise_for_status()
            markets_raw = m_resp.json()
            if isinstance(markets_raw, list) and markets_raw:
                return parse_polymarket_payload([{"id": clean_slug, "markets": markets_raw}])
            raise LookupError(f"No Polymarket event or market found for slug '{clean_slug}'.")
    except httpx.ConnectError as exc:
        raise RuntimeError(
            f"Live Polymarket API unreachable ({exc}). Pass inline 'market' JSON or test the built-in Trap Example."
        ) from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f"Polymarket API lookup failed: {exc}") from exc


def fetch_token_ask_depth_usdc(token_ids: list[str], timeout: float = 8.0) -> float:
    """Measure live bottleneck CLOB ask liquidity (USDC) across all leg token IDs."""
    clean_ids = [str(tid).strip() for tid in token_ids if str(tid).strip()]
    if not clean_ids:
        return 0.0
    leg_depths: list[float] = []
    try:
        with httpx.Client(verify=True, timeout=timeout, headers={"User-Agent": "PolyEdgeTerminal/1.0"}) as client:
            for tid in clean_ids:
                resp = client.get(CLOB_BOOK_URL, params={"token_id": tid})
                if resp.status_code != 200:
                    return 0.0
                book = resp.json() or {}
                depth = 0.0
                for lvl in book.get("asks") or []:
                    p = float(lvl.get("price", 0.0))
                    s = float(lvl.get("size", 0.0))
                    if 0.0 < p < 1.0 and s > 0.0:
                        depth += p * s
                if depth <= 0.0:
                    return 0.0
                leg_depths.append(depth)
    except (httpx.HTTPError, ValueError):
        return 0.0
    return round(min(leg_depths), 2) if leg_depths else 0.0


def fetch_active_events_raw(limit: int = 40) -> list[dict[str, Any]]:
    """Fetch top active Polymarket events by 24h volume without CLOB book overhead."""
    try:
        with httpx.Client(verify=True, timeout=10.0, headers={"User-Agent": "PolyEdgeTerminal/1.0"}) as client:
            resp = client.get(
                GAMMA_EVENTS_URL,
                params={
                    "active": "true",
                    "closed": "false",
                    "limit": limit,
                    "order": "volume24hr",
                    "ascending": "false",
                },
            )
            resp.raise_for_status()
            events = resp.json()
            return events if isinstance(events, list) else []
    except httpx.ConnectError as exc:
        raise RuntimeError(f"Live Polymarket API unreachable ({exc}).") from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f"Polymarket API lookup failed: {exc}") from exc
