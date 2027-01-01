# -*- coding: utf-8 -*-
"""런처 설정 화면 — accounts.json 반영·비밀값 저장(가짜 DPAPI, 임시 폴더). 실제 설정·암호 파일은 건드리지 않는다."""
import base64
import io
import json
import os
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, Mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import accounts  # noqa: E402
import list_certs  # noqa: E402
import secret_store  # noqa: E402

CERTS = [{"cn": "우리사무소()0001", "issuer": "yessign", "not_after": "2027-01-01", "dir": "x"},
         {"cn": "홍길동()0002", "issuer": "KICA", "not_after": "2027-02-01", "dir": "y"}]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Path, ModuleType]]:
    monkeypatch.setattr(accounts, "HOME", str(tmp_path))
    monkeypatch.setattr(accounts, "PATH", str(tmp_path / "accounts.json"))
    monkeypatch.setattr(secret_store, "HOME", str(tmp_path))
    from test_vault import FakeChip, FakeHello
    monkeypatch.setattr(secret_store, "CHIP", FakeChip(tmp_path / "chip"))
    monkeypatch.setattr(secret_store, "HELLO", FakeHello(secret_store.HelloCancelled))
    monkeypatch.setattr(secret_store, "_key", None)
    monkeypatch.setattr(secret_store, "USED", set())
    monkeypatch.setattr(list_certs, "SETTINGS", str(tmp_path / "settings.json"))
    monkeypatch.setattr(list_certs, "_OLD", str(tmp_path / "none.json"))
    monkeypatch.setattr(list_certs, "certs", lambda: CERTS)
    # 가짜 DPAPI — 평문이 파일에 그대로 남지 않는지만 본다
    monkeypatch.setattr(secret_store.win32crypt, "CryptProtectData", lambda b, *a: b"ENC" + b[::-1])
    monkeypatch.setattr(secret_store.win32crypt, "CryptUnprotectData", lambda b, *a: ("", b[3:][::-1]))
    import launcher
    monkeypatch.setattr(launcher, "OUT", str(tmp_path))
    monkeypatch.setattr(launcher, "_closing", threading.Event())
    launcher._reload()
    yield tmp_path, launcher
    launcher._forget()


def form(**kw):
    f = {"id": None, "label": "우리 사무소", "cert_cn": CERTS[0]["cn"],
         "sites": {"comwel": {"mode": "사무대행", "bizno": "1234567890", "account_hint": ""}, "nps": {"mng_no": "123-4567-8901"}, "nhis": {}},
         "secrets": {"cert_pw": "pw!1234", "rrn": "", "sitepw": "edi9"}}
    f.update(kw)
    return f


def test_first_account_saved_and_keys_appear(env):
    tmp, L = env
    aid = L._setup_save(form())
    acct = accounts.load()["accounts"][0]
    assert aid == "a1" and acct["label"] == "우리 사무소"
    assert acct["sites"]["comwel"]["bizno"] == "123-45-67890" and acct["sites"]["nps"]["mng_no"] == "12345678901"
    assert sorted(L.KEYS) == ["a1:comwel", "a1:nhis", "a1:nps"]
    ports = [s["port"] for s in acct["sites"].values()]
    assert len(set(ports)) == 3
    assert secret_store.get(CERTS[0]["cn"]) == "pw!1234" and secret_store.get("site:a1:nps") == "edi9"
    raw = (tmp / "vault.json").read_text(encoding="utf-8") + (tmp / "accounts.json").read_text(encoding="utf-8")
    assert "pw!1234" not in raw and "edi9" not in raw


def test_view_shows_saved_flags_not_values(env):
    _, L = env
    L._setup_save(form())
    v = L._setup_view()
    a = v["accounts"][0]
    assert a["cert_pw_saved"] and a["sites"]["nps"]["sitepw_saved"]
    assert "pw!1234" not in json.dumps(v, ensure_ascii=False)


def test_edit_keeps_port_and_secret_id(env):
    _, L = env
    data = {"accounts": [{"id": "office", "label": "사무소", "cert_cn": CERTS[0]["cn"],
                          "sites": {"nps": {"mng_no": "11111111111", "port": 9337, "profile": "p-nps", "secret_id": "nps"}}}]}
    accounts.save(data)
    secret_store.put(CERTS[0]["cn"], "old")
    L._setup_save(form(id="office", label="사무소", sites={"nps": {"mng_no": "11111111111"}},
                       secrets={"cert_pw": "", "rrn": "", "sitepw": "newpw"}))
    s = accounts.load()["accounts"][0]["sites"]["nps"]
    assert s["port"] == 9337 and s["profile"] == "p-nps" and s["secret_id"] == "nps"
    assert secret_store.get("site:nps") == "newpw" and secret_store.get(CERTS[0]["cn"]) == "old"


