import tomllib

from hunter.sources import SOURCES

CURRENCIES = ("RUB", "USD", "EUR")


def _amount_ok(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _check_min_budget(v, where: str) -> None:
    if isinstance(v, dict):
        extra = set(v) - set(CURRENCIES)
        if extra:
            raise ValueError(f"{where}.min_budget: unknown currencies: {', '.join(sorted(extra))}")
        for cur, n in v.items():
            if not _amount_ok(n):
                raise ValueError(f"{where}.min_budget.{cur} must be an integer >= 0")
    elif not _amount_ok(v):
        raise ValueError(f"{where}.min_budget must be an integer >= 0 or a table like {{RUB = 3000, USD = 50}}")


def _check_filters(f: dict, where: str) -> None:
    _check_min_budget(f["min_budget"], where)
    if not f.get("include"):
        raise ValueError(f"{where}.include is empty, nothing would ever match")
    if f.get("unknown_budget") not in ("pass", "drop"):
        raise ValueError(f"{where}.unknown_budget must be 'pass' or 'drop'")


def load(path: str) -> dict:
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    cfg.setdefault("interval_minutes", 10)
    cfg.setdefault("db_path", "data/hunter.db")
    cfg.setdefault("sources", {})
    f = cfg.setdefault("filters", {})
    f.setdefault("include", [])
    f.setdefault("exclude", [])
    f.setdefault("min_budget", 0)
    f.setdefault("unknown_budget", "pass")
    _check_filters(f, "filters")
    unknown = set(cfg["sources"]) - set(SOURCES)
    if unknown:
        raise ValueError(f"unknown sources: {', '.join(sorted(unknown))}")
    for name, scfg in cfg["sources"].items():
        override = scfg.get("filters")
        if override is None:
            continue
        extra = set(override) - set(f)
        if extra:
            raise ValueError(f"sources.{name}.filters: unknown keys: {', '.join(sorted(extra))}")
        merged = {**f, **override}
        _check_filters(merged, f"sources.{name}.filters")
    if cfg["interval_minutes"] < 5:
        raise ValueError("interval_minutes must be at least 5, do not hammer the sources")
    return cfg


def for_source(cfg: dict, name: str) -> dict:
    """Global filters with the source's `[sources.<name>.filters]` keys applied."""
    return {**cfg["filters"], **cfg.get("sources", {}).get(name, {}).get("filters", {})}
