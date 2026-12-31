"""Browser send executor for Sales OS: the command behind
`auto-send --execute --executor-cmd` that drives the user's real browser
(the Vivaldi `browse` CLI) to fill — and, for a verified adapter only, to
submit — a response form on a freelance platform.

The packet arrives on stdin exactly as the send pipeline built it (see
sales_os.executor.subprocess_executor). Safety rails: submit refuses an
unverified adapter (dry-run it on a test card first), a daily cap on proven
submissions counted from the JSONL attempt log, and a JS payload that never
throws — a failure before the click is a clean {ok:false}, a lost
confirmation after the click is reported as unknown so the response parks in
reconcile instead of taking a fake receipt. Every tab opens in a background
group and closes in finally; --keepOpen is never passed.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_GROUP = "sales-os-executor"
DEFAULT_TIMEOUT_MS = 30000
DEFAULT_MAX_PER_DAY = 2
DEFAULT_LOG = Path(__file__).resolve().parent.parent / "data" / "browser-executor.jsonl"
_ADAPTERS_PATH = Path(__file__).resolve().parent / "browser_adapters.json"
_REQUIRED_SELECTORS = ("text", "submit", "success", "receipt")


class BrowserExecutorError(RuntimeError):
    """A browser send attempt failed, or its outcome is unknown."""


def default_browse_bin() -> str:
    """The browse CLI location: BROWSE_BIN, then PATH, then the home install."""
    env = os.environ.get("BROWSE_BIN")
    if env:
        return env
    found = shutil.which("browse")
    if found:
        return found
    return str(Path.home() / ".local" / "bin" / "browse.exe")


def load_adapters(path=None) -> dict:
    """The shipped browser adapters (or an explicit file), validated: every
    adapter needs a verified bool, a hosts list and the core selectors."""
    adapters_path = Path(path) if path is not None else _ADAPTERS_PATH
    try:
        with open(adapters_path, encoding="utf-8") as f:
            adapters = json.load(f)
    except (OSError, ValueError) as e:
        raise BrowserExecutorError(
            f"cannot load browser adapters from {adapters_path}: {e}") from e
    if not isinstance(adapters, dict) or not adapters:
        raise BrowserExecutorError(
            f"browser adapters file {adapters_path} is not a non-empty JSON object")
    for name, cfg in adapters.items():
        if not isinstance(cfg, dict):
            raise BrowserExecutorError(f"adapter {name!r} must be a JSON object")
        if not isinstance(cfg.get("verified"), bool):
            raise BrowserExecutorError(f"adapter {name!r}: verified must be true or false")
        hosts = cfg.get("hosts")
        if (not isinstance(hosts, list) or not hosts
                or not all(isinstance(h, str) and h.strip() for h in hosts)):
            raise BrowserExecutorError(f"adapter {name!r}: hosts must be a non-empty list")
        selectors = cfg.get("selectors")
        if not isinstance(selectors, dict):
            raise BrowserExecutorError(f"adapter {name!r}: selectors must be an object")
        for key in _REQUIRED_SELECTORS:
            if not isinstance(selectors.get(key), str) or not selectors[key].strip():
                raise BrowserExecutorError(
                    f"adapter {name!r}: selectors.{key} must be a non-empty string")
    return adapters


def select_adapter(url, adapters, override=None) -> tuple[str, dict]:
    """The adapter for a packet url: an explicit override wins; otherwise the
    url hostname must be listed in the adapter's hosts (case-insensitive)."""
    if override is not None:
        if override not in adapters:
            raise BrowserExecutorError(f"unknown browser adapter: {override!r}")
        return override, adapters[override]
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError as e:
        raise BrowserExecutorError(f"cannot parse url: {url!r}") from e
    for name, cfg in adapters.items():
        hosts = [str(h).lower() for h in (cfg.get("hosts") or [])]
        if host and host in hosts:
            return name, cfg
    raise BrowserExecutorError(f"no browser adapter for host {host or url!r}")