def test_personal_mode_rrn(env):
    _, L = env
    L._setup_save(form(sites={"comwel": {"mode": "personal", "bizno": "", "account_hint": "홍길동"}},
                       secrets={"cert_pw": "x", "rrn": "900101-1234567", "sitepw": ""}))
    s = accounts.load()["accounts"][0]["sites"]["comwel"]
    assert s["login_tab"] == "personal" and s["account_hint"] == "홍길동"
    assert secret_store.get("rrn:a1:comwel") == "9001011234567"


@pytest.mark.parametrize("bad,msg", [
    (dict(label=" "), "계정 이름"),
    (dict(cert_cn="없는인증서"), "인증서"),
    (dict(sites={}), "사이트"),
    (dict(sites={"nps": {"mng_no": "123"}}), "11자리"),
    (dict(sites={"comwel": {"mode": "사무대행", "bizno": "12"}}), "10자리"),
    (dict(secrets={"cert_pw": "", "rrn": "", "sitepw": ""}), "인증서 비밀번호"),
    (dict(sites={"comwel": {"mode": "personal"}}, secrets={"cert_pw": "x", "rrn": "123", "sitepw": ""}), "13자리"),
])
def test_validation(env, bad, msg):
    _, L = env
    with pytest.raises(ValueError, match=msg):
        L._setup_save(form(**bad))
    assert not os.path.exists(accounts.PATH) or not accounts.load()["accounts"]


def test_second_account_and_delete(env):
    _, L = env
    L._setup_save(form())
    L._setup_save(form(label="대리인1", cert_cn=CERTS[1]["cn"], sites={"nhis": {}}))
    accts = accounts.load()["accounts"]
    assert [a["id"] for a in accts] == ["a1", "a2"]
    assert accts[1]["sites"]["nhis"]["port"] not in [s["port"] for s in accts[0]["sites"].values()]
    accounts.remove("a1")
    L._reload()
    assert sorted(L.KEYS) == ["a2:nhis"] and "a1:nps" not in L.STATE


def test_add_cert_dir(env):
    tmp, _ = env
    list_certs.add_dir("E:\\NPKI")
    list_certs.add_dir("E:\\NPKI")
    assert list_certs.extra_dirs() == ["E:\\NPKI"]


def test_work24_isoa_kind_saved_and_validated(env):
    """고용24 사무대행기관 = 사무대행기관번호 10자리 필수 · 대상 사업장관리번호 11자리(선택). 화면에는 값 그대로 돌려준다(비밀값 아님)."""
    _, L = env
    L._setup_save(form(sites={"work24": {"kind": "사무대행기관", "isoa_no": "12345-67890", "bplc_no": "123-4567-8901"}}))
    sc = accounts.load()["accounts"][0]["sites"]["work24"]
    assert sc["kind"] == "사무대행기관" and sc["isoa_no"] == "1234567890" and sc["bplc_no"] == "12345678901"
    assert L._setup_view()["accounts"][0]["sites"]["work24"]["isoa_no"] == "1234567890"
    with pytest.raises(ValueError):
        accounts.upsert(form(id="a1", sites={"work24": {"kind": "사무대행기관", "isoa_no": "123"}}), [CERTS[0]["cn"]])
    accounts.upsert(form(id="a1", sites={"work24": {"kind": "일반 사업자", "isoa_no": "1234567890"}}), [CERTS[0]["cn"]])
    sc = accounts.load()["accounts"][0]["sites"]["work24"]
    assert sc["kind"] == "일반 사업자" and "isoa_no" not in sc


def test_kosha_bizno_saved_validated_and_key_ready(env):
    """산업안전포털(kosha) = 사업자등록번호 10자리 필수, 키는 로그인 구현됨(ready)으로 뜬다(261124)."""
    _, L = env
    L._setup_save(form(sites={"kosha": {"bizno": "123 45 67890"}}))
    sc = accounts.load()["accounts"][0]["sites"]["kosha"]
    assert sc["bizno"] == "123-45-67890" and "port" in sc
    assert L._setup_view()["accounts"][0]["sites"]["kosha"]["bizno"] == "123-45-67890"
    k = accounts.key("a1:kosha")
    assert k["ready"] and k["org"] == "안전보건공단"
    with pytest.raises(ValueError):
        accounts.upsert(form(id="a1", sites={"kosha": {"bizno": "12345"}}), [CERTS[0]["cn"]])


def test_kosha_login_registered():
    import gov_login
    assert gov_login.SITES["kosha"] is gov_login.login_kosha
    assert [s[0] for s in accounts.SITES][7] == "kosha"  # 끝에 붙여 기존 사이트의 기본 포트 순번을 밀지 않는다


