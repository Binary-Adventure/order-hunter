# order-hunter

Watches FL.ru RSS and public Telegram channels, keeps the freelance orders that match your keywords and budget, and sends them to one Telegram chat.

[![tests](https://github.com/Binary-Adventure/order-hunter/actions/workflows/tests.yml/badge.svg)](https://github.com/Binary-Adventure/order-hunter/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-3da639?style=flat-square)](LICENSE)

[English](README.md) · [Русский](README.ru.md)

## Why this exists

I wrote it for my own freelance start: the plan said 5-10 proposals a day, and reading FL.ru and a handful of Telegram channels by hand for that is an hour of scrolling. A fresh order also gets answered faster than an old one, so I wanted the matches pushed to me instead.

## Status

All three sources, keyword and budget filtering, SQLite dedupe, Telegram delivery, the `run` loop and the empty-source warning work; 59 tests, no network or token: `python -m pytest`.

Live checks: `python -m hunter once --dry-run` on 2026-12-10 fetched 133 orders and matched 15. `python -m hunter run` ran from 2026-12-11 05:13 to 2026-12-12 12:28 MSK (188 cycles) and delivered 12 matches (3 from `flru`, 9 from `tgchannel`) into one chat, with no repeated post; three `tgchannel` fetch timeouts at 01:06, 01:16 and 01:26 on 2026-12-12 were logged and skipped, and the warning on the third cycle was not delivered because the Bot API timed out too. Run log: `data/run.log`, not in the repository.

Not built: per-source filter overrides, more than one target chat, a web interface, accounts, automatic replies.

## Quick start

Requirements: Python 3.11 or newer (for `tomllib`) and `pip`; network access to FL.ru, `t.me` and the Telegram Bot API; a bot token and chat ID only for sending, `once --dry-run` and the tests need neither.

```bash
pip install -r requirements.txt
cp hunter.example.toml hunter.toml     # PowerShell: Copy-Item hunter.example.toml hunter.toml
python -m hunter once --dry-run        # fetch and filter, print matches, send and store nothing
python -m pytest                       # 59 tests, no network or token
```

Sending matches to Telegram:

```bash
cp .env.example .env                   # PowerShell: Copy-Item .env.example .env
# put BOT_TOKEN and CHAT_ID into .env
python -m hunter once --backfill 3     # first run of a source: send its last 3 matches
python -m hunter run                   # loops every interval_minutes; never exits on its own, stop with Ctrl+C
```

## Output

`notify.format_order` builds the Telegram message: bold title, `budget · source`, text cut to 300 characters, link. The example uses made-up data, not a real order:

```text
Example: site parser
15 000 ₽ · flru
Need a Python script that collects a product catalog into a spreadsheet daily.
https://example.com/orders/1
```

`once --dry-run` prints each match with its source, budget, title, URL and the `include` keyword that matched, then a count such as `15 of 133 orders match`. `run` logs fetched counts per source, each sent order and `cycle done, sent N` per cycle.

## Supported inputs

| Source | What it reads | Fixture |
|---|---|---|
| `flru` | FL.ru RSS, `category = 5` is programming, no login | `tests/fixtures/flru.xml` |
| `tgchannel` | public preview `t.me/s/<channel>`, no token or login | `tests/fixtures/tgchannel.html` |
| `kwork` | public list `kwork.ru/projects`, embedded JSON, off by default | `tests/fixtures/kwork.html` |

Anything not listed is not parsed.

FL.ru budgets come from a parenthesized tail in the title; 36 of 60 FL.ru orders on 2026-12-10 named none. Telegram budgets are best effort: the first ruble amount in a post wins, so a rate quoted per 1,000 characters is read as the total, and dollar amounts are ignored. Kwork reads `priceLimit` from the embedded JSON. Each `tgchannel` read is one page per channel (about 20 posts), so a burst between two cycles loses the older posts. Channels are fetched one by one: a failing channel is logged and skipped, and the three-empty-cycle warning fires only when the whole source returns no posts.

Kwork has no API, and I sell there too. The source is off by default, and **I do not recommend turning it on**: automated reading of the project list may break Kwork's rules and get your account blocked on the platform, especially if you sell there. The plugin stays in the repo for anyone who consciously accepts that risk; `enabled = true` is entirely your decision and your risk.

This project is not affiliated with Kwork, FL.ru or Telegram and is not approved by them. The `kwork` plugin comes as is: I am not responsible for restrictions, a blocked account or any other consequence of turning it on. Following the rules of the sites you read orders from is your own responsibility.

Most Telegram order channels mix marketing, sales and people offering themselves with developer orders. On 2026-12-10 four such channels (`digitaltender`, `workk_on`, `freelancetaverna`, `webfrl`) produced 0 developer orders in 73 posts, while the developer-only `freelancetg_dev` matched 5 of 20. Check a new channel with `once --dry-run` before relying on it.

## How it works

Each cycle collects orders from every enabled source, skips ids already in the SQLite `seen` table, applies the filters, sends matches to the Telegram Bot API one per second, and marks them seen. An order is marked seen only after Telegram accepted the message; a failed send stops the cycle and leaves that order, and the rest of the queue, unseen for the next cycle. Orders that fail the filter are marked seen at once, so changing `include` or `exclude` does not resend old orders; delete `data/hunter.db` to reset.

The first run of a source is silent so a month of backlog does not land in the chat; `--backfill N` sends its newest N matches instead. At most 20 messages go out per cycle, one per second. Rows older than 60 days are deleted at the start of each cycle. One failing source is logged and skipped, the others still run. In `run`, a source that returns nothing 3 cycles in a row triggers one warning message in the chat; the counter resets when the source returns posts.

Keywords match at the start of a word, case-insensitive, over title and text, not as plain substrings: Telegram headers carry hashtags for "work", which a substring search for the Russian word for "bot" matched. There is no stemming, so Russian inflections need stems. `exclude` wins over `include`; `min_budget` applies when a budget is known; `unknown_budget = "pass"` keeps orders with no budget and `"drop"` removes them.

<details>
<summary>Schema, configuration and layout</summary>

```text
hunter/
  __main__.py   python -m hunter
  cli.py        once | once --dry-run | run  (--config, --backfill N)
  config.py     loads hunter.toml, validates filters, interval_minutes >= 5
  cycle.py      collect, dedupe, filter, 20-message cap, empty-source warning
  filters.py    word-start keyword match, budget rules
  models.py     Order
  notify.py     message format, Bot API call (the token never ends up in an error text)
  store.py      SQLite table seen(source, ext_id, first_seen, sent), 60-day cleanup
  sources/      __init__.py registry (kwork off by default), flru.py, tgchannel.py, kwork.py
tests/fixtures/ synthetic responses in the shape of FL.ru, a Telegram channel page and Kwork
```

Settings live in `hunter.toml`: `interval_minutes` (default 10, floor 5), `db_path` (default `data/hunter.db`), `[filters]` (`include`, `exclude`, `min_budget`, `unknown_budget` as `pass` or `drop`) and `[sources.*]` (`flru.category = 5`, `tgchannel.channels`, `kwork` needs `enabled = true`). `.env` holds `BOT_TOKEN` and `CHAT_ID`. The default keyword lists in `hunter.example.toml` are Russian stems and exclusion words tuned for mixed Telegram channels.

</details>

## Known issues

- When `t.me/s/` changes its page markup, a channel returns no posts without an error, and you learn about it only after three empty cycles in a row (30 minutes at the default interval) from one warning in the chat. If the Bot API is unreachable at that moment, the warning is not retried for the same outage. No workaround yet beyond watching the log. <!-- hunter/cycle.py: _watch_empty -->
- Running `once` from cron or Task Scheduler instead of a continuous `run` disables the empty-source warning, because the three-cycle counter lives in process memory. A broken source stays silent until you check the log. Workaround: keep `python -m hunter run` running. <!-- hunter/cli.py: main; hunter/cycle.py: _watch_empty -->

## License

MIT, see [LICENSE](LICENSE).
