First tagged version.

Sources: FL.ru RSS (programming category), public Telegram channel previews at `t.me/s/` (no token or login), Kwork as an optional plugin, off by default.
Filtering: include/exclude keywords matched at word start, a minimum budget, an explicit choice for orders that name no budget (36 of 60 FL.ru orders on 2026-12-10 named none).
Delivery: matches go to one Telegram chat over the Bot API, at most 20 per cycle, one per second; an order is marked seen only after Telegram accepted it.
State: one SQLite table `seen`, the first run of a source is silent, `--backfill N` sends its backlog, rows older than 60 days are dropped.
59 tests, no network and no token (`python -m pytest`).
Known limits: no screenshot, because a match is someone else's order; the evidence is the aggregated numbers in the README with the command that prints them. Live delivery was checked in one chat and a `run` of about two and a half hours (17 cycles), not days. CI is configured but had not run on GitHub at release time.
