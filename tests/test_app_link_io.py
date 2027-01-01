"""Offline integration tests with temporary accounts and an isolated Chrome profile."""
from __future__ import annotations

import asyncio
import base64
import http.client as http_client
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import DEFAULT, MagicMock, Mock

import pytest
from playwright.sync_api import sync_playwright

import accounts
import app_link as link
import gov_login as gov
import login_state
import native_host

KID = "a1:nps"
KEY = dict(id=KID, site="nps", cfg={}, port=12345, profile=r"C:\Fake Profile")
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
    monkeypatch.setattr(gov.secret_store, "HOME", str(home))
    monkeypatch.setattr(gov.secret_store, "status", lambda: {"hello": False})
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
    assert http.call_args.kwargs["timeout"] == 4
    procs.assert_not_called()
    response.read.return_value = b'{"webSocketDebuggerUrl":"ws://127.0.0.1:12345/devtools/browser/x"}'
    assert deps.window(KEY) == "other"
    listener.return_value = 44
    assert deps.window(KEY) == "ours"
    assert deps.window({**KEY, "profile": KEY["profile"] + "2"}) == "other"


def test_check_uses_page_rule_and_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    subprocess.run([sys.executable, "-c", "import app_link, sys; assert 'playwright' not in sys.modules"],
                   cwd=ROOT, check=True)
    assert link._site_url("nps", "https://nps.or.kr/")
    assert link._site_url("nps", "http://edi.NPS.or.kr:8080/")
    for url in ("https://badnps.or.kr", "https://nps.or.kr.example.org", "https://nps.or.kr@other.org",
                "file://nps.or.kr", "https://nhis.or.kr"):
        assert not link._site_url("nps", url)
    listener = Mock(return_value=44)
    monkeypatch.setattr(link, "_listener", listener)
    monkeypatch.setattr(link, "_window", lambda *_: "ours")
    monkeypatch.setattr(link, "_logged_in", lambda *_: True)
    deps = link.RealDeps()
    assert deps.window(KEY) == "ours"
    assert deps.logged_in(KEY)

    def changed_owner(key: dict, end: float) -> bool:
        listener.return_value = 45
        return True

    monkeypatch.setattr(link, "_logged_in", changed_owner)
    assert not deps.logged_in(KEY)
    listener.return_value = 44
    gate = threading.Event()
    monkeypatch.setattr(link, "_logged_in", lambda *_: gate.wait(2))
    deps.deadline = time.monotonic() + 0.05
    try:
        assert not deps.logged_in(KEY)
        assert time.monotonic() < deps.deadline + 1
    finally:
        gate.set()


def test_websocket_frames() -> None:
    async def receive(data: bytes) -> dict:
        reader = asyncio.StreamReader()
        reader.feed_data(data)
        reader.feed_eof()
        return await link._message(reader, writer)

    writer = Mock()
    assert asyncio.run(receive(b'\x01\x05{"a":\x89\x01x\x80\x021}')) == {"a": 1}
    pong = writer.write.call_args.args[0]
    assert pong[:2] == b"\x8a\x81" and pong[2] ^ pong[6] == ord("x")
    with pytest.raises(ConnectionError):
        asyncio.run(receive(b"\x88\x00"))
    with pytest.raises(ValueError, match="too large"):
        asyncio.run(receive(b"\x01\x01x\x80\x7f" + link._MAX_RESPONSE.to_bytes(8, "big")))


