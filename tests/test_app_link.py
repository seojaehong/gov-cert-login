"""Black-box acceptance tests for docs/app_link.md."""

from __future__ import annotations

import json
import sys
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import TypedDict

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app_link


class Key(TypedDict):
    id: str
    site: str
    acct_label: str
    port: int
    ready: bool
    cfg: dict[str, str]


Message = dict[str, object]
SITES = {"nps": "01234567891", "comwel": "01234567897", "nhis": "01234567"}
OPEN = dict(v=1, do="open", insurer="nps", site=SITES["nps"], account=None, restart=False)
STATE = dict(v=1, do="state", account="a1:nps")
LIMIT = 64 * 1024
NOW = 10000.0
PID = 4321


def key(name: str = "a1", insurer: str = "nps", port: int = 9400, *,
        number: str = "", ready: bool = True) -> Key:
    cfg = {"password": "private-password", "cert_name": "private-certificate"}
    if insurer == "nps":
        cfg["mng_no"] = number
    elif insurer == "comwel":
        cfg["bizno"] = number
    return Key(id=f"{name}:{insurer}", site=insurer, acct_label=f"사무소 {name}",
               port=port, ready=ready, cfg=cfg)


def encode(request: Message) -> bytes:
    return json.dumps(request, ensure_ascii=False).encode("utf-8")


def failure(reason: str) -> Message:
    return {"v": 1, "state": "failed", "reason": reason}


def public(k: Key) -> Message:
    return {"account": k["id"], "label": k["acct_label"]}


def choice(*keys: Key) -> Message:
    return {"v": 1, "state": "choose_account", "accounts": [public(k) for k in keys]}


def result(k: Key, state: str, **extra: object) -> Message:
    reply = {"v": 1, "state": state, **public(k)}
    if state == "ready":
        reply["port"] = k["port"]
    return {**reply, **extra}


class FakeDeps:
    def __init__(self, keys: list[Key], window: str = "free", logged: bool = False,
                 record: str | None = None, alive: bool = True, age: int = 0,
                 reason: str = "no_certificate") -> None:
        self.entries = keys
        self.kind = window
        self.logged = logged
        self.alive = alive
        self.records: dict[str, Message] = {}
        if record is not None:
            self.records[keys[0]["id"]] = {
                "state": record, "reason": reason if record == "failed" else None,
                "pid": PID, "since": NOW - age,
            }
        self.fail_spawn = False
        self.spawns: list[tuple[str, bool]] = []
        self.locks = {k["id"]: threading.Lock() for k in keys}
        self.owner = threading.local()
        self.lock_calls: list[str] = []
        self.probes: list[tuple[str, str | None]] = []
        self.violations: list[str] = []
        self.contender: threading.Event | None = None

    def keys(self) -> list[Key]:
        return self.entries

    @contextmanager
    def lock(self, key_id: str) -> Iterator[None]:
        self.lock_calls.append(key_id)
        if self.contender is not None and len(self.lock_calls) > 1:
            self.contender.set()
        mutex = self.locks[key_id]
        assert mutex.acquire(timeout=3), f"Lock timed out for {key_id}"
        self.owner.key_id = key_id
        try:
            yield
        finally:
            self.owner.key_id = None
            mutex.release()

    def observe(self, key_id: str) -> None:
        self.probes.append((key_id, getattr(self.owner, "key_id", None)))

    def window(self, key: Key) -> str:
        assert key in self.entries
        self.observe(key["id"])
        return self.kind

    def logged_in(self, key: Key) -> bool:
        assert key in self.entries
        self.observe(key["id"])
        if self.kind != "ours":
            self.violations.append(f"logged_in on {self.kind}")
        return self.logged

    def progress(self, key_id: str) -> Message | None:
        self.observe(key_id)
        record = self.records.get(key_id)
        return record.copy() if record else None

    def running(self, pid: int) -> bool:
        assert pid in (PID, PID + 1)
        return self.alive if pid == PID else True

    def now(self) -> float:
        return NOW

    def spawn(self, key_id: str, restart: bool) -> None:
        self.spawns.append((key_id, restart))
        if getattr(self.owner, "key_id", None) != key_id or type(restart) is not bool:
            self.violations.append(f"Invalid spawn context or flag for {key_id}")
        if self.fail_spawn:
            raise OSError("private-certificate private-password 01234567891")
        if self.contender is not None:
            # Allow the other caller to reach the lock before publishing progress.
            self.contender.wait(timeout=1)
        self.records[key_id] = dict(state="starting", reason=None, pid=PID + 1, since=NOW)