def validate_packet(packet, *, submit: bool) -> None:
    """The executor-cmd contract: the packet always carries send_key/channel/
    url/text; submit additionally demands the send pipeline's own verdict so a
    stale or hand-made packet can never click send on its own."""
    if not isinstance(packet, dict):
        raise ValueError("packet must be a JSON object")  # noqa: TRY004
    for field in ("send_key", "channel"):
        value = packet.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"packet.{field} must be a non-empty string")
    url = packet.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ValueError("packet.url must be a non-empty string")
    if urlsplit(url).scheme not in ("http", "https"):
        raise ValueError(f"packet.url must be an http(s) url: {url!r}")
    text = packet.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("packet.text must be a non-empty string")
    if not submit:
        return
    if packet.get("status") != "sending":
        raise ValueError("submit requires packet.status == 'sending'")
    if packet.get("send_mode") != "execute":
        raise ValueError("submit requires packet.send_mode == 'execute'")
    checks = packet.get("checks")
    if not isinstance(checks, dict):
        raise ValueError("submit requires packet.checks to be an object")  # noqa: TRY004
    if checks.get("eligible") is not True:
        raise ValueError("submit requires packet.checks.eligible to be true")
    if checks.get("auto_send_allowed") is not True:
        raise ValueError("submit requires packet.checks.auto_send_allowed to be true")


def _parse_browse_output(stdout: str):
    """browse answers JSON, sometimes prefixed with a `tab: <id>` line and a
    blank one; plain strings come back as strings, broken JSON is an error."""
    text = (stdout or "").strip()
    if not text:
        return ""
    first_line, _, rest = text.partition("\n")
    if re.fullmatch(r"tab:\s*\d+", first_line.strip()):
        text = rest.strip()
    if not text.startswith(("{", "[")):
        try:
            return json.loads(text)
        except ValueError:
            return text
    try:
        return json.loads(text)
    except ValueError as e:
        raise BrowserExecutorError(
            f"browse returned broken JSON: {text[:200]!r}") from e


def _run_browse(args: list[str], *, browse_bin: str, timeout: float = 120.0):
    """One browse CLI call: a nonzero rc or a broken answer becomes a clean
    BrowserExecutorError carrying a trimmed stdout/stderr tail."""
    try:
        proc = subprocess.run([browse_bin, *args], capture_output=True, text=True,
                              encoding="utf-8", timeout=timeout, check=False)
    except OSError as e:
        raise BrowserExecutorError(f"cannot run browse binary {browse_bin!r}: {e}") from e
    except subprocess.TimeoutExpired as e:
        raise BrowserExecutorError(
            f"browse timed out after {timeout}s: {' '.join(args[:2])}") from e
    if proc.returncode != 0:
        detail = " ".join(part for part in ((proc.stderr or "").strip(),
                                            (proc.stdout or "").strip()) if part)
        raise BrowserExecutorError(
            f"browse failed with rc={proc.returncode}: {detail[:500]}")
    return _parse_browse_output(proc.stdout or "")


# JS blocks for the browse sandbox: everything is ASCII (Cyrillic only as
# \u escapes), risky page calls are wrapped so the script never throws, and
# every failure before the click returns {ok:false, error:...} instead.
_JS_CHECK_URL = r"""
const _err = (name, extra) => Object.assign({ok: false, error: name}, extra || {});
const _safe = async (fn) => { try { return await fn(); } catch (e) { return null; } };
const currentUrl = await page.url();
const _host = (/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\/([^\/:?#]+)/.exec(currentUrl || "") || [])[1];
const host = (_host || "").toLowerCase();
if (!hosts.some((h) => String(h).toLowerCase() === host)) {
  return _err("unexpected_url", {url: currentUrl});
}
"""

