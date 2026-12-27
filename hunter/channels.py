import re
import tomllib
from pathlib import Path

NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")
LINK = re.compile(r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/(?:s/)?@?([^/?#\s]+)", re.I)

SOURCES = ("tgchannel", "tgchannel_en")


def normalize(value: str) -> str:
    """Accept @name, name, t.me/name, t.me/s/name or a link to a post; return the username."""
    raw = value.strip()
    if "joinchat" in raw.lower() or "/+" in raw:
        raise ValueError("invite links have no public web preview")
    m = LINK.search(raw)
    name = (m.group(1) if m else raw).lstrip("@")
    if not NAME.fullmatch(name):
        raise ValueError(f"not a Telegram username: {value!r}")
    return name


def _section_bounds(text: str, source: str) -> tuple[int, int] | None:
    m = re.search(rf"(?m)^\[sources\.{re.escape(source)}\]\s*$", text)
    if not m:
        return None
    nxt = re.search(r"(?m)^\[", text[m.end():])
    return m.end(), m.end() + (nxt.start() if nxt else len(text) - m.end())


def _read_list(section: str) -> list[str]:
    m = re.search(r"(?ms)^channels\s*=\s*\[(.*?)\]", section)
    if not m:
        return []
    return [a or b for a, b in re.findall(r'"([^"]*)"|\'([^\']*)\'', m.group(1))]


def _format_list(values: list[str]) -> str:
    if not values:
        return "[]"
    rows = [", ".join(f'"{v}"' for v in values[i : i + 4]) for i in range(0, len(values), 4)]
    return "[\n" + "".join(f"    {row},\n" for row in rows) + "]"


def _set_channels(section: str, values: list[str]) -> str:
    arr = _format_list(values)
    if re.search(r"(?m)^channels\s*=\s*\[", section):
        return re.sub(r"(?ms)(^channels\s*=\s*)\[.*?\]", lambda m: m.group(1) + arr, section, count=1)
    return section.rstrip() + f"\nchannels = {arr}\n\n"


def _set_enabled(section: str) -> str:
    return re.sub(r'(?m)^(enabled\s*=\s*)false(\s*(?:#.*)?)$', r"\1true\2", section, count=1)


def edit(path: str, source: str, add: list[str], remove: list[str]) -> dict:
    """Edit the config's channels list in place; returns {'added', 'removed', 'missing', 'enabled_changed'}."""
    if source not in SOURCES:
        raise ValueError(f"unknown Telegram source: {source}")
    p = Path(path)
    text = p.read_text(encoding="utf-8")
    bounds = _section_bounds(text, source)
    if bounds is None:
        if remove:
            raise ValueError(f"[sources.{source}] not found in {path}")
        section = f"\n[sources.{source}]\nenabled = true\nchannels = []\n"
        text += section
        bounds = _section_bounds(text, source)
    start, end = bounds
    section = text[start:end]
    current = _read_list(section)
    wanted_add = [normalize(v) for v in add]
    wanted_remove = [normalize(v) for v in remove]
    added = []
    for name in wanted_add:
        if name not in current:
            current.append(name)
            added.append(name)
    removed = []
    missing = []
    for name in wanted_remove:
        if name in current:
            current.remove(name)
            removed.append(name)
        else:
            missing.append(name)
    new_section = _set_channels(section, current)
    enabled_changed = False
    if added:
        before = new_section
        new_section = _set_enabled(new_section)
        enabled_changed = new_section != before
    new_text = text[:start] + new_section + text[end:]
    tomllib.loads(new_text)  # validate before replacing the file
    p.write_text(new_text, encoding="utf-8")
    return {"added": added, "removed": removed, "missing": missing, "enabled_changed": enabled_changed}
