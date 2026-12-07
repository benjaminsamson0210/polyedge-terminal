from __future__ import annotations

from typing import Any

from backend.models import ArbitrageOpportunity
from backend.storage import PolyEdgeStore


class FillSurvivalLogger:
    """Tracks post-alert CLOB depth survival at t=0, t=15s, and t=30s."""

    def __init__(self, store: PolyEdgeStore) -> None:
        self.store = store

    def log_t0(self, opportunity: ArbitrageOpportunity, category: str = "negrisk") -> str:
        return self.store.record_fill_snapshot(
            cluster_id=opportunity.cluster_id,
            title=opportunity.title,
            category=category,
            t0_profit_usdc=opportunity.guaranteed_profit,
            t0_fillable_usdc=opportunity.total_cost,
            status="PENDING",
        )

    def record_recheck(self, snapshot_id: str, elapsed_seconds: int, fillable_usdc: float) -> dict[str, Any]:
        snap = self.store.get_fill_snapshot(snapshot_id)
        if not snap:
            raise KeyError(f"Snapshot '{snapshot_id}' not found.")

        t0 = float(snap["t0_fillable_usdc"])
        min_keep = max(50.0, t0 * 0.50)

        if elapsed_seconds <= 20:
            t15 = fillable_usdc
            status = "SURVIVED_15S" if t15 >= min_keep else "FILLED_OUT"
            updated = self.store.update_fill_snapshot(
                snapshot_id,
                t15_fillable_usdc=t15,
                status=status,
            )
            return updated or snap

        t30 = fillable_usdc
        t15_prev = snap["t15_fillable_usdc"]
        t15_ok = (t15_prev is None and t30 >= min_keep) or (t15_prev is not None and float(t15_prev) >= min_keep)
        if t30 >= min_keep and t15_ok:
            status = "SURVIVED_30S"
        elif t15_ok:
            status = "SURVIVED_15S"
        else:
            status = "FILLED_OUT"

        updated = self.store.update_fill_snapshot(
            snapshot_id,
            t30_fillable_usdc=t30,
            status=status,
        )
        return updated or snap

    def get_public_summary(self, limit: int = 25) -> dict[str, Any]:
        rows = self.store.list_fill_snapshots(limit=limit)
        completed = [r for r in rows if r["status"] != "PENDING"]
        total = len(completed) if completed else len(rows)

        s15_count = sum(1 for r in completed if r["status"] in ("SURVIVED_15S", "SURVIVED_30S"))
        s30_count = sum(1 for r in completed if r["status"] == "SURVIVED_30S")
        avg_t0 = round(sum(float(r["t0_fillable_usdc"]) for r in rows) / len(rows), 2) if rows else 0.0

        recent = []
        for idx, r in enumerate(rows, start=1):
            recent.append(
                {
                    "id": r["id"],
                    "cluster_label": f"{r['category'].upper()}-CLUSTER-{idx:02d}",
                    "detected_at": r["detected_at"],
                    "t0_profit_usdc": r["t0_profit_usdc"],
                    "t0_fillable_usdc": r["t0_fillable_usdc"],
                    "t15_fillable_usdc": r["t15_fillable_usdc"],
                    "t30_fillable_usdc": r["t30_fillable_usdc"],
                    "status": r["status"],
                }
            )

        return {
            "total_logged": len(rows),
            "completed_checks": len(completed),
            "survived_15s_pct": round((s15_count / len(completed)) * 100.0, 1) if completed else 0.0,
            "survived_30s_pct": round((s30_count / len(completed)) * 100.0, 1) if completed else 0.0,
            "avg_t0_fillable_usdc": avg_t0,
            "recent": recent,
        }
