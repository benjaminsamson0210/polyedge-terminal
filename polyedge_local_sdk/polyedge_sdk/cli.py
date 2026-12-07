from __future__ import annotations

import argparse
import json
import os
import sys

from polyedge_sdk.executor import (
    LocalExecutionConfig,
    evaluate_opportunity,
    execute_plan,
    fetch_opportunities,
)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="PolyEdge Non-Custodial Local Execution CLI")
    ap.add_argument("--api-url", default=os.environ.get("POLYEDGE_API_URL", "http://127.0.0.1:8010"))
    ap.add_argument("--api-key", default=os.environ.get("POLYEDGE_API_KEY", ""))
    ap.add_argument("--source", choices=["snapshot", "live"], default="snapshot")
    ap.add_argument("--mode", choices=["maker", "taker"], default="taker")
    ap.add_argument("--max-usd", type=float, default=250.0)
    ap.add_argument("--min-roi", type=float, default=1.0)
    ap.add_argument("--dry-run", action="store_true", default=True)
    args = ap.parse_args(argv)

    if not args.api_key:
        print("Error: set POLYEDGE_API_KEY or pass --api-key.", file=sys.stderr)
        return 2

    cfg = LocalExecutionConfig(
        api_base_url=args.api_url,
        polyedge_api_key=args.api_key,
        max_usd_per_cluster=args.max_usd,
        min_net_roi_pct=args.min_roi,
        dry_run=args.dry_run,
    )
    opps = fetch_opportunities(cfg, source=args.source, execution_mode=args.mode)
    results = []
    for opp in opps:
        plan = evaluate_opportunity(opp, cfg)
        res = execute_plan(plan, dry_run=True)
        results.append({"plan": plan.model_dump(), "result": res.model_dump()})
    print(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