_JS_OPEN_FORM = r"""
try {
  if (sel.already && await page.locator(sel.already).first().isVisible()) {
    return _err("already_responded", {url: currentUrl});
  }
} catch (e) { /* no marker element: nothing was responded yet */ }
try {
  await page.locator(openSel).first().click();
} catch (e) {
  return _err("open_button_failed", {detail: String((e && e.message) || e)});
}
try {
  await page.waitForSelector(sel.text, {state: "visible", timeout: timeout});
} catch (e) {
  return _err("response_form_did_not_open", {detail: String((e && e.message) || e)});
}
try {
  const bodyText = await page.evaluate(() => document.body.innerText);
  if (/\u0443\u0436\u0435 \u043e\u0442\u043a\u043b\u0438\u043a\u0430\u043b\u0438\u0441\u044c|\u043e\u0442\u043a\u043b\u0438\u043a \u0443\u0436\u0435 \u043e\u0442\u043f\u0440\u0430\u0432\u043b\u0435\u043d/i.test(bodyText || "")) {
    return _err("already_responded", {url: currentUrl});
  }
} catch (e) { /* the page-text probe is best-effort */ }
"""

_JS_FILL = r"""
try {
  const textLoc = page.locator(sel.text).first();
  if (!await textLoc.isVisible()) {
    return _err("text_field_not_visible");
  }
  await textLoc.fill(packet.text);
} catch (e) {
  return _err("text_fill_failed", {detail: String((e && e.message) || e)});
}
let readPrice = null;
if (packet.price !== null && packet.price !== undefined && sel.price) {
  try {
    const priceLoc = page.locator(sel.price).first();
    await priceLoc.fill(String(packet.price));
    readPrice = await priceLoc.inputValue();
    if (String(readPrice) !== String(packet.price)) {
      return _err("fill_mismatch", {field: "price", readPrice: readPrice});
    }
  } catch (e) {
    return _err("price_fill_failed", {detail: String((e && e.message) || e)});
  }
}
let readText = null;
try {
  readText = await page.locator(sel.text).first().inputValue();
} catch (e) {
  return _err("read_back_failed", {detail: String((e && e.message) || e)});
}
if (readText !== packet.text) {
  return _err("fill_mismatch", {field: "text", readText: readText});
}
"""

_JS_DRY_RETURN = r"""
return {ok: true, submitted: false, filled: true, readText: readText,
        readPrice: readPrice, url: await _safe(() => page.url()),
        title: await _safe(() => page.title())};
"""

_JS_SUBMIT = r"""
try {
  const submitLoc = page.locator(sel.submit).first();
  if (!await submitLoc.isEnabled()) {
    return _err("submit_disabled");
  }
  await submitLoc.click();
} catch (e) {
  return _err("submit_click_failed", {detail: String((e && e.message) || e)});
}
try {
  await page.waitForSelector(sel.success, {state: "visible", timeout: timeout});
} catch (e) {
  return _err("no_confirmation_after_click",
              {unknown: true, url: await _safe(() => page.url())});
}
let receipt = null;
try {
  const receiptLoc = page.locator(sel.receipt).first();
  receipt = await receiptLoc.getAttribute(receiptAttr);
  if (!receipt) {
    receipt = (await receiptLoc.innerText() || "").trim();
  }
} catch (e) { /* no readable receipt: an unknown outcome, not a failure */ }
return {ok: true, submitted: true, receipt: receipt,
        url: await _safe(() => page.url()), title: await _safe(() => page.title())};
"""


