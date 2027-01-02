# Market analyzer

A daily research pipeline in which AI agents find market themes, trace them to companies and argue against each idea, while plain code sizes positions and places orders. It runs on paper money by default.

**Status:** step 7 of 12, from daily themes to simulated trades, and the research can run by itself every day. Everything up to the forecasts and the skeptic has run on real data. The portfolio manager and the background jobs have been tested only against stand-ins. It can place practice trades in a practice account at Interactive Brokers, which has been tested only against a stand-in. It cannot trade real money.

## Set up

You need [uv](https://docs.astral.sh/uv/) and Docker.

```sh
curl -fsSL https://claude.ai/install.sh | bash    # Claude Code, which runs the agents on your plan
~/.local/bin/claude auth login    # sign in with your Claude account
cp .env.example .env
docker compose up -d --wait
uv run desk init-db
uv run desk smoke           # one small Claude call; prints the stored record
uv run desk status
```

On the API, to see the spending cap work, set `daily_cap_usd` to `0.01` in `config/settings.yaml` and run `uv run desk smoke` again. The call is refused before it reaches Claude. Set it back to `8.00` afterwards.

## Let it run by itself

```sh
uv run desk schedule on       # start the background jobs, on a Mac
uv run desk schedule          # are they on, and how far is today's run?
uv run desk today --full      # the same, with everything each step wrote
uv run desk daily --now       # do the whole research now, also on a weekend
uv run desk schedule pause    # stop the daily research but keep collecting. `unpause` goes on
uv run desk schedule off      # stop them all
```

One job collects data every few minutes. The second watches for [breaking news](#watch-for-breaking-news). The third does the research once a day when the market is open, from 06:30 New York time: triage, signals, macro, chains, company data, candidates, annual reports and forecasts. The hours and other settings are under `daily` in `config/settings.yaml`.

- **Sleep:** nothing runs while the Mac sleeps. The research starts when it wakes, until 21:00, and goes on with the step where it stopped. While it works, the Mac does not fall asleep by itself, but closing the lid still does it.
- **Docker:** the research opens Docker Desktop if it is closed. Collecting never does, so quitting Docker pauses it.
- **Plan limits:** a step that meets the limit of your Claude plan is tried again every 30 minutes and is not counted as failed. Other failures are tried again after 10 minutes, up to 3 times.
- **Messages:** at the end you get the new themes and forecasts. You also hear when a day could not be finished or you have to sign in again.
- **Trades:** practice trades are left out until you set `trade: true` under `daily`, or turn on your [practice account at Interactive Brokers](#practice-account-at-interactive-brokers). The first one opens the account with `paper_equity_usd`, so choose that amount before.

On Linux, `desk schedule on` prints the lines to add with `crontab -e`.

## Open the app

```sh
uv run desk init-db           # after an update
uv run desk-app               # opens http://127.0.0.1:8321 in your browser
uv run desk-app --demo        # the same with invented sample data, in a separate database
```

The app shows the daily overview, themes and their company chains, forecasts with their evidence, the simulated portfolio, markets, company pages and news. **Ask** is a chat with Claude, on your Claude plan, about your research, companies and what you own. It shows the source of each point, gives buy, hold or sell views with reasons for and against, and keeps track of how earlier ones did. It gets your holdings as percentages, without amounts, account names or notes. **Your goals** can make the safety limits stricter for practice trades. It has buttons to run, stop or pause the research and to pause simulated trading. It answers only on this computer, reads the database without being able to change it, and writes only when you press a button. A run started there goes on when you close the app. Stop the app with Ctrl+C.

**Home** is your daily brief: how the news of the past 3 days leans, the stories that matter marked bullish or bearish, stocks to watch with the reasons, trending industries and topics, and a box with a fear and greed score and the VIX. The score is our own, from 0 (extreme fear) to 100 (extreme greed): the average of the VIX, the S&P 500 against its six-month average, the high-yield spread and how many industries are rising. It needs `FRED_API_KEY`, and prices for the last part. The small triage model marks each story while it sorts it, so stories sorted before this was added stay unmarked. The marks are the sentiment of the news, not a forecast. After an update, run `uv run desk init-db` once to add the new columns.

**Five markets:** the switch at the top chooses whether Home, Markets, Forecasts, News, the watchlist, the stock search and Ask show the US, Canada, Asia, emerging markets or crypto. See [Canadian stocks](#canadian-stocks) and [Asia, emerging markets and crypto](#asia-emerging-markets-and-crypto).

**Settings** has dark mode (on, off, or the same as your device) and a switch for the price bar, which shows at the bottom what you looked at last. Both are kept in the browser. After an update that changes the database, the app asks you to run `uv run desk init-db`.

**Markets** also holds your watchlist and a stock search:

- **Explore** is the first page under Markets: shortcuts to news, dates and your broker account, one kind of asset at a time (indices, stocks, funds, futures, forex, bonds, crypto) with small charts, and the top stories. Indices and futures are shown through funds that follow them, currencies are the Bank of Canada's daily averages, and everything is updated once a day.
- **The watchlist** is grouped the same way. Besides stocks and funds it takes coins and currency pairs, such as `BTCUSD` and `EURUSD`, the VIX and US yields. Press Edit to flag or remove something. Flagged shows what you flagged in every market.
- **Watchlist and price alerts:** follow companies and get a message when a price is reached. Prices arrive once a day, so an alert is checked against each day's highest and lowest price. The message comes from the background job, but the app shows reached alerts without it. The app's watchlist only adds company accounts and share counts. The `watchlist` in `config/settings.yaml` is the one that steers the research.
- **Charts:** candles, averages, Bollinger bands, RSI and MACD on every company page. The 200-day average needs 200 trading days of prices, and the first run fetches about 70. Load more once with `uv run desk collect massive_prices --since 2025-12-01T00:00-05:00`, which takes about an hour on the free plan.
- **Accounts:** sales, profit, cash and debt by quarter or year, and what the price is worth against them.
- **What you own:** import your real holdings from a broker's CSV file, such as Wealthsimple's holdings report. The app shows them together in Canadian or US dollars, with gains, industries, currencies, a year's dividends and a report to print. **Notes** keeps your own thoughts, also per company.
- **Possible prices:** a tab on each company page that simulates 2,000 futures from the stock's own past moves. It shows the range for up to a year, and how likely it is to reach a price you type.
- **Events and owners:** a tab on each company page with past results and how the price moved, an estimate of the next results day, dividends, what insiders bought and sold, and owners of more than 5%. Home lists the coming days of your companies.
- **Find stocks:** filter all US stocks by value, price, trading, growth and profit. It needs `sec_market`.
- **Takeovers:** mergers and takeovers of listed companies from their SEC filings, how far each has come, and what a stock's price says about an offer.
- **Crypto, gold and more:** ten coins, and metals, commodities, property, private markets and bonds through funds: how they moved, how much they swing and whether they follow stocks.
- **Predictions:** what people bet will happen in the economy, world affairs and politics, read live from Polymarket and never stored.
- **Options** (on every company's page): what nine common plans cost, gain and lose at each price of the stock, by the Black-Scholes formula or with real closing prices from Massive's free options plan. The app can't trade them.
- **World:** geopolitical risk, how many ships pass the main sea lanes compared with a year ago, and growth, inflation, unemployment and currency of 34 countries.
- **Company map:** a picture of who supplies whom, from the research, for everything, one theme or one company.

**Strategies** is where you write and test your own trading rules, in Python:

- **Write:** a strategy is a function that is called after each day's close and says how much to hold from the next opening. Start from an example. The page lists everything a strategy can use.
- **Test:** one button compares it with simply holding the same stocks, after costs, then tries your other settings, checks it on days it hadn't seen and compares its timing with chance. The costs are those under `trading` in `config/settings.yaml`.
- **Practice money:** follow a strategy on the days that come after you wrote it, with money of its own. The practice account of the research is a separate one.

Tests need stored prices. The first run fetches about 70 trading days, so load a longer history first, as described under Charts. Massive's free plan goes back 2 years. Your code runs in a process of its own without the app's keys, but with your rights on this computer, so only paste code that you trust.

**Interactive Brokers:** the app can show your account, and the pipeline can place its practice trades in your [practice account](#practice-account-at-interactive-brokers). Your real account is only read. Trader Workstation or IB Gateway must run on the same computer with "Enable ActiveX and Socket Clients" ticked and, for your real account, "Read-Only API" left on. Then open Portfolio, Interactive Brokers, and press Read my account. The ports are under `broker` in `config/settings.yaml`.

## Collect data

| Collector | What it saves | What you need in `.env` |
|---|---|---|
| `massive_news`, `massive_prices`, `massive_splits`, `massive_dividends`, `massive_tickers`, `massive_shares`, `massive_short_interest` | News, daily prices of all US stocks, splits, dividends, the list of tickers, short interest | `MASSIVE_API_KEY` ([free](https://massive.com/stocks), end-of-day, personal use) |
| `sec_breaking`, `headlines`, `trading_halts`, `x_breaking` | Fast sources of the breaking-news monitor | `SEC_USER_AGENT` for the first, `X_BEARER_TOKEN` for the last. The last is off |
| `sec_market` | Sales, profit, equity and share counts of every company that reports to the SEC, for the stock search | `SEC_USER_AGENT` |
| `sec_events` | Results days, insiders' trades and large owners of the companies you follow or research | `SEC_USER_AGENT` |
| `bank_of_canada` | Daily exchange rates in Canadian dollars | nothing |
| `canadian_prices` | Prices of Canadian stocks in Canadian dollars, see [Canadian stocks](#canadian-stocks) | nothing, or `EODHD_API_KEY` for prices from Toronto |
| `canadian_accounts`, `canadian_filings` | Accounts and press releases of Canadian companies that also report in the US | `SEC_USER_AGENT` |
| `canadian_economy` | Interest rates, inflation and commodity prices from the Bank of Canada | nothing |
| `sec_deals` | Filings about mergers and takeovers. The first run takes a few minutes | `SEC_USER_AGENT` |
| `massive_crypto` | Two years of daily prices of ten coins. Needs the free Currencies Basic plan in the same account | `MASSIVE_API_KEY` |
| `world_bank`, `geopolitical_risk`, `shipping_lanes` | Yearly figures of 34 countries (World Bank), an index of geopolitical risk (Iacoviello and Tong), ships through ten sea lanes (IMF PortWatch, not for commercial use) | nothing |
| `sec_filings`, `sec_annual`, `sec_facts` | New 8-K, 10-Q and other filings, then the latest annual report and the accounts of companies we follow | `SEC_USER_AGENT` (a name and contact address, which the SEC asks for) |
| `fred` | Economic figures with every revision | `FRED_API_KEY` (free) |
| `fred_calendar` | When those figures are next published | `FRED_API_KEY` |
| `fomc_calendar` | Dates of Federal Reserve rate decisions | nothing |
| `government` | Fed and SEC press releases, Federal Register | `SEC_USER_AGENT` |
| `gdelt` | Daily count of news articles per topic | nothing |
| `world_news` | Headlines from news sites worldwide about shortages, outages, cyberattacks and other unusual events | nothing |
| `official_feeds` | White House, FTC, FDA, CISA, Bank of Canada and ECB announcements | nothing |
| `hacker_news` | Technology stories with many votes | nothing |
| `bluesky` | Public posts that match a topic | nothing |
| `x` | A capped sample of posts per topic | `X_BEARER_TOKEN`, and see below |

A collector whose keys are missing is skipped. Topics, the watchlist and each collector's pace are in `config/settings.yaml`.

```sh
uv run desk collect government   # run one
uv run desk collect              # run every collector that is due
uv run desk health               # is each source delivering?
uv run desk coverage             # rows per trading day, repeats and gaps
uv run desk collect sec_filings --since 2026-12-01T00:00-05:00   # load history
```

Alerts go to Telegram if its two settings are filled in, and otherwise appear as Mac notifications. There is one when a source has delivered nothing for twice its usual pace, and one when it is back.

**News sources were chosen by their terms.** `official_feeds` reads the publishers under `feeds` in the settings, so add only ones that allow automated reading. `world_news` reads [GDELT's list](https://blog.gdeltproject.org/announcing-the-gdelt-article-list-rss-feed/) of articles from news sites worldwide, which any use may be made of if [the GDELT Project](https://www.gdeltproject.org/) is cited. It downloads about 120 MB a day and keeps titles and short descriptions whose title has one of the `news` words or topic keywords. The New York Times closed its developer API, and the Guardian and PR Newswire don't allow use with AI without permission.

**X is off by default.** X charges per post read and requires you to describe your use when you apply. Do that, set a spending limit in the X developer console, then set `enabled: true` under `collectors: x`. `x_daily_post_cap` limits what this program reads each day. To erase a post after a deletion request, run `uv run desk withdraw x POST_ID`.

**Social posts are kept for 7 days.** Usernames are removed, authors are stored as pseudonyms, and the text is erased after `social_text_days`. Reddit is not used because it no longer accepts new API applications.

**GDELT has holes.** Whole days are missing from its data, and its daily total swings several-fold. Compare a topic by its share of all articles, and don't read a missing day as zero.

**History is marked.** Rows loaded for a past period carry the time they became public and `backfilled = true`. All other rows carry the time this program first saw them.

## Canadian stocks

The app knows the Toronto listings in `config/canada.csv`, about 240 of the largest. A symbol there ends in `.TO`, such as `RY.TO`, and its prices are always in Canadian dollars, written C$. Add or remove lines as you like. `us` is the ticker of the same share in the US, if there is one, and `industry` is one of the names already used there, or `fund`.

- **You place these trades yourself.** The daily research, breaking news and practice trading are for US listings. Interactive Brokers doesn't take orders from programs on Canadian exchanges.
- **Home** has the same sections as for the US. The small triage model marks Canadian press releases bullish or bearish too, which uses a little more of your Claude plan. When fewer than 3 marked stories came in 3 days, Home reads the past week. Its fear and greed score comes from prices alone, because there is no free Canadian VIX.
- **Buy, keep or sell:** ask on the Canadian side of Ask, or press the button on the Canadian Home page. Claude chooses from the list, looks companies up and gives its views on the Toronto listing. The track record compares them with the Canadian market. Each question uses your Claude plan.
- **Prices without a key:** for the 115 or so companies that are also listed in the US, the app takes the US closing price times the Bank of Canada's rate of that day. That is close to the price in Toronto but not the same, so check with your broker before you trade. Companies that trade in Toronto alone have no price then.
- **Prices from Toronto:** put a key from [EODHD](https://eodhd.com) in `.env` as `EODHD_API_KEY`. The free plan allows 20 calls a day, which is enough for what you own and follow and a few others in turn. The paid plan "EOD All World" ($19.99 a month in December 2026) covers all of them daily: then set `eodhd_calls_per_day` under `canada` to 1000. The plans are for private use by one person. This part was written from EODHD's documentation and has only been tested with stand-in replies.
- **Accounts, press releases and events** come from the SEC, so they exist only for companies that also report there. For the others the app links to SEDAR+ and SEDI, the official Canadian registers, which have no free access for programs.

## Asia, emerging markets and crypto

These three show the companies and funds in `config/regions.csv`, about 220. All of them are listed in the US and priced in US dollars, so they can be bought from Canada like any US stock and need no new key. Add or remove lines as you like. `country` decides the market, and China, India, Taiwan, South Korea and others belong to both Asia and emerging markets. `coin` names the coin that a crypto fund holds.

- **Not in the app:** shares that trade only in Tokyo, Hong Kong, Mumbai and so on, because there is no free price source for them here.
- **The US side is unchanged.** It still includes these companies, since they are US listings, and the daily research can pick them.
- **News:** a story belongs to a market if it names one of its companies or if its title names a country or coin. The marks and the 3 days or past week work as for Canada.
- **Fear and greed** comes from prices alone. For Asia and emerging markets it needs about a year of prices, so load a longer history first, as described under Charts.
- **Coins** come from `massive_crypto` and have a page each. Claude's buy, keep or sell views are about the funds and companies, not about the coins themselves.
- **Buying crypto from Canada:** besides the US funds, some Bitcoin, Ether and XRP funds trade in Toronto in Canadian dollars. Their prices need `EODHD_API_KEY`. Interactive Brokers' help pages say that its Canadian accounts can't trade coins themselves (December 2026, so check before you count on it). For coins, use a platform on the [regulators' list](https://www.securities-administrators.ca/crypto-trading-platforms-authorized-to-do-business-with-canadians).

## Watch for breaking news

```sh
uv run desk init-db                 # once after the update
uv run desk schedule on             # again after the update, so that the monitor joins the other background jobs
uv run desk monitor --minutes 0     # or look once by hand
```

The monitor looks at fast sources all day and sends an alert when something important is confirmed. It never trades. Each item goes through these steps:

1. **Listen:** new 8-K filings at the SEC every minute, announcements by the FDA, FTC, White House, central banks and others every few minutes, and headlines from GDELT's worldwide list every 5 minutes. At night and on weekends it looks every 15 minutes. GDELT lists articles 15 minutes to a few hours after they appear, so filings are the fast part.
2. **Filter:** plain rules drop most items: old, copied or routine ones, and companies that trade less than $5 million a day unless you follow or own them.
3. **Read:** the small Claude model reads what is left, at most 150 items a day on your plan. It says which stocks are affected, in which direction and how much. Code checks its quotes, numbers and tickers.
4. **Confirm:** an official source is enough. Otherwise two outlets must report it in their own words. The rest is shown in the app without an alert.
5. **Alert:** by Telegram, or as a Mac notification if that isn't set up. At most 15 a day, for news that could move a stock by several percent, and for smaller news about companies you follow or own.

**World events**, such as a military strike or an earthquake, rarely name a company in the headline, so they take another way. When at least 40 news sites write about the same subject within an hour, and 2.5 times more of them than usual, the larger Claude model works out which listed companies it could help or hurt, and why. It reads at most 6 events a day on your plan. The app shows them under Breaking news, and Ask knows them. The event itself needs two separate reports, but the companies are Claude's judgment and not in the news. Replaying December 28, 2026, the US strike on Cuba was noticed at 3:15 New York time, about an hour after the first reports. Claude's own choice of companies hasn't been tested on it yet. The page shows what each stock did afterwards.

To ask about an event that the monitor missed or that happened before you started it:

```sh
uv run desk event Cuba --at 2026-12-28T04:00-05:00   # the hour before 4:00 New York time
```

**The track record** is under News, Breaking news in the app. It compares each stock with the S&P 500 1, 5 and 20 trading days later, starting from the first opening or closing price after the news was confirmed, with costs taken off. The free prices come once a day, so it can't show what happened within minutes.

The limits, words and kinds of filing are under `monitor` in `config/settings.yaml`. Everything needs `SEC_USER_AGENT` and `MASSIVE_API_KEY`. Nothing runs while the Mac sleeps. `keep_awake: true` stops it from falling asleep by itself, which drains the battery if it isn't plugged in.

**The X feed** is under News, X feed in the app. It follows the accounts you pick, in four groups: crypto, futures, stocks and options. Plain rules link each post to the coins, futures, stocks or options it names, and you get an alert with a link to the post. Posts never count as a confirmation, are never shown to Claude, and their text is never shown in the app, because X limits how it may be shown elsewhere.

It is off until you do this:

1. Open a developer account at X, describe this use, and set a spending limit there.
2. Add `X_BEARER_TOKEN` to `.env`.
3. List accounts by market under `monitor.x_accounts`, at most 20 in all.
4. Set `x_breaking` to `enabled: true` under `collectors`.

It asks for new posts every minute, day and night, instead of using X's live stream, because a stream bills whatever it delivers. `monitor.x_daily_post_cap` can't be passed: 200 posts are $1 a day at $0.005 a post. `x_alerts_per_day` and `x_alert_markets` limit the alerts.

The feed also shows which accounts were right, 1, 5 and 20 days later. Not every market can be measured equally well:

| Market | Measured by |
|---|---|
| Stocks | The stock against the S&P 500 |
| Crypto | The coin's own price, for the ten coins of `massive_crypto` |
| Futures | A fund that follows the same price, such as USO for oil |
| Options | The stock only, since there are no past prices of option contracts |

**Trading halts** come from [Nasdaq's free feed](https://www.nasdaqtrader.com/Trader.aspx?id=TradeHaltRSS), which covers all US exchanges. An alert says when trading in the stock was stopped. Using the feed means accepting [its terms](https://www.nasdaqtrader.com/content/administrationsupport/agreementstrading/THRSSFeedTermsCond.pdf).

## Find what is growing

```sh
uv run desk triage     # a small model tags each new item by topic, company, type and relevance
uv run desk signals    # plain code measures what is unusual, stores it and prints the top of each list
```

| Signal | Meaning |
|---|---|
| `mention_z` | Mentions in the latest day against the past 30 days, per source. Above 2 is unusual. |
| `acceleration` | The 3-day average divided by the 14-day average. |
| `source_spread` | How many separate outlets and platforms mentioned it in 3 days. |
| `return_1d`, `return_5d`, `return_20d` | Price change, also against SPY and the closest sector fund. |
| `volume_ratio` | The latest day's volume against its 20-day average. |
| `days_to_cover`, `short_pct_of_shares` | Short interest, with its report date. It uses all shares, so "percent of float" would be higher. |
| `lead_gap` | The mention score where attention is rising but the linked stocks have not moved more than usual. |

A signal that can't be measured is stored empty with the reason. `mention_z` needs 10 earlier days of data from a source, so most scores appear after about two weeks.

On social platforms each account counts once a day, the same post from 3 or more accounts counts once, and likely promotion is left out. New accounts can't be spotted, because Bluesky's stream does not give an account's age.

**Check the tags yourself** after a few days of data. This writes 200 random items to a spreadsheet without showing the tags. Fill in the last six columns, then score it. The target is 85% agreement.

```sh
uv run desk export-labels labels/first.csv
uv run desk score-labels labels/first.csv
```

Use yes or no for `real_world_action`, 0 to 3 for `relevance`, and the choices in `prompts/triage.md` for the rest. The sheet holds copies of articles and posts, so git ignores it. Delete it when you are done.

## Write the daily overview

```sh
uv run desk macro      # needs triage and signals from the past 24 hours
```

It runs two agents. The first searches the web and opens pages, starting from the most relevant tagged items, the signals, the calendar and the earlier themes. Each page it reads is saved as evidence. The second has no web access. It writes the overview and up to 8 themes, and every fact must quote the saved evidence word for word. Code drops any claim whose quote is not there, and any theme left without a claim. It also prints the latest FRED figures and names the sites behind each theme, with a mark if there is only one.

A theme keeps its id from day to day, so its stage and wording can be followed in `theme_updates`. A theme that is not mentioned for 30 days starts afresh.

On the server, run it at 06:00 New York time on weekdays, after a fresh triage:

```
CRON_TZ=America/New_York
0 6 * * 1-5 cd /path/to/market-analyzer && uv run desk triage && uv run desk signals && uv run desk macro
30 6 * * 1-5 cd /path/to/market-analyzer && (uv run desk chain; uv run desk collect sec_facts; uv run desk collect massive_shares; uv run desk candidates; uv run desk collect sec_annual; uv run desk research; uv run desk trade; uv run desk map-companies)
```

It also runs on market holidays, which costs one run and does no harm.

`--as-of` replays a past moment without web search. It refuses if later themes already exist, so use a separate database for replays.

**Check it yourself** for ten days: read the overview and look for a claim that its quote does not support. Code checks that a quote is real, not that it proves the point.

## Trace themes to companies

```sh
uv run desk chain                # trace new or changed themes, emerging ones first, at most 2 a run
uv run desk collect sec_facts    # share counts and accounts of the companies it found
uv run desk collect massive_shares  # share counts, also of foreign companies
uv run desk candidates           # rank them with plain code and mark up to 4
uv run desk collect sec_annual   # their latest annual reports
uv run desk map-companies        # read who their customers and suppliers are
```

`chain` also runs in two stages: one agent searches the web, the next writes the links, up to four steps out from the theme. A link without a verified quote is dropped, and so is everything that follows from it. A ticker is kept only if it is listed and its registered name resembles the company's. A share of revenue is kept only if a quote contains the number.

The company map (`company_relations`) grows with every chain and annual report. Each tie has its quote, source and date, and later chains start from it. Only annual reports of companies that a theme led to are read, at most 5 a day. Many reports name no customer.

`candidates` multiplies four numbers from 0 to 1:

| Part | Meaning |
|---|---|
| confidence | How sure the agent was of each link, multiplied along the chain |
| exposure | 1 if at least half of revenue depends on the product, 0.1 if none does, 0.4 if no source says |
| room | 1 if the stock has not moved in the expected direction in 5 days, 0.5 after its usual 5-day move, less after more |
| liquidity | 1 if the largest allowed position is within 1% of a day's trading |

These weights are a starting point, not a tested formula. A stock below $5, or worth under $300 million or an unknown amount, is labelled `small_risky` and never dropped for it. A stock without recent prices is listed but not ranked.

The marked companies are not simply the first four. The system can't sell short, so at most one place a day goes to a company expected to lose, and a place that no gainer fills stays empty. Every step away from the theme lowers a score, so one place is kept for the best gainer two or more steps out. That is where the ideas are that fewer people have noticed. Change the split under `chains` in `config/settings.yaml`.

A company that the news calls by another name than its registered one goes under `known_as` in the same file, or it loses its ticker.

**Check it on chains you know.** Write five of them in a file such as `labels/chains.yaml`. The agent sees the theme but never the companies you expect.

```yaml
- theme: Utilities order transformers years ahead because data centers need power
  expected: [Eaton, Hubbell]     # names or tickers
```

```sh
uv run desk check-chains labels/chains.yaml   # found, missed, unsupported and other companies
```

## Write and review forecasts

```sh
uv run desk research             # after `desk candidates`
```

For each selected company, one agent searches the web and a second writes a forecast: whether the stock beats or lags a benchmark fund within a number of trading days, and how likely that is. A third, the skeptic, sees the same evidence but not that probability. It tests the case and gives its own. Both numbers are stored, and forecasts can't be edited or deleted. "No view" is a normal answer.

Horizons count trading days. Code works out the end date and gives it to both agents, together with the facts of the latest macro overview, so that a newer fact can correct an older page.

At most 2 companies on one side of a theme are selected, because they mostly rise and fall together. "No view" doesn't count toward that. A company with a forecast from the past 7 days is not researched again. If the daily spending cap stops a run, the next one finishes the open reviews first.

If a review rests on a mistake, `uv run desk research --review CRWV` has the skeptic judge that company's latest forecast again. The first review stays stored and the latest one counts. Use it for errors, not to get a kinder answer.

A forecast is not a trade. Nothing is bought or sold in this step.

## Trade on paper

```sh
uv run desk trade        # settle, propose, check against the limits, place practice orders
uv run desk settle       # only fill orders and stops with new prices; free
uv run desk portfolio    # the account, positions and open orders
uv run desk kill --reason "why"   # no new trades until `uv run desk resume`
```

Set `paper_equity_usd` before the first run. It is read once, when the account opens.

An agent proposes at most 3 buys and sells from the forecasts that passed review. It never sees or sets an amount. Then plain code (`risk.py`) refuses each buy or sizes it to the smallest of these limits, which are under `limits` and `trading` in the settings:

| Limit | Value |
|---|---|
| Loss at the stop | 0.5% of the account, with the stop 2 average daily ranges below the last close |
| One position | 5%, or 1% if `small_risky` |
| One theme, all positions | 15%, 60%, and never more than the cash |
| Order size | 1% of an average day's trading |
| New positions | 3 a day, and none the day after a 2% loss |
| Sentiment trades | None after a 50% gain in 5 days, sold after 10 trading days |
| Kill switch | At 10% below the peak. It stops new trades and cancels open buys, but does not sell |

It also refuses a buy when the skeptic's own probability is 50% or lower. Bearish forecasts are never traded, only scored and used to close positions. A gap at the opening can lose more than the stop allows.

**The simulator** fills orders after the close with that day's real prices. A buy is good for one day and fills only if the price reached its limit. A stop that could have been hit counts as hit, and an opening below it sells at the opening. Every fill costs an assumed fee and slippage. Dividends are not counted. If the prices of a day are missing, or a jump looks like an unreported split, it stops and says so.

`TRADING_MODE` must stay `paper`. `approve` and `auto` would mean real money and are refused.

### Practice account at Interactive Brokers

Instead of the simulator, your practice account at Interactive Brokers can fill the orders. Only US stocks are traded, the limits above stay in front, and the account is still counted from `paper_equity_usd`, however much practice money Interactive Brokers gives you.

1. **Get the practice account.** On the Interactive Brokers website, open Settings, then Paper Trading Account. Its help pages say that the real account has to be approved and funded first, and that the practice account is usually ready within a day. It has its own username.
2. **Check its currency.** Interactive Brokers may refuse to buy US stocks with Canadian dollars. If needed, convert some to US dollars in Trader Workstation while signed in to the practice account.
3. **Install [Trader Workstation](https://www.interactivebrokers.com/en/trading/tws.php) or [IB Gateway](https://www.interactivebrokers.com/en/trading/ibgateway-stable.php)** on the computer that runs this program. Choose Paper Trading when you sign in, and use the practice username.
4. **Allow the connection.** In Trader Workstation, open Global Configuration, API, Settings (in IB Gateway: Configure, Settings, API, Settings). Tick "Enable ActiveX and Socket Clients" and untick "Read-Only API". Keep the port: 7497 in Trader Workstation, 4002 in IB Gateway.
5. **Turn it on** in the app under Portfolio, Interactive Brokers, or with `uv run desk practice-on`. It connects first and refuses anything but a practice account. From then on, the daily run trades.

```sh
uv run desk practice-check    # look at the account now, book its trades and repair stops
uv run desk practice-off      # no new orders there. Positions keep their stops and are still looked after
```

Keep the program of Interactive Brokers open on trading days. It may ask you to sign in again from time to time, and you get a message once a day if it can't be reached while you hold something.

- **Orders:** a buy goes out with its stop, which stays at Interactive Brokers and works even when your computer is off. A buy is good for one day. Sales are made at the market, after the stop is cancelled.
- **The background job** looks at the account every few minutes on trading days, and once after the close. It books the real practice prices and fees, and replaces a stop that is missing or has the wrong size.
- **If the computer was off** and a trade can no longer be fetched, trading stops until you enter it with `uv run desk practice-record TICKER buy` or `sell`, and its `--shares`, `--price`, `--fee` and `--day`. Nothing is guessed.
- **Leave these stocks alone** in the practice account. Trading the same ones by hand makes the two accounts differ, and new buys then wait.
- **It isn't the real market.** Interactive Brokers fills practice orders by its own simulation, and real orders can do worse.

## Tests

```sh
docker compose exec db createdb -U desk desk_test
uv run pytest
```

## Who pays for Claude

`CLAUDE_BILLING` in `.env` decides. Nothing switches from one to the other by itself.

**`plan`** (the default) uses your Claude plan through [Claude Code](https://code.claude.com/docs/en/headless), signed in on this computer. A run has no bill of its own, but it shares the plan's 5-hour and weekly limits with your own chats. At a limit the job stops, says when the limit resets and lists what is left. Run the same command again later: finished work is kept, and research that was done but not yet written up is reused for 12 hours.

- An API key is never passed to Claude Code, and a run is stopped if Claude Code reports a key or paid usage credits in use. The credits show up only after a first reply, so turn "Usage credits" off at [claude.ai/settings/usage](https://claude.ai/settings/usage) to rule out any charge.
- Claude Code gets only the agent's prompt. Its own tools, settings, memory and connectors are off. The researchers may search, and open pages through a small reader of ours (`pages.py`) that saves the exact text Claude saw, so quotes can still be checked. The reader runs on this computer and opens public addresses only. Some sites refuse it.
- Sign-ins expire. If a run says so, run `claude auth login` again.
- Anthropic sizes these plans for [ordinary, individual use](https://code.claude.com/docs/en/legal-and-compliance). Anything you offer to other people needs the API.

**`api`** uses `ANTHROPIC_API_KEY`, billed per use up to the daily cap below.

## How the spending cap works

This applies to the API only. Runs on the plan cost $0 here.

Before each call, the runner reserves the most that call could cost. If that would pass the daily cap, the call is refused. When the reply arrives, the reserve is replaced by the real cost. A lost connection keeps its reserve, because the call may still have been billed. The day starts at midnight in New York.

An agent that searches the web reads everything it has found again before each new search, so its cost is harder to predict. `desk macro` reserves about $5 before searching. That is a cautious estimate, not a strict limit, because a long PDF can exceed the page size. If the day has less than that left, the run is refused. Each theme in `desk chain` reserves about $6 in the same way, and themes that do not fit wait for the next run.

The cap relies on the prices in `config/settings.yaml`, so update them if Anthropic changes its prices. Set a spending limit in the Claude Console as well.
