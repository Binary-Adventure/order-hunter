"""Versioned sales policy (owner 2026-12-30): free responses only, new verticals allowed.

The policy file is the single source of truth for what the pipeline may touch;
load_policy refuses anything that weakens the safety rules.
"""

import re
import tomllib
from dataclasses import dataclass, field
from functools import cache

# Canonical sendability values, shared with sales_os.triage (re-exported there).
SENDABILITIES = ("free", "paid", "unknown", "inaccessible")

# Send rollout modes (MVP-3): shadow watches, assist prepares a packet a human
# clicks, execute lets the automation send on its own behind the same policy.
AUTOMATION_MODES = ("shadow", "assist", "execute")


@dataclass(frozen=True)
class Vertical:
    key: str
    title: str
    core: bool
    allowed_to_respond: bool
    auto_send: bool
    acceptance_template_required: bool
    review_required: bool
    keywords: tuple[str, ...]


@dataclass(frozen=True)
class Automation:
    """The [automation] table; every field has the assist-safe default."""

    mode: str = "assist"
    auto_send_enabled: bool = False
    alert_chat_id: str = "-5597335125"
    followup_exchange_hours: int = 20
    followup_hh_working_days: int = 2
    max_followups: int = 2
    stale_send_minutes: int = 15


@dataclass(frozen=True)
class Policy:
    version: str
    rules: dict
    hard_stops: tuple[str, ...]
    verticals: tuple[Vertical, ...]
    sendability: dict[str, str]
    automation: Automation = field(default_factory=Automation)


_VERTICAL_KEYS = (
    "key", "title", "core", "allowed_to_respond", "auto_send",
    "acceptance_template_required", "review_required", "keywords",
)


def _bool_rule(rules: dict, key: str, expected: bool, path: str) -> None:
    value = rules.get(key)
    if not isinstance(value, bool) or value is not expected:
        raise ValueError(f"{path}: rules.{key} must be {str(expected).lower()}")


def _num_rule(rules: dict, key: str, path: str) -> float:
    value = rules.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        # tests expect ValueError for a malformed policy file, not TypeError
        raise ValueError(f"{path}: rules.{key} must be a number")  # noqa: TRY004
    return value


def _vertical(v: dict, index: int, path: str) -> Vertical:
    where = f"{path}: verticals[{index}]"
    if not isinstance(v, dict):
        # tests expect ValueError for a malformed policy file, not TypeError
        raise ValueError(f"{where}: must be a table")  # noqa: TRY004
    missing = [k for k in _VERTICAL_KEYS if k not in v]
    if missing:
        raise ValueError(f"{where}: missing keys: {', '.join(missing)}")
    key = v["key"]
    if not isinstance(key, str) or not key:
        raise ValueError(f"{where}.key must be a non-empty string")
    if not isinstance(v["core"], bool):
        # tests expect ValueError for a malformed policy file, not TypeError
        raise ValueError(f"{where} ({key}).core must be a boolean")  # noqa: TRY004
    keywords = v["keywords"]
    if not isinstance(keywords, list) or not keywords or not all(isinstance(k, str) and k for k in keywords):
        raise ValueError(f"{where} ({key}).keywords must be a non-empty list of non-empty strings")
    if not v["core"]:
        # New territory stays behind human review: no auto-send, explicit acceptance template
        if not v["allowed_to_respond"]:
            raise ValueError(f"{where} ({key}): non-core verticals must set allowed_to_respond = true")
        if v["auto_send"]:
            raise ValueError(f"{where} ({key}): non-core verticals must set auto_send = false")
        if not v["acceptance_template_required"]:
            raise ValueError(f"{where} ({key}): non-core verticals must set acceptance_template_required = true")
        if not v["review_required"]:
            raise ValueError(f"{where} ({key}): non-core verticals must set review_required = true")
    return Vertical(
        key=key, title=v["title"], core=v["core"], allowed_to_respond=v["allowed_to_respond"],
        auto_send=v["auto_send"], acceptance_template_required=v["acceptance_template_required"],
        review_required=v["review_required"], keywords=tuple(keywords),
    )


def _automation(raw: dict, path: str) -> Automation:
    """Validated [automation] table; a missing table keeps the safe defaults."""
    table = raw.get("automation")
    if table is None:
        return Automation()
    where = f"{path}: [automation]"
    if not isinstance(table, dict):
        # tests expect ValueError for a malformed policy file, not TypeError
        raise ValueError(f"{where} must be a table")  # noqa: TRY004
    defaults = Automation()

    def _int(key: str, low: int, high: int | None = None) -> int:
        value = table.get(key, getattr(defaults, key))
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{where}: {key} must be an integer")  # noqa: TRY004
        if value < low or (high is not None and value > high):
            bound = f"{low}..{high}" if high is not None else f">= {low}"
            raise ValueError(f"{where}: {key} must be an integer {bound}")
        return value

    mode = table.get("mode", defaults.mode)
    if mode not in AUTOMATION_MODES:
        raise ValueError(f"{where}: mode must be one of: {', '.join(AUTOMATION_MODES)}")
    auto_send = table.get("auto_send_enabled", defaults.auto_send_enabled)
    if not isinstance(auto_send, bool):
        raise ValueError(f"{where}: auto_send_enabled must be a boolean")  # noqa: TRY004
    if auto_send and mode != "execute":
        raise ValueError(f"{where}: auto_send_enabled requires mode = 'execute'")
    chat_id = table.get("alert_chat_id", defaults.alert_chat_id)
    if not isinstance(chat_id, str) or not chat_id:
        raise ValueError(f"{where}: alert_chat_id must be a non-empty string")
    return Automation(
        mode=mode,
        auto_send_enabled=auto_send,
        alert_chat_id=chat_id,
        followup_exchange_hours=_int("followup_exchange_hours", 18, 24),
        followup_hh_working_days=_int("followup_hh_working_days", 1, 3),
        max_followups=_int("max_followups", 1, 2),
        stale_send_minutes=_int("stale_send_minutes", 1),
    )


