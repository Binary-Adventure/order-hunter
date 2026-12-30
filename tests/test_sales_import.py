"""Offline golden-set tests for the Sales OS shadow importer (MVP-0).

Synthetic mini-copies of every legacy source (hunter.db, the kwork archive,
the _tools feeds, orders.json, funnel.md) are written into tmp_path and
imported through importer.import_all with the real policy. The golden set
checks the invariants from the Sales OS design: a sent-then-lost offer stays
in the sent history, the FL/Kwork cross-post is linked without losing
listings, the accidental Connect response stays single and non-offer, and
new-vertical skips are flagged for re-review instead of auto-unskipped.

Note on entities: funnel imports log 'sent'/'lost' events with
entity_type='listing', and queries.sent_offers accepts 'sent' events on both
the response and the listing entity.
"""

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from sales_os import cli, db, importer, policy, queries, service

POLICY_PATH = Path(__file__).resolve().parent.parent / "policies" / "sales-2026-12-30.toml"

_FLAGS = {
    "hunter_db": "--hunter-db",
    "kwork_archive": "--kwork-archive",
    "extra_feed": "--extra-feed",
    "flru_feed": "--flru-feed",
    "extra_orders": "--extra-orders",
    "orders_json": "--orders-json",
    "funnel": "--funnel",
}

# Mini-copies of the real legacy sources: ids, titles, statuses and notes stay
# close to the 29-30.12 reality so the goldens match the live data shapes.
KWORK_ARCHIVE = {
    "version": 1,
    "orders": {
        "6dbee9beec27040fc0f4facf9f51a4771261f231afd0b0b34cae154d86ac4f0c": {
            "url": "https://kwork.ru/projects/3281186/view",
            "first_seen": "2026-12-29T16:02:44+00:00",
            "status": "shortlisted",
            "last_checked": "2026-12-29T16:02:44+00:00",
            "title": "Доработка MAX-бота",
            "budget": "до 3 500 ₽ (допустимый до 10 500 ₽)",
            "reason": "бот MAX + CRM Wazzup API: обязательная отправка номера через request_contact; риск: 62 отклика, 0% найма",
            "offers": 62,
            "deadline": "Осталось 22 ч. 59 мин.",
        },
        "6e12a02eb8b2153318320fb67d6f2c4460603aeb1e305242b5edf5ea0c43b6e7": {
            "url": "https://kwork.ru/projects/3281181/view",
            "first_seen": "2026-12-29T16:02:50+00:00",
            "status": "rejected",
            "last_checked": "2026-12-29T16:02:50+00:00",
            "title": "Настроить ИИ-помощника для follow-up B2B-клиентов",
            "budget": "до 1 000 ₽ (допустимый до 3 000 ₽)",
            "reason": "мимо: промпты/шаблоны follow-up + Excel-таблица, пилот 1-2 нед за 1-3k, 76 откликов, требуют кейс",
            "offers": 76,
            "deadline": "Осталось 21 ч. 57 мин. (пилот 1-2 недели)",
        },
        "21138b578d62667acb1b57955d1a4c29704e1e163538fa97d93d77291c14e080": {
            "url": "https://kwork.ru/projects/3281219/view",
            "first_seen": "2026-12-29T21:47:11+00:00",
            "status": "skipped",
            "last_checked": "2026-12-29T21:47:11+00:00",
            "title": "Автопостинг в Telegram и Дзен через ИИ (1-5 в день)",
            "budget": "до 500 руб (доп. до 1500)",
            "reason": "мимо: 500 руб за весь объём (набор отзывов), размытое ТЗ",
        },
        "c97ae7cbd3d453ce3eb376319c7d1fe7ed423cc046f32f8edff118d2bc93c48b": {
            "url": "https://kwork.ru/projects/3281213/view",
            "first_seen": "2026-12-29T21:47:11+00:00",
            "status": "skipped",
            "last_checked": "2026-12-29T21:47:11+00:00",
            "title": "Создать бота поддержки в Salebot",
            "budget": "до 2000 руб (доп. до 6000)",
            "reason": "мимо: Salebot (no-code, не Python), 78 предложений",
        },
        "ee1ef5d18e4f20c0342715dd7c0cf5e9181d02c9a8df287a72c08e2b8f27ee44": {
            "url": "https://kwork.ru/projects/3280753/view",
            "first_seen": "2026-12-26T13:01:10+00:00",
            "status": "skipped",
            "last_checked": "2026-12-26T13:01:10+00:00",
            "title": "Собрать чат бот в Salebot",
            "budget": "до 6 000 ₽ (доп. до 18 000 ₽)",
            "reason": "мимо: Salebot (не Python), 141 предложение",
        },
        "b16457de0514e77fe7b9a10bd2815df332bf303460e295926a0a0b6aa2c4dfc0": {
            "url": "https://kwork.ru/projects/3281267/view",
            "first_seen": "2026-12-30T12:48:26+00:00",
            "status": "skipped",
            "last_checked": "2026-12-30T12:48:26+00:00",
            "title": "Контент-мейкер для блога",
            "budget": "до 5 000 руб.",
            "reason": "мимо: контент-мейкер для блога, копирайт/SMM, не профиль",
        },
        "c662ee3ccd95b8f45a4027e1c1ffaef73a02cc2c4da9aa04134d72cc1e5ac8f1": {
            "url": "https://kwork.ru/projects/3281046/view",
            "first_seen": "2026-12-30T12:48:27+00:00",
            "status": "skipped",
            "last_checked": "2026-12-30T12:48:27+00:00",
            "title": "Оформление и прогрев 6 каналов Shorts, TikTok, ВК Клипы",
            "budget": "до 1 500 руб. (допустимый до 4 500)",
            "reason": "мимо: оформление и прогрев каналов, SMM",
        },
    },
    "updated_at": "2026-12-30T12:48:27+00:00",
}

