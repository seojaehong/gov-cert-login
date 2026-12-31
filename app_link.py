"""One local UTF-8 JSON request per process. See docs/app_link.md."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import http.client
import json
import math
import os
import re
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from pathlib import Path
from typing import TypeVar
from urllib.parse import urlsplit

import accounts
import native_host
from login_state import logged_in

LIMIT = 64 * 1024
ACTIVE = {"starting": 240, "waiting_user": 300}
SETTLE = 30  # 로그인 직후에는 화면이 뜨는 중이라 글자를 못 읽을 수 있다(261231 연금 실측)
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


def progress_status(record: dict, deps: RealDeps) -> str | None:
    state = record.get("state")
    if state not in ACTIVE:
        return None
    if not deps.running(record["pid"]):
        return "login_failed"
    return state if deps.now() - record["since"] <= ACTIVE[state] else "timeout"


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
    with ExitStack() as stack:
        if opening:
            try:
                stack.enter_context(deps.lock(kid))
            except TimeoutError:
                return reply("starting")
        window = deps.window(key)
        if window == "other":
            return reply("failed", reason="port_taken", window=False)
        ours = window == "ours"
        record = deps.progress(kid) or {}
        status = progress_status(record, deps)
        if status in ACTIVE:
            return reply(status)
        if opening and (not ours or req["restart"]):
            try:
                deps.spawn(kid, ours)
            except OSError:
                return reply("failed", reason="no_chrome", window=ours)
            return reply("starting")
        if ours and deps.logged_in(key):
            return reply("ready", port=key["port"])
        if ours and record.get("state") == "done" and 0 <= deps.now() - record["since"] <= SETTLE:
            return reply("starting")
        if not opening:
            if record.get("state") == "failed":
                reason = record.get("reason")
                return reply("failed", reason=reason if reason in REASONS else "login_failed", window=ours)
            if status:
                return reply("failed", reason=status, window=ours)
        return reply("signed_out" if ours else "closed")


def answer(raw: bytes, deps: RealDeps) -> dict:
    try:
        return _answer(raw, deps)
    except Exception:
        return _failure("login_failed")


def _path(key_id: str) -> Path:
    name = hashlib.sha256(key_id.encode("utf-8")).hexdigest()
    return Path(accounts.HOME) / "link" / f"{name}.json"


@contextmanager
def account_lock(key_id: str, timeout: float = 4) -> Iterator[None]:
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


def _retry_permission(call: Callable[[], T]) -> T:
    for delay in (0.02, 0.05, 0.1, 0.2):
        try:
            return call()
        except PermissionError:
            time.sleep(delay)
    return call()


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
        _retry_permission(lambda: os.replace(tmp.name, path))
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _bounded(call: Callable[[], T], seconds: float, fallback: T) -> T:
    # Bound the whole operation, including WMI and socket I/O.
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
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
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


_MAX_RESPONSE = 8 * 1024 * 1024
_FRAME = """(() => {
    const e = self === top && document.getElementById('mf_wfm_header_txt_memberName');
    let href = location.href;
    try { href = top.location.href; } catch (e) {}
    return [self.origin, href, document.body ? document.body.innerText.slice(0, 6000) : '',
            e && e.offsetParent ? e.innerText.trim() : ''];
})()"""


def _site_url(site: str, url: str) -> bool:
    parts = urlsplit(url)
    host = parts.hostname or ""
    domain = f"{site}.or.kr"
    return parts.scheme in ("http", "https") and (host == domain or host.endswith("." + domain))


def _send(writer: asyncio.StreamWriter, data: bytes, opcode: int = 1) -> None:
    mask = os.urandom(4)
    size = len(data)
    length = bytes([128 | size]) if size < 126 else b"\xfe" + size.to_bytes(2, "big")
    writer.write(bytes([128 | opcode]) + length + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))


async def _message(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> dict:
    data = bytearray()
    opcode = 1
    while True:
        a, b = await reader.readexactly(2)
        kind = a & 15
        if a & 0x70 or b & 128 or (kind >= 8 and (a < 128 or b > 125)):
            raise ValueError("Invalid WebSocket frame")
        if kind == 8:
            raise ConnectionError("WebSocket closed")
        if kind in (9, 10):
            payload = await reader.readexactly(b)
            if kind == 9:
                _send(writer, payload, 10)
            continue
        if kind != opcode:
            raise ValueError("Unexpected WebSocket opcode")
        size = b if b < 126 else int.from_bytes(await reader.readexactly(2 if b == 126 else 8), "big")
        if len(data) + size > _MAX_RESPONSE:
            raise ValueError("CDP response too large")
        data.extend(await reader.readexactly(size))
        if a & 128:
            return json.loads(data)
        opcode = 0


async def _page(port: int, site: str, target: dict, hint: str) -> bool:
    # Use only the verified loopback port, never an address supplied by a tab.
    path = f"/devtools/page/{target['id']}"
    if not re.fullmatch(r"/devtools/page/[a-zA-Z0-9-]+", path):
        return False
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        key = base64.b64encode(os.urandom(16)).decode()
        writer.write((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                      "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        status = await reader.readline()
        headers = (await reader.readuntil(b"\r\n\r\n")).split(b"\r\n")
        digest = hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        accept = next((h.partition(b":")[2].strip() for h in headers
                       if h.lower().startswith(b"sec-websocket-accept:")), None)
        if not status.startswith(b"HTTP/1.1 101 ") or accept != base64.b64encode(digest):
            return False

        _send(writer, b'{"id":1,"method":"Page.enable"}')
        _send(writer, b'{"id":2,"method":"Runtime.enable"}')
        pending: set[int] = set()
        enabled = False
        while not enabled or pending:
            msg = await _message(reader, writer)
            if msg.get("method") == "Page.javascriptDialogOpening":
                return False
            if msg.get("method") == "Runtime.executionContextCreated":
                ctx = msg["params"]["context"]
                if ctx.get("auxData", {}).get("isDefault"):
                    seq = ctx["id"] + 2
                    pending.add(seq)
                    params = dict(expression=_FRAME, contextId=ctx["id"], returnByValue=True)
                    _send(writer, json.dumps(dict(id=seq, method="Runtime.evaluate", params=params)).encode())
            elif msg.get("id") == 2:
                enabled = True
            elif msg.get("id") in pending:
                pending.remove(msg["id"])
                value = msg.get("result", {}).get("result", {}).get("value")
                if isinstance(value, list) and len(value) == 4:
                    origin, href, text, member = value
                    # The tab may have moved since /json/list, so judge each document by its own origin.
                    if (_site_url(site, origin) and logged_in(href, text)
                            and (not hint or member and re.search(hint, member))):
                        return True
        return False
    finally:
        writer.close()


async def _pages(port: int, site: str, targets: list[dict], hint: str, end: float) -> bool:
    tasks = [asyncio.create_task(_page(port, site, target, hint)) for target in targets]
    try:
        for result in asyncio.as_completed(tasks, timeout=max(0, end - time.monotonic())):
            try:
                if await result:
                    return True
            except Exception:
                continue  # A closed or unresponsive tab says nothing about the others.
        return False
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _logged_in(key: dict, end: float) -> bool:
    port, site = key["port"], key["site"]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=min(1.5, end - time.monotonic()))
    try:
        conn.request("GET", "/json/list")
        response = conn.getresponse()
        raw = response.read(_MAX_RESPONSE + 1)
        if response.status != 200 or len(raw) > _MAX_RESPONSE:
            return False
        targets = [t for t in json.loads(raw) if t.get("type") == "page" and _site_url(site, t["url"])]
    finally:
        conn.close()
    hint = key["cfg"].get("account_hint") if site == "comwel" else ""
    return bool(targets) and asyncio.run(_pages(port, site, targets, hint or "", end))


class RealDeps:
    keys = staticmethod(accounts.keys)
    now = staticmethod(time.time)

    def __init__(self, *, single_request: bool = False) -> None:
        self.deadline = None if single_request else time.monotonic() + 4.1
        self._since: dict[int, float] = {}
        self._owners: dict[int, int] = {}

    def _remaining(self) -> float:
        if self.deadline is None:
            import win32api
            import win32process
            created = win32process.GetProcessTimes(win32api.GetCurrentProcess())["CreationTime"]
            self.deadline = time.monotonic() + 13 - (time.time() - created.timestamp())
        return self.deadline - time.monotonic()

    def lock(self, key_id: str) -> AbstractContextManager[None]:
        return account_lock(key_id, min(3, self._remaining()))  # 창과 로그인 확인에 쓸 시간을 남긴다

    def window(self, key: dict) -> str:
        self._owners.pop(key["port"], None)
        try:
            pid = _listener(key["port"])
        except OSError:
            return "other"
        if pid is None:
            return "free"
        kind = _bounded(lambda: _window(key, pid), min(6, self._remaining()), "other")  # 넘기면 port_taken 이 되니 넉넉히
        if kind == "ours":
            self._owners[key["port"]] = pid
        return kind

    def logged_in(self, key: dict) -> bool:
        port = key["port"]
        pid = self._owners.get(port)
        if pid is None:
            return False
        limit = min(3.5, self._remaining())  # 멈춘 창은 여기까지만 기다린다
        end = time.monotonic() + limit
        return _bounded(lambda: _logged_in(key, end) and _listener(port) == pid, limit, False)

    def progress(self, key_id: str) -> dict | None:
        try:
            record = json.loads(_retry_permission(lambda: _path(key_id).read_text(encoding="utf-8")))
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
