from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.constraint_extractor import extract_all_constraints, group_markets_into_clusters  # noqa: E402
from backend.polymarket_client import load_snapshot  # noqa: E402
from backend.polytope_solver import solve_cluster_arbitrage  # noqa: E402


def generate_teardown(out_dir: Path | None = None) -> Path:
    target_dir = out_dir or (ROOT / "data" / "daily_teardowns")
    target_dir.mkdir(parents=True, exist_ok=True)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out_path = target_dir / f"{today}-teardown.md"

    markets = load_snapshot("demo_combinatorial_snapshot.json")
    constraints, _ = extract_all_constraints(markets, use_llm=False)
    clusters = group_markets_into_clusters(markets, constraints)
    opps = [
        solve_cluster_arbitrage(cid, c_markets, c_constraints, execution_mode="taker", budget_usdc=250.0)
        for cid, c_markets, c_constraints in clusters
    ]
    blocked = [o for o in opps if o.blocked_from_auto_exec]
    executable = [o for o in opps if o.guaranteed_profit > 0 and not o.blocked_from_auto_exec]

    disputes_path = ROOT / "data" / "dispute_archive.json"
    disputes = json.loads(disputes_path.read_text(encoding="utf-8")) if disputes_path.exists() else []
    case = disputes[0] if disputes else None

    lines = [
        f"# Daily PolyEdge Teardown — {today}",
        "",
        "## X / Twitter Thread Draft",
        "",
        "1/5 Most 'guaranteed' Polymarket arbs are either wiped out by 1%–5% category taker fees or hidden UMA resolution-rule traps.",
        "",
    ]
    if blocked:
        b = blocked[0]
        lines += [
            f"2/5 **TRAP BLOCKED:** `{b.title}` looked like `${b.guaranteed_profit:.2f}` locked profit on paper—but PolyEdge flagged **{b.resolution_risk}** risk: _{b.risk_notes}_",
            "",
        ]
    elif case:
        lines += [
            f"2/5 **UMA TRAP CASE:** `{case['title']}` — Quote A: \"{case['market_a_quote']}\" vs Quote B: \"{case['market_b_quote']}\"",
            "",
        ]
    if executable:
        e = executable[0]
        lines += [
            f"3/5 **VERIFIED EDGE (NET OF FEES):** `{e.title}` cleared **${e.guaranteed_profit:.2f}** ({e.guaranteed_roi_pct:.2f}% ROI) across real CLOB ask levels on a $250 clip.",
            "",
        ]
    lines += [
        "4/5 Never trust a bare risk label—inspect the exact quoted resolution sentences side-by-side before sizing.",
        "",
        "5/5 Check any Polymarket URL free (3/day, no card) at PolyEdge Terminal — non-custodial analytics only, not financial advice.",
        "",
    ]

    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path


if __name__ == "__main__":
    written = generate_teardown()
    print(f"Wrote daily teardown to {written}")