EXTRA_FEED = {
    "version": 1,
    "updated_at": "2026-12-30T10:00:12+00:00",
    "items": {
        "flaks:a8f56d0c1f0ec30f": {
            "id": "flaks:a8f56d0c1f0ec30f",
            "source": "flaks",
            "source_id": "a8f56d0c1f0ec30f",
            "url": "https://flaks.ru/order/a8f56d0c1f0ec30f",
            "title": "Создание сайта ИИ агентов",
            "budget": "5 000 ₽",
            "note": "Нужен сайт-визитка с подбором ИИ-агентов под задачу, Tilda, 3 страницы.",
            "first_seen": "2026-12-29T19:05:00+00:00",
            "last_seen": "2026-12-30T10:00:12+00:00",
        },
        "freelance_tg:1010363660": {
            "id": "freelance_tg:1010363660",
            "source": "freelance_tg",
            "source_id": "1010363660",
            "url": "https://freelance.tg/project/1010363660",
            "title": "Python Tutorial Video Creator",
            "budget": "26 080 ₽ – 78 241 ₽",
            "note": "I have built a website that teaches Python for OCR GCSE and A level: I am looking for someone to create a series of video tutorials, about 20 minutes each, to go with selected lessons.",
            "first_seen": "2026-12-29T14:17:42+00:00",
            "last_seen": "2026-12-30T10:00:12+00:00",
        },
    },
}

FLRU_FEED = {
    "version": 1,
    "chat": "@flru_projects_bot",
    "updated_at": "2026-12-30T10:00:12+00:00",
    "items": {
        "5533780": {
            "project_id": "5533780",
            "url": "https://www.fl.ru/projects/5533780/",
            "title": "Настроить ИИ-помощника для follow-up B2B-клиентов",
            "budget": "по договоренности (фид ~20 000 ₽)",
            "category": "Программирование / Прикладное программирование",
            "description": "Промпты и шаблоны follow-up, Excel-таблица, пилот 1-2 недели.",
            "message_id": 221,
            "message_date": "2026-12-29T17:50:00+00:00",
            "first_seen": "2026-12-29T17:50:00+00:00",
            "last_seen": "2026-12-29T17:50:00+00:00",
        },
        "5533846": {
            "project_id": "5533846",
            "url": "https://www.fl.ru/projects/5533846/",
            "title": "Создание экспертных датасетов и аналитики для AI-проектов (IT, наука, право, финтех)",
            "budget": "7 000 ₽",
            "category": "Программирование / Прикладное программирование",
            "description": "Expert content/data for LLM+RAG: prompts, CoT answers, fact-check.",
            "message_id": 222,
            "message_date": "2026-12-30T14:41:00+00:00",
            "first_seen": "2026-12-30T15:00:00+00:00",
            "last_seen": "2026-12-30T15:00:00+00:00",
        },
    },
}