def test_local_chrome_frames_hint_and_blocked_tabs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profile = tmp_path / "chrome"
    local = "http://127.0.0.1/"
    with sync_playwright() as pw, pw.chromium.launch_persistent_context(
        profile, channel="chrome", headless=True, args=["--remote-debugging-port=0"]
    ) as ctx:
        port = int((profile / "DevToolsActivePort").read_text().splitlines()[0])
        key = dict(site="comwel", port=port, cfg={}, profile=str(profile))
        deps = link.RealDeps()
        monkeypatch.setattr(link, "_chrome_procs", lambda pid: [(pid, f'chrome.exe "--user-data-dir={profile}"')])
        assert deps.window(key) == "ours"
        page = ctx.pages[0]
        ctx.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<body></body>"))
        page.goto(local + "good")
        page.set_content("""
            <div id="mf_wfm_header_txt_memberName">가상 계정</div>
            <iframe srcdoc="<body><script>Object.defineProperty(document.body,
                'innerText', {get() {throw Error()}})</script>"></iframe>
            <iframe srcdoc="로그아웃"></iframe>""")

        def check() -> bool:
            deps.deadline = time.monotonic() + 2
            return deps.logged_in(key)

        assert not check()
        monkeypatch.setattr(link, "_site_url", lambda site, url: url.startswith(local))
        assert not check()  # 목록에서는 맞는 주소였지만 지금 문서의 출처는 아니다
        monkeypatch.setattr(link, "_site_url", lambda site, url: (url + "/").startswith(local))
        assert check()
        key["cfg"]["account_hint"] = "^가상"
        assert not check()  # 계정 이름은 맞지만 그 문서에 로그인 표시가 없다
        page.evaluate("() => document.body.append('로그아웃')")
        key["cfg"]["account_hint"] = "로그아웃"
        assert not check()
        key["cfg"]["account_hint"] = "^가상"
        assert check()
        page.locator("div").evaluate("e => e.hidden = true")
        assert not check()
        page.locator("div").evaluate("e => e.hidden = false")
        key["cfg"].clear()
        page.evaluate("path => history.pushState(null, '', path)", login_state.INSURE4_AGREE)
        assert not check()
        page.evaluate("history.back()")
        page.wait_for_url(local + "good")
        dialog_page = ctx.new_page()
        dialog_page.goto(local + "dialog")
        with dialog_page.expect_event("dialog") as opened:
            dialog_page.evaluate("() => {setTimeout(() => alert('test'), 0)}")
        try:
            stuck = ctx.new_page()
            stuck.goto(local + "stuck")
            with stuck.expect_event("console", predicate=lambda msg: msg.text == "busy") as started:
                stuck.evaluate("""() => {setTimeout(() => {
                    console.log('busy');
                    const end = performance.now() + 4000;
                    while (performance.now() < end) {}
                }, 0)}""")
            assert started.value.text == "busy"
            assert check()
        finally:
            opened.value.dismiss()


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
    write = link.write_progress

    def record(kid: str, state: str, reason: str | None = None) -> None:
        write(kid, state, reason)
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


