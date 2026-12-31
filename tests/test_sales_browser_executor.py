"""Contract tests for the Sales OS browser executor (the browse CLI command
behind `auto-send --execute --executor-cmd`).

The offline half runs only against tmp_path and a monkeypatched _run_browse:
no real browser, no network, no write into data/. The live test at the
bottom serves the local test card (tests/fixtures/browser_executor_test.html)
on 127.0.0.1 and drives the user's real Vivaldi through the browse CLI —
loopback only, no freelance platform is ever touched, and it is skipped
unless SALES_OS_LIVE_BROWSE is set.
"""

import http.server
import json
import os
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sales_os import browser_executor, executor


def _packet(**overrides):
    packet = {
        "listing_id": 1,
        "send_key": "b" * 32,
        "channel": "test",
        "url": "http://127.0.0.1:8000/card",
        "title": "Test order card",
        "text": "Возьмусь за задачу",
        "price": 5000,
    }
    packet.update(overrides)
    return packet


def _submit_packet(**overrides):
    base = {"status": "sending", "send_mode": "execute",
            "checks": {"eligible": True, "auto_send_allowed": True,
                       "reasons": [], "auto_send_reasons": []}}
    base.update(overrides)
    return _packet(**base)


class FakeBrowse:
    """Stands in for _run_browse: records every call and answers navigate /
    execute / tabs close from a canned script."""

    def __init__(self, execute_result):
        self.calls = []
        self.execute_result = execute_result

    def __call__(self, args, *, browse_bin, timeout=120.0):
        self.calls.append(list(args))
        if args[0] == "navigate":
            return {"tab": 1126, "url": args[1], "title": "Test order card"}
        if args[0] == "execute":
            return self.execute_result
        if args[:2] == ["tabs", "close"]:
            return {"closed": [args[3]]}
        raise AssertionError(f"unexpected browse call: {args}")


def _forbidden_browse(args, *, browse_bin, timeout=120.0):
    raise AssertionError(f"browse must not be called: {args}")


def _read_log(log_path):
    lines = log_path.read_text(encoding="utf-8").strip().splitlines()
    return [json.loads(line) for line in lines]


# --- load_adapters / select_adapter / validate_packet ----------------------------


def test_load_adapters_default_file():
    adapters = browser_executor.load_adapters()
    test = adapters["test"]
    assert test["verified"] is True
    assert "127.0.0.1" in test["hosts"] and "localhost" in test["hosts"]
    assert test["open"] is None
    assert {"already", "text", "price", "submit", "success", "receipt"} <= set(
        test["selectors"])
    kwork = adapters["kwork"]
    assert kwork["verified"] is False  # draft selectors: submit stays gated
    assert kwork["open"] and "kwork.ru" in kwork["hosts"]
    assert {"text", "submit", "success", "receipt"} <= set(kwork["selectors"])


def test_load_adapters_validates_shape(tmp_path):
    path = tmp_path / "adapters.json"
    path.write_text(json.dumps({"broken": {"verified": True, "hosts": ["x.com"],
                                           "selectors": {"text": "textarea"}}}),
                    encoding="utf-8")
    with pytest.raises(browser_executor.BrowserExecutorError):
        browser_executor.load_adapters(path)
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(browser_executor.BrowserExecutorError):
        browser_executor.load_adapters(path)


def test_select_adapter_by_host_override_and_unknown():
    adapters = browser_executor.load_adapters()
    name, cfg = browser_executor.select_adapter("http://127.0.0.1:8000/card", adapters)
    assert (name, cfg["verified"]) == ("test", True)
    assert browser_executor.select_adapter("https://KWORK.ru/projects/9/view",
                                           adapters)[0] == "kwork"
    assert browser_executor.select_adapter("https://example.com/x", adapters,
                                           "kwork")[0] == "kwork"
    with pytest.raises(browser_executor.BrowserExecutorError,
                       match="unknown browser adapter"):
        browser_executor.select_adapter("https://example.com/x", adapters, "nope")
    with pytest.raises(browser_executor.BrowserExecutorError,
                       match="no browser adapter for host"):
        browser_executor.select_adapter("https://example.com/x", adapters)


def test_validate_packet_dry_run_and_submit_contract():
    browser_executor.validate_packet(_packet(), submit=False)
    browser_executor.validate_packet(_submit_packet(), submit=True)
    for field, value in (("send_key", ""), ("channel", None), ("text", "  "),
                         ("url", "ftp://127.0.0.1/card"), ("url", "")):
        with pytest.raises(ValueError):
            browser_executor.validate_packet(_packet(**{field: value}), submit=False)
    # submit additionally demands the send pipeline's own verdict
    for overrides in ({"status": "ready"}, {"send_mode": "assist"},
                      {"checks": {"eligible": True}},
                      {"checks": {"eligible": False, "auto_send_allowed": True}},
                      {"checks": {"eligible": True, "auto_send_allowed": False}}):
        with pytest.raises(ValueError):
            browser_executor.validate_packet(_submit_packet(**overrides), submit=True)
    # dry-run skips the pipeline fields entirely
    browser_executor.validate_packet(_packet(status="draft"), submit=False)