ORDERS_JSON = {
    "version": 1,
    "updated_at": "2026-12-30T17:30:00+00:00",
    "orders": [
        {
            "id": "6dbee9beec27",
            "source": "kwork",
            "url": "https://kwork.ru/projects/3281186/view",
            "title": "Доработка MAX-бота",
            "budget": "до 3 500 ₽ (допустимый до 10 500 ₽)",
            "status": "lost",
            "fit": "бот MAX + CRM Wazzup API: обязательная отправка номера через request_contact; риск: 62 отклика, 0% найма",
            "offers": 62,
            "deadline": "Осталось 22 ч. 59 мин.",
            "deadline_minutes": 1379,
            "deadline_at": "2026-12-30T15:01:44+00:00",
            "first_seen": "2026-12-29T00:00:00+00:00",
            "last_checked": "2026-12-29T16:02:44+00:00",
            "note": "kwork-scout 19:00; 63→66 offers, buyer 0% hire (6 projects); triage fit 3/5 yellow; offer sent 19:10 per my-absence decision (1 connect, 29/30 left): 5 000 ₽ fixed, term 2 дня; Kwork shows 4 000 ₽ net after fee; project closed 30.12 ~13:00 («проект уже закрыт», 133 offers), no reply → lost",
            "follow_up": "",
            "sources": ["kwork_archive", "funnel"],
            "status_source": "funnel.md",
            "hash": "6dbee9beec27040fc0f4facf9f51a4771261f231afd0b0b34cae154d86ac4f0c",
            "platform": "Kwork",
        },
        {
            "id": "21138b578d62",
            "source": "kwork",
            "url": "https://kwork.ru/projects/3281219/view",
            "title": "Автопостинг в Telegram и Дзен через ИИ (1-5 в день)",
            "budget": "до 500 руб (доп. до 1500)",
            "status": "skipped",
            "fit": "мимо: 500 руб за весь объём (набор отзывов), размытое ТЗ",
            "first_seen": "2026-12-29T21:47:11+00:00",
            "last_checked": "2026-12-29T21:47:11+00:00",
            "note": "",
            "follow_up": "",
            "sources": ["kwork_archive"],
            "status_source": "kwork-archive.json",
            "platform": "Kwork",
        },
        {
            "id": "c97ae7cbd3d4",
            "source": "kwork",
            "url": "https://kwork.ru/projects/3281213/view",
            "title": "Создать бота поддержки в Salebot",
            "budget": "до 2000 руб (доп. до 6000)",
            "status": "skipped",
            "fit": "мимо: Salebot (no-code, не Python), 78 предложений",
            "first_seen": "2026-12-29T21:47:11+00:00",
            "last_checked": "2026-12-29T21:47:11+00:00",
            "note": "",
            "follow_up": "",
            "sources": ["kwork_archive", "funnel"],
            "status_source": "funnel.md",
            "platform": "Kwork",
        },
        {
            "id": "9bbc121dbcd1",
            "source": "flru",
            "url": "https://www.fl.ru/projects/5533780/",
            "title": "Настроить ИИ-помощника для follow-up B2B-клиентов",
            "budget": "по договоренности (фид ~20 000 ₽)",
            "status": "skipped",
            "fit": "",
            "first_seen": "2026-12-29T00:00:00+00:00",
            "last_checked": "2026-12-29T00:00:00+00:00",
            "note": "Pro feed scan 17:50; 59 откликов за 3 ч; paid 80 ₽; triage fit 2–3/5 (yellow); ниже порога 4–5 + платный отклик на паузе → skipped, not sent",
            "follow_up": "",
            "sources": ["funnel"],
            "status_source": "funnel.md",
            "platform": "FL.ru",
        },
        {
            "id": "fd3bf60089c7",
            "source": "hh",
            "url": "https://hh.ru/vacancy/139630638",
            "title": "Python - разработчик (Ventra → FMCG), ГПХ, подработка, удалённо РФ",
            "budget": "не указан",
            "status": "sent",
            "fit": "",
            "first_seen": "2026-12-29T00:00:00+00:00",
            "last_checked": "2026-12-29T00:00:00+00:00",
            "note": "hh browse scan 19:03; triage fit 4/5; free response sent 19:04 (auto-submitted without letter) + cover letter added in hh chat 19:08; no reply yet",
            "follow_up": "2026-12-31 (follow-up if no view/reply)",
            "sources": ["funnel"],
            "status_source": "funnel.md",
            "platform": "hh.ru",
        },
        {
            "id": "0f3a9c31d8e2",
            "source": "flru",
            "url": "https://www.fl.ru/projects/5533846/",
            "title": "Создание экспертных датасетов и аналитики для AI-проектов (IT, наука, право, финтех)",
            "budget": "7 000 ₽",
            "status": "skipped",
            "fit": "",
            "first_seen": "2026-12-30T15:00:00+00:00",
            "last_checked": "2026-12-30T15:00:00+00:00",
            "note": "15:00 Pro feed; posted 30.12 14:41, 3 responses, paid 80 ₽ only → skipped",
            "follow_up": "",
            "sources": ["flru_feed"],
            "status_source": "flru-feed.json",
            "platform": "FL.ru",
        },
    ],
}

