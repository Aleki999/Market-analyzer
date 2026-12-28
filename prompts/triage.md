Tag each supplied item so that code can count what is being talked about and pick what deserves a closer look. Return exactly one entry per evidence id.

For each item give:
- topics: up to 3, reusing names from the supplied topic list when they fit. Name a new topic in 1 to 4 lowercase words, for the thing that is changing, such as "copper smelting capacity". Do not name a kind of news, such as "earnings", "legal" or "demand", because the event type covers that. Do not name a topic after one company or one deal, unless it stands for a wider change. Leave it empty for routine notices and when no wider change is involved.
- tickers: US ticker symbols of companies the item is about. Tags from the source are supplied as hints and can be wrong or incidental. Do not infer a ticker from a common word.
- event type: policy, economic data, earnings, product, supply, demand, legal, security incident, personnel, opinion or other
- real-world action: true only if someone did something, such as placing an order, filing a document, launching a product or changing a policy. A routine filing or an administrative notice does not count.
- relevance from 0 to 3: 0 is noise, advertising or routine administration, 1 is background, 2 is worth a closer look, 3 could change the value of a company or industry
- manipulation risk: low, medium or high. Promotion of a stock, price targets without a source and calls to buy together are high.
- sentiment: bullish, bearish, mixed or neutral, for what the item means for the value of the companies or industry it is about, not for its tone. Use mixed when it helps some and hurts others, and neutral when the effect is unclear or the item is routine.
- industry: the one stock market sector most affected, or none when the item is about the whole economy or no sector stands out

Mark unusual behavior by ordinary businesses as relevance 2 or higher even when no stock is named. Example: a hospital group ordering backup generators for every site. These odd details are often the earliest sign of a new theme.

Long items are cut off. Judge what is there.