def test_kosha_logged_in_ignores_logout_inside_popup():
    """세션 만료 안내창(.popup .alert) 안의 「로그아웃」 버튼은 로그인 표지가 아니다(261124 --dry 오판)."""
    import gov_login
    js = gov_login.KOSHA_LOGGED_JS
    assert "closest('.popup, .alert')" in js and "getBoundingClientRect" in js


def test_vault_launch_many_once_without_state_lock(env: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    tmp, launcher = env
    launcher._setup_save(form())
    api = launcher.Api()
    assert api.set_hello(True)["ok"]
    hello = secret_store.HELLO
    hello.calls.clear()
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    sign = hello.sign

    def wait(name: str, challenge: bytes) -> bytes:
        entered.set()
        assert release.wait(5)
        return sign(name, challenge)

    monkeypatch.setattr(hello, "sign", wait)
    monkeypatch.setattr(launcher, "_alive", lambda _: False)
    monkeypatch.setattr(launcher.time, "sleep", lambda _: None)
    monkeypatch.setattr(launcher, "PROCS", {})
    child = MagicMock()
    popen = Mock(return_value=child)
    monkeypatch.setattr(launcher.subprocess, "Popen", popen)
    original = launcher._launch

    def launch(k: str) -> str:
        result = original(k)
        if k == "a1:nps":
            done.set()
        return result

    monkeypatch.setattr(launcher, "_launch", launch)
    api.launch_many(["a1:nhis", "a1:nps"])
    assert entered.wait(5)
    try:
        assert launcher.LOCK.acquire(timeout=1)
        try:
            assert api.state()["keys"]
        finally:
            launcher.LOCK.release()
    finally:
        release.set()
    assert done.wait(5)
    assert len(hello.calls) == 1 and popen.call_count == 2
    line = base64.b64encode(launcher._cached)
    pipe = child.stdin.__enter__.return_value
    assert [call.args[0] for call in pipe.write.call_args_list] == [line + b"\n"] * 2
    for call in popen.call_args_list:
        assert call.args[0][-1] == "--vault-key-stdin" and call.kwargs["stdin"] == launcher.subprocess.PIPE
        assert "env" not in call.kwargs and line.decode() not in repr(call)
    assert line.decode() not in repr(api.state())
    assert all(line not in p.read_bytes() for p in tmp.glob("*.log"))


def test_vault_expiry_rotation_and_reset(env: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    tmp, launcher = env
    launcher._setup_save(form())
    api = launcher.Api()
    assert api.set_hello(True)["ok"]
    hello = secret_store.HELLO
    hello.calls.clear()
    clock = Mock(return_value=10)
    monkeypatch.setattr(launcher.time, "monotonic", clock)
    first = launcher._login_key()
    clock.return_value = 609
    assert launcher._login_key() == first and len(hello.calls) == 1
    launcher._forget(610)
    assert launcher._cached == first
    clock.return_value = 1209
    assert launcher._login_key() == first and len(hello.calls) == 2
    launcher._cached = b"x" * 32
    assert launcher._login_key() == first and len(hello.calls) == 3
    assert api.set_hello(False)["ok"] and launcher._cached is None
    accounts_before = accounts.load()
    (tmp / "vault.json").write_bytes(b"invalid")
    assert api.setup_get()["vault"]["broken"]
    assert api.reset_vault()["ok"] and accounts.load() == accounts_before
    assert not secret_store.has(CERTS[0]["cn"])


def test_vault_cancel_before_spawn_or_save(env: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    _, launcher = env
    launcher._setup_save(form())
    api = launcher.Api()
    assert api.set_hello(True)["ok"]
    secret_store.HELLO.cancel = True
    monkeypatch.setattr(launcher, "_alive", lambda _: False)
    spawn = Mock()
    monkeypatch.setattr(launcher.subprocess, "Popen", spawn)
    assert api.launch("a1:nhis") == "QA cancelled"
    spawn.assert_not_called()
    before = accounts.load()
    assert not api.setup_save(form(id="a1", label="changed"))["ok"]
    assert accounts.load() == before


@pytest.mark.parametrize("stdin", [False, True])
def test_vault_check_isolated(env: tuple, monkeypatch: pytest.MonkeyPatch, stdin: bool,
                              capsys: pytest.CaptureFixture[str]) -> None:
    import gov_login
    tmp, _ = env
    monkeypatch.setattr(secret_store.HELLO, "packages", lambda: True, raising=False)
    line = base64.b64encode(os.urandom(32))
    monkeypatch.setattr(sys, "stdin", Mock(buffer=io.BytesIO(line + b"\n")))
    assert gov_login._vault_check(stdin)
    assert not (tmp / "vault.json").exists() and not list((tmp / "chip").iterdir())
    assert not secret_store.HELLO.calls and secret_store.HOME == str(tmp)
    out = capsys.readouterr().out
    assert "roundtrip ok" in out and line.decode() not in out