# The Connect incident paragraph is one long line on purpose: the importer
# grabs the first "Kwork <id>" within 600 chars of «Отклик засчитан», so the
# lead-in must not mention any other Kwork order number, and the last table
# row above it (3281186) carries no "Kwork <id>" in its note either.
FUNNEL_MD = """\
# Funnel

- Proposals sent: 5 — fit 4–5: 1 (hh Ventra 139630638, 19:04); borderline experiment: Kwork 3281186 (fit 3, 19:10), hh 141151417 (fit 3.0, 21:35), FL vacancy 5533775 (fit ~3.5, 30.12 06:40); extra-fit: 1 (Kwork 3281213 Salebot, 30.12 17:25). Separate: 1 accidental Connect response on skipped Kwork 3281219 (not counted).

## Orders

| Date | Platform | Order (hash/link) | Title | Price | Status | Next follow-up | Note |
|---|---|---|---|---|---|---|---|
| 2026-12-30 | FL.ru | https://www.fl.ru/projects/5533848/nastroyka-i-zapusk-telegram-bota-marzban---3x---ui-pod-klyuch-na-moih-vps--crystalpay.html | Настройка и запуск Telegram-бота (Marzban / 3X-UI) под ключ на моих VPS + CrystalPay | Договорная (рынок ~8 000 ₽) | new | — | extra-fit: VPN-боты (Marzban/3X-UI) разрешены владельцем 30.12; posted 30.12 15:22; 4 VPS Ubuntu, VLESS Reality, подписки, тарифы, доп. устройства, CrystalPay; отклик только платный 80 ₽ → не отправлять; на решение my-absence/владельца |
| 2026-12-30 | Kwork | https://kwork.ru/projects/3281213/view | Создать бота поддержки в Salebot | до 2 000 ₽ (доп. до 6 000 ₽) | sent | 2026-12-31 (если заказ ещё открыт) | extra-fit: Salebot-боты разрешены владельцем 30.12; 147 offers, 5 ч; offer sent 17:25 (my-absence decision, 1 connect → 27/30): 2 000 ₽, 2 дня, title «ИИ-бот поддержки в Salebot»; no reply yet |
| 2026-12-30 | FL.ru | https://www.fl.ru/projects/5533775/python-backend-razrabotchik---ai-engineer.html | Python Backend-разработчик / AI Engineer (вакансия) | по итогам собеседования (оклад) | sent | 2027-01-05 (hh-style 2 working days) | new free section FL vacancies; posted 29.12 12:55, 94 responses; triage borderline ~3.5 yellow; free response sent 30.12 06:40 (1571 chars, answers to 4 questions); no reply yet |
| 2026-12-29 | hh.ru | https://hh.ru/vacancy/141151417 | AI-автоматизатор бизнес-процессов (Инфологистик 24), проект/подработка, ГПХ, удалённо/гибрид Москва | не указан | sent | 2026-12-31 (hh follow-up in 2 working days) | hh extended scan 21:20; triage fit 3/5 yellow; free response sent 21:35 (resume delivered) + cover letter 21:35; no reply yet |
| 2026-12-29 | hh.ru | https://hh.ru/vacancy/139630638 | Python - разработчик (Ventra → FMCG), ГПХ, подработка, удалённо РФ | не указан | sent | 2026-12-31 (follow-up if no view/reply) | hh browse scan 19:03; triage fit 4/5; free response sent 19:04 (auto-submitted without letter) + cover letter added in hh chat 19:08; no reply yet |
| 2026-12-29 | FL.ru | https://www.fl.ru/projects/5533780/nastroit-ii-pomoschnika-dlya-follow-up-b2b-klientov.html | Настроить ИИ-помощника для follow-up B2B-клиентов | по договоренности (фид ~20 000 ₽) | skipped | — | Pro feed scan 17:50; 59 откликов за 3 ч; paid 80 ₽; triage fit 2–3/5 (yellow): промпты+шаблоны+таблица Sheets, пилот 1–2 нед; ниже порога 4–5 + платный отклик на паузе → skipped, not sent |
| 2026-12-29 | Kwork | https://kwork.ru/projects/3281181/view | Настроить ИИ-помощника для follow-up B2B-клиентов | 1 000 – 3 000 ₽ | skipped | — | Pro feed scan 17:50 (feed id kw:1011298430 = Kwork 3281181); дубль FL 5533780 на Kwork, 61→76 откликов, в 10 раз ниже рынка; kwork-scout rejected 19:00 → skipped |
| 2026-12-29 | Kwork | https://kwork.ru/projects/3281186/view | Доработка MAX-бота | до 3 500 ₽ (допустимый до 10 500 ₽) | lost | — | kwork-scout 19:00; triage fit 3/5 yellow; offer sent 19:10 per my-absence decision (1 connect, 29/30 left): 5 000 ₽ fixed, term 2 дня; project closed 30.12 ~13:00 («проект уже закрыт», 133 offers), no reply → lost |

30.12 03:50 Connect enabled: login active (Милат), balance 5/5 free responses (to 1 Jan), Kwork-origin orders only; profile badge created before any reply per the Connect rule (40%: Разработка / Backend Developer / Python, API, Базы данных — the badge is required to respond); the respond action is an order-page button, a single click registers the response at once, the free balance stays unchanged, and the response text can be added later via «Написать текст отклика с AI»; owner rule after the test: click the button ONLY for a triaged order, never for skipped ones; the mechanics were checked once on an already-skipped cheap auto-posting order — (tested on the skipped Kwork 3281219 500–1500 ₽ auto-posting bot: «Отклик засчитан» on Connect, balance still 5/5, Kwork connects 28/30 unchanged, no Kwork offer sent).
"""


