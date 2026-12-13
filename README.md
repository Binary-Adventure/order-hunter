# order-hunter

Watches FL.ru RSS and public Telegram channels, keeps the freelance orders that match your keywords and budget, and sends them to one Telegram chat.

[![tests](https://github.com/Binary-Adventure/order-hunter/actions/workflows/tests.yml/badge.svg)](https://github.com/Binary-Adventure/order-hunter/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-3da639?style=flat-square)](LICENSE)

[English](README.md) · [Русский](README.ru.md)

I wrote it for my own freelance start: the plan said 5-10 proposals a day, and reading FL.ru and a handful of Telegram channels by hand for that is an hour of scrolling. A fresh order also gets answered faster than an old one, so I wanted the matches pushed to me instead.

59 tests, no network, no token: `python -m pytest`.

## Numbers from live runs

There is no screenshot in this repository because every real match is someone else's order posting. Instead, here are aggregated counts and the commands that produced them:

- `python -m hunter once --dry-run` on 2026-12-10 fetched 133 orders and matched 15. In that run FL.ru returned 60 orders and 36 of them named no budget.
- Four mixed Telegram channels (`digitaltender`, `workk_on`, `freelancetaverna`, `webfrl`) held 73 posts and 0 developer orders on 2026-12-10. The programming-only channel `freelancetg_dev` matched 5 of 20 posts.
- `python -m hunter once --backfill 3` on 2026-12-10 delivered 3 orders into the target Telegram chat.
- `python -m hunter run` started on 2026-12-11 at 05:13 MSK. Its log (`data/run.log`, not in the repository) showed 17 cycles by 07:54 MSK, one every 10 minutes, no errors. The first cycle sent 5 matches (3 from `flru`, 2 from `tgchannel`). Of the next 16 cycles, 15 sent nothing and one, at 07:44, sent a single new post from `freelancetg_dev`: the only proof so far that a new order arrives once and is not repeated.

## Output format

This is the layout produced by `notify.format_order`: bold title, `budget · source`, text cut to 300 characters, link. It is an example of the format with made-up data, not a real order.

```text
Пример: парсер сайта
15 000 ₽ · flru
Нужен скрипт на Python для ежедневного сбора каталога товаров в таблицу.
https://example.com/orders/1
```

In `once --dry-run` the console also prints `совпало: <keyword>`, so you can see which `include` stem triggered a match.

## Quick start

Without a Telegram token or `.env`:

```bash
pip install -r requirements.txt
cp hunter.example.toml hunter.toml     # PowerShell: Copy-Item hunter.example.toml hunter.toml
python -m hunter once --dry-run        # fetches and filters, sends and stores nothing
python -m pytest
```

Sending matches to Telegram:

```bash
cp .env.example .env                   # PowerShell: Copy-Item .env.example .env
# put BOT_TOKEN and CHAT_ID into .env
python -m hunter once --backfill 3     # first run of a source: send its last 3 matches
python -m hunter run                   # loops every interval_minutes; never exits on its own, stop it with Ctrl+C
```

## Sources

| Source | What it reads | Budget |
|---|---|---|
| `flru` | FL.ru RSS, `category = 5` is programming, no login | from the title tail `(Бюджет: 50 000 ₽)`; 36 of 60 orders on 2026-12-10 had none |
| `tgchannel` | public preview `t.me/s/<channel>`, no token or login | first ruble amount in the post, best effort |
| `kwork` | public list `kwork.ru/projects`, **off by default** | `priceLimit` field of the embedded JSON |

Kwork has no API, and I sell there too. The source is off by default and I do not recommend turning it on: automated reading of the project list may break Kwork's rules and get your account blocked on the platform, especially if you sell there. The plugin stays in the repo for anyone who consciously accepts that risk — `enabled = true` is entirely your decision and your risk.

Disclaimer: this project is not affiliated with Kwork, FL.ru or Telegram and is not approved by them. The `kwork` plugin comes as is: I am not responsible for restrictions, a blocked account or any other consequence of turning it on. Following the rules of the sites you read orders from is your own responsibility.

Most Telegram order channels mix marketing, sales and people offering themselves with developer orders. On 2026-12-10 four of them gave 0 developer orders in 73 posts, `freelancetg_dev` gave 5 in 20. Check a new channel with `once --dry-run` before you rely on it.

## Filters

Copied from `hunter.example.toml`; the `exclude` list is tuned on mixed Telegram channels:

```toml
[filters]
include = ["python", "пайтон", "парс", "бот", "скрипт", "автоматизац"]
exclude = [
    "wordpress", "1с", "битрикс", "отзыв", "копирайт",
    # people offering themselves and non-dev vacancies that Telegram channels mix in
    "меня зовут", "резюме", "ищу проект", "ищу себе", "ищу работу", "smm", "смм", "монтаж", "ассистент",
    "ищете", "маркетолог", "администратор", "менеджер по продажам",
]
min_budget = 3000
unknown_budget = "pass"   # pass | drop: what to do with orders that name no budget
```

Words match at the start of a word, case-insensitive, over title and text. `бот` hits `боты` and does not hit `работа`; plain substring matching did, because channel headers carry `#работа`. There is no stemming, so Russian inflections need stems like `парс`.

## How it works

```mermaid
flowchart LR
    S[sources] --> C[collect]
    C --> D[seen in SQLite?]
    D --> F[keyword and budget filter]
    F --> N[Telegram Bot API]
    N --> M[mark seen]
```

An order is marked seen only after Telegram accepted the message; a failed send stops the cycle and the order is retried next time. Orders that fail the filter are marked seen at once. The first run of a source is silent so a month of backlog does not land in the chat; `--backfill N` sends its newest N matches instead. At most 20 messages go out per cycle, one per second. Rows older than 60 days are deleted at the start of each cycle. One failing source is logged and skipped, the others still run. A source that returns nothing 3 cycles in a row triggers one warning message in the chat.

## Known issues

- No screenshot: matches are other people's orders. The evidence is the numbers above and `python -m hunter once --dry-run`, which reproduces the filtering on live data.
- `run` was observed for about two and a half hours (17 cycles), not for days.
- Live delivery was checked in one chat only.
- The markup of `t.me/s/` is not a contract. The only protection is the warning after 3 empty cycles; it fires once and repeats only after the source recovers and goes empty again.
- Telegram budgets: the first ruble amount wins, so `200 руб / 1000 знаков` reads as 200 ₽. Dollars are ignored.
- Changing `include` or `exclude` does not resend old orders, they are already marked seen. Reset by deleting `data/hunter.db`.
- One filter set and one chat for all sources.
- `tgchannel` reads one page per channel (about 20 posts), so a burst between two cycles loses the older posts.
- `kwork` ships off and I do not recommend turning it on: automated reading may break Kwork's rules and block a seller's account (see Sources).

<details>
<summary>Layout and configuration</summary>

```text
hunter/
  cli.py        once | once --dry-run | run  (--config, --backfill N)
  config.py     loads hunter.toml, validates filters, interval_minutes >= 5
  cycle.py      collect, dedupe, filter, 20-message cap, empty-source warning
  filters.py    word-start keyword match, budget rules
  models.py     Order
  notify.py     message format, Bot API call (the token never ends up in an error text)
  store.py      SQLite table seen(source, ext_id, first_seen, sent), 60-day cleanup
  sources/      flru.py, tgchannel.py, kwork.py
tests/fixtures/ synthetic responses in the shape of FL.ru, a Telegram channel page and Kwork
```

Settings live in `hunter.toml` (`interval_minutes`, `db_path`, `[filters]`, `[sources.*]`) and `.env` (`BOT_TOKEN`, `CHAT_ID`).

</details>

## License

MIT, see [LICENSE](LICENSE).