def _build_fill_js(packet, adapter, timeout_ms, submit: bool) -> str:
    """The `browse execute` script for one packet. All literals are embedded
    as ensure_ascii JSON so the code stays pure ASCII through the CLI; the
    open-form block is added only for adapters with an `open` selector and
    the submit block only for submit (a dry-run never clicks submit; it may
    click the adapter's open-form button when the adapter needs one)."""
    head = "\n".join((
        "const packet = " + json.dumps(packet, ensure_ascii=True) + ";",
        "const sel = " + json.dumps(adapter.get("selectors") or {},
                                     ensure_ascii=True) + ";",
        "const hosts = " + json.dumps(adapter.get("hosts") or [],
                                      ensure_ascii=True) + ";",
        "const timeout = " + str(int(timeout_ms)) + ";",
        "const openSel = " + (json.dumps(adapter.get("open"), ensure_ascii=True)
                              if adapter.get("open") else "null") + ";",
        "const receiptAttr = " + json.dumps(adapter.get("receipt_attr") or "data-receipt",
                                            ensure_ascii=True) + ";",
    ))
    blocks = [head, _JS_CHECK_URL]
    if adapter.get("open"):
        blocks.append(_JS_OPEN_FORM)
    blocks.append(_JS_FILL)
    blocks.append(_JS_SUBMIT if submit else _JS_DRY_RETURN)
    return "\n".join(blocks)


def _count_today_submissions(log_path, today: str) -> int:
    """Proven submissions (submitted is true) logged for this UTC date; broken
    log lines are ignored, they must never block or double-count a send."""
    path = Path(log_path)
    if not path.exists():
        return 0
    count = 0
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if (isinstance(record, dict) and record.get("submitted") is True
                    and isinstance(record.get("ts"), str)
                    and record["ts"].startswith(today)):
                count += 1
    return count


def _log_event(log_path, record) -> None:
    """Append one audit record as a JSON line, durable enough for the daily
    cap to survive a crash right after a submission."""
    path = Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def execute_packet(packet, *, adapter=None, submit=False, dry_run=False,
                   browse_bin=None, adapters_path=None, group=DEFAULT_GROUP,
                   timeout_ms=DEFAULT_TIMEOUT_MS, log_path=None,
                   max_per_day=DEFAULT_MAX_PER_DAY,
                   allow_unverified=False) -> dict:
    """Drive one packet through the real browser: dry_run fills the form and
    reads it back, submit also clicks and requires a receipt. Raises
    BrowserExecutorError on any failure; after a clicked submit the outcome is
    reported as unknown, never as cleanly failed. The tab always closes."""
    if bool(submit) == bool(dry_run):
        raise ValueError("exactly one of submit or dry_run must be true")
    validate_packet(packet, submit=submit)
    adapters = load_adapters(adapters_path)
    name, cfg = select_adapter(packet["url"], adapters, adapter)
    if submit and not cfg.get("verified") and not allow_unverified:
        raise BrowserExecutorError(
            f"adapter {name} is not verified; run --dry-run on a test card first"
            " or pass --allow-unverified")
    log = Path(log_path or DEFAULT_LOG)
    if submit:
        today = datetime.now(UTC).strftime("%Y-%m-%d")
        used = _count_today_submissions(log, today)
        if used >= max_per_day:
            raise BrowserExecutorError(
                f"browser executor daily cap reached: {used} of {max_per_day}"
                f" submissions today ({log})")
    browse = browse_bin or default_browse_bin()
    url = packet["url"]
    base = {
        "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "action": "submit" if submit else "dry_run",
        "adapter": name,
        "send_key": packet["send_key"],
        "listing_id": packet.get("listing_id"),
        "url": url,
    }
    nav = _run_browse(["navigate", url, "--group", group, "--timeout", str(int(timeout_ms))],
                      browse_bin=browse)
    if not isinstance(nav, dict) or not nav.get("tab"):
        raise BrowserExecutorError(f"browse navigate returned no tab: {str(nav)[:200]}")
    tab = nav["tab"]
    try:
        code = _build_fill_js(packet, cfg, timeout_ms, submit=submit)
        raw = _run_browse(["execute", "--tab", str(tab), "--code", code,
                           "--timeoutMs", str(int(timeout_ms) + 15000)],
                          browse_bin=browse)
        result = raw if isinstance(raw, dict) else {
            "ok": False, "error": "bad_result", "raw": str(raw)[:300]}
        if not result.get("ok"):
            error = str(result.get("error") or "executor_failed")
            _log_event(log, {**base, "ok": False, "submitted": False,
                             "unknown": bool(result.get("unknown")), "error": error})
            raise BrowserExecutorError(
                error + (" (outcome unknown after click)" if result.get("unknown") else ""))
        if submit:
            receipt = str(result.get("receipt") or "").strip()
            if not receipt:
                _log_event(log, {**base, "ok": False, "submitted": False,
                                 "unknown": True, "error": "no_receipt_after_confirmation"})
                raise BrowserExecutorError(
                    "no_receipt_after_confirmation (outcome unknown after click)")
            out = {
                "receipt": f"{cfg.get('receipt_prefix', name)}:"
                           f"{packet['send_key'][:8]}:{receipt}",
                "adapter": name,
                "send_key": packet["send_key"],
                "listing_id": packet.get("listing_id"),
                "url": result.get("url"),
                "title": result.get("title"),
                "submitted": True,
                "tab": tab,
            }
            _log_event(log, {**base, "ok": True, "submitted": True, "unknown": False,
                             "receipt": out["receipt"]})
            return out
        out = {
            "dry_run": True,
            "ok": True,
            "filled": True,
            "adapter": name,
            "send_key": packet["send_key"],
            "listing_id": packet.get("listing_id"),
            "url": result.get("url"),
            "title": result.get("title"),
            "read_text": result.get("readText"),
            "read_price": result.get("readPrice"),
            "tab": tab,
        }
        _log_event(log, {**base, "ok": True, "submitted": False, "unknown": False})
        return out
    finally:
        try:
            _run_browse(["tabs", "close", "--tab", str(tab)], browse_bin=browse)
        except Exception:  # noqa: BLE001, S110 — a leaked tab is reaped by auto-close anyway
            pass


