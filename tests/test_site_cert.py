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
def pw():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        yield p


@pytest.fixture(scope="module")
def page(pw):
    b = pw.chromium.launch(channel="chrome", headless=True)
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
    ([f"<td>{B} 별관</td>"], None),                                  # 이 PC 의 다른 인증서
    ([f"<td>{B}-2</td>"], None),
    ([f"<td title='{B}2'>{B}</td>", f"<td>{B}</td>"], 1),            # 보이는 이름은 같지만 전체 이름이 다르다
    ([f"<td>{B} KICA</td>"], 0),
    ([f"<td>{B} 20270102</td>"], 0),
    (["<td>가상법인 달별빛 인...</td>", f"<td>{B} [유효]</td>"], 1),   # 전체 이름이 보이는 쪽이 먼저
    ([f"<td title='{B}'>가상...</td>"], 0),                          # 10글자보다 짧게 잘렸다
    ([f"<td><a aria-label='{B}9 선택됨'>가상법인…</a></td>", f"<td><a aria-label='{B} 선택됨'>가상법인…</a></td>"], 1),
    ([f"<td title='동{B}'>동가상…</td>", f"<td title='{B}'>가상…</td>"], 1),   # 앞에 글자가 붙은 다른 이름
    ([f"<td title='{B}'>가상법인 달별빛 인… (만료예정)</td>"], 0),       # 칸에 표시가 섞여도 속성의 전체 이름을 본다
    ([f"<td title='{B}'>만료예정{B}</td>", "<td>동가상법인 달별빛 인…</td>"], 0),
    ([f"<td>만료예정{B}</td>"], 0),
])
def test_cert_row_picks_only_this_cert(page, rows, want, monkeypatch):
    monkeypatch.setattr(gov_login, "certs", lambda: [{"cn": c} for c in (B, "전혀 다른 이름", *([B + " 별관"] if "별관" in str(rows) else []))])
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


def test_cut_name_shared_by_two_certs_is_not_picked(page, monkeypatch):
    monkeypatch.setattr(gov_login, "certs", lambda: [{"cn": A}, {"cn": B}])
    page.set_content("<table><tr><td>가상법인 달별빛 인...</td></tr></table>")
    assert gov_login._cert_row(page.locator("tr"), B) is None
    # 홈택스 — 칸은 잘려 있고 전체 이름은 링크에 있다
    page.set_content("<table>" + "".join(f"<tr><td><a aria-label='{c} 선택됨'>가상법인 달별빛 인...</a></td></tr>" for c in (A, B)) + "</table>")
    assert B in gov_login._cert_row(page.locator("tr"), B).evaluate("e => e.outerHTML")


@pytest.mark.parametrize("names, want", [((A, B), 1), (("동" + B, B), 1), (("(주) " + B, B), 1), ((B + "9", B), 1), ((B + "9",), 0), ((A,), None)])
def test_hometax_row_reads_the_full_name(page, names, want):
    page.set_content("<table id=dataTable><tbody>" + "".join(
        f"<tr><td><a id=a{i} aria-label='{c} 선택됨'>가상 표시… [NPKI]</a></td></tr>" for i, c in enumerate(names)) + "</tbody></table>")
    row = gov_login._hometax_row(page, B)
    assert (row and row.get_attribute("id")) == (None if want is None else f"a{want}")


def test_used_secrets_never_reach_the_log(env, capsys, monkeypatch):  # noqa: F811
    monkeypatch.setattr(secret_store, "USED", set())
    pw = 'pa"s\\w'
    secret_store.put("k", pw)
    secret_store.get("k")
    gov_login.print("알림:", pw, [pw], __import__("json").dumps(pw), flush=True)
    out = capsys.readouterr().out
    assert "w" not in out and out.startswith("알림:")


def test_agree_page_is_not_logged_in():
    from login_state import logged_in
    assert logged_in("https://www.4insure.or.kr/main.do", "로그아웃")
    assert not logged_in("https://www.4insure.or.kr/x/updateTrsmAgreYmdView.do", "로그아웃")
    assert not logged_in("https://www.4insure.or.kr/main.do", "로그인")


