import tomllib

from hunter.sources import SOURCES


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
    if not f["include"]:
        raise ValueError("filters.include is empty, nothing would ever match")
    if f["unknown_budget"] not in ("pass", "drop"):
        raise ValueError("filters.unknown_budget must be 'pass' or 'drop'")
    if cfg["interval_minutes"] < 5:
        raise ValueError("interval_minutes must be at least 5, do not hammer the sources")
    unknown = set(cfg["sources"]) - set(SOURCES)
    if unknown:
        raise ValueError(f"unknown sources: {', '.join(sorted(unknown))}")
    return cfg
