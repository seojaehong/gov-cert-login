"""Offline integration tests. No real accounts, browser or insurance sites."""
from __future__ import annotations

import http.client as http_client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest

import accounts
import app_link as link
import gov_login as gov
import login_state
import native_host

KID = "a1:nps"
KEY = dict(id=KID, port=12345, profile=r"C:\Fake Profile")
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    home = tmp_path / "gov-cert-login"
    monkeypatch.setattr(accounts, "HOME", str(home))
    monkeypatch.setattr(accounts, "PATH", str(home / "accounts.json"))
    monkeypatch.setattr(accounts, "LOGS", str(home / "logs"))
    monkeypatch.setattr(gov, "_clear_stale_profile", Mock(return_value=0))
    monkeypatch.setattr(gov, "certs", lambda: [])
    monkeypatch.setattr(gov.secret_store, "USED", set())
    monkeypatch.setattr(gov.secret_store, "get", lambda _: None)


@pytest.mark.parametrize("windowless", [False, True])
def test_one_utf8_reply(windowless: bool) -> None:
    accounts.save({"accounts": [dict(id=k, label="가상", sites={"nhis": {}}) for k in ("a", "b")]})
    request = dict(v=1, do="open", insurer="nhis", site="00000000", account=None, restart=False)
    cmd = [sys.executable, "app_link.py"]
    if windowless:
        cmd = [sys.executable, "-c", "import sys,app_link;sys.stdin=sys.stdout=None;app_link.main()"]
    result = subprocess.run(cmd, cwd=ROOT, input=json.dumps(request).encode(), capture_output=True, check=True)
    assert result.stdout.count(b"\n") == 1
    assert "가상" in result.stdout.decode("utf-8")
    assert json.loads(result.stdout)["state"] == "choose_account"


def test_unexpected_error_is_private(monkeypatch: pytest.MonkeyPatch) -> None:
    deps = link.RealDeps()
    monkeypatch.setattr(deps, "keys", Mock(side_effect=RuntimeError("sensitive")))
    result = link.answer(b'{"v":1,"do":"state","account":"a1:nps"}', deps)
    assert result == dict(v=1, state="failed", reason="login_failed")


def test_progress_replace_and_pid_reuse(monkeypatch: pytest.MonkeyPatch) -> None:
    deps = link.RealDeps()
    link.write_progress(KID, "starting")
    path = link._path(KID)
    original = path.read_bytes()
    record = deps.progress(KID)
    assert record == dict(state="starting", reason=None, pid=os.getpid(), since=record["since"])
    assert deps.running(os.getpid())
    monkeypatch.setattr(os, "replace", Mock(side_effect=OSError))
    with pytest.raises(OSError):
        link.write_progress(KID, "waiting_user")
    assert path.read_bytes() == original and list(path.parent.iterdir()) == [path]
    path.write_text(json.dumps({**record, "since": 1}), encoding="utf-8")
    assert not deps.running(deps.progress(KID)["pid"])
    path.write_bytes(b"{")
    assert deps.progress(KID) is None