def test_execute_packet_requires_exactly_one_mode():
    with pytest.raises(ValueError):
        browser_executor.execute_packet(_packet(), submit=False, dry_run=False)
    with pytest.raises(ValueError):
        browser_executor.execute_packet(_submit_packet(), submit=True, dry_run=True)


# --- _parse_browse_output ---------------------------------------------------------


def test_parse_browse_output_shapes():
    assert browser_executor._parse_browse_output(
        '{"tab": 7, "url": "u"}') == {"tab": 7, "url": "u"}
    assert browser_executor._parse_browse_output(
        'tab: 1126\n\n{"ok": true, "readText": "x"}') == {"ok": True, "readText": "x"}
    assert browser_executor._parse_browse_output("plain-text") == "plain-text"
    for broken in ('{"ok": true', 'tab: 1\n\n{"broken":'):
        with pytest.raises(browser_executor.BrowserExecutorError):
            browser_executor._parse_browse_output(broken)


# --- execute_packet with a fake browse --------------------------------------------


def test_execute_packet_dry_run_never_clicks_and_logs(tmp_path, monkeypatch):
    fake = FakeBrowse({"ok": True, "submitted": False, "filled": True,
                       "readText": "Возьмусь за задачу", "readPrice": "5000",
                       "url": "http://127.0.0.1:8000/card",
                       "title": "Test order card"})
    monkeypatch.setattr(browser_executor, "_run_browse", fake)
    log = tmp_path / "exec.jsonl"

    result = browser_executor.execute_packet(
        _packet(), adapter="test", dry_run=True, browse_bin="browse",
        log_path=log, group="g1")

    assert (result["dry_run"], result["ok"], result["filled"]) == (True, True, True)
    assert result["read_text"] == "Возьмусь за задачу"
    assert result["read_price"] == "5000"
    # navigate opened a grouped background tab without --keepOpen
    nav = fake.calls[0]
    assert nav[:2] == ["navigate", "http://127.0.0.1:8000/card"]
    assert nav[nav.index("--group") + 1] == "g1"
    assert "--keepOpen" not in nav
    # the fill script is pure ASCII and clicks nothing in a dry run
    run = fake.calls[1]
    assert run[:3] == ["execute", "--tab", "1126"]
    assert run[run.index("--timeoutMs") + 1] == "45000"
    code = run[run.index("--code") + 1]
    assert ".click(" not in code
    assert code.isascii()
    # the tab was closed in the finally block
    assert fake.calls[2] == ["tabs", "close", "--tab", "1126"]
    records = _read_log(log)
    assert len(records) == 1
    assert (records[0]["action"], records[0]["ok"],
            records[0]["submitted"]) == ("dry_run", True, False)


def test_execute_packet_submit_returns_receipt_and_logs(tmp_path, monkeypatch):
    fake = FakeBrowse({"ok": True, "submitted": True, "receipt": "test-receipt-1",
                       "url": "http://127.0.0.1:8000/card", "title": "Test order card"})
    monkeypatch.setattr(browser_executor, "_run_browse", fake)
    log = tmp_path / "exec.jsonl"
    packet = _submit_packet()

    result = browser_executor.execute_packet(
        packet, adapter="test", submit=True, browse_bin="browse", log_path=log)

    assert result["submitted"] is True
    assert result["receipt"] == f"test:{packet['send_key'][:8]}:test-receipt-1"
    code = fake.calls[1][fake.calls[1].index("--code") + 1]
    assert ".click(" in code  # the submit script does click send
    records = _read_log(log)
    assert len(records) == 1
    assert (records[0]["action"], records[0]["ok"],
            records[0]["submitted"]) == ("submit", True, True)
    assert records[0]["receipt"] == result["receipt"]
    assert fake.calls[-1] == ["tabs", "close", "--tab", "1126"]


def test_submit_refuses_unverified_adapter_without_a_browser(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_executor, "_run_browse", _forbidden_browse)
    log = tmp_path / "exec.jsonl"
    with pytest.raises(browser_executor.BrowserExecutorError, match="not verified"):
        browser_executor.execute_packet(
            _submit_packet(url="https://kwork.ru/projects/9/view"),
            submit=True, log_path=log)
    assert not log.exists()

    # allow_unverified opts in explicitly, and only then the browser runs
    fake = FakeBrowse({"ok": True, "submitted": True, "receipt": "kw-1",
                       "url": "https://kwork.ru/projects/9/view", "title": "t"})
    monkeypatch.setattr(browser_executor, "_run_browse", fake)
    result = browser_executor.execute_packet(
        _submit_packet(url="https://kwork.ru/projects/9/view"),
        submit=True, log_path=log, allow_unverified=True)
    assert result["submitted"] is True
    assert result["receipt"].startswith("kwork:")