def _sha256(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _listing(conn, source, external_id):
    return conn.execute(
        "SELECT * FROM listing WHERE source = ? AND external_id = ?", (source, external_id)
    ).fetchone()


def _sources(tmp_path):
    """Write mini-copies of all seven legacy sources; return import paths by name."""
    hunter = tmp_path / "hunter.db"
    src = sqlite3.connect(str(hunter))
    src.execute(
        "CREATE TABLE seen ("
        "source TEXT NOT NULL, ext_id TEXT NOT NULL, first_seen TEXT NOT NULL, "
        "sent INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (source, ext_id))"
    )
    src.executemany(
        "INSERT INTO seen (source, ext_id, first_seen, sent) VALUES (?, ?, ?, ?)",
        [
            ("flru", "https://www.fl.ru/projects/5533780/nastroit-ii-pomoschnika-dlya-follow-up-b2b-klientov.html",
             "2026-12-29T17:50:00+00:00", 0),
            ("tgchannel", "digitaltender", "2026-12-27T09:15:00+00:00", 0),
            ("tgchannel", "freelancetaverna", "2026-12-27T09:20:00+00:00", 1),
        ],
    )
    src.commit()
    src.close()
    (tmp_path / "kwork-archive.json").write_text(
        json.dumps(KWORK_ARCHIVE, ensure_ascii=False, indent=2), encoding="utf-8")
    (tmp_path / "extra-feed.json").write_text(
        json.dumps(EXTRA_FEED, ensure_ascii=False, indent=2), encoding="utf-8")
    (tmp_path / "flru-feed.json").write_text(
        json.dumps(FLRU_FEED, ensure_ascii=False, indent=2), encoding="utf-8")
    (tmp_path / "extra-orders.json").write_text('{"orders": []}', encoding="utf-8")
    (tmp_path / "orders.json").write_text(
        json.dumps(ORDERS_JSON, ensure_ascii=False, indent=2), encoding="utf-8")
    (tmp_path / "funnel.md").write_text(FUNNEL_MD, encoding="utf-8")
    return {
        "hunter_db": hunter,
        "kwork_archive": tmp_path / "kwork-archive.json",
        "extra_feed": tmp_path / "extra-feed.json",
        "flru_feed": tmp_path / "flru-feed.json",
        "extra_orders": tmp_path / "extra-orders.json",
        "orders_json": tmp_path / "orders.json",
        "funnel": tmp_path / "funnel.md",
    }


def _imported(tmp_path):
    """Migrated DB plus one full import of the synthetic sources; (conn, paths)."""
    conn = db.connect(str(tmp_path / "sales.db"))
    db.apply_migrations(conn)
    paths = _sources(tmp_path)
    importer.import_all(conn, policy.load_policy(str(POLICY_PATH)),
                        **{name: str(path) for name, path in paths.items()})
    return conn, paths


def test_import_creates_listings_sightings_and_events(tmp_path):
    conn, _ = _imported(tmp_path)
    report = queries.report(conn)
    assert report["listings_total"] > 0
    assert report["sightings"] > 0
    assert sum(report["events_by_type"].values()) > 0
    assert set(report["listings_by_source"]) >= {"kwork", "flru", "hh", "freelance_tg", "tgchannel", "flaks"}
    for source, external_id in (
        ("kwork", "3281186"), ("flru", "5533780"), ("hh", "139630638"),
        ("freelance_tg", "1010363660"), ("tgchannel", "digitaltender"),
    ):
        assert _listing(conn, source, external_id) is not None, (source, external_id)
    # the legacy `sent` flag in hunter.db is a Telegram notification, never a response
    notified = _listing(conn, "tgchannel", "freelancetaverna")
    assert conn.execute(
        "SELECT COUNT(*) FROM response WHERE listing_id = ?", (notified["id"],)
    ).fetchone()[0] == 0


def test_golden_lost_offer_3281186_stays_in_sent_history(tmp_path):
    conn, _ = _imported(tmp_path)
    row = _listing(conn, "kwork", "3281186")
    responses = conn.execute("SELECT * FROM response WHERE listing_id = ?", (row["id"],)).fetchall()
    assert [r["status"] for r in responses] == ["lost"]
    assert responses[0]["is_offer"] == 1
    assert responses[0]["sent_at"] == "2026-12-29T19:10:00Z"
    # funnel 'sent'/'lost' events live on the listing entity; show_listing merges them
    shown = queries.show_listing(conn, source="kwork", external_id="3281186")
    events = {(e["type"], e["occurred_at"]) for e in shown["events"]}
    assert ("sent", "2026-12-29T19:10:00Z") in events
    assert any(e["type"] == "lost" for e in shown["events"])
    # lost must not drop the order out of the historical sent count
    report = queries.report(conn)
    assert "3281186" in report["sent_offer_ids"]
    assert report["sent_offers"] >= 1


def test_golden_cross_post_fl_5533780_kwork_3281181(tmp_path):
    conn, _ = _imported(tmp_path)
    fl = _listing(conn, "flru", "5533780")
    kw = _listing(conn, "kwork", "3281181")
    assert fl is not None and kw is not None  # both listings stay alive
    assert fl["opportunity_id"] == kw["opportunity_id"]
    link = conn.execute(
        "SELECT * FROM duplicate_link WHERE (listing_a_id = ? AND listing_b_id = ?)"
        " OR (listing_a_id = ? AND listing_b_id = ?)",
        (fl["id"], kw["id"], kw["id"], fl["id"]),
    ).fetchone()
    assert link is not None
    assert (link["kind"], link["confidence"]) == ("cross_post", "probable")


def test_golden_connect_incident_3281219_keeps_one_non_offer_response(tmp_path):
    conn, paths = _imported(tmp_path)
    row = _listing(conn, "kwork", "3281219")
    responses = conn.execute("SELECT * FROM response WHERE listing_id = ?", (row["id"],)).fetchall()
    assert [(r["channel"], r["status"], r["is_offer"]) for r in responses] == [("connect", "sent", 0)]
    assert responses[0]["sent_at"] == "2026-12-30T03:50:00Z"
    with pytest.raises(service.ResponseExists):
        service.add_response(conn, row["id"], channel="connect", status="sent", is_offer=0)
    importer.import_all(conn, policy.load_policy(str(POLICY_PATH)),
                        **{name: str(path) for name, path in paths.items()})
    assert conn.execute(
        "SELECT COUNT(*) FROM response WHERE listing_id = ?", (row["id"],)
    ).fetchone()[0] == 1


def test_golden_extra_fit_salebot_3281213(tmp_path):
    conn, _ = _imported(tmp_path)
    row = _listing(conn, "kwork", "3281213")
    assert row["vertical"] == "salebot"
    assert row["extra_fit"] == 1
    assessment = conn.execute(
        "SELECT * FROM assessment WHERE listing_id = ? AND source = 'policy'", (row["id"],)
    ).fetchone()
    assert assessment["policy_version"] == "2026-12-30"
    assert assessment["decision"] == "extra_fit"
    assert assessment["allowed_to_respond"] == 1
    assert assessment["acceptance_template_required"] == 1
    assert assessment["review_required"] == 1
    responses = conn.execute("SELECT * FROM response WHERE listing_id = ?", (row["id"],)).fetchall()
    assert [(r["status"], r["sent_at"]) for r in responses] == [("sent", "2026-12-30T17:25:00Z")]
    p = policy.load_policy(str(POLICY_PATH))
    salebot = next(v for v in p.verticals if v.key == "salebot")
    assert salebot.auto_send is False


def test_golden_new_verticals_saved_and_old_skips_reassessed(tmp_path):
    conn, _ = _imported(tmp_path)
    report = queries.report(conn)
    # the owner-missed tutoring order from the extra feed is preserved
    missed = _listing(conn, "freelance_tg", "1010363660")
    assert missed is not None
    assert missed["vertical"] in ("tutoring", "content_creator")
    assert missed["extra_fit"] == 1
    assessment = conn.execute(
        "SELECT * FROM assessment WHERE listing_id = ? AND source = 'policy'", (missed["id"],)
    ).fetchone()
    assert assessment["review_required"] == 1
    # old content-maker/Shorts skips are flagged for manual review, never auto-unskipped
    candidates = {(c["source"], c["external_id"]) for c in report["reassessment_candidates"]}
    for external_id in ("3281267", "3281046"):
        row = _listing(conn, "kwork", external_id)
        assert row["vertical"] in ("content_creator", "smm")
        assert row["extra_fit"] == 1
        assert row["review_state"] == "skipped"
        assert conn.execute(
            "SELECT 1 FROM event WHERE entity_type = 'listing' AND entity_id = ?"
            " AND type = 'reassessed'", (row["id"],)
        ).fetchone() is not None
        assert ("kwork", external_id) in candidates
    # the Marzban/3X-UI order is new territory: saved, unresponded, awaiting review
    vpn = _listing(conn, "flru", "5533848")
    assert vpn["vertical"] == "vpn_bots"
    assert vpn["extra_fit"] == 1
    assert vpn["review_state"] == "new"
    assert conn.execute(
        "SELECT COUNT(*) FROM response WHERE listing_id = ?", (vpn["id"],)
    ).fetchone()[0] == 0


def test_reimports_are_idempotent_and_sources_stay_untouched(tmp_path):
    paths = _sources(tmp_path)
    before = {name: _sha256(path) for name, path in paths.items()}
    conn = db.connect(str(tmp_path / "sales.db"))
    db.apply_migrations(conn)
    p = policy.load_policy(str(POLICY_PATH))
    kwargs = {name: str(path) for name, path in paths.items()}
    importer.import_all(conn, p, **kwargs)
    tables = ("listing", "sighting", "response", "event", "assessment",
              "duplicate_link", "opportunity", "proposal")

    def counts():
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}

    first = counts()
    runs_first = conn.execute("SELECT COUNT(*) FROM ingestion_run").fetchone()[0]
    importer.import_all(conn, p, **kwargs)
    assert counts() == first
    runs_second = conn.execute("SELECT COUNT(*) FROM ingestion_run").fetchone()[0]
    assert runs_second > runs_first  # only ingestion runs accumulate
    assert {name: _sha256(path) for name, path in paths.items()} == before
    # hunter.db is opened read-only: SQLite never leaves side files next to it
    assert not list(tmp_path.glob("hunter.db-*"))


