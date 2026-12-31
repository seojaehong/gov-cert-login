# -*- coding: utf-8 -*-
"""사이트별 인증서와 비슷한 이름의 인증서 고르기. 가짜 값만 쓴다."""
import re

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


class Rows:
    def __init__(self, html):
        self.html = html

    def filter(self, has_text):
        return Rows([h for h in self.html if has_text in h])

    def count(self):
        return len(self.html)

    def nth(self, i):
        return Rows([self.html[i]])

    first = property(lambda self: self.nth(0))

    def evaluate(self, _js):
        return self.html[0]

    def inner_text(self):
        return re.sub(r"<[^>]+>", "\t", self.html[0])


def test_similar_names_pick_the_exact_cert():
    a, b = "가상법인 달별빛 인천(WI)0001", "가상법인 달별빛 인천(Wi)0002"
    assert gov_login._cert_row(Rows([f"<tr>{a}</tr>", f"<tr>{b}</tr>"]), b).html == [f"<tr>{b}</tr>"]
    assert gov_login._cert_row(Rows(["<tr>가상법인 달별빛 인...</tr>"]), b).html == ["<tr>가상법인 달별빛 인...</tr>"]
    # 비슷한 이름의 다른 인증서만 있으면 그것을 고르지 않는다
    assert gov_login._cert_row(Rows([f"<tr>{a}</tr>"]), b) is None
    assert gov_login._cert_row(Rows(["<tr>다른 이름</tr>"]), b) is None
    with pytest.raises(RuntimeError, match="비슷한"):
        gov_login._cert_row(Rows(["<tr>가상법인 달별빛 인...</tr>"] * 2), b)


def test_new_site_does_not_move_default_ports():
    assert [s[0] for s in accounts.SITES][-1] == "insure4" and set(gov_login.SITES) == {s[0] for s in accounts.SITES}
