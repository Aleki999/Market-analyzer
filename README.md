# Market analyzer

A daily research pipeline in which AI agents find market themes, trace them to companies and argue against each idea, while plain code sizes positions and places orders. It runs on paper money by default.

**Status:** step 1 of 12, the foundations. It has the database, the record formats, the agent runner and the spending cap. It does not collect data or trade yet.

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

## Tests

```sh
docker compose exec db createdb -U desk desk_test
uv run pytest
```

## How the spending cap works

Before each call, the runner reserves the most that call could cost. If that would pass the daily cap, the call is refused. When the reply arrives, the reserve is replaced by the real cost. A lost connection keeps its reserve, because the call may still have been billed. The day starts at midnight in New York.

The cap relies on the prices in `config/settings.yaml`, so update them if Anthropic changes its prices. Set a spending limit in the Claude Console as well.