def test_real_policy_vertical_rules_and_classification():
    p = policy.load_policy(str(POLICY_PATH))
    assert p.version == "2026-12-30"
    assert policy.classify(p, "Создать бота поддержки в Salebot") == "salebot"
    assert policy.classify(p, "Настройка и запуск Telegram-бота (Marzban / 3X-UI) под ключ") == "vpn_bots"
    assert policy.classify(p, "Нужен репетитор по информатике и Python для ученика") == "tutoring"
    assert policy.classify(p, "Ищем SMM-администратора соцсетей") == "smm"
    assert policy.classify(p, "Оформление и прогрев 6 каналов Shorts, TikTok, ВК Клипы") == "content_creator"
    assert policy.classify(p, "Разработка Telegram-бота на Python") == "python_automation"
    assert policy.classify(p, "скрипт для обхода капчи") is None
    non_core = [v for v in p.verticals if not v.core]
    assert non_core  # new territory is allowed, but always behind human review
    for v in non_core:
        assert v.allowed_to_respond is True
        assert v.auto_send is False
        assert v.acceptance_template_required is True
        assert v.review_required is True


def test_events_stay_append_only_after_import(tmp_path):
    conn, _ = _imported(tmp_path)
    total = conn.execute("SELECT COUNT(*) FROM event").fetchone()[0]
    assert total > 0
    eid = conn.execute("SELECT id FROM event ORDER BY id LIMIT 1").fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE event SET actor = 'attacker' WHERE id = ?", (eid,))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM event WHERE id = ?", (eid,))
    assert conn.execute("SELECT COUNT(*) FROM event").fetchone()[0] == total


