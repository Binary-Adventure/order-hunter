# order-hunter — project plan

Order monitor for a freelancer: pulls new orders from several sources, keeps the ones that match my filters, sends them to my Telegram. Repo name: `order-hunter`, local folder: `order-hunter/`.

Status (2026-12-10): M1-M6 code is done, 59 tests green. Left: a real send through a live bot, a screenshot, git push, release. Details: `../memory/projects/order-hunter.md`. Stage 1, project B of the portfolio plan in `../career/CONTEXT.md`.

## Why it exists

Step 3 of the 30-day plan is 5-10 proposals a day, with 40+ proposals by week 3. Reading FL.ru and 4-5 Telegram channels by hand for that is an hour a day of scrolling, and the first reply to a fresh order wins more often than the tenth. The tool does the scrolling; I only read matches. It is also a portfolio repo that shows the thing I sell: a parser, a filter, a Telegram bot, tests without network.

## What it is

`python -m hunter run`: every N minutes, fetch each enabled source, normalise to one `Order` shape, drop what was already seen, apply filters, send each match to a Telegram chat. No web UI, no accounts, no auto-replies to clients.

## Sources (checked live on 2026-12-10)

| Source | How | State |
|---|---|---|
| FL.ru | `https://www.fl.ru/rss/all.xml`, programming only with `?category=5` | 200, 60 items per fetch, back to 2026-11-30. Each item has `title`, `link`, `guid`, `description`, `pubDate`, `category` ("Программирование / Python"). |
| Telegram channels | public preview `https://t.me/s/<channel>`, plain HTML, no token | 200, 20 posts per page. No budget field, free text. |
| Kwork | `/projects`, JSON inside the HTML (`"wants":[...]`) | Reachable, but it is the platform I sell on: scraping risks the account. Decision 2026-12-10: a plugin, `enabled = false` by default, ToS note in the README. Defaults are FL.ru and Telegram only. |

Telegram channels, status on 2026-12-10:
- Live with recent posts: `digitaltender` (last post 2026-12-09), `freelancetaverna` (2026-12-10), `webfrl` (2026-12-07), `workk_on` (2026-12-10), `zapwork` (2026-12-08).
- Dead: `ipomogator` (last post 2025-12), `workzavr` (last post 2023-07), and `freelance_tg` is a different, abandoned channel (2022-2023).
- `@freelance_tgbot` is a bot with no web preview, so it cannot be a source. Keep it as a manual subscription.
- All live channels mix professions (marketing, PR, sales next to development), so the keyword filter does the real work there.

## Order shape

```text
Order(source, ext_id, title, text, url, budget_rub: int | None, category: str | None, published: datetime | None)
```

- `ext_id`: FL.ru `guid`; Telegram `<channel>/<post number>`.
- FL.ru budget sits in the title tail: `(Бюджет: 50 000 ₽, для всех)`, `(для всех)` with no budget, or no tail at all. Parse digits to an int; no number means `None`.
- Telegram budget: regex on the post text (`20 000₽`, `от 15000 руб`). Not found means `None`. Best effort, and the README says so.

## Filters

Config in `hunter.toml` (in git as `hunter.example.toml`):

```toml
[filters]
include = ["python", "парс", "telegram", "бот", "скрипт", "автоматизац"]
exclude = ["wordpress", "1с", "битрикс", "отзыв", "копирайт"]
min_budget = 3000
unknown_budget = "pass"   # pass | drop
```

Rules:
- Match at the start of a word, case-insensitive, over title + text. A plain substring is wrong: `бот` hits `работа`, and channel posts carry `#работа` in every header (seen on 2026-12-10).
- A match needs at least one `include` and zero `exclude`.
- `min_budget` applies only when a budget is known. `unknown_budget` decides the rest (default `pass`: most real orders say "договорная").
- Per-source overrides are out of v1. One filter set, if it hurts later it becomes a note in the README.

## Notifications

- Telegram Bot API `sendMessage` through plain HTTP, `parse_mode=HTML`, all user text escaped. No aiogram: the tool only sends, never polls.
- Message: title, budget (or "бюджет не указан"), source, first 300 characters, link.
- At most 20 messages per run, one per second (Bot API limit per chat). The rest is sent next run, not dropped.
- A failed send does not mark the order as seen.

## Storage

SQLite, one table:

```sql
seen(source TEXT, ext_id TEXT, first_seen TEXT, sent INTEGER, PRIMARY KEY (source, ext_id))
```

