# -*- coding: utf-8 -*-
"""사이트별 인증서와 비슷한 이름의 인증서 고르기. 가짜 값만 쓴다."""
import pytest

import accounts
import gov_login
import secret_store
from test_setup import CERTS, env, form  # noqa: F401


def _sites(**kw):
    return {"nhis": {}, "hometax": {}, "insure4": {}, **kw}


def _cn(site):
    return next(k["cfg"]["cert_cn"] for k in accounts.keys() if k["site"] == site)


def test_one_site_uses_its_own_cert_and_password(env):  # noqa: F811
    tmp, L = env
    other = CERTS[1]["cn"]
    L._setup_save(form(sites=_sites(hometax={"cert_cn": other}), secrets={"cert_pw": "main1", "site_cert_pw": {"hometax": "tax2"}}))
    assert (_cn("nhis"), _cn("insure4"), _cn("hometax")) == (CERTS[0]["cn"], CERTS[0]["cn"], other)
    assert (secret_store.get(CERTS[0]["cn"]), secret_store.get(other)) == ("main1", "tax2")
    assert "tax2" not in (tmp / "accounts.json").read_text(encoding="utf-8") + (tmp / "secrets.json").read_text(encoding="utf-8")
    view = L._setup_view()["accounts"][0]["sites"]
    assert view["hometax"]["cert_cn"] == other and view["nhis"]["cert_cn"] == ""
    # 비우면 계정 인증서로 돌아가고, 칸을 보내지 않는 옛 화면은 고른 값을 지우지 않는다
    aid = accounts.load()["accounts"][0]["id"]
    L._setup_save(form(id=aid, sites=_sites(), secrets={}))
    assert _cn("hometax") == other
    L._setup_save(form(id=aid, sites=_sites(hometax={"cert_cn": ""}), secrets={}))
    assert _cn("hometax") == CERTS[0]["cn"]


def test_site_cert_needs_password_and_must_exist(env):  # noqa: F811
    _, L = env
    with pytest.raises(ValueError, match="홈택스"):
        L._setup_save(form(sites=_sites(hometax={"cert_cn": CERTS[1]["cn"]})))
    with pytest.raises(ValueError, match="홈택스"):
        L._setup_save(form(sites=_sites(hometax={"cert_cn": "없는 인증서"}), secrets={"cert_pw": "a", "site_cert_pw": {"hometax": "b"}}))
    assert accounts.load()["accounts"] == []


A, B = "가상법인 달별빛 인천(WI)0001", "가상법인 달별빛 인천(Wi)0002"


@pytest.fixture(scope="module")
def page():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(channel="chrome", headless=True)
        yield b.new_page()
        b.close()


@pytest.mark.parametrize("rows, want", [
    ([f"<td>{A}</td>", f"<td>{B}</td>"], 1),
    ([f"<td>{B}9</td>", f"<td>{B}</td>"], 1),                       # 이 이름으로 시작하는 더 긴 이름
    ([f"<td>{B} 2</td>", f"<td>{B}</td>"], 1),
    ([f"<td>{B} 2</td>"], None),
    ([f"<td>{A}</td>"], None),                                      # 비슷한 다른 인증서만 있다
    (["<td>다른 이름</td>"], None),
    (["<td>가상법인 달별빛 인...</td>"], 0),                          # 잘린 이름 하나
    ([f"<td title='{A}'>가상법인 달별빛 인...</td>"], None),          # 잘렸지만 전체 이름이 다르다
    ([f"<td title='{A}'>가상법인 달별빛 인…</td>", f"<td title='{B}'>가상법인 달별빛 인…</td>"], 1),
    ([f"<td>가상법인 <span>달별빛</span> 인천(Wi)0002 [유효]</td>"], 0),  # 태그로 나뉘고 표시가 붙었다
    ([f"<td>{B} 2027-01-02</td><td>가상기관</td>"], 0),
    (["<td>가상법인 달별빛 인...</td>"] * 2, RuntimeError),
])
def test_cert_row_picks_only_this_cert(page, rows, want):
    page.set_content("<table>" + "".join(f"<tr id=r{i}>{r}</tr>" for i, r in enumerate(rows)) + "</table>")
    if want is RuntimeError:
        with pytest.raises(RuntimeError, match="비슷한"):
            gov_login._cert_row(page.locator("tr"), B)
        return
    row = gov_login._cert_row(page.locator("tr"), B)
    assert (row and row.get_attribute("id")) == (None if want is None else f"r{want}")