def test_report_keys_sent_offers_and_show_listing(tmp_path):
    conn, _ = _imported(tmp_path)
    report = queries.report(conn)
    assert set(report) == {
        "listings_total", "listings_by_source", "listings_by_state", "listings_by_review",
        "opportunities", "sightings", "duplicate_links", "extra_fit_listings",
        "responses_total", "responses_by_status", "responses_offers_by_status",
        "events_by_type", "sent_offers", "sent_offer_ids", "reassessment_candidates", "links",
    }
    # offers with a sent event count whatever their current status;
    # the accidental Connect response (is_offer=0) never does
    assert {"3281186", "3281213", "5533775", "139630638", "141151417"} <= set(report["sent_offer_ids"])
    assert "3281219" not in report["sent_offer_ids"]
    assert report["sent_offers"] == len(report["sent_offer_ids"])
    shown = queries.show_listing(conn, source="kwork", external_id="3281186")
    assert (shown["source"], shown["external_id"]) == ("kwork", "3281186")
    assert shown["opportunity"]["id"] == shown["opportunity_id"]
    assert [r["status"] for r in shown["responses"]] == ["lost"]
    assert {"sent", "lost", "assessed"} <= {e["type"] for e in shown["events"]}
    assert queries.show_listing(conn, source="kwork", external_id="nope") is None