def main(argv: list[str] | None = None) -> int:
    """CLI: packet JSON on stdin, result JSON on stdout, rc 1 on any error."""
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(
        prog="python -m sales_os.browser_executor",
        description="Fill (dry-run) or submit one response packet in the real"
                    " browser through the browse CLI; the packet JSON arrives"
                    " on stdin.")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--submit", action="store_true",
                      help="click send and require a receipt")
    mode.add_argument("--dry-run", dest="dry_run", action="store_true",
                      help="fill the form and read it back; never click submit")
    p.add_argument("--adapter", default=None,
                   help="adapter key override (default: chosen by url host)")
    p.add_argument("--browse", default=None,
                   help="browse binary (default: BROWSE_BIN, PATH, home install)")
    p.add_argument("--adapters", default=None,
                   help="browser adapters JSON (default: the shipped file)")
    p.add_argument("--group", default=DEFAULT_GROUP,
                   help=f"background tab group (default: {DEFAULT_GROUP})")
    p.add_argument("--timeout-ms", type=int, default=DEFAULT_TIMEOUT_MS,
                   help=f"per-step browser timeout in ms (default: {DEFAULT_TIMEOUT_MS})")
    p.add_argument("--log", default=str(DEFAULT_LOG),
                   help=f"JSONL attempt log (default: {DEFAULT_LOG})")
    p.add_argument("--max-per-day", type=int, default=DEFAULT_MAX_PER_DAY,
                   help=f"max proven submissions per UTC day (default: {DEFAULT_MAX_PER_DAY})")
    p.add_argument("--allow-unverified", action="store_true",
                   help="let an unverified adapter submit anyway (test cards only)")
    args = p.parse_args(argv)
    try:
        # stdin bytes decoded here: the pipeline pipes UTF-8 regardless of the
        # console code page, and the packet text is Russian
        packet = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        result = execute_packet(
            packet, adapter=args.adapter, submit=args.submit, dry_run=args.dry_run,
            browse_bin=args.browse, adapters_path=args.adapters, group=args.group,
            timeout_ms=args.timeout_ms, log_path=args.log,
            max_per_day=args.max_per_day, allow_unverified=args.allow_unverified)
    except Exception as e:  # noqa: BLE001 — CLI boundary: stderr message + rc 1
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
