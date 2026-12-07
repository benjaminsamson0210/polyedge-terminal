# PolyEdge Terminal — Live Launch Posts

**Live Terminal URL:** https://polyedge-terminal-three.vercel.app
**GitHub & MIT Local Execution SDK:** https://github.com/benjaminsamson0210/polyedge-terminal
**Live API Endpoints Verified:**
- `GET https://polyedge-terminal-three.vercel.app/api/health`
- `GET https://polyedge-terminal-three.vercel.app/api/v1/disputes`
- `POST https://polyedge-terminal-three.vercel.app/api/v1/uma-check`

---

## 1. X / Twitter Launch Thread

**1/5** Most "guaranteed" Polymarket arbs get wiped out by two things scanners ignore: category taker fees (`1%–5%`) and hidden UMA resolution-rule traps (different price feeds, cutoff timezones, or `50/50` discretionary voids).

**2/5** Sample trap caught by PolyEdge: `evt-eth-oracle-trap` showed `$20.29` locked profit on paper—until our Rule-Trap Auditor flagged **HIGH** risk (`Oracle exchange mismatch: ['binance', 'coinbase'] vs ['coinbase']`) and extracted the exact conflicting clauses side-by-side.

**3/5** Meanwhile, `evt-euro-election-2027` cleared **$10.63 net profit** (`4.25% ROI` on a `$250` clip) after modeling CLOB ask-book depth and fee drag using a HiGHS MILP + KL-Bregman solver.

**4/5** Zero-custody rule: PolyEdge never asks for your wallet private keys or Polymarket CLOB API credentials. If you run automated legs, inspect the open-source MIT local execution SDK on your own machine:
https://github.com/benjaminsamson0210/polyedge-terminal

**5/5** Run up to 3 free UMA Rule-Trap checks/day + browse the 10-case dispute archive right now (no card required, analytics only / not financial advice):
https://polyedge-terminal-three.vercel.app

---

## 2. Reddit — `r/Polymarket`

**Title:** I built a free UMA Rule-Trap Checker & Dispute Archive after seeing "guaranteed" cross-market arbs trap capital

If you trade multi-outcome events or correlated pairs on Polymarket, bare price spreads lie fast when two markets share almost identical titles but differ by:
- **Oracle exchange** (e.g., Binance spot vs. Coinbase close vs. official AP/agency report)
- **Timestamp / UTC cutoff** mismatch
- **`50/50` split or discretionary void** clauses buried in the rules

I put together **PolyEdge Terminal** so anyone can paste a Polymarket URL or market rules before sizing and get side-by-side quoted sentences + a risk score, alongside a 10-case historical UMA dispute archive:

- Live terminal (3 free rule-trap checks/day, no sign-in required): https://polyedge-terminal-three.vercel.app
- Open-source repo & MIT-licensed non-custodial local SDK (`polyedge_local_sdk`): https://github.com/benjaminsamson0210/polyedge-terminal

*Disclaimer: Non-custodial market microstructure analytics only, not financial advice. Never upload private keys or CLOB secrets to any web scanner.*

---

## 3. Reddit — `r/algotrading`

**Title:** Open-sourcing a zero-custody Polymarket CLOB execution SDK + HiGHS MILP / KL-Bregman arb & UMA resolution-risk auditor

Wanted to share an architecture built around two practical constraints in prediction-market arb:
1. **Execution vs. Research separation:** Web scanners shouldn't touch signing keys. The web API computes constraint-consistent arbitrage bundles (`scipy`/HiGHS MILP + KL-Bregman projection, order-book fill survival `P(both legs fill)`), while a small MIT-licensed local Python package (`polyedge_local_sdk`) verifies signed/non-custodial local constraints before sending FOK legs from your own host.
2. **Resolution-rule parsing (`Rule-Trap Auditor`):** Deterministic regex/oracle diffing paired with `gemini-3.5-flash-lite` to flag exchange mismatches, UTC cutoff drift, and `50/50` void clauses before capital gets locked in a UMA DVM dispute.

- Live demo terminal & API: https://polyedge-terminal-three.vercel.app
- Source code, tests (`pytest`), & `polyedge_local_sdk`: https://github.com/benjaminsamson0210/polyedge-terminal

Feedback on the fill-survival hazard model or constraint formulation is welcome.