def test_submit_daily_cap_blocks_only_submissions(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_executor, "_run_browse", _forbidden_browse)
    log = tmp_path / "exec.jsonl"
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    log.write_text(json.dumps({"ts": f"{today}T01:00:00Z", "submitted": True}) + "\n",
                   encoding="utf-8")

    with pytest.raises(browser_executor.BrowserExecutorError, match="daily cap"):
        browser_executor.execute_packet(_submit_packet(), submit=True,
                                        log_path=log, max_per_day=1)

    # a dry run is never capped, and a broken log line never blocks a send
    with open(log, "a", encoding="utf-8") as f:
        f.write("{broken line\n")
    fake = FakeBrowse({"ok": True, "submitted": False, "filled": True,
                       "readText": "x", "readPrice": "5000",
                       "url": "http://127.0.0.1:8000/card", "title": "t"})
    monkeypatch.setattr(browser_executor, "_run_browse", fake)
    dry = browser_executor.execute_packet(_packet(), dry_run=True, log_path=log)
    assert dry["dry_run"] is True
    # the seeded line still counts, the broken one does not: 1 < 2 sends
    fake.execute_result = {"ok": True, "submitted": True, "receipt": "test-receipt-2",
                           "url": "http://127.0.0.1:8000/card", "title": "t"}
    result = browser_executor.execute_packet(_submit_packet(), submit=True,
                                             log_path=log, max_per_day=2)
    assert result["submitted"] is True


def test_submit_unknown_outcome_after_click_is_logged_and_raised(tmp_path,
                                                                 monkeypatch):
    fake = FakeBrowse({"ok": False, "error": "no_confirmation_after_click",
                       "unknown": True, "url": "http://127.0.0.1:8000/card"})
    monkeypatch.setattr(browser_executor, "_run_browse", fake)
    log = tmp_path / "exec.jsonl"

    with pytest.raises(browser_executor.BrowserExecutorError) as excinfo:
        browser_executor.execute_packet(_submit_packet(), submit=True, log_path=log)

    assert "no_confirmation_after_click" in str(excinfo.value)
    assert "unknown" in str(excinfo.value)
    records = _read_log(log)
    assert (records[0]["ok"], records[0]["submitted"],
            records[0]["unknown"]) == (False, False, True)
    assert fake.calls[-1] == ["tabs", "close", "--tab", "1126"]  # no leaked tab


# --- subprocess_executor safety fix -----------------------------------------------


def test_subprocess_executor_rejects_object_answers_without_receipt(tmp_path):
    dry = tmp_path / "dry.py"
    dry.write_text("import json\nprint(json.dumps({'dry_run': True}))\n",
                   encoding="utf-8")
    dry_send = executor.subprocess_executor(f'"{sys.executable}" "{dry}"', timeout=60)
    with pytest.raises(RuntimeError, match="no receipt"):
        dry_send({"send_key": "x"})

    ok = tmp_path / "ok.py"
    ok.write_text("import json\nprint(json.dumps({'receipt': 'r1'}))\n",
                  encoding="utf-8")
    ok_send = executor.subprocess_executor(f'"{sys.executable}" "{ok}"', timeout=60)
    assert ok_send({"send_key": "x"}) == "r1"


# --- live: the real browse CLI against the local test card ------------------------


@pytest.mark.skipif(not os.environ.get("SALES_OS_LIVE_BROWSE"),
                    reason="needs the real browse CLI (Vivaldi); set SALES_OS_LIVE_BROWSE=1")
def test_live_browser_executor_on_local_test_card(tmp_path):
    html = (Path(__file__).parent / "fixtures"
            / "browser_executor_test.html").read_bytes()

    class _CardHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, *args):
            pass  # keep the test output quiet

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CardHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        browse = browser_executor.default_browse_bin()
        log = tmp_path / "exec.jsonl"
        packet = _packet(url=f"http://127.0.0.1:{port}/card", send_key="a" * 32,
                         text="Тестовый текст отклика", price=5000)

        dry = browser_executor.execute_packet(
            packet, adapter="test", dry_run=True, browse_bin=browse,
            log_path=log, group="sales-os-selftest")
        assert (dry["dry_run"], dry["ok"], dry["filled"]) == (True, True, True)
        assert dry["read_text"] == "Тестовый текст отклика"
        assert dry["read_price"] == "5000"

        sent = browser_executor.execute_packet(
            _submit_packet(url=f"http://127.0.0.1:{port}/card", send_key="a" * 32,
                           text="Тестовый текст отклика", price=5000),
            adapter="test", submit=True, browse_bin=browse,
            log_path=log, group="sales-os-selftest")
        assert sent["submitted"] is True
        assert sent["receipt"].startswith("test:")
        assert "test-receipt-1" in sent["receipt"]

        records = _read_log(log)
        assert len(records) == 2
        assert records[1]["submitted"] is True

        # no tab of our group may survive the run
        try:
            tabs = browser_executor._run_browse(["tabs", "list"], browse_bin=browse)
        except browser_executor.BrowserExecutorError:
            tabs = None  # an unlistable tab set cannot fail the run itself
        if tabs is not None:
            assert "sales-os-selftest" not in str(tabs)
    finally:
        server.shutdown()
        server.server_close()
