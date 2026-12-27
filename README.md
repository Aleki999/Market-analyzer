# Market analyzer

A daily research pipeline in which AI agents find market themes, trace them to companies and argue against each idea, while plain code sizes positions and places orders. It runs on paper money by default.

**Status:** step 2 of 12, the data collectors. Bluesky, the Federal Reserve and the Federal Register have been tested for real. GDELT delivers data but often refuses requests. The others have been tested only against stand-in replies. It does not analyse or trade yet.

## Set up

You need [uv](https://docs.astral.sh/uv/) and Docker.

```sh
cp .env.example .env        # then add your ANTHROPIC_API_KEY
docker compose up -d --wait
uv run desk init-db
uv run desk smoke           # one small Claude call; prints the stored record and its cost
uv run desk status
```

To see the spending cap work, set `daily_cap_usd` to `0.01` in `config/settings.yaml` and run `uv run desk smoke` again. The call is refused before it reaches Claude. Set it back to `8.00` afterwards.

## Collect data

| Collector | What it saves | What you need in `.env` |
|---|---|---|
| `alpaca_news`, `alpaca_bars` | Company news, daily and 5-minute prices | `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` (free paper-trading keys) |
| `sec_filings`, `sec_facts` | 8-K, 10-Q and other filings, company accounts | `SEC_USER_AGENT` (a name and contact address, which the SEC asks for) |
| `fred` | Economic figures with every revision | `FRED_API_KEY` (free) |
| `government` | Fed and SEC press releases, Federal Register | `SEC_USER_AGENT` |
| `gdelt` | Daily count of news articles per topic | nothing |
| `bluesky` | Public posts that match a topic | nothing |
| `finra_short_interest` | Short interest, twice a month | `FINRA_CLIENT_ID`, `FINRA_CLIENT_SECRET` (free, non-commercial use) |
| `x` | A capped sample of posts per topic | `X_BEARER_TOKEN`, and see below |

A collector whose keys are missing is skipped. Topics, the watchlist and each collector's pace are in `config/settings.yaml`.

```sh
uv run desk collect government   # run one
uv run desk collect              # run every collector that is due
uv run desk health               # is each source delivering?
uv run desk coverage             # rows per trading day, repeats and gaps
uv run desk collect sec_filings --since 2026-12-01T00:00-05:00   # load history
```

On the server, let cron run the jobs every minute. Each source keeps its own pace, and a collector never overlaps itself.

```
* * * * *   cd /path/to/market-analyzer && uv run desk collect
*/5 * * * * cd /path/to/market-analyzer && uv run desk health --alert
```

Alerts go to Telegram if its two settings are filled in, and only when a source breaks or recovers.

**X is off by default.** X charges per post read and requires you to describe your use when you apply. Do that, set a spending limit in the X developer console, then set `enabled: true` under `collectors: x`. `x_daily_post_cap` limits what this program reads each day. To erase a post after a deletion request, run `uv run desk withdraw x POST_ID`.

**Social posts are kept for 7 days.** Usernames are removed, authors are stored as pseudonyms, and the text is erased after `social_text_days`. Reddit is not used because it no longer accepts new API applications.

**GDELT has holes.** Whole days are missing from its data, and its daily total swings several-fold. Compare a topic by its share of all articles, and don't read a missing day as zero.

**History is marked.** Rows loaded for a past period carry the time they became public and `backfilled = true`. All other rows carry the time this program first saw them.

## Tests

```sh
docker compose exec db createdb -U desk desk_test
uv run pytest
```

## How the spending cap works

Before each call, the runner reserves the most that call could cost. If that would pass the daily cap, the call is refused. When the reply arrives, the reserve is replaced by the real cost. A lost connection keeps its reserve, because the call may still have been billed. The day starts at midnight in New York.

The cap relies on the prices in `config/settings.yaml`, so update them if Anthropic changes its prices. Set a spending limit in the Claude Console as well.