def check(reply: Message, deps: FakeDeps, *expected: Message, query: bool = False,
          spawn: tuple[str, bool] | None = None, site: str = "") -> None:
    assert not deps.violations
    assert deps.spawns == ([] if spawn is None else [spawn])
    if query:
        assert not deps.lock_calls
        assert not deps.spawns
    else:
        assert all(k == owner for k, owner in deps.probes), deps.probes
    assert isinstance(reply, dict)
    if "accounts" in reply:
        assert isinstance(reply["accounts"], list)
    # JSON preserves nested key order and distinguishes true/false from 1/0.
    wire = json.dumps(reply, ensure_ascii=False, allow_nan=False)
    for secret in [site, *(v for k in deps.entries for v in k["cfg"].values())]:
        if secret:
            assert secret not in wire
    assert wire in [json.dumps(item, ensure_ascii=False) for item in expected]


def bad(raw: bytes, *, query: bool = False) -> None:
    deps = FakeDeps([key(), key("a1", "nhis", 9401)])
    check(app_link.answer(raw, deps), deps, failure("bad_request"), query=query)


@pytest.mark.parametrize("request_data,field", [
    (data, field) for data in (OPEN, STATE) for field in data
])
def test_missing_key(request_data: Message, field: str) -> None:
    raw = encode({k: v for k, v in request_data.items() if k != field})
    bad(raw, query=request_data is STATE)


@pytest.mark.parametrize("data", [OPEN, STATE], ids=["open", "state"])
@pytest.mark.parametrize("change", [
    {"extra": 1}, {"v": True}, {"v": 1.0}, {"v": 2}, {"v": "1"},
    {"do": "login"}, {"account": 1}, {"account": False}, {"account": []},
])
def test_invalid_common_fields(data: Message, change: Message) -> None:
    bad(encode({**data, **change}), query=data is STATE)


@pytest.mark.parametrize("change", [
    {"restart": 0}, {"restart": 1}, {"restart": None}, {"restart": "false"},
    {"insurer": "other"}, {"site": 12345678901}, {"site": "0123456789x"},
    {"site": "0123456789\n"}, {"account": "a1:nhis"},
])
def test_invalid_open(change: Message) -> None:
    bad(encode({**OPEN, **change}))


@pytest.mark.parametrize("change", [{"account": None}, {"restart": False}, {"site": SITES["nps"]}])
def test_invalid_state(change: Message) -> None:
    bad(encode({**STATE, **change}), query=True)


@pytest.mark.parametrize("insurer", SITES)
@pytest.mark.parametrize("delta", [-1, 1])
def test_wrong_site_length(insurer: str, delta: int) -> None:
    bad(encode({**OPEN, "insurer": insurer, "site": "1" * (len(SITES[insurer]) + delta)}))


@pytest.mark.parametrize("raw", [
    b"", b"not JSON", b"{", b"null", encode(STATE) + encode(STATE),
    b"[" + encode(OPEN) + b"]", encode(STATE).replace(b"a1", b"a\xff1"),
    b'{"v":2,"v":3,"do":"state","account":"a1:nps"}',
])
def test_invalid_input(raw: bytes) -> None:
    bad(raw)


@pytest.mark.parametrize("size", [LIMIT - 1, LIMIT, LIMIT + 1])
@pytest.mark.parametrize("query", [True, False])
def test_byte_limit(size: int, query: bool) -> None:
    k = key("한글")
    deps = FakeDeps([k], "ours", True)
    raw = encode({**(STATE if query else OPEN), "account": k["id"]}).ljust(size)
    expected = result(k, "ready") if size <= LIMIT else failure("bad_request")
    check(app_link.answer(raw, deps), deps, expected, query=query)