def test_mutex_survives_contender_and_owner_exit() -> None:
    child = """
import os, app_link
with app_link.account_lock('a1:nps', 0.05):
    print('locked', flush=True)
    input()
    os._exit(0)
"""
    with subprocess.Popen([sys.executable, "-c", child], cwd=ROOT, text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        try:
            assert proc.stdout.readline().strip() == "locked"
            with link.account_lock("b:nps", 0):
                with pytest.raises(TimeoutError), link.account_lock(KID, 0.03):
                    pytest.fail("same account admitted twice")
        finally:
            proc.communicate("\n")
    with link.account_lock(KID, 0.1):
        assert proc.returncode == 0


def test_two_processes_open_once(tmp_path: Path) -> None:
    accounts.save({"accounts": [
        dict(id="a1", sites={"comwel": {"bizno": "000-00-00000"}}),
        dict(id="a2", sites={"comwel": {"bizno": "111-11-11111"}}),
    ]})
    child = """
import json, os, time, app_link, native_host
from pathlib import Path
from types import SimpleNamespace

def pretend_spawn(kid: str, restart: bool) -> SimpleNamespace:
    with (Path(os.environ['LOCALAPPDATA']) / 'spawns').open('a') as f:
        print(kid, file=f)
    time.sleep(0.2)
    return SimpleNamespace(pid=os.getppid())

native_host.spawn_login = pretend_spawn
deps = app_link.RealDeps()
deps.window = lambda key: 'free'
request = dict(v=1, do='open', insurer='comwel', site='00000000001', account=None, restart=False)
print(json.dumps(app_link.answer(json.dumps(request).encode(), deps)))
"""
    procs = [subprocess.Popen([sys.executable, "-c", child], cwd=ROOT, stdout=subprocess.PIPE)
             for _ in range(2)]
    results = [proc.communicate()[0] for proc in procs]
    assert all(proc.returncode == 0 for proc in procs)
    assert [json.loads(raw)["state"] for raw in results] == ["starting", "starting"]
    assert (tmp_path / "spawns").read_text().splitlines() == ["a1:comwel"]


def test_spawn_records_bootstrap_pid_and_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    popen = Mock(return_value=Mock(pid=6789))
    monkeypatch.setattr(native_host, "FROZEN", True)
    monkeypatch.setattr(subprocess, "Popen", popen)
    deps = link.RealDeps()
    with deps.lock(KID):
        deps.spawn(KID, True)
    assert popen.call_args.args[0][1:] == ["--run", "gov_login", "login", KID, "--keep", "--restart"]
    assert popen.call_args.kwargs["creationflags"] & native_host.DETACHED_PROCESS
    assert deps.progress(KID)["pid"] == 6789
    with pytest.raises(SystemExit):
        gov.login(KID, None, False)
    assert deps.progress(KID)["pid"] == os.getpid()


def test_listener_identifies_own_dummy_socket() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        assert link._listener(sock.getsockname()[1]) == os.getpid()


def test_window_requires_same_pid_and_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    deps = link.RealDeps()
    listener = Mock(return_value=None)
    http = MagicMock()
    response = http.return_value.getresponse.return_value
    response.status = 200
    response.read.return_value = b"{}"
    procs = Mock(return_value=[(44, r'chrome.exe "--user-data-dir=C:\Fake Profile"')])
    monkeypatch.setattr(link, "_listener", listener)
    monkeypatch.setattr(http_client, "HTTPConnection", http)
    monkeypatch.setattr(link, "_chrome_procs", procs)
    assert deps.window(KEY) == "free"
    late = link.RealDeps()
    late.deadline = 0
    assert late.window(KEY) == "free"
    http.assert_not_called()
    listener.return_value = 45
    assert deps.window(KEY) == "other"
    procs.assert_not_called()
    response.read.return_value = b'{"webSocketDebuggerUrl":"ws://127.0.0.1:12345/devtools/browser/x"}'
    assert deps.window(KEY) == "other"
    listener.return_value = 44
    assert deps.window(KEY) == "ours"
    assert deps.window({**KEY, "profile": KEY["profile"] + "2"}) == "other"


def test_check_uses_page_rule_and_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    pw, page = MagicMock(), MagicMock()
    browser = pw.chromium.connect_over_cdp.return_value
    browser.contexts = [Mock(pages=[page])]
    page.url = "https://example.invalid/"
    page.frames = [Mock(evaluate=Mock(return_value="로그아웃"))]
    monkeypatch.setattr(login_state, "sync_playwright", lambda: nullcontext(pw))
    deps = link.RealDeps()
    assert deps.logged_in(KEY)
    page.url += login_state.INSURE4_AGREE
    assert not deps.logged_in(KEY)
    browser.close.assert_not_called()
    gate = threading.Event()
    monkeypatch.setattr(link, "_logged_in", lambda _: gate.wait(2))
    deps.deadline = time.monotonic() + 0.05
    try:
        assert not deps.logged_in(KEY)
        assert time.monotonic() < deps.deadline + 1
    finally:
        gate.set()


@pytest.fixture
def fake_login(monkeypatch: pytest.MonkeyPatch) -> tuple[MagicMock, list[tuple]]:
    page, pw = MagicMock(), MagicMock()
    ctx = pw.chromium.launch_persistent_context.return_value
    ctx.pages = [page]
    ctx.on.side_effect = lambda event, cb: cb(ctx)
    monkeypatch.setattr(gov, "sync_playwright", lambda: nullcontext(pw))
    monkeypatch.setattr(gov, "_resolve", lambda _: ("nps", {"_site": KID, "mng_no": "00000000000"}, "p", "1", "tag"))
    monkeypatch.setattr(gov, "_pick_cert", lambda *_: {"cn": "private", "not_after": "?"})
    monkeypatch.setattr(gov, "_secret", lambda _: "password")
    monkeypatch.setattr(gov.time, "sleep", lambda _: None)
    events = []

    def record(kid: str, state: str, reason: str | None = None) -> None:
        events.append((kid, state, reason, os.getpid()))

    monkeypatch.setattr(link, "write_progress", record)
    return page, events


@pytest.mark.parametrize("kind", ["keypad", "nps", "comwel", "nhis"])
def test_manual_steps(fake_login: tuple[MagicMock, list], kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    page, events = fake_login
    if kind == "keypad":
        page.locator.return_value.first.is_visible.return_value = False
        monkeypatch.setitem(gov.SITES, "nps", lambda p, *_: gov._wait_user_keypad(p) is None)
    elif kind == "nps":
        monkeypatch.setattr(gov, "_ksbiz_frame", Mock())
        monkeypatch.setattr(gov, "_fill_ksbiz", Mock())
        page.inner_text.return_value = "로그아웃"
    elif kind == "comwel":
        monkeypatch.setattr(gov, "_comwel_member", Mock(side_effect=["", "ok"]))
        monkeypatch.setattr(gov, "_fill_xwup", Mock())
        page.input_value.side_effect = ["0" * 6, "0" * 7]
        monkeypatch.setitem(gov.SITES, "nps", lambda p, cfg, *a: gov.login_comwel(p, dict(cfg, login_tab="personal"), *a))
    else:
        monkeypatch.setenv("GOV_NHIS_MODE", "browser")
        page.locator.return_value.count.return_value = 1
        page.wait_for_selector.side_effect = TimeoutError
        page.frames = [Mock(is_detached=Mock(return_value=False), evaluate=Mock(return_value="로그아웃"))]
        monkeypatch.setitem(gov.SITES, "nps", gov.login_nhis)
    assert gov.login(KID, None, True, restart=True)
    assert events == [(KID, s, None, os.getpid()) for s in ("starting", "waiting_user", "starting", "done")]
    gov._clear_stale_profile.assert_called_once_with("p", "1", force=True)


@pytest.mark.parametrize("expiry,ok,reason", [
    ("2000-01-01", False, "no_certificate"), ("2000-01-01", True, None),
    ("?", False, "login_failed"), ("?", TimeoutError("private"), "timeout"),
])
def test_finish(fake_login: tuple[MagicMock, list], monkeypatch: pytest.MonkeyPatch,
                expiry: str, ok: bool | Exception, reason: str | None) -> None:
    _, events = fake_login
    monkeypatch.setattr(gov, "_pick_cert", lambda *_: {"cn": "private", "not_after": expiry})
    step = Mock(side_effect=ok) if isinstance(ok, Exception) else Mock(return_value=ok)
    monkeypatch.setitem(gov.SITES, "nps", step)
    assert gov.login(KID, None, False) is (ok is True)
    step.assert_called_once()
    assert events[-1][1:3] == ("done" if ok is True else "failed", reason)


def test_dialog_and_exception_stay_out_of_progress(fake_login: tuple[MagicMock, list],
                                                  monkeypatch: pytest.MonkeyPatch,
                                                  capsys: pytest.CaptureFixture) -> None:
    page, events = fake_login
    private = "private-certificate 00000000000"
    page.on.side_effect = lambda _, cb: cb(Mock(message=private))
    monkeypatch.setitem(gov.SITES, "nps", Mock(side_effect=RuntimeError(private)))
    assert not gov.login(KID, None, False)
    assert private not in repr(events)
    page.screenshot.assert_called_once()  # 실패 화면과 알림은 전처럼 실행 기록에 남는다


@pytest.mark.parametrize("step,reason", [("_pick_cert", "no_certificate"), ("_secret", "no_password"),
                                         ("sync_playwright", "no_chrome")])
def test_early_failure(fake_login: tuple[MagicMock, list], monkeypatch: pytest.MonkeyPatch,
                       step: str, reason: str) -> None:
    _, events = fake_login
    monkeypatch.setattr(gov, step, Mock(side_effect=SystemExit("private")))
    with pytest.raises(SystemExit):
        gov.login(KID, None, False)
    assert events[-1][1:3] == ("failed", reason)


def test_dry_and_unwritable(fake_login: tuple[MagicMock, list], monkeypatch: pytest.MonkeyPatch) -> None:
    _, events = fake_login
    monkeypatch.setitem(gov.SITES, "nps", lambda *_: True)
    assert gov.login(KID, None, False, dry=True)
    assert not events
    monkeypatch.setattr(link, "write_progress", Mock(side_effect=OSError("private")))
    assert gov.login(KID, None, False)