def test_other_fields_can_be_saved_without_the_usb(env, monkeypatch):  # noqa: F811
    _, L = env
    main, other = CERTS[0]["cn"], CERTS[1]["cn"]
    accounts.save({"accounts": [{"id": "a1", "label": "옛", "cert_cn": main, "sites": {"nhis": {}, "hometax": {"cert_cn": other}}}]})
    secret_store.put(main, "m")
    monkeypatch.setattr(L.list_certs, "certs", lambda *a, **k: [])
    L._setup_save(form(id="a1", label="새 이름", sites={"nhis": {"cert_cn": ""}, "hometax": {"cert_cn": other}}, secrets={}))
    assert accounts.load()["accounts"][0]["label"] == "새 이름" and _cn("hometax") == other
    with pytest.raises(ValueError):  # 없는 인증서로 새로 바꾸는 것은 막는다
        L._setup_save(form(id="a1", cert_cn=other, sites={"nhis": {}}, secrets={"cert_pw": "x"}))


def _ports():
    return {k["id"]: k["port"] for k in accounts.keys()}


def test_ports_do_not_move_or_collide(env):  # noqa: F811
    _, L = env
    cn = CERTS[0]["cn"]
    secret_store.put(cn, "m")
    accounts.save({"accounts": [{"id": i, "label": i, "cert_cn": cn, "sites": {"nhis": {}}} for i in "abc"]})
    before = _ports()
    L._setup_save(form(id="b", label="b", sites={"nhis": {}}, secrets={}))
    assert _ports() == before
    accounts.remove("a")
    assert _ports() == {k: v for k, v in before.items() if k != "a:nhis"}
    # 이미 겹친 번호는 그 계정을 저장할 때 풀린다
    accounts.save({"accounts": [{"id": "o", "label": "o", "cert_cn": cn, "sites": {"comwel": {}}},
                                {"id": "p", "label": "p", "cert_cn": cn, "sites": {"nhis": {"port": 9400}}}]})
    L._setup_save(form(id="o", label="o", secrets={}, sites={"comwel": {"mode": "personal"}}))
    assert len(set(_ports().values())) == 2 and _ports()["p:nhis"] == 9400


def test_plain_chrome_never_joins_a_window_it_did_not_open(monkeypatch):
    monkeypatch.setattr(gov_login, "_port_alive", lambda _p: True)
    monkeypatch.setattr(__import__("subprocess"), "Popen", lambda *a, **k: pytest.fail("크롬을 띄우면 안 된다"))
    with pytest.raises(SystemExit, match="포트"):
        gov_login._open_plain(None, "x", "9", "hometax")


def test_plain_chrome_leaves_a_stranger_alone(pw, monkeypatch, tmp_path):
    """띄운 직후 다른 크롬이 같은 포트에서 답하면 그 창을 닫지 않고, 띄운 것만 정리한다."""
    import socket
    import subprocess
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = str(s.getsockname()[1])
    exe, real, mine = gov_login._chrome_path(), subprocess.Popen, []

    def spawn(args, **kw):  # 우리 창은 다른 포트로 떠 있고, 이 포트에는 남의 창이 답한다
        mine.append(real([exe, "--headless=new", "--user-data-dir=" + str(tmp_path / "mine"), "about:blank"]))
        return mine[0]
    other = real([exe, "--headless=new", "--user-data-dir=" + str(tmp_path / "other"), "--remote-debugging-port=" + port, "about:blank"])
    try:
        alive = gov_login._port_alive
        for _ in range(40):
            if alive(port):
                break
            gov_login.time.sleep(0.5)
        first = iter([False])
        monkeypatch.setattr(gov_login, "_port_alive", lambda p: next(first, None) is None and alive(p))
        monkeypatch.setattr(subprocess, "Popen", lambda a, **k: spawn(a) if a[0] == exe else real(a, **k))
        with pytest.raises(RuntimeError, match="다른 크롬"):
            gov_login._open_plain(pw, str(tmp_path / "mine"), port, "hometax")
        mine[0].wait(40)
        assert other.poll() is None and alive(port)
    finally:
        monkeypatch.undo()
        subprocess.run(["taskkill", "/PID", str(other.pid), "/T", "/F"], capture_output=True)


def test_profile_path_with_space():
    p = r"C:\가상 폴더\p1"
    for cmd in (f'chrome.exe "--user-data-dir={p}" --x', f'chrome.exe --user-data-dir="{p}" --x'):
        assert gov_login._profile_pids(p, [(7, cmd)]) == [7]


def test_new_site_does_not_move_default_ports():
    assert [s[0] for s in accounts.SITES][-1] == "insure4" and set(gov_login.SITES) == {s[0] for s in accounts.SITES}