@pytest.mark.parametrize("raw", [
    encode({**OPEN, "site": "０１２３４５６７８９１"}),
    b'{"v":1,"v":1,"do":"open","insurer":"nps","site":"01234567891",'
    b'"account":null,"restart":false}',
], ids=["fullwidth-digits", "duplicate-key"])
def test_fullwidth_digits_and_duplicate_keys_are_rejected(raw: bytes) -> None:
    k = key()
    deps = FakeDeps([k], "ours", True)
    check(app_link.answer(raw, deps), deps, failure("bad_request"))


@pytest.mark.parametrize("insurer", SITES)
def test_no_account_or_sole_account(insurer: str) -> None:
    other = key("foreign", "nhis" if insurer == "nps" else "nps")
    raw = encode({**OPEN, "insurer": insurer, "site": SITES[insurer]})
    deps = FakeDeps([other])
    check(app_link.answer(raw, deps), deps, failure("no_account"))
    only = key("only", insurer, 9450, number="9" * (10 if insurer == "comwel" else 11))
    deps = FakeDeps([other, only])
    check(app_link.answer(raw, deps), deps, result(only, "starting"),
          spawn=(only["id"], False), site=SITES[insurer])


@pytest.mark.parametrize("insurer,number,near", [
    ("nps", "01234567891", "01234567890"),
    ("comwel", "0123456789", "0123456788"),
])
@pytest.mark.parametrize("case", ["unique", "duplicate", "none", "explicit"])
def test_number_selection(insurer: str, number: str, near: str, case: str) -> None:
    first = key("z", insurer, number=near)
    match = key("b", insurer, 9401, number=number if case != "none" else near)
    last = key("a", insurer, 9402, number=number if case == "duplicate" else "")
    deps = FakeDeps([first, key("foreign", "nhis", 9403), match, last])
    site = SITES[insurer]
    raw = encode({**OPEN, "insurer": insurer, "site": site,
                  "account": first["id"] if case == "explicit" else None})
    reply = app_link.answer(raw, deps)
    if case in ("duplicate", "none"):
        check(reply, deps, choice(first, match, last), site=site)
    else:
        target = first if case == "explicit" else match
        check(reply, deps, result(target, "starting"), spawn=(target["id"], False), site=site)


def test_nhis_has_no_number_matching() -> None:
    first, second = key("z", "nhis"), key("a", "nhis", 9401)
    second["cfg"].update(mng_no=SITES["nhis"], bizno=SITES["nhis"])
    deps = FakeDeps([first, second])
    raw = encode({**OPEN, "insurer": "nhis", "site": SITES["nhis"]})
    check(app_link.answer(raw, deps), deps, choice(first, second), site=SITES["nhis"])


@pytest.mark.parametrize("query", [True, False])
def test_unknown_account(query: bool) -> None:
    deps = FakeDeps([key()])
    raw = encode({**(STATE if query else OPEN), "account": "absent:nps"})
    check(app_link.answer(raw, deps), deps, failure("unknown_account"), query=query)


def test_unsupported_launcher_account() -> None:
    outside = key("a1", "other")
    deps = FakeDeps([outside, key("a1", port=9401)], "ours", True)
    raw = encode({**STATE, "account": outside["id"]})
    check(app_link.answer(raw, deps), deps, failure("unknown_account"), query=True)


@pytest.mark.parametrize("query", [True, False])
def test_not_ready_account_never_selects_a_substitute(query: bool) -> None:
    k = key(ready=False)
    deps = FakeDeps([key("another", port=9401), k], "ours", True)
    raw = encode({**(STATE if query else OPEN), "account": k["id"]})
    check(app_link.answer(raw, deps), deps, failure("unknown_account"), query=query)


def test_not_ready_in_auto_selection_preserves_order_and_ready_candidates() -> None:
    first = key("z")
    inactive = key("b", port=9401, ready=False)
    last = key("a", port=9402)
    deps = FakeDeps([first, inactive, last])
    reply = app_link.answer(encode(OPEN), deps)
    check(reply, deps, choice(first, last))


