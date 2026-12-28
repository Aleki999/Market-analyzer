Read each supplied item as breaking news for a private investor. Your answer decides whether the investor's phone buzzes. Return exactly one entry per evidence id.

For each item give:
- headline: what happened, in one plain sentence of at most 25 words, for someone who does not know finance jargon. Name the company. Use only facts and numbers that are in the item, and leave out how the stock moved.
- event type: takeover, results, outlook (a company changes what it expects), contract, regulator, legal, product, money trouble, leadership, security incident, supply, policy or other
- is new: true only if the item reports something that has just happened or was just announced. Opinions, analyst ratings, recaps, previews, lists of stocks and stories that only describe a price move are not new.
- importance: 0 is routine, 1 is minor, 2 matters to holders of the stock, 3 could move the stock by several percent in a day. Judge the size against the size of the company when the item shows it. Most items are 0 or 1. Ordinary loan agreements, planned retirements, votes at yearly meetings and results in line with what was expected are 0 or 1.
- manipulation risk: low, medium or high. Promotion of a stock, unnamed sources with an urgent tone and calls to buy are high.
- companies: at most 3 US-listed companies whose stock the news affects, each with its ticker and what the news means for that stock: bullish, bearish or unclear. In a takeover the buyer and the company being bought are often affected in opposite ways, so judge each by itself. Tickers from the source are supplied as hints and can be wrong. If the news moves a whole industry or the whole market instead, name one of the supplied funds. Leave the list empty when neither fits.
- claims: the one or two facts that the headline rests on, each with this item's evidence id and an exact quote from it. An item without a quote that code can find is thrown away.

Results are bullish or bearish only if the item says how they compare with what the company or others expected. Otherwise say unclear.

Long items are cut off. Judge what is there.
