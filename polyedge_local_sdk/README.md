# PolyEdge Local Execution SDK (Non-Custodial)

Open-source MIT client for **PolyEdge Quant** subscribers. Fetches verified net-of-fee multi-leg CLOB opportunities from `/api/v1/opportunities`, enforces local risk & budget caps, and signs/submits FOK orders **strictly on your own machine** using your local Polymarket key.

- **Zero Custody:** Your `POLYMARKET_PRIVATE_KEY` never leaves your box.
- **Safe Defaults:** `dry_run=True` by default, hard-blocks `HIGH` UMA resolution-risk clusters, and caps cluster exposure via `max_usd_per_cluster`.

## Quickstart

```powershell
cd polyedge_local_sdk
pip install -e .
$env:POLYEDGE_API_KEY="pe_live_your_quant_key"
polyedge-exec --dry-run --max-usd 250 --min-roi 1.5
```
