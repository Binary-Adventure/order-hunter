"""URL and title normalization for unified ingestion (stdlib only).

The parse/canonical forms are the single source of truth for every ingest
worker: one listing must map to one (source, external_id) and one url_key
whatever feed syntax brought it in.
"""

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# Recognized listing platforms: source name -> id capture in the URL.
_URL_SOURCES = (
    ("kwork", re.compile(r"kwork\.ru/projects/(\d+)")),
    ("flru", re.compile(r"fl\.ru/projects/(\d+)")),
    ("hh", re.compile(r"hh\.ru/vacancy/(\d+)")),
    ("freelance_tg", re.compile(r"freelance\.tg/project/(\d+)")),
)
_CANONICAL_URL = {
    "kwork": "https://kwork.ru/projects/{}",
    "flru": "https://www.fl.ru/projects/{}/",
    "hh": "https://hh.ru/vacancy/{}",
    "freelance_tg": "https://freelance.tg/project/{}",
}
# Tracking params never identify the listing; they only poison dedupe keys.
_TRACKING_EXACT = ("fbclid", "gclid", "yclid")
_TRACKING_PREFIXES = ("utm_", "ref")


def parse_listing_url(url: str | None) -> tuple[str, str] | None:
    """Map a listing URL to (source, external_id); None when unrecognized."""
    text = str(url or "")
    for source, pattern in _URL_SOURCES:
        m = pattern.search(text)
        if m:
            return source, m.group(1)
    return None


def _is_tracking(name: str) -> bool:
    lowered = name.lower()
    return lowered.startswith(_TRACKING_PREFIXES) or lowered in _TRACKING_EXACT


def canonical_url(url: str | None) -> str | None:
    """Stable dedupe key for a listing URL; None for empty input.

    Known platforms map to their one canonical form. Everything else keeps
    scheme, host (lowercased, no www.), path and query, with the fragment,
    tracking params and the trailing slash removed.
    """
    parsed = parse_listing_url(url)
    if parsed is not None:
        return _CANONICAL_URL[parsed[0]].format(parsed[1])
    text = str(url or "").strip()
    if not text:
        return None
    parts = urlsplit(text)
    if not parts.scheme or not parts.netloc:
        return None  # no host to build a stable key from
    host = parts.netloc.lower().removeprefix("www.")
    query = urlencode(sorted(
        (name, value) for name, value in parse_qsl(parts.query, keep_blank_values=True)
        if not _is_tracking(name)
    ))
    # the slash is stripped in the path, not the built URL: a root "/" stays
    # when a clean query keeps the address from collapsing into the host
    path = parts.path
    if path not in ("", "/"):
        path = path.rstrip("/")
    if path == "/" and not query:
        path = ""
    return urlunsplit((parts.scheme.lower(), host, path, query, ""))


def norm_title(title: str | None) -> str:
    """Lowercase title with non-word runs collapsed to single spaces."""
    text = re.sub(r"[^\wа-яё]+", " ", (title or "").lower())
    return " ".join(text.split())


def title_key(title: str | None) -> str | None:
    """Normalized title for cross-post grouping; empty/short titles never group."""
    key = norm_title(title)
    return key if len(key) >= 10 else None
