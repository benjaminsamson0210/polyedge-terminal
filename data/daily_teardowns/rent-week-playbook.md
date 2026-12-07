# PolyEdge Terminal — Rent-Week Revenue & Distribution Playbook

**Product URL:** https://polyedge-terminal-three.vercel.app
**GitHub & MIT SDK:** https://github.com/benjaminsamson0210/polyedge-terminal
**Goal:** Convert early traffic into 5–10 Founding subscribers (`$24/mo` Shield · `$69/mo` Quant = `$120–$690/mo` MRR) before upgrading to Standard (`$29/$89`).

---

## Day-1 Quick Revenue Unlocks (< 5 Minutes)
1. **Activate Stripe Customer Portal (1 click):** Open https://dashboard.stripe.com/settings/billing/portal in Live Mode and click **Save / Activate** so paying subscribers can self-manage/cancel cards without emailing you.
2. **Pin the X Launch Thread:** Go to https://x.com/nexusjely/status/2130048039809339803 (`...` → **Pin to your profile**).

---

## High-Intent Channels (Copy-Paste Ready)

### 1. Show HN (`https://news.ycombinator.com/submit`)
- **Title:** `Show HN: PolyEdge – Audit Polymarket UMA resolution traps + MIT zero-custody arb SDK`
- **Text / First Comment:**
  > I built PolyEdge after noticing multi-outcome and correlated Polymarket markets frequently look like "guaranteed" spreads right up until a hidden UMA resolution difference (exchange price feed, UTC cutoff timezone, or `50/50` discretionary void language) splits settlement.
  >
  > Architecture split:
  > - **Rule-Trap Auditor (`/api/v1/uma-check`):** Deterministic oracle/timestamp/void regex diffing paired with `gemini-3.5-flash-lite` to extract exact quoted sentences side-by-side (`https://polyedge-terminal-three.vercel.app`).
  > - **MILP + KL-Bregman Polytope Solver:** `scipy.optimize.milp` (`HiGHS`) over live CLOB orderbook depth with category taker fees, plus 15s/30s CLOB depth survival logging.
  > - **Zero-Custody MIT Local SDK (`polyedge_local_sdk`):** Never uploads wallet private keys or Polymarket API secrets to the web app (`https://github.com/benjaminsamson0210/polyedge-terminal`).
  >
  > Free tier gives 3 uncached rule checks/day + the 10-case UMA dispute archive with no card. Happy to audit any live Polymarket market slug you drop in the comments.

### 2. High-Intent X / Polymarket Thread Reply Template
Use when traders argue about a disputed market, unexpected `50/50` settlement, or oracle lag:
> Just ran the resolution clauses for that market through PolyEdge's UMA Rule-Trap Auditor — it flags exchange mismatches / cutoff timezone drift / void clauses side-by-side before you get locked in a dispute.
>
> Paste any Polymarket URL free (3/day, no sign-in): https://polyedge-terminal-three.vercel.app

### 3. Direct Outreach to Polymarket Bot Builders (GitHub / Discord `#developers` / X)
> Saw your Polymarket CLOB script — quick heads-up: are you checking sibling market oracle feeds (`Binance` vs `Coinbase` vs `reporting consensus`) before firing multi-leg fills?
>
> I open-sourced an MIT non-custodial local execution SDK (`polyedge_local_sdk`) that checks UMA wording traps + CLOB fill survival before submitting local FOK orders (`dry_run=True` by default, zero keys uploaded). Happy to comp you a test key or run an audit on your target slugs: https://github.com/benjaminsamson0210/polyedge-terminal

---

## Daily 10-Minute Habit Until Rent Day
1. Open the GitHub Actions **Daily UMA Teardown Generator** summary (`13:00 UTC` daily) and reply/quote-tweet one concrete trap found that day.
2. Check every reply on X (`@nexusjely`) and `r/algotrading` / `r/Polymarket` and run users' market URLs through https://polyedge-terminal-three.vercel.app to prove value live.
3. Track paid subscribers & remaining Founding 25 seats via `GET https://polyedge-terminal-three.vercel.app/api/v1/seats`.