- First run on an empty `seen` marks everything as seen and sends nothing, otherwise the first run floods the chat with a month of backlog. `--backfill N` sends the last N matches instead.
- Rows older than 60 days are deleted on each run.

## Module layout

```text
hunter/
  __main__.py      python -m hunter -> cli
  cli.py           run | once | once --dry-run
  config.py        .env (BOT_TOKEN, CHAT_ID, DB_PATH) + hunter.toml
  models.py        Order
  filters.py       match(order, cfg)
  store.py         seen table
  notify.py        format + send
  sources/
    __init__.py    registry: name -> fetch(cfg) -> list[Order]
    flru.py
    tgchannel.py
    kwork.py       off by default (M5)
tests/
  fixtures/        trimmed real responses: flru.xml, tgchannel.html
```

Dependencies: standard library plus `requests` and `pytest`. RSS via `xml.etree`, HTML via `re`/`html.parser`, config via `tomllib`.

## Commands

- `run`: loop with `interval_minutes` (default 10, floor 5 so I do not hammer FL.ru).
- `once`: one cycle, for cron or Task Scheduler.
- `once --dry-run`: fetch and filter, print matches to the console, send nothing and write nothing. Needs no token. This is the first thing a stranger runs, and the source of the README output block.

## Errors

- One source failing (timeout, 4xx/5xx, changed markup) is logged and skipped; the other sources still run.
- A source returning 0 items 3 runs in a row sends one warning to the chat ("FL.ru: 0 orders 3 times, markup changed?"). A silent parser is the real failure mode here.
- Network timeouts: 15 s. No retry storms: the next cycle is the retry.

## Tests

No network, no token. Sources get their fixtures; `notify` gets a fake HTTP session.

- `flru`: budget forms (`50 000 ₽`, no budget, no tail), `guid` as id, category field, broken item skipped.
- `tgchannel`: post id and text extracted, HTML tags and emoji stripped, budget regex hits and misses.
- `filters`: word-start matching (`бот` does not hit `работа`), include/exclude, `min_budget`, `unknown_budget` both modes.
- `store`: dedupe, first-run silent, `--backfill`, 60-day cleanup.
- `notify`: HTML escaping, 300-character cut, failed send leaves the order unseen, 20-per-run cap.
- `cli`: `once --dry-run` writes nothing to the DB.
- Target: 25-35 tests, all under a second. CI on push, `permissions: contents: read`, Python 3.13.

## Milestones

| # | Scope | Done when |
|---|---|---|
| M1 | skeleton: config, models, store, FL.ru source, `once --dry-run` | dry-run prints real programming orders from FL.ru; 8+ green tests |
| M2 | filters + budget parsing | the same command prints only matching orders, with the reason for each |
| M3 | Telegram notify, dedupe, first-run silence, `run` loop | a real match lands in my chat once and is not repeated on the next cycle |
| M4 | `tgchannel` source, source-failure warning | `digitaltender` and `workk_on` posts appear next to FL.ru ones |
| M5 | `kwork` plugin, `enabled = false` by default | with `enabled = true` Kwork orders appear in `--dry-run`; default config never touches Kwork |
| M6 | README, `.env.example`, LICENSE, CI, topics, release `v1.0.0` | a stranger runs `once --dry-run` from the README in 5 minutes |

Each milestone: commit, green tests, no half-finished module.

## README outline (stage 2)

First person: why I built it (step 3 of my own plan, the scrolling). One claim, one real screenshot of a match in Telegram (account and chat name hidden, per `../career/publication/README.md`), quick start with `once --dry-run`, real console output, a table of what each source gives and does not give, config table, known issues.

## Risks

- Terms of service. FL.ru publishes the RSS for this purpose and `t.me/s/` is the public preview; neither needs a login. The README says that and says that any other source is on the user. No Kwork, no login-based scraping, no auto-replies.
- The tool reads my real channels and my real chat. The screenshot and the fixtures must not carry my chat id, token or client contact details. Fixtures get trimmed to a few items and checked by eye before the commit.
- Telegram channel markup is not a contract. The zero-items warning is the mitigation; the README lists it under known issues.
- Scope creep: scoring, ML ranking, proposal generation, web panel are all out. The list above is the contract.

## Open questions

- Interval 10 minutes is a guess; adjust after a week of real use.

## Decided (2026-12-10)

- Kwork: plugin, off by default.
- One Telegram chat for all sources.