@pytest.mark.parametrize("window", ["free", "ours", "other"])
@pytest.mark.parametrize("record", [None, "starting", "waiting_user", "done", "failed"])
@pytest.mark.parametrize("alive", [False, True], ids=["dead", "alive"])
@pytest.mark.parametrize("age", [240, 241, 300, 301])
@pytest.mark.parametrize("logged", [False, True], ids=["out", "in"])
@pytest.mark.parametrize("restart", [None, False, True], ids=["state", "open", "restart"])
def test_state_and_open_tables(window: str, record: str | None, alive: bool,
                               age: int, logged: bool, restart: bool | None) -> None:
    k = key(number="98765432109")
    deps = FakeDeps([k], window, logged, record, alive, age)
    ours = window == "ours"
    active = alive and (
        (record == "starting" and age <= 240)
        or (record == "waiting_user" and age <= 300)
    )
    spawn = None
    if window == "other":
        expected = result(k, "failed", reason="port_taken", window=False)
    elif active:
        assert record is not None
        expected = result(k, record)
    elif restart is not None:
        if ours and not restart:
            expected = result(k, "ready" if logged else "signed_out")
        else:
            expected = result(k, "starting")
            spawn = (k["id"], ours)
    elif ours and logged:
        expected = result(k, "ready")
    elif record == "failed":
        expected = result(k, "failed", reason="no_certificate", window=ours)
    elif record in ("starting", "waiting_user"):
        reason = "timeout" if alive else "login_failed"
        expected = result(k, "failed", reason=reason, window=ours)
    else:
        expected = result(k, "signed_out" if ours else "closed")

    data = STATE if restart is None else {**OPEN, "account": k["id"], "restart": restart}
    reply = app_link.answer(encode(data), deps)
    check(reply, deps, expected, query=restart is None, spawn=spawn, site=SITES["nps"])


@pytest.mark.parametrize("window", ["free", "ours"])
@pytest.mark.parametrize("reason", [
    "no_password", "no_certificate", "no_chrome", "port_taken", "login_failed", "timeout",
])
def test_state_preserves_failure_reason(window: str, reason: str) -> None:
    k = key()
    deps = FakeDeps([k], window, record="failed", reason=reason)
    expected = result(k, "failed", reason=reason, window=window == "ours")
    check(app_link.answer(encode(STATE), deps), deps, expected, query=True)


@pytest.mark.parametrize("window,restart", [("free", False), ("free", True), ("ours", True)])
def test_spawn_oserror(window: str, restart: bool) -> None:
    k = key(number="98765432109")
    deps = FakeDeps([k], window, logged=True)
    deps.fail_spawn = True
    reply = app_link.answer(encode({**OPEN, "restart": restart}), deps)
    expected = result(k, "failed", reason="no_chrome", window=window == "ours")
    check(reply, deps, expected, spawn=(k["id"], window == "ours"), site=SITES["nps"])


@pytest.mark.parametrize("window,restart", [("free", False), ("free", True), ("ours", True)])
def test_two_simultaneous_opens_spawn_once(window: str, restart: bool) -> None:
    k = key()
    deps = FakeDeps([k], window, logged=True)
    deps.contender = threading.Event()
    start = threading.Barrier(2, timeout=3)

    def call(account: str | None) -> Message:
        raw = encode({**OPEN, "restart": restart, "account": account})
        start.wait()
        return app_link.answer(raw, deps)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(call, account) for account in (None, k["id"])]
        replies = [future.result(timeout=5) for future in futures]
    for reply in replies:
        check(reply, deps, result(k, "starting"), spawn=(k["id"], window == "ours"))


def test_busy_lock_reports_starting_without_spawn() -> None:
    k = key()
    deps = FakeDeps([k])

    @contextmanager
    def busy(key_id: str) -> Iterator[None]:
        raise TimeoutError(key_id)
        yield

    deps.lock = busy
    check(app_link.answer(encode(OPEN), deps), deps, result(k, "starting"))


@pytest.mark.parametrize("window", ["free", "ours"])
@pytest.mark.parametrize("age", [0, 30, 31])
@pytest.mark.parametrize("logged", [False, True])
@pytest.mark.parametrize("query", [False, True])
def test_page_settling_after_login(window: str, age: int, logged: bool, query: bool) -> None:
    k = key()
    deps = FakeDeps([k], window, logged, "done", age=age)
    reply = app_link.answer(encode(STATE if query else OPEN), deps)
    if window == "free":
        expected = result(k, "closed" if query else "starting")
        check(reply, deps, expected, query=query, spawn=None if query else (k["id"], False))
    else:
        state = "ready" if logged else "starting" if age <= 30 else "signed_out"
        check(reply, deps, result(k, state), query=query)
