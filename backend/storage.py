from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from typing import Any
import uuid


def _default_db_path() -> Path:
    data_dir = os.environ.get("POLYEDGE_DATA_DIR")
    if data_dir:
        return Path(data_dir) / "polyedge.db"
    if os.environ.get("VERCEL"):
        return Path("/tmp/polyedge_data/polyedge.db")
    return Path(__file__).resolve().parent.parent / "data" / "polyedge.db"


DEFAULT_DB_PATH = _default_db_path()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def hash_value(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class PolyEdgeStore:
    """Zero-dependency SQLite store for audit caching, subscribers, rate limits, and fill logs."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS market_audit_cache (
                    cache_key TEXT PRIMARY KEY,
                    market_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS subscribers (
                    id TEXT PRIMARY KEY,
                    email TEXT UNIQUE NOT NULL,
                    tier TEXT NOT NULL,
                    status TEXT NOT NULL,
                    founding INTEGER NOT NULL DEFAULT 0,
                    api_key_hash TEXT UNIQUE NOT NULL,
                    stripe_customer_id TEXT,
                    stripe_subscription_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rate_limits (
                    ip_hash TEXT NOT NULL,
                    day_utc TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (ip_hash, day_utc)
                );
                CREATE TABLE IF NOT EXISTS fill_survival_snapshots (
                    id TEXT PRIMARY KEY,
                    cluster_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'general',
                    detected_at TEXT NOT NULL,
                    t0_profit_usdc REAL NOT NULL,
                    t0_fillable_usdc REAL NOT NULL,
                    t15_fillable_usdc REAL,
                    t30_fillable_usdc REAL,
                    status TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS waitlist (
                    id TEXT PRIMARY KEY,
                    email TEXT UNIQUE NOT NULL,
                    tier TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )

    # ── Audit Cache ──────────────────────────────────────────────────────────
    def get_cached_audit(self, cache_key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM market_audit_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if not row:
                return None
            return json.loads(row["payload_json"])

    def save_cached_audit(self, cache_key: str, market_id: str, payload: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO market_audit_cache (cache_key, market_id, payload_json, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    created_at = excluded.created_at
                """,
                (cache_key, market_id, json.dumps(payload), _utc_now_iso()),
            )

    # ── Rate Limiting ────────────────────────────────────────────────────────
    def increment_ip_rate(self, ip: str, day_utc: str | None = None, limit: int = 3) -> tuple[bool, int]:
        day = day_utc or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        ip_h = hash_value(ip or "unknown")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT count FROM rate_limits WHERE ip_hash = ? AND day_utc = ?",
                (ip_h, day),
            ).fetchone()
            current = int(row["count"]) if row else 0
            if current >= limit:
                return False, current
            new_count = current + 1
            conn.execute(
                """
                INSERT INTO rate_limits (ip_hash, day_utc, count)
                VALUES (?, ?, ?)
                ON CONFLICT(ip_hash, day_utc) DO UPDATE SET count = excluded.count
                """,
                (ip_h, day, new_count),
            )
            return True, new_count

    # ── Subscribers & Seats ──────────────────────────────────────────────────
    def upsert_subscriber(
        self,
        *,
        email: str,
        tier: str,
        status: str,
        api_key_hash: str,
        stripe_customer_id: str | None = None,
        stripe_subscription_id: str | None = None,
        founding: bool = False,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        clean_email = email.strip().lower()
        sub_id = f"sub_{uuid.uuid4().hex[:12]}"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO subscribers (
                    id, email, tier, status, founding, api_key_hash,
                    stripe_customer_id, stripe_subscription_id, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(email) DO UPDATE SET
                    tier = excluded.tier,
                    status = excluded.status,
                    founding = excluded.founding,
                    api_key_hash = excluded.api_key_hash,
                    stripe_customer_id = COALESCE(excluded.stripe_customer_id, subscribers.stripe_customer_id),
                    stripe_subscription_id = COALESCE(excluded.stripe_subscription_id, subscribers.stripe_subscription_id),
                    updated_at = excluded.updated_at
                """,
                (
                    sub_id,
                    clean_email,
                    tier,
                    status,
                    1 if founding else 0,
                    api_key_hash,
                    stripe_customer_id,
                    stripe_subscription_id,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM subscribers WHERE email = ?", (clean_email,)).fetchone()
            return dict(row)

    def update_subscriber_by_stripe(
        self,
        *,
        stripe_subscription_id: str | None = None,
        stripe_customer_id: str | None = None,
        tier: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any] | None:
        now = _utc_now_iso()
        with self._connect() as conn:
            row = None
            if stripe_subscription_id:
                row = conn.execute(
                    "SELECT * FROM subscribers WHERE stripe_subscription_id = ?",
                    (stripe_subscription_id,),
                ).fetchone()
            if row is None and stripe_customer_id:
                row = conn.execute(
                    "SELECT * FROM subscribers WHERE stripe_customer_id = ?",
                    (stripe_customer_id,),
                ).fetchone()
            if row is None:
                return None

            new_tier = tier or row["tier"]
            new_status = status or row["status"]
            conn.execute(
                """
                UPDATE subscribers
                SET tier = ?, status = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_tier, new_status, now, row["id"]),
            )
            updated = conn.execute("SELECT * FROM subscribers WHERE id = ?", (row["id"],)).fetchone()
            return dict(updated)

    def get_subscriber_by_api_key(self, raw_key: str) -> dict[str, Any] | None:
        if not raw_key:
            return None
        key_h = hash_value(raw_key.strip())
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM subscribers WHERE api_key_hash = ?",
                (key_h,),
            ).fetchone()
            return dict(row) if row else None

    def get_subscriber_by_email(self, email: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM subscribers WHERE email = ?",
                (email.strip().lower(),),
            ).fetchone()
            return dict(row) if row else None

    def count_active_tier(self, tier: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM subscribers WHERE tier = ? AND status = 'active'",
                (tier,),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def count_active_founding(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM subscribers WHERE founding = 1 AND status = 'active'",
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def add_waitlist(self, email: str, tier: str = "quant") -> dict[str, Any]:
        now = _utc_now_iso()
        clean_email = email.strip().lower()
        wid = f"wl_{uuid.uuid4().hex[:12]}"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO waitlist (id, email, tier, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(email) DO UPDATE SET tier = excluded.tier
                """,
                (wid, clean_email, tier, now),
            )
            row = conn.execute("SELECT * FROM waitlist WHERE email = ?", (clean_email,)).fetchone()
            return dict(row)

    # ── Fill Survival Snapshots ──────────────────────────────────────────────
    def record_fill_snapshot(
        self,
        *,
        cluster_id: str,
        title: str,
        category: str,
        t0_profit_usdc: float,
        t0_fillable_usdc: float,
        status: str = "PENDING",
    ) -> str:
        sid = f"fs_{uuid.uuid4().hex[:12]}"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO fill_survival_snapshots (
                    id, cluster_id, title, category, detected_at,
                    t0_profit_usdc, t0_fillable_usdc, status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sid,
                    cluster_id,
                    title,
                    category,
                    _utc_now_iso(),
                    round(float(t0_profit_usdc), 4),
                    round(float(t0_fillable_usdc), 4),
                    status,
                ),
            )
        return sid

    def get_fill_snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM fill_survival_snapshots WHERE id = ?",
                (snapshot_id,),
            ).fetchone()
            return dict(row) if row else None

    def update_fill_snapshot(
        self,
        snapshot_id: str,
        *,
        t15_fillable_usdc: float | None = None,
        t30_fillable_usdc: float | None = None,
        status: str | None = None,
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM fill_survival_snapshots WHERE id = ?",
                (snapshot_id,),
            ).fetchone()
            if not row:
                return None
            new_t15 = row["t15_fillable_usdc"] if t15_fillable_usdc is None else round(float(t15_fillable_usdc), 4)
            new_t30 = row["t30_fillable_usdc"] if t30_fillable_usdc is None else round(float(t30_fillable_usdc), 4)
            new_status = status or row["status"]
            conn.execute(
                """
                UPDATE fill_survival_snapshots
                SET t15_fillable_usdc = ?, t30_fillable_usdc = ?, status = ?
                WHERE id = ?
                """,
                (new_t15, new_t30, new_status, snapshot_id),
            )
            updated = conn.execute(
                "SELECT * FROM fill_survival_snapshots WHERE id = ?",
                (snapshot_id,),
            ).fetchone()
            return dict(updated)

    def list_fill_snapshots(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM fill_survival_snapshots ORDER BY detected_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
