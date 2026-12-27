# order-hunter

Watches FL.ru RSS and public Telegram channels, keeps the freelance orders that match your keywords and budget, and sends them to one Telegram chat.

[![tests](https://github.com/Binary-Adventure/order-hunter/actions/workflows/tests.yml/badge.svg)](https://github.com/Binary-Adventure/order-hunter/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-3da639?style=flat-square)](LICENSE)

[English](README.md) · [Русский](README.ru.md)

## Why this exists

I wrote it for my own freelance start: the plan said 5-10 proposals a day, and reading FL.ru and a handful of Telegram channels by hand for that is an hour of scrolling. A fresh order also gets answered faster than an old one, so I wanted the matches pushed to me instead.

## Status

All four sources, keyword and budget filtering, per-source filter overrides, SQLite dedupe, Telegram delivery, the `run` loop, the `channels` CLI and the empty-channel warning work; 129 tests, no network or token: `python -m pytest`.

Not built: more than one target chat, a web interface, accounts, automatic replies.

## Quick start

Requirements: Python 3.11 or newer (for `tomllib`) and `pip`; network access to FL.ru, `t.me` and the Telegram Bot API; a bot token and chat ID only for sending, `once --dry-run` and the tests need neither.

```bash
pip install -r requirements.txt
cp hunter.example.toml hunter.toml     # PowerShell: Copy-Item hunter.example.toml hunter.toml
python -m hunter once --dry-run        # fetch and filter, print matches, send and store nothing
python -m hunter channels list         # edit channels in hunter.toml (add/remove, --source tgchannel_en)
python -m pytest                       # 129 tests, no network or token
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

Budgets keep their currency: `12 000 ₽`, `$500`, `€300`; an order without one shows `бюджет не указан`.

`once --dry-run` prints each match with its source, budget, title, URL and the `include` keyword that matched, then a count such as `15 of 133 orders match`. `run` logs fetched, new, hits, sent and dropped counts (by reason) per source, each sent order and `cycle done, sent N` per cycle.

## Supported inputs

| Source | What it reads | Fixture |
|---|---|---|
| `flru` | FL.ru RSS, `category` is one id or a list, example `[5, 31]` (programming, AI), no login | `tests/fixtures/flru.xml` |
| `tgchannel` | public preview `t.me/s/<channel>`, no token or login | `tests/fixtures/tgchannel.html` |
| `tgchannel_en` | English-language channels: same parser, own filters and `seen` rows, off by default | `tests/fixtures/tgchannel.html` |
| `kwork` | public list `kwork.ru/projects`, embedded JSON, off by default | `tests/fixtures/kwork.html` |

Anything not listed is not parsed.

FL.ru budgets come from a parenthesized tail in the title; 36 of 60 FL.ru orders named none. Telegram budgets are best effort: the earliest amount in a post wins together with its currency (`₽`/руб, `$`/usd, `€`/eur; `тыс.`/`к`/`k` multiplies by 1000, decimals like `1.5k` are ignored), so a rate quoted per 1,000 characters is read as the total; amounts in different currencies are never converted. Kwork reads `priceLimit` from the embedded JSON and is always in rubles. Each Telegram channel read is one page per channel (about 20 posts), so a burst between two cycles loses the older posts. Channels are fetched one by one: a failing channel is logged and skipped, the rest of the source still runs, and the three-empty-cycle warning fires per channel.

Kwork has no API, and I sell there too. The source is off by default, and **I do not recommend turning it on**: automated reading of the project list may break Kwork's rules and get your account blocked on the platform, especially if you sell there. The plugin stays in the repo for anyone who consciously accepts that risk; `enabled = true` is entirely your decision and your risk.

This project is not affiliated with Kwork, FL.ru or Telegram and is not approved by them. The `kwork` plugin comes as is: I am not responsible for restrictions, a blocked account or any other consequence of turning it on. Following the rules of the sites you read orders from is your own responsibility.

Most Telegram order channels mix marketing, sales and people offering themselves with developer orders. Four such channels (`digitaltender`, `workk_on`, `freelancetaverna`, `webfrl`) produced 0 developer orders in 73 posts, while the developer-only `freelancetg_dev` matched 5 of 20. Check a new channel with `once --dry-run` before relying on it.

## How it works

Each cycle collects orders from every enabled source, skips ids already in the SQLite `seen` table, applies the source's filters, sends matches to the Telegram Bot API one per second, and marks them seen. An order is marked seen only after Telegram accepted the message; a failed send stops the cycle and leaves that order, and the rest of the queue, unseen for the next cycle. Orders that fail the filter are marked seen at once, so changing `include` or `exclude` does not resend old orders; delete `data/hunter.db` to reset.

The first run of a source is silent so a month of backlog does not land in the chat; the same holds for each Telegram channel, and `--backfill N` sends the newest N matches of each instead. At most 20 messages go out per cycle, one per second. Rows older than 60 days are deleted at the start of each cycle. One failing source is logged and skipped, the others still run. In `run`, a source or a Telegram channel (named `tgchannel:<channel>` in the warning) that returns nothing 3 cycles in a row triggers one warning message in the chat; the counter resets when it returns posts, and a warning whose send failed is retried next cycle.

Keywords match at the start of a word, case-insensitive, over title and text, not as plain substrings: Telegram headers carry hashtags for "work", which a substring search for the Russian word for "bot" matched. A leading `=` requires the whole word (`=bot` matches "bot" but not "bottom"). There is no stemming, so Russian inflections need stems. `exclude` wins over `include`; `min_budget` is an int (rubles only) or a per-currency table (`{RUB = 3000, USD = 50, EUR = 50}`), and a currency missing from the table is not checked; `unknown_budget = "pass"` keeps orders with no budget and `"drop"` removes them.

<details>
<summary>Schema, configuration and layout</summary>

```text
hunter/
  __main__.py   python -m hunter
  cli.py        once | once --dry-run | run | channels list|add|remove  (--config, --backfill N, --source)
  channels.py   edits the channels list in hunter.toml in place, validates usernames and links
  config.py     loads hunter.toml, validates global and per-source filters, interval_minutes >= 5
  cycle.py      collect, dedupe, filter, 20-message cap, per-channel empty warning
  filters.py    word-start keyword match ("=" = whole word), per-currency budget rules
  models.py     Order
  notify.py     message format, Bot API call (the token never ends up in an error text)
  store.py      SQLite table seen(source, ext_id, first_seen, sent), 60-day cleanup
  sources/      __init__.py registry (kwork and tgchannel_en off by default), flru.py, tgchannel.py, kwork.py
tests/fixtures/ synthetic responses in the shape of FL.ru, a Telegram channel page and Kwork
```

Settings live in `hunter.toml`: `interval_minutes` (default 10, floor 5), `db_path` (default `data/hunter.db`), `[filters]` (`include`, `exclude`, `min_budget` as an int or a per-currency table, `unknown_budget` as `pass` or `drop`) and `[sources.*]` (`flru.category` is an int or a list, example `[5, 31]`; `tgchannel.channels`; `tgchannel_en` is off by default and carries its own `[sources.tgchannel_en.filters]`; `kwork` needs `enabled = true`). A `[sources.<name>.filters]` block overrides the keys it names for that source only (`include`, `exclude`, `min_budget`, `unknown_budget`); keys it does not name fall back to `[filters]`, and a `min_budget` table in an override replaces the global table whole. `python -m hunter channels list|add|remove [--source tgchannel|tgchannel_en]` edits the channel list in `hunter.toml` in place: `add` accepts `@name`, `name`, `t.me/name`, `t.me/s/name` or a post link, skips names already listed, and turns a disabled source on when it actually adds; `remove` reports names that were not listed. `.env` holds `BOT_TOKEN` and `CHAT_ID`. The default keyword lists in `hunter.example.toml` are Russian stems and exclusion words tuned for mixed Telegram channels; the `tgchannel_en` block has its own English stems and dollar/euro thresholds.

</details>

## Known issues

- When `t.me/s/` changes its page markup, a channel returns no posts without an error, and you learn about it only after three empty cycles in a row (30 minutes at the default interval) from one warning in the chat naming the channel. No workaround yet beyond watching the log. <!-- hunter/cycle.py: _watch_empty -->
- Running `once` from cron or Task Scheduler instead of a continuous `run` disables the empty-source warning, because the three-cycle counter lives in process memory. A broken source stays silent until you check the log. Workaround: keep `python -m hunter run` running. <!-- hunter/cli.py: main; hunter/cycle.py: _watch_empty -->

## License

MIT, see [LICENSE](LICENSE).