def test_same_cert_has_one_password(env):  # noqa: F811
    _, L = env
    other = CERTS[1]["cn"]
    two = _sites(nhis={"cert_cn": other}, hometax={"cert_cn": other})
    with pytest.raises(ValueError, match="서로 다른 비밀번호"):
        L._setup_save(form(sites=two, secrets={"cert_pw": "m", "site_cert_pw": {"nhis": "x", "hometax": "y"}}))
    assert not secret_store.has(other)
    L._setup_save(form(sites=two, secrets={"cert_pw": "m", "site_cert_pw": {"hometax": "y"}}))  # 어느 칸에 넣어도 된다
    assert secret_store.get(other) == "y"


def test_missing_usb_keeps_site_cert_and_explicit_default(env, monkeypatch):  # noqa: F811
    _, L = env
    main, other = CERTS[0]["cn"], CERTS[1]["cn"]
    L._setup_save(form(sites=_sites(hometax={"cert_cn": other}, nhis={"cert_cn": main}),
                       secrets={"cert_pw": "m", "site_cert_pw": {"hometax": "y"}}))
    acct = accounts.load()["accounts"][0]
    assert acct["sites"]["nhis"]["cert_cn"] == main  # 계정 인증서와 같아도 고른 것은 남는다
    monkeypatch.setattr(L.list_certs, "certs", lambda *a, **k: CERTS[:1])
    L._setup_save(form(id=acct["id"], sites=_sites(hometax={"cert_cn": other}), secrets={}))
    assert _cn("hometax") == other


def test_new_key_does_not_take_an_old_implicit_port(env):  # noqa: F811
    accounts.save({"accounts": [{"id": "old", "label": "옛", "cert_cn": CERTS[0]["cn"], "sites": {"comwel": {}, "nhis": {}}}]})
    old = {k["id"]: k["port"] for k in accounts.keys()}
    _, L = env
    L._setup_save(form(sites=_sites(), secrets={"cert_pw": "m"}))
    ports = {k["id"]: k["port"] for k in accounts.keys()}
    assert len(set(ports.values())) == len(ports) and {k: ports[k] for k in old} == old


def test_password_is_removed_from_errors():
    pw = 'pa"s\\w'
    for shown in (pw, repr(pw), __import__("json").dumps(pw)):
        assert "s" not in gov_login._hide(shown, pw)
    assert gov_login._hide("그대로", None) == "그대로"


def test_plain_chrome_never_joins_a_window_it_did_not_open(monkeypatch):
    monkeypatch.setattr(gov_login, "_port_alive", lambda _p: True)
    monkeypatch.setattr(__import__("subprocess"), "Popen", lambda *a, **k: pytest.fail("크롬을 띄우면 안 된다"))
    with pytest.raises(SystemExit, match="포트"):
        gov_login._open_plain(None, "x", "9", "hometax")


def test_profile_path_with_space():
    p = r"C:\가상 폴더\p1"
    for cmd in (f'chrome.exe "--user-data-dir={p}" --x', f'chrome.exe --user-data-dir="{p}" --x'):
        assert gov_login._profile_pids(p, [(7, cmd)]) == [7]


def test_new_site_does_not_move_default_ports():
    assert [s[0] for s in accounts.SITES][-1] == "insure4" and set(gov_login.SITES) == {s[0] for s in accounts.SITES}