@pytest.mark.parametrize("mode", ["pc", "browser"])
def test_nhis_reads_again_while_page_moves(fake_login: tuple[MagicMock, list], mode: str,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """로그인 직후 화면이 넘어가는 순간에 읽기가 깨져도 다음 차례에 다시 본다."""
    page, events = fake_login
    moving = gov.PlaywrightError("Execution context was destroyed, most likely because of a navigation")
    frame = Mock(is_detached=Mock(return_value=False), evaluate=Mock(side_effect=[moving, "", moving, "로그아웃"]))
    page.frames, page.is_closed.return_value = [frame], False
    page.locator.return_value.count.return_value = 1
    monkeypatch.setenv("GOV_NHIS_MODE", mode)
    for name in ("_ensure_anysign", "_check_anysign_version", "_fill_xwup"):
        monkeypatch.setattr(gov, name, Mock())
    if mode == "pc":
        page.wait_for_selector.side_effect = TimeoutError
    monkeypatch.setitem(gov.SITES, "nps", gov.login_nhis)
    assert gov.login(KID, None, False)
    assert events[-1][1:3] == ("done", None)
    assert frame.evaluate.call_count == 4


@pytest.mark.parametrize("closed,message", [(True, "Frame was detached"),
                                            (False, "Target page, context or browser has been closed")])
def test_nhis_stops_when_window_closes(fake_login: tuple[MagicMock, list], closed: bool, message: str,
                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """창이 닫혔으면 시한까지 기다리지 않고 바로 실패로 끝낸다."""
    page, events = fake_login
    frame = Mock(is_detached=Mock(return_value=False), evaluate=Mock(side_effect=gov.PlaywrightError(message)))
    page.frames, page.is_closed.return_value = [frame], closed
    page.locator.return_value.count.return_value = 1
    monkeypatch.setenv("GOV_NHIS_MODE", "browser")
    monkeypatch.setattr(gov, "_fill_xwup", Mock())
    monkeypatch.setitem(gov.SITES, "nps", gov.login_nhis)
    assert not gov.login(KID, None, False)
    assert events[-1][1:3] == ("failed", "login_failed")
    assert frame.evaluate.call_count == 1


@pytest.mark.parametrize("expiry,ok,reason", [
    ("2000-01-01", False, "no_certificate"), ("2000-01-01", True, None),
    ("?", False, "login_failed"), ("?", TimeoutError("private"), "timeout"),
    ("2000-01-01", TimeoutError("private"), "timeout"),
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


@pytest.mark.parametrize("answer", [2, 32000, 1])
def test_vault_cancel_before_browser(fake_login: tuple[MagicMock, list], monkeypatch: pytest.MonkeyPatch,
                                     answer: int) -> None:
    _, events = fake_login
    notice = Mock(return_value=answer)
    unlock = Mock(side_effect=gov.secret_store.HelloCancelled())
    monkeypatch.setattr(gov.ctypes.windll.user32, "MessageBoxTimeoutW", notice)
    monkeypatch.setattr(gov.secret_store, "status", lambda: {"hello": True})
    monkeypatch.setattr(gov.secret_store, "unlock", unlock)
    assert not gov.login(KID, None, False)
    assert events[-1][1:3] == ("failed", "no_password")
    assert notice.call_args.args[-1] == 120_000
    assert unlock.call_count == int(answer == 1)
    gov._clear_stale_profile.assert_not_called()


@pytest.mark.parametrize("valid", [True, False])
def test_vault_pipe_no_prompt(fake_login: tuple[MagicMock, list], monkeypatch: pytest.MonkeyPatch,
                              valid: bool, capsys: pytest.CaptureFixture[str]) -> None:
    _, events = fake_login
    key = os.urandom(32)
    line = base64.b64encode(key) if valid else b"invalid!"
    use, notice = Mock(), Mock()
    monkeypatch.setattr(sys, "stdin", Mock(buffer=io.BytesIO(line + b"\n")))
    monkeypatch.setattr(gov, "_hello_notice", notice)
    monkeypatch.setattr(gov.secret_store, "status", lambda: {"hello": True})
    monkeypatch.setattr(gov.secret_store, "use_key", use)
    monkeypatch.setitem(gov.SITES, "nps", lambda *_: True)
    assert gov.login(KID, None, False, vault_key_stdin=True) is valid
    if valid:
        use.assert_called_once_with(key)
    else:
        assert events[-1][1:3] == ("failed", "no_password")
        gov._clear_stale_profile.assert_not_called()
    notice.assert_not_called()
    assert line.decode() not in capsys.readouterr().out + repr(events)


def test_dry_and_unwritable(fake_login: tuple[MagicMock, list], monkeypatch: pytest.MonkeyPatch) -> None:
    _, events = fake_login
    monkeypatch.setitem(gov.SITES, "nps", lambda *_: True)
    assert gov.login(KID, None, False, dry=True)
    assert not events
    monkeypatch.setattr(link, "write_progress", Mock(side_effect=OSError("private")))
    assert gov.login(KID, None, False)


@pytest.fixture
def stranger() -> Iterator[int]:
    """살아 있는 다른 로그인 과정 노릇을 하는 프로세스."""
    proc = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        yield proc.pid
    finally:
        proc.communicate(b"\n", timeout=20)


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("state", ["starting", "waiting_user"])
def test_existing_login_untouched(monkeypatch: pytest.MonkeyPatch, stranger: int, restart: bool, state: str) -> None:
    link.write_progress(KID, state, pid=stranger)
    original = link._path(KID).read_bytes()
    login = Mock(return_value=True)
    monkeypatch.setattr(gov, "_login", login)
    with pytest.raises(SystemExit, match="이미 로그인하는 중입니다"):
        gov.login(KID, None, False, restart=restart)
    login.assert_not_called()
    assert gov.login(KID, None, False, dry=True)
    assert link._path(KID).read_bytes() == original


def test_venv_launcher_pid_is_not_a_rival(fake_login: tuple[MagicMock, list], monkeypatch: pytest.MonkeyPatch) -> None:
    """가상환경의 python.exe 는 진짜 파이썬을 자식으로 띄우므로 부모가 적은 pid 가 자식의 부모다."""
    monkeypatch.setattr(link.RealDeps, "progress",
                        lambda *_: dict(state="starting", reason=None, since=time.time(),
                                         pid=os.getpid() if fake_login[1] else os.getppid()))
    monkeypatch.setitem(gov.SITES, "nps", lambda *_: True)
    assert gov.login(KID, None, False)
    assert [e[1] for e in fake_login[1]] == ["starting", "done"]


def test_parent_waiting_for_user_is_a_rival(monkeypatch: pytest.MonkeyPatch) -> None:
    link.write_progress(KID, "waiting_user", pid=os.getppid())
    monkeypatch.setattr(gov, "_login", Mock())
    with pytest.raises(SystemExit, match="이미 로그인하는 중입니다"):
        gov.login(KID, None, False)
    gov._login.assert_not_called()


def test_handoff_and_late_records(monkeypatch: pytest.MonkeyPatch, stranger: int) -> None:
    deps = link.RealDeps()
    link.write_progress(KID, "starting", pid=os.getpid())
    first = gov._Progress(KID)
    first.mark("starting", first=True)
    first.mark("waiting_user")
    assert deps.progress(KID)["state"] == "waiting_user"
    link.write_progress(KID, "starting", pid=stranger)
    original = link._path(KID).read_bytes()
    for state in ("waiting_user", "starting", "done", "failed"):
        first.mark(state)
        assert link._path(KID).read_bytes() == original
    monkeypatch.setattr(link.RealDeps, "now", staticmethod(lambda: time.time() + 241))
    gov._Progress(KID).mark("starting", first=True)
    assert deps.progress(KID)["pid"] == os.getpid()


def test_first_lock_timeout_skips_all_records(fake_login: tuple[MagicMock, list],
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    lock = Mock(side_effect=TimeoutError)
    monkeypatch.setattr(link, "account_lock", lock)
    monkeypatch.setitem(gov.SITES, "nps", lambda *_: True)
    assert gov.login(KID, None, False)
    lock.assert_called_once_with(KID, timeout=15)
    assert not fake_login[1]


def test_retry_permission_and_final_state(monkeypatch: pytest.MonkeyPatch) -> None:
    deps = link.RealDeps()
    progress = gov._Progress(KID)
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", Mock(wraps=os.replace, side_effect=[PermissionError(), PermissionError(), DEFAULT]))
        progress.mark("starting", first=True)
        assert os.replace.call_count == 3
        path = link._path(KID)
        patch.setattr(Path, "read_text", Mock(wraps=path.read_text, side_effect=[PermissionError(), DEFAULT]))
        assert deps.progress(KID)["state"] == "starting"
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", Mock(side_effect=PermissionError))
        progress.mark("done")
        assert not progress.finished
    progress.mark("done")
    assert progress.finished and deps.progress(KID)["state"] == "done"


def test_hide_numbers_in_dialog_log(fake_login: tuple[MagicMock, list], monkeypatch: pytest.MonkeyPatch,
                                    capsys: pytest.CaptureFixture) -> None:
    cfg = dict(mng_no="12345678901", bizno="987-65-43210")
    monkeypatch.setattr(gov, "_resolve", lambda _: ("nps", cfg, "p", "1", "tag"))
    text = "123-45-67890-1 12345678901 987-65-43210 9876543210"
    monkeypatch.setattr(gov, "_numbers", {"1234567890"})
    assert gov._hide("접수 912345678907") == "접수 912345678907"
    assert gov._hide("123-45-67890-1, 12345678901, 1234567890.") == "●●●, ●●●, ●●●."
    gov._numbers.clear()
    page, _ = fake_login
    page.on.side_effect = lambda _, cb: cb(Mock(message=text))
    monkeypatch.setitem(gov.SITES, "nps", Mock(side_effect=RuntimeError(text)))
    assert not gov.login(KID, None, True)
    log = (Path(accounts.LOGS) / "last_tag.txt").read_text(encoding="utf-8")
    for output in (log, capsys.readouterr().out):
        assert "●●●" in output
        assert all(number not in output for number in text.split())
    assert gov._hide(text) == text
