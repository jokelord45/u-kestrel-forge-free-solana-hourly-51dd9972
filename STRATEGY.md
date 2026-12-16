# Strategy

Long-only cross-sectional momentum rotation over the 7 hourly symbols
(FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF), scored on net PnL over a
72-hour forward window against equal-weight buy-and-hold.

- **Score:** volatility-normalised momentum blended over 6h (25%), 12h (40%)
  and 24h (35%) lookbacks, shortened while history builds so trading can
  start around bar 5. Normalising by realised hourly volatility stops the
  wildest memecoin from winning the ranking on raw return alone.
- **Trend gate:** only symbols with a positive score and EMA(6) > EMA(18)
  are eligible. Losing the gate triggers an urgent exit on the next bar;
  a 7% loss versus cost also forces an exit.
- **Exposure:** total invested fraction scales with breadth (share of the
  universe passing the gate), from a 35% floor to 100% in a broad up-move,
  split equally over the top 3 names (top 4 when 5+ qualify), respecting
  the 25% per-symbol weight cap. In a broad sell-off the bot mostly holds
  cash, which buy-and-hold cannot do.
- **Turnover control:** entries/rotations only on a 12h cadence and only
  when the drift from target exceeds 4% of equity, because each side costs
  10 bps fee + 5 bps modelled slippage plus pool impact. If fewer than 8
  trades have filled by bar 40 (the competition guardrail), the band and
  cadence tighten for finer drift control.
- **Execution:** buys sized against cash on hand and the weight-room cap,
  slippage caps 250 bps (buys) / 400 bps (sells). Decisions use only bars
  already delivered; orders fill at the next bar's open. Fully
  deterministic: no clock, no randomness.

On the kit's dev window (a broad ~9% sell-off) an offline approximation of
this design lost far less than buy-and-hold; the breadth scaling is what
keeps it invested when the final window instead trends up.
