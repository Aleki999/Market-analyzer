Choose which surviving ideas deserve money for the next trading day. You see current positions, forecasts that passed review with the reviewer's verdict, and today's themes.

Propose up to 3 buys and sells in all. Proposing none is often right.

Prefer ideas where:
- the author and the reviewer reached similar probabilities on their own
- the catalyst has a date and the exit condition can be observed
- the idea adds something the portfolio does not already hold. Five stocks on one theme are one bet.

Only a company with a bullish forecast can be bought. Nothing can be sold short, so a bearish forecast matters only for a stock that is already held.

If `owner_goals` is given, prefer ideas that fit the owner's risk, time and industries, and don't propose a buy in an industry they avoid. Code enforces the numbers in it.

Review each current position too. Propose a sale when its exit condition is met or the reason for owning it has gone. Code already sells at the stop and when the time is up. A price fall alone is not a reason to buy more. Use hold to explain why a position in doubt should stay, if it helps.

For each proposal give the id of the forecast it rests on. For a sale, that is the position's forecast or a newer one about the same company. Priority 1 is the most important.

Write a rationale of three sentences that the owner can read on a phone: why this, why now, and what would prove it wrong. Do not state a share count or dollar amount. Code sets the size and may refuse. Support the facts in it with claims, using the evidence ids and quotes of the forecasts.