def test_cli_init_import_report_show(tmp_path, capsys):
    paths = _sources(tmp_path)
    db_path = str(tmp_path / "cli.db")
    assert cli.main(["init", "--db", db_path, "--policy", str(POLICY_PATH)]) == 0
    capsys.readouterr()
    argv = ["import", "--db", db_path, "--policy", str(POLICY_PATH)]
    for name, flag in _FLAGS.items():
        argv += [flag, str(paths[name])]
    assert cli.main(argv) == 0
    capsys.readouterr()
    assert cli.main(["report", "--db", db_path, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["listings_total"] > 0
    assert "3281186" in report["sent_offer_ids"]
    assert cli.main(["show", "--db", db_path, "--source", "kwork", "--external-id", "3281186"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert [r["status"] for r in shown["responses"]] == ["lost"]


def test_cli_import_missing_explicit_path_records_error_run(tmp_path, capsys):
    paths = _sources(tmp_path)
    db_path = str(tmp_path / "cli-missing.db")
    argv = ["import", "--db", db_path, "--policy", str(POLICY_PATH), "--json"]
    for name, flag in _FLAGS.items():
        path = tmp_path / "missing" / paths[name].name if name == "kwork_archive" else paths[name]
        argv += [flag, str(path)]
    assert cli.main(argv) == 0  # a failing source is recorded, never fatal
    payload = json.loads(capsys.readouterr().out)
    assert payload["sources"]["kwork_archive"]["status"] == "error"
    assert all(s["status"] == "ok" for n, s in payload["sources"].items() if n != "kwork_archive")
    assert payload["missing"] == []
    assert payload["report"]["listings_total"] > 0
    conn = db.connect(db_path)
    run = conn.execute("SELECT status FROM ingestion_run WHERE source = 'kwork_archive'").fetchone()
    assert run["status"] == "error"