def load_policy(path: str) -> Policy:
    """Load and validate a policy TOML; ValueError on any unsafe or malformed input."""
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    version = raw.get("version")
    if not isinstance(version, str) or not version:
        raise ValueError(f"{path}: version must be a non-empty string")
    rules = raw.get("rules")
    if not isinstance(rules, dict):
        # tests expect ValueError for a malformed policy file, not TypeError
        raise ValueError(f"{path}: [rules] table is required")  # noqa: TRY004
    _bool_rule(rules, "paid_responses_allowed", False, path)
    _bool_rule(rules, "price_500_is_not_skip_reason", True, path)
    _bool_rule(rules, "auto_send_requires_acceptance_template", True, path)
    _bool_rule(rules, "extra_fit_auto_send", False, path)
    borderline = _num_rule(rules, "fit_borderline_min", path)
    auto_min = _num_rule(rules, "fit_auto_send_min", path)
    if auto_min < borderline:
        raise ValueError(f"{path}: rules.fit_auto_send_min must be >= rules.fit_borderline_min")
    per_day = rules.get("max_auto_per_day")
    if isinstance(per_day, bool) or not isinstance(per_day, int) or per_day <= 0:
        raise ValueError(f"{path}: rules.max_auto_per_day must be an integer > 0")
    stops = (raw.get("hard_stops") or {}).get("keywords")
    if not isinstance(stops, list) or not stops or not all(isinstance(s, str) and s for s in stops):
        raise ValueError(f"{path}: hard_stops.keywords must be a non-empty list of non-empty strings")
    raw_verticals = raw.get("verticals")
    if not isinstance(raw_verticals, list) or not raw_verticals:
        raise ValueError(f"{path}: at least one [[verticals]] entry is required")
    verticals: list[Vertical] = []
    seen: set[str] = set()
    for i, v in enumerate(raw_verticals):
        vert = _vertical(v, i, path)
        if vert.key in seen:
            raise ValueError(f"{path}: duplicate vertical key: {vert.key}")
        seen.add(vert.key)
        verticals.append(vert)
    sendability = raw.get("sendability")
    if sendability is None:
        sendability = {}
    if not isinstance(sendability, dict):
        # tests expect ValueError for a malformed policy file, not TypeError
        raise ValueError(f"{path}: [sendability] must be a table")  # noqa: TRY004
    for name, value in sendability.items():
        if value not in SENDABILITIES:
            raise ValueError(
                f"{path}: [sendability].{name} must be one of: {', '.join(SENDABILITIES)}")
    return Policy(version=version, rules=rules, hard_stops=tuple(stops),
                  verticals=tuple(verticals), sendability=sendability,
                  automation=_automation(raw, path))


@cache
def _word_start(keyword: str) -> re.Pattern[str]:
    """Matcher for a keyword at the start of a word: «бот» must not hit «работа»."""
    return re.compile(r"(?<!\w)" + re.escape(keyword.lower()))


def hard_stop(policy: Policy, text: str) -> bool:
    """True when any hard-stop keyword starts a word in the text (case-insensitive)."""
    lowered = text.lower()
    return any(_word_start(s).search(lowered) for s in policy.hard_stops)


def classify(policy: Policy, text: str) -> str | None:
    """Vertical key for the text, or None on a hard stop or no match.

    Keywords match at the start of a word, so stems like «автоматизац»
    still work while «удалённая работа» never hits «бот». Non-core verticals
    are matched first (file order), core last, so new territory is not
    swallowed by the broad core keywords.
    """
    if hard_stop(policy, text):
        return None
    lowered = text.lower()
    ordered = [v for v in policy.verticals if not v.core] + [v for v in policy.verticals if v.core]
    for v in ordered:
        if any(_word_start(k).search(lowered) for k in v.keywords):
            return v.key
    return None


def is_extra_fit(policy: Policy, key: str) -> bool:
    """True when the vertical exists and is not core (new-territory extra fit)."""
    return any(v.key == key and not v.core for v in policy.verticals)


def sendability_for(policy: Policy, source: str) -> str:
    """Sendability of a source under the policy; sources without a row are 'unknown'."""
    return policy.sendability.get(source, "unknown")
