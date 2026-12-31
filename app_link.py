"""One local UTF-8 JSON request per process. See docs/app_link.md."""
from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from pathlib import Path
from typing import TypeVar

import accounts
import native_host

LIMIT = 64 * 1024
ACTIVE = {"starting": 240, "waiting_user": 300}
REASONS = ("no_password", "no_certificate", "no_chrome", "port_taken", "login_failed", "timeout")
T = TypeVar("T")


def _unique(pairs: list[tuple[str, object]]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _parse(raw: bytes) -> dict | None:
    if len(raw) > LIMIT:
        return None
    try:
        req = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        return None
    if not isinstance(req, dict) or type(req.get("v")) is not int or req["v"] != 1:
        return None
    account = req.get("account")
    if req.get("do") == "state":
        return req if req.keys() == {"v", "do", "account"} and isinstance(account, str) else None
    if req.get("do") != "open" or req.keys() != {"v", "do", "account", "insurer", "site", "restart"}:
        return None
    insurer, site = req["insurer"], req["site"]
    if insurer not in native_host.ALLOWED_SITES or type(req["restart"]) is not bool:
        return None
    if not isinstance(site, str) or not site.isascii() or not site.isdigit() or len(site) != (8 if insurer == "nhis" else 11):
        return None
    if account is not None and (not isinstance(account, str) or
                                (":" in account and account.rsplit(":", 1)[1] != insurer)):
        return None
    return req


def _public(key: dict) -> dict:
    return {"account": key["id"], "label": key["acct_label"]}


def _failure(reason: str) -> dict:
    return {"v": 1, "state": "failed", "reason": reason}


def _answer(raw: bytes, deps: RealDeps) -> dict:
    req = _parse(raw)
    if req is None:
        return _failure("bad_request")
    keys = native_host._visible(deps.keys())
    if req["account"] is not None:
        key = next((k for k in keys if k["id"] == req["account"]), None)
        if key is None:
            return _failure("unknown_account")
        if req.get("insurer", key["site"]) != key["site"]:
            return _failure("bad_request")
    else:
        insurer = req["insurer"]
        candidates = [k for k in keys if k["site"] == insurer]
        if not candidates:
            return _failure("no_account")
        if len(candidates) > 1 and insurer != "nhis":
            field, size = ("mng_no", 11) if insurer == "nps" else ("bizno", 10)
            matches = [k for k in candidates if re.sub("[^0-9]", "", str(k["cfg"].get(field, "")))
                       == req["site"][:size]]
            if len(matches) == 1:
                candidates = matches
        if len(candidates) != 1:
            return {"v": 1, "state": "choose_account", "accounts": [_public(k) for k in candidates]}
        key = candidates[0]

    def reply(state: str, **extra: object) -> dict:
        return {"v": 1, "state": state, **_public(key), **extra}

    kid = key["id"]
    opening = req["do"] == "open"
    with deps.lock(kid) if opening else nullcontext():
        window = deps.window(key)
        if window == "other":
            return reply("failed", reason="port_taken", window=False)
        ours = window == "ours"
        record = deps.progress(kid) or {}
        state = record.get("state")
        if state in ACTIVE:
            alive = deps.running(record["pid"])
            if alive and deps.now() - record["since"] <= ACTIVE[state]:
                return reply(state)
        if opening and (not ours or req["restart"]):
            try:
                deps.spawn(kid, ours)
            except OSError:
                return reply("failed", reason="no_chrome", window=ours)
            return reply("starting")
        if ours and deps.logged_in(key):
            return reply("ready", port=key["port"])
        if not opening:
            if state == "failed":
                reason = record.get("reason")
                return reply("failed", reason=reason if reason in REASONS else "login_failed", window=ours)
            if state in ACTIVE:
                return reply("failed", reason="timeout" if alive else "login_failed", window=ours)
        return reply("signed_out" if ours else "closed")


def answer(raw: bytes, deps: RealDeps) -> dict:
    try:
        return _answer(raw, deps)
    except Exception:
        return _failure("login_failed")


def _path(key_id: str) -> Path:
    import hashlib
    name = hashlib.sha256(key_id.encode("utf-8")).hexdigest()
    return Path(accounts.HOME) / "link" / f"{name}.json"


@contextmanager
def account_lock(key_id: str, timeout: float = 4) -> Iterator[None]:
    import hashlib
    import win32event
    name = hashlib.sha256(str(_path(key_id)).casefold().encode("utf-8")).hexdigest()
    mutex = win32event.CreateMutex(None, False, f"Global\\GovLogin-{name}")
    try:
        result = win32event.WaitForSingleObject(mutex, max(0, int(timeout * 1000)))
        if result not in (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED):
            raise TimeoutError("account lock")
        try:
            yield
        finally:
            win32event.ReleaseMutex(mutex)
    finally:
        mutex.Close()


def write_progress(key_id: str, state: str, reason: str | None = None, pid: int | None = None) -> None:
    import tempfile
    valid_reason = reason in REASONS if state == "failed" else reason is None
    if state not in (*ACTIVE, "done", "failed") or not valid_reason:
        raise ValueError("invalid progress")
    path = _path(key_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = dict(state=state, reason=reason, pid=pid or os.getpid(), since=time.time())
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8")
    try:
        with tmp:
            json.dump(record, tmp)
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _bounded(call: Callable[[], T], seconds: float, fallback: T) -> T:
    # WMI and frame.evaluate have no reliable per-call timeout.
    import threading
    from concurrent.futures import Future
    if seconds <= 0:
        return fallback
    result: Future[T] = Future()

    def run() -> None:
        try:
            result.set_result(call())
        except Exception as exc:
            result.set_exception(exc)

    threading.Thread(target=run, daemon=True).start()
    try:
        return result.result(timeout=seconds)
    except Exception:
        return fallback


def _norm_path(s: str) -> str:
    return s.replace("/", "\\").rstrip("\\").lower()


def _profile_pids(profile: str, procs: list[tuple[int, str | None]]) -> list[int]:
    """(pid, 명령줄) 목록에서 이 계정 전용 프로필(--user-data-dir)을 잡은 프로세스만 고른다.
    다른 계정 프로필(…-nhis1)이나 사용자 크롬은 고르지 않는다."""
    want = _norm_path(profile)
    out = []
    for pid, cmd in procs:
        if not cmd:
            continue
        # 경로에 공백이 있으면 인자 전체가 따옴표로 묶이기도 한다("--user-data-dir=C:\\A B\\…")
        m = re.search(r'"--user-data-dir=([^"]+)"|--user-data-dir=(?:"([^"]+)"|(\S+))', cmd)
        if m and _norm_path(m.group(1) or m.group(2) or m.group(3)) == want:
            out.append(pid)
    return out


def _chrome_procs(pid: int | None = None) -> list[tuple[int, str | None]]:
    """실행 중인 chrome.exe 의 (pid, 명령줄). 못 읽으면 빈 목록.
    전부 물으면 2~4초, pid 하나만 물으면 1초 안이다(261231 실측, 크롬 90개)."""
    try:
        import win32com.client
        wmi = win32com.client.GetObject("winmgmts:")
        return [(int(p.ProcessId), p.CommandLine) for p in
                wmi.ExecQuery("SELECT ProcessId, CommandLine FROM Win32_Process WHERE Name='chrome.exe'"
                              + (f" AND ProcessId={int(pid)}" if pid else ""))]
    except Exception:  # noqa: BLE001
        return []


def _listener(port: int) -> int | None:
    # TCP_TABLE_OWNER_PID_LISTENER, IPv4. A refused connect on Windows can take seconds.
    import ctypes
    import socket
    query = ctypes.windll.iphlpapi.GetExtendedTcpTable
    size = ctypes.c_ulong()
    if query(None, ctypes.byref(size), False, socket.AF_INET, 3, 0) != 122:
        raise OSError("TCP table")
    data = (ctypes.c_ulong * (size.value // 4))()
    if query(data, ctypes.byref(size), False, socket.AF_INET, 3, 0):
        raise OSError("TCP table")
    for i in range(1, 1 + 6 * data[0], 6):
        # MIB_TCPROW_OWNER_PID: state, local address/port, remote address/port, PID.
        if data[i + 1] in (0, 0x0100007F) and data[i + 2] & 0xffff == socket.htons(port):
            return data[i + 5]
    return None


def _window(key: dict, pid: int) -> str:
    port = key["port"]
    import http.client
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
    try:
        conn.request("GET", "/json/version")
        response = conn.getresponse()
        if response.status != 200:
            return "other"
        info = json.loads(response.read(LIMIT))
        if not info["webSocketDebuggerUrl"].startswith(f"ws://127.0.0.1:{port}/devtools/browser/"):
            return "other"
    finally:
        conn.close()
    import pythoncom
    pythoncom.CoInitialize()
    try:
        matches = _profile_pids(key["profile"], _chrome_procs(pid))
        return "ours" if pid in matches and _listener(port) == pid else "other"
    finally:
        pythoncom.CoUninitialize()


def _logged_in(key: dict) -> bool:
    import login_state
    with login_state.sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{key['port']}", timeout=1500)
        return any(login_state.page_logged_in(page) for ctx in browser.contexts
                   for page in ctx.pages if page.url.startswith("http"))


class RealDeps:
    keys = staticmethod(accounts.keys)
    now = staticmethod(time.time)

    def __init__(self, *, single_request: bool = False) -> None:
        self.deadline = None if single_request else time.monotonic() + 4.1
        self._since: dict[int, float] = {}

    def _remaining(self) -> float:
        if self.deadline is None:
            import win32api
            import win32process
            created = win32process.GetProcessTimes(win32api.GetCurrentProcess())["CreationTime"]
            self.deadline = time.monotonic() + 4.6 - (time.time() - created.timestamp())
        return self.deadline - time.monotonic()

    def lock(self, key_id: str) -> AbstractContextManager[None]:
        return account_lock(key_id, self._remaining())

    def window(self, key: dict) -> str:
        try:
            pid = _listener(key["port"])
        except OSError:
            return "other"
        if pid is None:
            return "free"
        return _bounded(lambda: _window(key, pid), min(2.5, self._remaining()), "other")

    def logged_in(self, key: dict) -> bool:
        return _bounded(lambda: _logged_in(key), self._remaining(), False)

    def progress(self, key_id: str) -> dict | None:
        try:
            record = json.loads(_path(key_id).read_text(encoding="utf-8"))
            pid, since = record["pid"], record["since"]
            if type(pid) is not int or not 0 < pid <= 0xffffffff or not math.isfinite(since):
                return None
            if record["state"] not in (*ACTIVE, "done", "failed"):
                return None
            self._since[pid] = since
            return record
        except (FileNotFoundError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
            return None

    def running(self, pid: int) -> bool:
        import win32api
        import win32event
        import win32process
        try:
            handle = win32api.OpenProcess(0x101000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
            try:
                created = win32process.GetProcessTimes(handle)["CreationTime"].timestamp()
                return (created <= self._since.get(pid, self.now())
                        and win32event.WaitForSingleObject(handle, 0) == win32event.WAIT_TIMEOUT)
            finally:
                handle.Close()
        except win32api.error:
            return False

    def spawn(self, key_id: str, restart: bool) -> None:
        proc = native_host.spawn_login(key_id, restart)
        try:
            write_progress(key_id, "starting", pid=proc.pid)
        except OSError:
            if sys.stderr:
                print("Cannot publish login progress", file=sys.stderr)


def _pipe(fd: int) -> int:
    # A windowed PyInstaller executable can inherit pipes without CRT descriptors.
    import msvcrt
    import win32api
    process = win32api.GetCurrentProcess()
    handle = win32api.DuplicateHandle(process, win32api.GetStdHandle(-10 - fd), process, 0, False, 2)
    return msvcrt.open_osfhandle(handle.Detach(), os.O_BINARY | (os.O_WRONLY if fd else os.O_RDONLY))


def main() -> None:
    try:
        if sys.stdin is None:
            with os.fdopen(_pipe(0), "rb") as stream:
                raw = stream.read(LIMIT + 1)
        else:
            raw = sys.stdin.buffer.read(LIMIT + 1)
        data = json.dumps(answer(raw, RealDeps(single_request=True)), ensure_ascii=False).encode("utf-8")
    except Exception:
        data = json.dumps(_failure("login_failed")).encode("utf-8")
    if sys.stdout is None:
        with os.fdopen(_pipe(1), "wb") as stream:
            stream.write(data + b"\n")
    else:
        sys.stdout.buffer.write(data + b"\n")
        sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
