"""공단 사이트 공동인증서 자동 로그인 (1단계: 근로복지공단 토탈서비스).

비밀번호는 이 PC·이 윈도우 계정에서만 풀리게(DPAPI) 암호화해 저장한다.
화면·로그·파일 어디에도 평문으로 남기지 않는다.

  python gov_login.py certs                 # PC 인증서 목록(번호)
  python gov_login.py store <인증서번호>     # 비밀번호 1회 등록(입력 숨김)
  python gov_login.py login comwel [--cert N] [--keep]
        → 로그인 성공 시 브라우저를 열어 둔 채 대기(--keep) 또는 세션 저장 후 종료
"""
import argparse
import base64
import builtins
import ctypes
import getpass
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

import pywintypes
import accounts
import app_link
from app_link import _chrome_procs, _profile_pids
import login_state
import logkeep
import secret_store
from list_certs import certs, files_of
from version import __version__

if sys.stdout:  # 설치본(창 없는 exe)에서 출력처가 없을 수 있다
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
if sys.stderr:
    sys.stderr.reconfigure(encoding="utf-8")


def _logs():
    os.makedirs(accounts.LOGS, exist_ok=True)
    return accounts.LOGS



# ── 비밀번호 저장소 (DPAPI, secret_store.py) ──────────────────────────
def store(cert_idx):
    cs = certs()
    c = cs[cert_idx]
    print(f"인증서: {c['cn']} (만료 {c['not_after']})")
    if sys.stdin.isatty():
        p1 = getpass.getpass("인증서 비밀번호: ")
        p2 = getpass.getpass("한 번 더: ")
    else:  # 터미널 입력이 없는 곳(Claude Code `!` 등) → 별표로 가리는 작은 창
        import tkinter as tk
        from tkinter import simpledialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        p1 = simpledialog.askstring("gov-cert-login", f"{c['cn']}\n인증서 비밀번호", show="*", parent=root) or ""
        p2 = simpledialog.askstring("gov-cert-login", "한 번 더", show="*", parent=root) or ""
        root.destroy()
    if not p1 or p1 != p2:
        sys.exit("두 입력이 다릅니다. 저장하지 않았습니다.")
    secret_store.put(c["cn"], p1)
    print("저장했습니다(이 PC 계정에서만 풀립니다).")


def store_rrn(site):
    """개인 탭 로그인용 주민등록번호를 DPAPI 로 저장한다. 사용자가 PowerShell 에서 직접 실행한다."""
    import getpass as _gp
    p1 = "".join(ch for ch in _gp.getpass(f"[{site}] 주민등록번호(13자리, 화면에 안 보임): ") if ch.isdigit())
    p2 = "".join(ch for ch in _gp.getpass("한 번 더: ") if ch.isdigit())
    if len(p1) != 13 or p1 != p2:
        sys.exit("13자리가 아니거나 두 입력이 다릅니다. 저장하지 않았습니다.")
    secret_store.put("rrn:" + site, p1)
    print("저장했습니다(이 PC 계정에서만 풀립니다).")


def store_sitepw(site):
    """국민연금 EDI 「사업장 비밀번호」(인증서 비밀번호와 별개)를 DPAPI 로 저장. 사용자가 PowerShell 에서 직접 실행."""
    import getpass as _gp
    p1 = _gp.getpass(f"[{site}] EDI 사업장 비밀번호(화면에 안 보임): ")
    p2 = _gp.getpass("한 번 더: ")
    if not p1 or p1 != p2:
        sys.exit("두 입력이 다릅니다. 저장하지 않았습니다.")
    secret_store.put("site:" + site, p1)
    print("저장했습니다(이 PC 계정에서만 풀립니다).")


def _sitepw(site):
    return secret_store.get("site:" + str(site))


def _rrn(site):
    return secret_store.get("rrn:" + str(site))


def _secret(cn):
    v = secret_store.get(cn)
    if v is None:
        sys.exit(f"인증서 비밀번호가 등록되지 않았습니다 — 런처의 「설정」에서 입력하세요  ({cn})")
    return v


# ── 사이트별 로그인 ──────────────────────────────────────────────────


def _pick_cert(site_cfg, idx):
    cs = certs()
    if idx is not None:
        return cs[idx]
    want = site_cfg.get("cert_cn")
    for c in cs:
        if want and c["cn"] == want:
            return c
    sys.exit(f"config.json 의 cert_cn 과 맞는 인증서가 없습니다. --cert 번호로 지정하세요. 목록: python gov_login.py certs")


DROP_JS = r"""
(items) => {
  const dt = new DataTransfer();
  for (const it of items) {
    const bin = Uint8Array.from(atob(it.b64), c => c.charCodeAt(0));
    dt.items.add(new File([bin], it.name, {type: 'application/octet-stream'}));
  }
  // certselect.js setPFXDragAndDrop: dragenter 는 부모, drop 은 #xwup_drag_zone 이 받는다(261103 소스 확인)
  const zone = document.querySelector('#xwup_drag_zone');
  if (!zone) return ['no #xwup_drag_zone'];
  const ev = t => new DragEvent(t, {bubbles: true, cancelable: true, dataTransfer: dt});
  zone.parentNode.parentNode.dispatchEvent(ev('dragenter'));
  zone.dispatchEvent(ev('dragover'));
  zone.dispatchEvent(ev('drop'));
  return ['#xwup_drag_zone'];
}
"""


def _type_pw(page, sel, pw, fr=None):
    """AnySign 암호칸은 fill(값만 대입)을 무시해 「인증서 암호를 입력하십시오」가 난다(261103 실측 3회) → 키 입력으로 넣는다.
    fr = 인증서 창이 iframe 안에 있을 때(국민연금 KSBiz). 키 입력은 페이지 키보드로 보낸다."""
    t = fr or page
    try:
        t.click(sel, timeout=5000)
    except Exception:  # noqa: BLE001 — 건보 PC 경로: 암호칸 위를 투명 층이 덮어 클릭이 막힌다(261103 실측) → 초점만 준다
        t.focus(sel)
    t.fill(sel, "")
    page.keyboard.type(pw, delay=40)
    time.sleep(0.5)


def _click_ok(page):
    """xwup 확인 버튼 — 투명 층에 막히면 MouseEvent 로 직접 누른다."""
    try:
        page.click("#xwup_OkButton", timeout=5000)
    except Exception:  # noqa: BLE001
        page.evaluate("""() => { const b = document.querySelector('#xwup_OkButton');
          ['mousedown','mouseup','click'].forEach(t => b.dispatchEvent(new MouseEvent(t, {bubbles: true, cancelable: true, view: window}))); }""")


# 행마다 적힌 이름 후보 — 보이는 칸 글자와, 잘린 이름의 전체가 들어 있곤 하는 속성
ROW_NAMES_JS = """rows => rows.map(e => [...[...e.querySelectorAll('td, th')].map(x => x.innerText), e.innerText,
  ...[e, ...e.querySelectorAll('*')].flatMap(x => ['title', 'aria-label', 'alt'].map(a => x.getAttribute(a)))].filter(Boolean))"""


def _name_rank(texts, cn, others):
    """행의 글자들이 이 CN 인가 — 3 이름만 똑같이 적혔다 / 2 이름 뒤에 표시가 붙었다 / 1 잘렸지만 보이는 만큼은 같다 / 0 아니다.
    others = 이 PC 의 다른 인증서 이름. 다른 이름이 한 군데라도 적혀 있으면 아니다."""
    def tight(s):
        return re.sub(r"\s+", "", s)
    want, head, others = tight(cn), tight(cn[:10]), [tight(o) for o in others]
    longer = [o for o in others if want in o and o != want]
    whole = re.compile(r"\s*".join(map(re.escape, want)))
    rank, differs = 0, False
    for text in texts:
        for line in re.split(r"[\t\r\n]+", text):
            s = tight(line)
            m = whole.search(line)
            if s == want:
                rank = 3
            elif m:
                # 글자가 바로 이어지거나(…0001 → …00012, …0001-2) 짧은 번호가 붙으면 더 긴 다른 이름이다
                if any(o in s for o in longer) or re.match(r"[-_]?\w|\s+\d{1,3}(?!\d|[-./])", line[m.end():]):
                    return 0
                rank = max(rank, 1 if line[:m.start()].strip() else 2)  # 앞에 글자가 붙었으면 표시인지 다른 이름인지 모른다
            elif head in s:
                seen = s[s.index(head):].rstrip(".…")
                if not want.startswith(seen):
                    differs = True
                elif not any(o.startswith(seen) for o in others if o != want):  # 보이는 만큼으로 다른 인증서와 갈린다
                    rank = max(rank, 1)
    return 0 if differs and rank < 2 else rank  # 전체 이름이 적혀 있으면 칸에 섞인 다른 표시는 보지 않는다


def _cert_row(rows, cn):
    """인증서 창 목록에서 이 인증서의 행(없으면 None). 한 사무소에 이름 앞부분이 같은 인증서가 여럿이면 앞 10글자로는 갈리지 않는다
    (261231 — 「○○ 인천(WI)…」과 「○○ 인천(Wi)…」). 이름이 가장 분명한 행을 고르고, 잘린 이름만 여럿이면 엉뚱한 인증서를 고르지 않고 멈춘다."""
    others = [c["cn"] for c in certs()]
    ranks = [_name_rank(texts, cn, others) for texts in rows.evaluate_all(ROW_NAMES_JS)]
    best = max(ranks, default=0)
    if not best:
        return None
    if best == 1 and ranks.count(1) > 1:
        raise RuntimeError(f"이름이 비슷한 인증서가 {ranks.count(1)}개라 고르지 못했습니다. 인증서 창에서 직접 골라 주세요.")
    return rows.nth(ranks.index(best))


def _fill_xwup(page, cert, pw):
    """AnySign 웹 인증서 창(xwup).

    ① 브라우저 저장소 목록에 그 인증서가 있으면 → 행 선택 → 암호(#xwup_certselect_lite_input1) → 확인
    ② 없으면 → signCert.der+signPri.key 를 #xwup_drag_zone 에 끌어놓기 → 뜨는 암호창
       (#xwup_inputpasswd_tek_input1, 「브라우저에 저장」 기본 체크) 에 암호 → #xwup_ok.
       이때 브라우저 저장소에 저장되므로 다음부터는 ① 로 간다.
    """
    try:
        page.wait_for_selector("#xwup_OkButton", state="visible", timeout=45000)
    except Exception:
        page.screenshot(path=os.path.join(_logs(), "xwup_fail.png"))
        raise
    time.sleep(2)
    row = _cert_row(page.locator("#xwup_cert_table tbody tr"), cert["cn"])
    if row:
        row.click()
        if pw is None:
            print("[dry] 브라우저 저장소에 인증서 있음 → 목록 선택 경로")
            return
        # 암호칸은 경로마다 다르다 — 브라우저 저장소=lite, PC(AnySign4PC 하드디스크)=tek(261103 건보 실측). 보이는 칸을 쓴다
        sel = page.evaluate("""() => { const e = [...document.querySelectorAll('input.xwup-pw-box[type=password]')]
          .find(x => x.getBoundingClientRect().width > 0); return e ? '#' + e.id : '#xwup_certselect_lite_input1'; }""")
        if _keypad_only(page, sel):
            _wait_user_keypad(page)
            return
        _type_pw(page, sel, pw)
        _click_ok(page)
        return
    _drop_and_pw(page, cert, pw)


def _keypad_only(page, sel):
    """건보 EDI 는 암호칸이 readonly·disabled 인 보안 키패드 전용이다(261103 실측) — 자동 입력하지 않는다."""
    return page.evaluate("s => { const e = document.querySelector(s); return !!e && (e.readOnly || e.disabled); }", sel)


class _Progress:
    def __init__(self, target: str | None) -> None:
        self.target = target
        self.reason = "login_failed"
        self.finished = False

    def mark(self, state: str, *, first: bool = False) -> None:
        if not self.target or self.finished:
            return
        try:
            with app_link.account_lock(self.target, timeout=15):
                deps = app_link.RealDeps()
                record = deps.progress(self.target) or {}
                # 가상환경의 python.exe 는 진짜 파이썬을 자식으로 띄워, 띄운 쪽이 적은 pid 가 우리 부모다
                handed = first and record.get("state") == "starting" and record.get("pid") == os.getppid()
                if record.get("pid") != os.getpid() and not handed:
                    if not first:
                        return
                    if app_link.progress_status(record, deps) in app_link.ACTIVE:
                        self.target = None
                        raise SystemExit("이미 로그인하는 중입니다")
                app_link.write_progress(self.target, state, self.reason if state == "failed" else None)
                self.finished = state in ("done", "failed")
        except Exception:
            if first:
                self.target = None
            print("Cannot write login progress", file=sys.stderr)


_progress: ContextVar[_Progress | None] = ContextVar("progress", default=None)


@contextmanager
def _waiting_user(manual: bool = True) -> Iterator[None]:
    progress = _progress.get() if manual else None
    if progress:
        progress.mark("waiting_user")
    try:
        yield
    finally:
        if progress:
            progress.mark("starting")


def _failure_reason(reason: str) -> None:
    progress = _progress.get()
    if progress:
        progress.reason = reason


@_waiting_user()
def _wait_user_keypad(page, sec=300):
    print("▶ 보안 키패드입니다. 화면 키패드로 인증서 비밀번호를 직접 눌러 확인해 주세요(최대 5분 기다립니다).", flush=True)
    for _ in range(sec // 2):
        time.sleep(2)
        if not page.locator("#xwup_OkButton, #xwup_ok").first.is_visible():
            return
    _failure_reason("timeout")


def _drop_and_pw(page, cert, pw):
    files = files_of(cert)
    fin = page.locator("input[type=file]")
    done = False
    for i in range(fin.count()):
        try:
            fin.nth(i).set_input_files(files)
            done = True
            break
        except Exception:  # noqa: BLE001
            continue
    if not done:  # 파일 input 이 없다(261103 실측) → 끌어놓기(drop) 이벤트로 파일 전달
        payload = [{"name": os.path.basename(f), "b64": base64.b64encode(open(f, "rb").read()).decode()} for f in files]
        res = page.evaluate(DROP_JS, payload)
        done = "drop"
        print("[drop]", res)
    page.wait_for_selector("#xwup_inputpasswd_tek_input1", state="visible", timeout=15000)
    if pw is not None:
        if _keypad_only(page, "#xwup_inputpasswd_tek_input1"):
            _wait_user_keypad(page)
            return
        _type_pw(page, "#xwup_inputpasswd_tek_input1", pw)
        page.click("#xwup_ok")
        return
    if pw is None:  # 시험(--dry): 암호 입력 전까지만
        rows = page.locator("#xwup_cert_table").inner_text()
        print("[dry] 파일입력:", "input" if done else "chooser", "| 목록:", " ".join(rows.split())[:200])
        print("[dry] 보이는 암호칸·버튼:", page.evaluate(r"""() => [...document.querySelectorAll('input[type=password], [id^=xwup] button, [id^=xwup] input[type=checkbox]')]
            .filter(e => e.offsetParent !== null).map(e => e.id + ':' + (e.innerText || e.type || '').trim().slice(0, 12))"""))
        print("[dry] 암호창 요소:", page.evaluate(r"""() => {
            let d = document.getElementById('xwup_inputpasswd_tek_input1');
            for (let i = 0; i < 8 && d; i++) { d = d.parentElement; if (d.querySelectorAll('button').length) break; }
            return d ? [d.id + '.' + d.className, ...[...d.querySelectorAll('button, input')].filter(e => e.offsetParent !== null)
                .map(e => e.tagName + '#' + e.id + '.' + e.className + ':' + (e.innerText || e.value || e.type || '').trim().slice(0, 14))] : [];
        }"""))
        return
    _type_pw(page, "#xwup_certselect_lite_input1", pw)
    _click_ok(page)


def _unmodal(page):
    """로그인 직후 「보험사무대행기관 정보 확인」·공지 레이어(_modal)가 클릭을 가로챈다(261103 실측)."""
    page.evaluate("""() => {
      document.querySelectorAll('[id$=samuInfoPopup_close], .w2popup_window [id$=_close], .w2window [id$=_close]')
        .forEach(e => { if (e.offsetParent) ['mousedown','mouseup','click'].forEach(t => e.dispatchEvent(new MouseEvent(t, {bubbles: true}))); });
      const m = document.getElementById('_modal'); if (m) m.style.display = 'none';
    }""")
    time.sleep(1.5)


def _comwel_member(page):
    """헤더의 로그인 계정명(로그아웃 상태면 빈 문자열)."""
    return page.evaluate("""() => { const e = document.getElementById('mf_wfm_header_txt_memberName');
      return e && e.offsetParent ? e.innerText.trim() : ''; }""")


def login_comwel(page, site_cfg, cert, pw):
    page.goto("https://total.comwel.or.kr/", wait_until="domcontentloaded", timeout=60000)
    time.sleep(6)
    hint = site_cfg.get("account_hint")
    who = _comwel_member(page)
    if who:
        if not hint or re.search(hint, who):
            return True
        print("다른 계정으로 로그인돼 있어 로그아웃합니다:", who)
        _unmodal(page)
        page.evaluate("""() => { const a = document.getElementById('mf_wfm_header_btn_logout');
          ['mouseover','mousedown','mouseup','click'].forEach(t => a.dispatchEvent(new MouseEvent(t, {bubbles: true, cancelable: true, view: window}))); }""")
        time.sleep(6)
        page.goto("https://total.comwel.or.kr/", wait_until="domcontentloaded", timeout=60000)
        time.sleep(6)
        if _comwel_member(page):
            raise SystemExit("로그아웃이 되지 않았습니다: " + _comwel_member(page))
    _unmodal(page)
    page.evaluate("""() => { const a = document.getElementById('mf_wfm_header_btn_login');
      ['mouseover','mousedown','mouseup','click'].forEach(t => a.dispatchEvent(new MouseEvent(t, {bubbles: true, cancelable: true, view: window}))); }""")
    time.sleep(6)
    if site_cfg.get("login_tab") == "personal":
        # 개인 탭 → 사무대행 「대표자/소속직원」 → 주민번호는 사용자가 직접 입력(도구는 입력하지 않는다)
        page.click("#mf_wfm_content_tabControl1_tab_tabs1_tabHTML")
        time.sleep(2)
        page.click("label[for=mf_wfm_content_u_group_fg3_input_0]")
        page.click("label[for=mf_wfm_content_chkAgreeRgno1_input_0]")
        page.focus("#mf_wfm_content_rgno1_1")
        rrn = _rrn(site_cfg.get("_site"))
        if rrn:  # 화면에는 두 칸으로 나눠 넣으므로 조각도 기록에서 가린다
            secret_store.USED.update((rrn[:6], rrn[6:]))
        manual = not rrn
        if rrn:  # 사용자가 store-rrn 으로 저장해 둔 값(DPAPI) — 화면·로그에 찍지 않는다
            page.keyboard.type(rrn[:6], delay=40)
            page.focus("#mf_wfm_content_rgno1_2")
            page.keyboard.type(rrn[6:], delay=40)
            rrn = None
        with _waiting_user(manual):
            if manual:
                print("▶ 브라우저의 주민등록번호 칸에 직접 입력해 주세요(최대 5분 기다립니다).", flush=True)
            for _ in range(150):
                time.sleep(2)
                if len(page.input_value("#mf_wfm_content_rgno1_1")) == 6 and len(page.input_value("#mf_wfm_content_rgno1_2")) == 7:
                    break
            else:
                _failure_reason("timeout")
                raise SystemExit("주민등록번호 입력을 기다리다 시간이 지났습니다")
        time.sleep(1)
        page.locator("a.boxes").filter(has_text="[개인] 공동인증서").first.click()
        _fill_xwup(page, cert, pw)
        for _ in range(30):
            time.sleep(2)
            who = _comwel_member(page)
            if who:
                print("로그인 계정:", who)
                return not hint or bool(re.search(hint, who))
        return False
    page.click("#mf_wfm_content_tabControl1_tab_tabs2_tabHTML")          # 사업자 탭
    time.sleep(2)
    kind = {"사업장": 0, "사무대행": 1, "의료기관": 2}[site_cfg.get("kind", "사무대행")]
    page.click(f"label[for=mf_wfm_content_u_group_fg_input_{kind}]")
    a, b, c = site_cfg["bizno"].split("-")
    page.fill("#mf_wfm_content_drno1_1", a)
    page.fill("#mf_wfm_content_drno1_2", b)
    page.fill("#mf_wfm_content_drno1_3", c)
    page.locator("a.boxes").filter(has_text="[사업자] 공동인증서").first.click()
    _fill_xwup(page, cert, pw)
    if pw is None:
        time.sleep(5)
        return False
    for _ in range(30):
        time.sleep(2)
        who = _comwel_member(page)
        if who:
            print("로그인 계정:", who)
            return not hint or bool(re.search(hint, who))
    return False


def _has(fr, eid):
    try:
        return fr.evaluate("id => !!document.getElementById(id)", eid)
    except Exception:  # noqa: BLE001
        return False


def _ksbiz_frame(page, timeout=30):
    for _ in range(timeout):
        for fr in page.frames:
            if _has(fr, 'certpwd'):
                return fr
        time.sleep(1)
    page.screenshot(path=os.path.join(_logs(), "ksbiz_fail.png"))
    _failure_reason("timeout")
    sys.exit("KSBiz 인증서 창을 찾지 못했습니다: " + " ".join(f.url[-30:] + "=" + str(_has(f, "certpwd")) + "/" + str(f.is_detached()) for f in page.frames))


def _fill_ksbiz(page, fr, cert, pw):
    """라온시큐어 KSBiz 인증서 창(국민연금 EDI, 261103 실측).

    ① 브라우저 저장소 목록에 있으면 → 행 선택 → #certpwd → 확인
    ② 없으면 → 「인증서 찾기」(#searchSign) → 알림 「열기」 → 파일선택 signCert.der+signPri.key
       → 암호창 #pop_cert (「브라우저에 저장」 #save_sign 기본 체크) → 그 창의 확인
    """
    time.sleep(2)
    row = _cert_row(fr.locator("tr"), cert["cn"])
    if not row:
        fs = files_of(cert)
        fr.locator("#searchSign").click()
        time.sleep(1.5)
        with page.expect_file_chooser(timeout=10000) as fc:
            fr.get_by_text("열기", exact=True).first.click()
        fc.value.set_files(fs)
        fr.wait_for_selector("#pop_cert", state="visible", timeout=15000)
        if pw is None:
            print("[dry] 파일 넣기 → 암호창(#pop_cert)까지 확인")
            return
        _type_pw(page, "#pop_cert", pw, fr)
        fr.locator("#pop_cert").locator("xpath=ancestor::*[.//a[contains(@class,'btn_org')]][1]").locator("a.btn_org").first.click()
        time.sleep(3)
        # 저장과 함께 바로 서명·로그인되면 KSBiz 프레임이 닫혀 is_visible 이 「Frame was detached」를 던진다(261107 실측)
        try:
            if fr.is_detached() or not fr.locator("#certpwd").is_visible():
                return
        except Exception:  # noqa: BLE001
            return
        row = _cert_row(fr.locator("tr"), cert["cn"])
    if not row:
        _failure_reason("no_certificate")
        raise RuntimeError("연금 인증서 창 목록에 이 인증서가 없습니다.")  # 고르지 못한 채 암호를 넣지 않는다
    row.click()
    if pw is None:
        print("[dry] 브라우저 저장소에 인증서 있음 → 목록 선택 경로")
        return
    _type_pw(page, "#certpwd", pw, fr)
    fr.locator("#certpwd").locator("xpath=ancestor::*[.//a[contains(@class,'btn_org')]][1]").locator("a.btn_org").first.click()


def login_nps(page, site_cfg, cert, pw):
    page.goto("https://edi.nps.or.kr/", wait_until="domcontentloaded", timeout=60000)
    time.sleep(8)
    # 프로필에 로그인이 살아 있으면 로그인 칸 대신 메인(「로그아웃」·「업무사업장 선택」 창)이 뜬다 — 실패로 오판하던 자리(261128)
    if not page.locator("#txtBplcMngNo").is_visible() and "로그아웃" in page.inner_text("body")[:5000]:
        print("이미 로그인돼 있습니다(프로필 세션)")
        return True
    page.fill("#txtBplcMngNo", site_cfg["mng_no"])
    page.locator("button.managment-number-button").first.click()
    time.sleep(3)
    page.get_by_text("전체동의", exact=True).first.click()      # 로그인마다 뜨는 이용약관 동의(사용자가 매번 누르던 것)
    time.sleep(1)
    page.get_by_text("공동인증", exact=True).first.click()
    _fill_ksbiz(page, _ksbiz_frame(page), cert, pw)
    if pw is None:
        time.sleep(5)
        return False
    # 인증서 다음에 「비밀번호 확인」(EDI 사업장 비밀번호) 창이 뜬다(261103 실측, #pwdPassword)
    manual = False
    try:
        page.wait_for_selector("#pwdPassword", state="visible", timeout=20000)
        sp = _sitepw(site_cfg["_site"])  # 사업장 비밀번호는 계정마다 다르다(secret_id 별 저장)
        if sp:
            _type_pw(page, "#pwdPassword", sp)
            sp = None
            page.locator("#pwdPassword").locator("xpath=ancestor::*[.//button[normalize-space()='확인'] or .//a[normalize-space()='확인']][1]") \
                .locator("button:has-text('확인'), a:has-text('확인')").first.click()
        else:
            manual = True
    except secret_store.VaultError:
        raise
    except Exception:  # noqa: BLE001 — 창이 안 뜨는 계정이면 그냥 진행
        pass
    with _waiting_user(manual):
        if manual:
            print("▶ 사업장 비밀번호(EDI)를 화면에 직접 넣고 확인을 눌러 주세요 — 저장하려면 store-sitepw nps", flush=True)
        for _ in range(30):
            time.sleep(2)
            if "로그아웃" in page.inner_text("body")[:5000]:
                return True
        if manual:
            _failure_reason("timeout")
    return False


ANYSIGN_EXE = r"C:\Program Files (x86)\SoftForum\XecureWeb\AnySign\dll\AnySign4PC.exe"


ANYSIGN_CONF = r"C:\Program Files (x86)\SoftForum\XecureWeb\AnySign\config\AnySign.conf"
NHIS_DIRECT_PORT = 10531  # 건보 페이지가 직접 붙는 데몬 포트(사이트 mDirectPort 10530 + 1, wss)


def _anysign_port():
    """데몬이 실제로 여는 TLS 포트 — 설치 설정에서 읽는다. 못 읽으면 None."""
    try:
        with open(ANYSIGN_CONF, encoding="utf-8", errors="replace") as f:
            return int(json.load(f)["tls_listen_port"])
    except Exception:  # noqa: BLE001
        return None


def _anysign_installed_version():
    """설치된 AnySign4PC.exe 파일 버전(예 1.1.5.1). 못 읽으면 None."""
    import subprocess
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              f"(Get-Item -LiteralPath '{ANYSIGN_EXE}').VersionInfo.FileVersion"],
                             capture_output=True, text=True, timeout=20, creationflags=0x08000000).stdout.strip()
        return out or None
    except Exception:  # noqa: BLE001
        return None


def _check_anysign_version(page):
    """사이트가 요구하는 AnySign 버전과 설치본이 다르면 사이트는 설치돼 있어도 「설치가 필요」를 반복한다
    (261103 실측 — 설치본 1.1.5.0, 사이트 1.1.5.1). 다르면 실행 기록에 남긴다."""
    try:
        want = page.evaluate("() => (window.AnySign && AnySign.mAnySignVersion) || ''")
    except Exception:  # noqa: BLE001
        return
    have = _anysign_installed_version()
    if want and have and want.strip() != have.strip():
        print(f"⚠ AnySign4PC 버전이 다릅니다 — 설치 {have}, 사이트 요구 {want}. 사이트 안내대로 새로 설치하세요\n"
              f"  (트레이의 AnySign 을 끈 뒤 설치해야 덮어써집니다).")


def _anysign_listening(port):
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def _ensure_anysign(wait=30):
    """건보 PC 인증서 경로 전에 AnySign4PC 데몬을 점검한다.
    ①포트: 건보 페이지는 설치 확인 수준 1 이라 Launcher(31026)로 돌아가지 않고 데몬 직접 포트 10531 만 본다.
      다른 기관이 설치한 AnySign 이 설정을 30308·30309 로 덮어쓰면 건보는 늘 「AnySign for PC 설치가 필요」가 된다(261112 실측).
    ②기동: 데몬은 붙는 곳이 없으면 40초 뒤 꺼지고, 다시 뜰 때 포트를 여는 데 12~15초 걸린다 → 미리 띄우고 기다린다."""
    if not os.path.exists(ANYSIGN_EXE):
        return
    port = _anysign_port() or NHIS_DIRECT_PORT
    if port != NHIS_DIRECT_PORT:
        print(f"⚠ AnySign4PC 포트 설정이 {port} 입니다. 건보는 {NHIS_DIRECT_PORT} 를 찾으므로 「설치가 필요」가 뜹니다.\n"
              f"  다른 기관 사이트의 보안프로그램 설치가 설정을 바꾼 것입니다. 관리자 권한으로 {ANYSIGN_CONF} 의\n"
              f"  no_tls_listen_port 를 10530, tls_listen_port 를 10531 로 고친 뒤 AnySign4PC 를 다시 띄우세요.")
    if _anysign_listening(port):
        return
    import subprocess
    print("AnySign4PC 데몬을 띄웁니다(최대 %d초 대기)." % wait)
    subprocess.Popen([ANYSIGN_EXE], creationflags=0x00000008 | 0x00000200)  # DETACHED | NEW_PROCESS_GROUP
    for _ in range(wait * 2):
        time.sleep(0.5)
        if _anysign_listening(port):
            return
    print("AnySign4PC 데몬 포트가 열리지 않았습니다 — 그대로 진행합니다.")


def _nhis_logged_in(page):
    """건보 EDI — 로그인 뒤 화면에만 있는 글자가 어느 프레임에든 보이는가.
    로그인 직후 화면이 넘어가는 순간에는 읽기가 「Execution context was destroyed」로 깨진다(261231 — 로그인됐는데 실패로 기록)
    → 그 프레임은 건너뛰고 다음 회차에 다시 본다. 창이 닫힌 것이면 기다리지 않고 그대로 끝낸다."""
    for f in page.frames:
        try:
            text = "" if f.is_detached() else f.evaluate("() => document.body ? document.body.innerText.slice(0, 4000) : ''")
        except PlaywrightError as e:
            if page.is_closed() or "has been closed" in str(e):
                raise
            continue
        if any(k in text for k in ("로그아웃", "신규문서", "단위사업장 기호")):
            return True
    return False


def login_nhis(page, site_cfg, cert, pw):
    """건보 EDI — 「브라우저인증서 로그인」(img 두 번째, enableAnySignLite(true)) → 키보드보안 권유 confirm 취소
    → 토탈과 같은 AnySign xwup 창(261103 실측)."""
    pc = os.environ.get("GOV_NHIS_MODE", "pc") == "pc"
    if pc:
        _ensure_anysign()  # 페이지가 열릴 때 데몬을 찾으므로 goto 전에
    page.goto("https://edi.nhis.or.kr/", wait_until="domcontentloaded", timeout=60000)
    time.sleep(10)
    if pc:
        _check_anysign_version(page)
    # 새 프로필에서는 첫 클릭이 무시되는 일이 있다(261103) → 창이 뜰 때까지 최대 3회
    # 261103 — 기본은 PC 경로(AnySign4PC, img 첫 번째). 크롬 「로컬 네트워크 접근 차단」을 launch 인자로 풀어야
    # 데몬(wss://localhost:10531)에 붙는다(안 풀면 설치돼 있어도 「설치하라」만 반복). GOV_NHIS_MODE=browser 면 옛 경로.
    xw = False
    for _ in range(3):
        btn = page.locator("img[alt='공동인증서 로그인']")
        (btn.nth(0 if pc else 1) if btn.count() > 1 else page.get_by_text("브라우저인증서 로그인").first).click()
        try:
            page.wait_for_selector("#xwup_OkButton", state="visible", timeout=15000)
            xw = True
            break
        except Exception:
            if pc:
                break  # PC 경로는 브라우저 창이 아니라 별도 인증서 창이 뜬다
            time.sleep(3)
    if not xw:
        with _waiting_user():
            print("▶ PC 인증서 창이 떴으면 인증서를 고르고 암호를 입력해 주세요(최대 5분).")
            for _ in range(150):
                time.sleep(2)
                if _nhis_logged_in(page):
                    return True
            _failure_reason("timeout")
        return False
    _fill_xwup(page, cert, pw)
    if pw is None:
        time.sleep(5)
        return False
    for _ in range(30):
        time.sleep(2)
        if _nhis_logged_in(page):
            return True
    return False


HSFMS_URL = "https://id.hsfms.co.kr/login"


def login_hsfms(page, site_cfg, cert, pw):
    """효성에프엠에스(효성CMS) — 「사업자등록번호」 탭 → 사업자번호 → 로그인 → AnySign 인증서 창(261119).
    로그인되면 /login 을 벗어난다. 「아이디를 만드시겠습니까?」 확인창이 뜨면 취소해 인증서 로그인으로 간다."""
    page.goto(HSFMS_URL, wait_until="domcontentloaded", timeout=60000)
    time.sleep(3)
    if "/login" not in page.url:
        return True  # 이미 로그인돼 있다
    page.locator("a.tab-name").filter(has_text="사업자등록번호").first.click()
    time.sleep(1)
    page.fill("#bizNoInput", "".join(ch for ch in site_cfg["bizno"] if ch.isdigit()))
    if page.locator("#birthDtInput").count():
        print("▶ 생년월일 칸이 있습니다. 브라우저에서 직접 입력해 주세요.", flush=True)
    # 건보와 같은 AnySign4PC 직접 포트(10531). 이 페이지는 로딩 때가 아니라 서명 때 데몬에 붙고,
    # 데몬은 붙는 곳이 없으면 40초 뒤 꺼진다 → 버튼 누르기 직전에 깨운다(261119 실측 — 아니면 설치 페이지로 빠진다)
    _ensure_anysign()
    page.click("#bizLoginBtn")
    time.sleep(3)
    # 아이디 생성 권유 → 취소하면 인증서 창으로 간다. 인증서 창(xwup)의 취소는 누르지 않는다(261119 — 눌러서 창이 닫혔다)
    cancel = page.locator("button:visible:not([id^=xwup])").filter(has_text="취소")
    if not page.locator("#xwup_OkButton").is_visible() and cancel.count():
        cancel.first.click()
        time.sleep(2)
    _fill_xwup(page, cert, pw)
    if pw is None:
        time.sleep(5)
        return False
    # 로그인되면 효성CMS PLUS(ap.hyosungcmsplus.co.kr)가 새 탭으로 열린다 — 컨텍스트의 모든 탭을 본다(261119 실측)
    seen = []
    for _ in range(45):
        page.wait_for_timeout(2000)  # time.sleep 은 이벤트를 안 받아 page.url 이 /login 에 멈춰 보인다(261119 실측)
        for pg in page.context.pages:
            u = pg.url
            if u not in seen:
                seen.append(u)
            if "hyosungcmsplus.co.kr" in u or (u.startswith("https://id.hsfms.co.kr") and "/login" not in u and "AnySign" not in u):
                print("로그인 후 주소:", u[:80])
                return True
    print("거친 주소:", [s[:70] for s in seen])
    return False


WORK24_LOGIN = "https://www.work24.go.kr/cm/z/b/0210/openLginPage.do?loginGbn=EBM00"


def _work24_logged_in(page):
    """고용24 — 로그인되면 머리말에 「로그아웃」 버튼이 보인다. 로그인 화면에도 숨은 #btn_logout 이 있다(261122 — 글자만 보고 오판)."""
    # page.evaluate 는 쓰지 않는다 — 로그인 뒤 고용24 화면이 전역 Map 을 덮어써 evaluate 가 「refs.set is not a function」으로 깨진다(261122)
    try:
        # 로그인 화면의 #btn_logout 은 숨은 채로 늘 있고, 로그인 뒤 머리말 버튼은 id 가 없다 → 「보이는」 로그아웃 글자 버튼
        return page.locator("a:visible, button:visible").filter(has_text=re.compile(r"^\s*로그아웃\s*$")).count() > 0
    except Exception:  # noqa: BLE001 — 이동 중이면 다음 회차에 다시 본다
        return False


def login_work24(page, site_cfg, cert, pw):
    """고용24 기업회원 — 기업회원 탭(#btnArea02) → 유형(일반 사업자·사무대행기관·대리인·훈련기관) → 공동인증서(#btnEntrCrt)
    → AnySign 인증서 창(xwup, 토탈과 같은 창). 사업자용 인증서만 받는다(대표자 개인·전자세금용 불가 — 화면 안내, 261122 탐침)."""
    page.goto(WORK24_LOGIN, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(4000)
    if _work24_logged_in(page):
        return True
    page.click("#btnArea02")
    page.wait_for_timeout(1500)
    kind = site_cfg.get("kind") or "사무대행기관"
    if kind not in ("일반 사업자", "사무대행기관"):
        raise ValueError(f"고용24 기업회원 「{kind}」 로그인은 아직 지원하지 않습니다(일반 사업자·사무대행기관만).")
    page.locator("button:visible").filter(has_text=re.compile("^" + kind + "$")).first.click()
    page.wait_for_timeout(1000)
    if kind == "사무대행기관":
        # 사무대행기관은 「대상 사업장관리번호(11) + 사무대행기관번호(10)」로 사업장마다 따로 들어간다(261122 탐침).
        # 대상 사업장은 키마다 바뀌므로 GOV_WORK24_BPLC 로 바꿔 넣을 수 있다(없으면 설정값).
        bplc = "".join(ch for ch in (os.environ.get("GOV_WORK24_BPLC") or site_cfg.get("bplc_no") or "") if ch.isdigit())
        isoa = "".join(ch for ch in (site_cfg.get("isoa_no") or "") if ch.isdigit())
        if len(bplc) != 11 or len(isoa) != 10:
            raise ValueError("고용24 사무대행기관 로그인에는 대상 사업장관리번호 11자리와 사무대행기관번호 10자리가 필요합니다.")
        page.fill("#bplcManageNo", bplc)
        page.fill("#isoaNo", isoa)
        page.click("#btnEntrCrt02")
    else:
        page.click("#btnEntrCrt")
    _fill_xwup(page, cert, pw)
    if pw is None:
        time.sleep(5)
        return False
    for _ in range(40):
        page.wait_for_timeout(2000)  # time.sleep 은 이벤트를 안 받아 이동이 안 보인다(261119 효성 실측)
        if _work24_logged_in(page):
            print("로그인 후 주소:", page.url[:80])
            return True
    # 실패 사유가 화면 안 안내창(레이어)으로만 뜨는 경우가 있어 보이는 안내 문구를 남긴다
    try:
        print("화면 안내:", page.evaluate("""() => [...document.querySelectorAll('.layer,.popup,[role=dialog],.alert,.modal')]
          .filter(e => e.getBoundingClientRect().width > 0).map(e => e.innerText.trim().replace(/\\s+/g, ' ').slice(0, 200)).slice(0, 3)"""))
    except Exception:  # noqa: BLE001
        pass
    return False


LABOR_LOGIN = "https://labor.moel.go.kr/login/security.do"


def login_labor(page, site_cfg, cert, pw):
    """고용노동부 노동포털(민원 — 취업규칙 신고·노사협의회 규정 제출) 기업회원.
    기업 탭(#tab02) → 사업자등록번호(#brno1~3) → 「공동, 브라우저인증서」(#company_join) → MagicLine 인증서 창(iframe Child.html)
    → 하드디스크 목록(#dataTable)에서 CN 행 → #input_cert_pw → #btn_confirm_iframe (261122 실측).
    인증서 창은 PC 의 MagicLine4NX(127.0.0.1:42235)에 붙으므로 크롬 로컬 네트워크 확인을 끄고 연다(login() 의 args).
    창이 최소화돼 있으면 크롬이 그리지 않아 클릭이 멈춘다."""
    page.goto(LABOR_LOGIN, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(3000)
    if _work24_logged_in(page):  # 보이는 「로그아웃」 버튼 — 같은 판정
        return True
    b ="".join(ch for ch in (site_cfg.get("bizno") or "") if ch.isdigit())
    if len(b) != 10:
        raise ValueError("노동포털 기업 로그인에는 사업자등록번호 10자리가 필요합니다.")
    page.click("#tab02")
    page.fill("#brno1", b[:3])
    page.fill("#brno2", b[3:5])
    page.fill("#brno3", b[5:])
    page.click("#company_join")
    fr = None
    for _ in range(30):
        page.wait_for_timeout(1000)
        fr = next((f for f in page.frames if "MagicLine4Web" in f.url), None)
        if fr and fr.locator("#ML_window").is_visible():
            break
    else:
        raise RuntimeError("MagicLine 인증서 창이 뜨지 않았습니다(MagicLine4NX 설치·실행 확인).")
    page.wait_for_timeout(2500)  # 하드디스크 목록을 읽어 온다
    if cert.get("files"):  # pfx — 「브라우저」 저장소 → 「브라우저로 공동인증서 가져오기」 → #filefile2 + 가져오기 암호(261128 실측)
        fr.click("#stg_web")
        page.wait_for_timeout(2000)
        if not _cert_row(fr.locator("#dataTable tbody tr"), cert["cn"]):
            if pw is None:
                print("[dry] 브라우저 저장소 열기까지 확인(pfx 가져오기는 암호가 필요해 건너뜀)")
                return False
            fr.click("#in_browser")
            page.wait_for_timeout(1500)
            fr.set_input_files("#filefile2", files_of(cert))
            page.wait_for_timeout(1500)
            fr.locator("#add_browser_password").fill(pw)
            fr.locator("#browser_save_yn").set_checked(False)  # 브라우저 저장소에 남기지 않는다 — 매번 파일에서 가져온다
            fr.click("#btn_common_confirm")  # 가져오기 확인이 곧 로그인이다 — 인증서 창 프레임이 사라지고 메인으로 간다(261128 실측)
            for _ in range(20):
                page.wait_for_timeout(1500)
                if _work24_logged_in(page):
                    print("로그인 후 주소:", page.url[:80])
                    return True
            return False
    row = _cert_row(fr.locator("#dataTable tbody tr"), cert["cn"])
    if not row:
        raise RuntimeError("인증서 창 목록에 이 인증서가 없습니다.")
    row.click()
    if pw is None:
        print("[dry] 인증서 창·목록 선택까지 확인")
        return False
    fr.locator("#input_cert_pw").first.fill(pw)
    fr.locator("#btn_confirm_iframe").click()
    for _ in range(20):
        page.wait_for_timeout(1500)
        if _work24_logged_in(page):
            print("로그인 후 주소:", page.url[:80])
            return True
    return False


KOSHA_HOME = "https://portal.kosha.or.kr/"
KSIGN_PW = "#kc_content_default input.kc-pw-box"  # KSign KCase 인증서 창 암호칸(TouchEn nxKey E2E 대상)


KOSHA_LOGGED_JS = """() => [...document.querySelectorAll('a, button')].some(e => {
  if (!/^\\s*로그아웃\\s*$/.test(e.innerText || '') || e.closest('.popup, .alert')) return false;
  const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && getComputedStyle(e).visibility !== 'hidden'; })"""


def _kosha_logged_in(page):
    """산업안전포털 — 보이는 「로그아웃」 버튼. 로그아웃 상태에도 세션 만료 안내창(.popup .alert) 안에 「로그아웃」 버튼이 있고,
    첫 렌더 순간에는 그 창이 잠깐 보이는 것으로 잡혀 「로그인 성공」 오판이 났다(261124 --dry) → 안내창 안 버튼은 빼고, 1초 뒤 한 번 더 본다."""
    try:
        if not page.evaluate(KOSHA_LOGGED_JS):
            return False
        page.wait_for_timeout(1000)
        return bool(page.evaluate(KOSHA_LOGGED_JS))
    except Exception:  # noqa: BLE001 — 이동 중이면 다음 회차에 다시 본다
        return False


def _kosha_open_cert_popup(page, bizno):
    """산업안전포털 사업자 로그인 — 「로그인」 → 「사업자」 탭 → (Any-ID 사업장 사용자 등록 안내 닫기)
    → 「안전보건공단 로그인」 구역의 공동인증서 → 사업자등록번호(vid1) → 「인증」 → KSign 인증서 창(새 창). 그 창을 돌려준다.
    Any-ID(정부 통합인증) 쪽 공동인증서는 사업장 사용자 등록이 먼저라 쓰지 않는다(261124 탐침)."""
    page.locator("button:visible").filter(has_text=re.compile(r"^\s*로그인\s*$")).first.click()
    page.wait_for_timeout(2000)
    page.click("#tab_login_02 button")
    page.wait_for_timeout(1500)
    for b in page.locator("button:visible").filter(has_text=re.compile(r"^\s*닫기\s*$")).all():  # 사업장 사용자 등록 안내창
        try:
            b.click(timeout=2000)
        except Exception:  # noqa: BLE001
            pass
    page.wait_for_timeout(800)
    page.locator("li.id a.login-link:visible").filter(has_text="공동인증서").first.click()
    page.wait_for_selector("input[name=vid1]", state="visible", timeout=15000)
    page.fill("input[name=vid1]", bizno)
    with page.context.expect_page(timeout=30000) as pop_info:
        page.locator("button:visible").filter(has_text=re.compile(r"^\s*인증\s*$")).first.click()
    pop = pop_info.value
    pop.wait_for_selector(KSIGN_PW, state="visible", timeout=45000)
    pop.wait_for_timeout(2000)  # 브라우저 저장소 목록을 읽어 온다
    return pop


def login_kosha(page, site_cfg, cert, pw):
    """안전보건공단 산업안전포털(portal.kosha.or.kr) 사업자 — 「안전보건공단 로그인」 공동인증서 경로.
    인증서 창 = KSign KCase 웹(새 창, 브라우저 저장소 목록·#fileInput 으로 pfx/der+key 가져오기). 암호칸은 TouchEn nxKey E2E 대상이다.
    로그인 판정 = 안내창 밖에 보이는 「로그아웃」 버튼(_kosha_logged_in)."""
    page.goto(KOSHA_HOME, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(3000)
    if _kosha_logged_in(page):
        return True
    b = "".join(ch for ch in (site_cfg.get("bizno") or "") if ch.isdigit())
    if len(b) != 10:
        raise ValueError("산업안전포털 사업자 로그인에는 사업자등록번호 10자리가 필요합니다.")
    pop = _kosha_open_cert_popup(page, b)
    pop.on("dialog", lambda d: (secret_store.USED and print("인증서 창 알림:", _hide(d.message)[:120]), d.accept()))
    row = _cert_row(pop.locator("#kc_cert_list tr"), cert["cn"])
    if not row:  # 브라우저 저장소에 없으면 인증서 파일을 넣는다 → 「브라우저 저장소에 인증서가 등록되었습니다」
        pop.set_input_files("#fileInput", files_of(cert))
        pop.wait_for_timeout(3000)
        row = _cert_row(pop.locator("#kc_cert_list tr"), cert["cn"])
    if not row:
        raise RuntimeError("KSign 인증서 창 목록에 이 인증서가 없습니다.")
    row.click()
    if pw is None:
        print("[dry] KSign 인증서 창·목록 선택까지 확인")
        return False
    if _keypad_only(pop, KSIGN_PW):
        _wait_user_keypad(pop)
    else:
        _type_pw(pop, KSIGN_PW, pw)
        pop.click("#kc_dialog_default button.kc-btn-blue")  # 확인 버튼은 암호칸(#kc_content_default) 밖 대화상자 단추줄에 있다(261124 실측)
    for _ in range(30):
        page.wait_for_timeout(2000)
        if _kosha_logged_in(page):
            print("로그인 후 주소:", page.url[:80])
            return True
    return False


HOMETAX_HOME = "https://hometax.go.kr/websquare/websquare.html?w2xPath=/ui/pp/index_pp.xml&menuCd=index3"
# 로그인된 첫 화면(index4)은 이 창에서 스크립트 오류로 cmErrorPage 로 튕긴다(261224 실측). 전자세금계산서 목록 화면은 정상이라 그리로 보낸다.
HOMETAX_LIST = ("https://hometax.go.kr/websquare/websquare.html?w2xPath=/ui/pp/index_pp.xml"
                "&tmIdx=46&tm2lIdx=4609050000&tm3lIdx=4609050100")


def _hometax_row(fr, cn):
    """인증서 창 목록에서 이 CN 의 링크(없으면 None). 칸 글자는 잘려 있고 전체 CN 은 링크의 aria-label(「<CN> 선택됨」)에 있다(261224 실측).
    이름이 똑같은 행을 먼저 찾고, 없으면 그 이름으로 시작하는 행을 쓴다."""
    want = re.sub(r"\s+", "", cn)
    links = fr.locator("#dataTable tbody tr a[aria-label]")
    names = [re.sub(r"\s+", "", s) for s in links.evaluate_all("e => e.map(x => x.getAttribute('aria-label') || '')")]
    for same in (lambda s: s in (want, want + "선택됨"), lambda s: s.startswith(want)):
        for i, s in enumerate(names):
            if same(s):
                return links.nth(i)
    return None


def _hometax_logged_in(page):
    """첫 화면을 그리는 도중 로그아웃 상태에서도 「로그아웃」이 잠깐 보인다(261224 — 인증서 창을 열기도 전에 「로그인 성공」 오판).
    로그인 상자가 없고 「로그아웃」이 보이는 상태가 2초 간격 두 번 이어질 때만 로그인으로 본다."""
    for n in range(2):
        try:
            if n:
                page.wait_for_timeout(2000)
            if "/error/" in page.url or not _work24_logged_in(page) or page.locator("#mf_txppWframe_loginboxFrame_anchor22").is_visible():
                return False
        except Exception:  # noqa: BLE001 — 이동 중이면 다음 회차에 다시 본다
            return False
    return True


def _hometax_leave_error(page):
    if "/error/" in page.url:
        page.goto(HOMETAX_LIST, wait_until="commit", timeout=60000)
        page.wait_for_timeout(4000)


def login_hometax(page, site_cfg, cert, pw):
    """국세청 홈택스 — 첫 화면 로그인 상자 「공동·금융인증」 → 인증서 창(iframe#dscert, NTSMagicLine4Web) → 하드디스크 목록에서
    CN 이 같은 행 → #input_cert_pw → #btn_confirm_iframe (261224 실측). 노동포털과 같은 MagicLine 계열이다.
    로그인만 한다 — 세금계산서 발급·신고 제출은 하지 않는다."""
    page.goto(HOMETAX_HOME, wait_until="domcontentloaded", timeout=60000)
    btn = page.locator("#mf_txppWframe_loginboxFrame_anchor22")
    for _ in range(30):  # WebSquare 가 화면을 늦게 그린다
        page.wait_for_timeout(1000)
        _hometax_leave_error(page)  # 이미 로그인된 창이면 첫 화면이 오류로 튕긴다
        if _hometax_logged_in(page):
            return True
        if btn.count() and btn.is_visible():
            break
    else:
        raise RuntimeError("홈택스 첫 화면에서 「공동·금융인증」을 찾지 못했습니다.")
    page.wait_for_timeout(1500)
    btn.click()
    for _ in range(30):
        page.wait_for_timeout(1000)
        fr = next((f for f in page.frames if "NTSMagicLine4Web" in f.url), None)
        if fr and fr.locator("#btn_confirm_iframe").is_visible():
            break
    else:
        raise RuntimeError("홈택스 인증서 창이 뜨지 않았습니다(MagicLine4NX 설치·실행 확인).")
    if cert.get("files"):
        raise RuntimeError("홈택스는 PC 에 설치된 인증서(NPKI)만 지원합니다 — pfx 파일은 아직 안 됩니다.")
    row = None
    for n in range(14):  # 창이 뜨면 하드디스크 목록을 스스로 읽는다. 이때 「하드디스크」를 누르면 드라이브 선택으로 바뀌어 목록이 지워진다
        page.wait_for_timeout(1000)
        row = _hometax_row(fr, cert["cn"])
        if row:
            break
        if n == 7:  # 다른 저장 위치로 열렸을 때만 드라이브를 직접 고른다
            fr.locator("#stg_hdd").click()
            page.wait_for_timeout(1000)
            c_drive = fr.get_by_text(re.compile(r"\(C:?\)")).first
            if c_drive.is_visible():
                c_drive.click()
    if not row:
        raise RuntimeError("홈택스 인증서 창 목록에 이 인증서가 없습니다.")
    row.click()
    if pw is None:
        print("[dry] 홈택스 인증서 창·목록 선택까지 확인")
        return False
    fr.locator("#input_cert_pw").first.fill(pw)
    fr.locator("#btn_confirm_iframe").click()
    for _ in range(25):
        page.wait_for_timeout(1500)
        _hometax_leave_error(page)
        if _hometax_logged_in(page):
            return True
    return False


INSURE4_LOGIN = "https://www.4insure.or.kr/pbiz/mjon/processIdPswdLgnView.do?isInstall=1"


def _insure4_agree(page):
    """이용약관 재동의 화면인가 — 여기에도 로그아웃 버튼이 있을 수 있어 로그인 완료로 보지 않는다."""
    return login_state.INSURE4_AGREE in page.url


def login_insure4(page, site_cfg, cert, pw):
    """4대사회보험 정보연계센터(4insure.or.kr) 사업장 회원 — 「공동인증서 인증」(#btnCertLgn1) → AnySign4PC 인증서 창(261231).
    사이트에서 인증서를 먼저 등록해 둔 회원만 들어간다. 로그인만 한다 — 신고 제출은 하지 않는다."""
    _ensure_anysign()  # 페이지가 열릴 때 데몬을 찾으므로 goto 전에
    page.goto(INSURE4_LOGIN, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(3000)
    if not _insure4_agree(page):  # 처음부터 재동의 화면이면 이미 인증서로 들어온 상태다
        if _work24_logged_in(page):
            return True
        _ensure_anysign()
        page.click("#btnCertLgn1")
        _fill_xwup(page, cert, pw)
    if pw is None:
        return False
    told = False
    n = 0
    while n < (200 if told else 25):  # 약관 재동의가 뜨면 최대 5분 기다린다
        n += 1
        page.wait_for_timeout(1500)
        agree = _insure4_agree(page)
        if not agree and _work24_logged_in(page):
            return True
        if not told and agree:
            told = True
            print("▶ 이용약관 재동의 화면입니다. 내용을 읽고 창에서 직접 동의해 주세요(최대 5분 기다립니다).", flush=True)
    print("로그인 뒤 화면 안내:", page.evaluate("() => { const e = document.querySelector('.swal2-popup'); return e ? e.innerText.slice(0, 200) : '없음'; }"))
    return False


SITES = {"comwel": login_comwel, "nps": login_nps, "nhis": login_nhis, "hsfms": login_hsfms, "work24": login_work24,
        "labor": login_labor, "kosha": login_kosha, "hometax": login_hometax, "insure4": login_insure4}


def _port_alive(port):
    import urllib.request
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2).read()
        return True
    except Exception:  # noqa: BLE001
        return False


def _clear_stale_profile(profile, port, force=False):
    """창은 닫혔는데 그 프로필을 잡은 크롬이 남아 있으면 새 창이 「기존 브라우저 세션에서 여는 중」으로
    바로 꺼진다(261104 건보 대리인1 실측 — 포트 없음, 다시 누르면 됨). 포트가 죽어 있을 때만 정리한다.
    force=True(--restart) 는 창이 살아 있어도 이 계정 프로필의 크롬만 닫는다 — 로그아웃된 창을 다시 로그인할 때."""
    if _port_alive(port) and not force:
        return 0
    pids = _profile_pids(profile, _chrome_procs())
    if not pids:
        return 0
    import subprocess
    for pid in pids:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    for _ in range(10):  # 프로필 잠금이 풀릴 때까지 최대 5초
        if not _profile_pids(profile, _chrome_procs()):
            break
        time.sleep(0.5)
    print(f"남아 있던 크롬 {len(pids)}개를 정리했습니다(프로필 {os.path.basename(profile)}).")
    return len(pids)


def _resolve(target):
    """target = accounts.json 키 id("계정:사이트") → (사이트, 사이트설정, 프로필, 포트, 파일 꼬리표)."""
    import accounts
    k = accounts.key(target)
    if not k["ready"]:
        raise SystemExit(f"{k['org']} 로그인은 아직 지원하지 않습니다.")
    cfg = dict(k["cfg"], _site=k["secret_id"])  # _site = 저장 암호·주민번호를 찾는 이름
    return k["site"], cfg, k["profile"], str(k["port"]), target.replace(":", "_")


# 자동화 방식으로 띄운 크롬에는 인증서 로그인 응답을 비워 보내는 사이트(261231 홈택스 — 4조건 비교 실측).
# 크롬을 평소처럼 띄우고 포트로 붙는다. 브라우저가 알리는 값은 바꾸지 않는다.
PLAIN_CHROME = {"hometax"}
LOCAL_DAEMON = {"nhis", "hsfms", "labor", "kosha", "hometax", "insure4"}  # 보안모듈 데몬(127.0.0.1) 접속 허용 — 건보 261103, 노동포털 261122


def _chrome_path():
    import winreg
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            path = winreg.QueryValue(root, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe").strip('"')
        except OSError:
            continue
        if os.path.isfile(path):
            return path
    for env in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
        path = os.path.join(os.environ.get(env) or "", "Google", "Chrome", "Application", "chrome.exe")
        if os.environ.get(env) and os.path.isfile(path):
            return path
    raise RuntimeError("크롬을 찾지 못했습니다. 크롬을 설치한 뒤 다시 눌러 주세요.")


def _open_plain(p, profile, port, site):
    """크롬을 평소처럼 띄우고 붙은 뒤 (컨텍스트, 닫는 함수)를 돌려준다."""
    import subprocess
    if _port_alive(port):  # 우리가 띄우지 않은 창에 붙거나 그 창을 닫지 않는다
        raise SystemExit("이 키의 창이 이미 열려 있거나 다른 프로그램이 같은 포트를 쓰고 있습니다. 그 창을 닫고 다시 눌러 주세요.")
    proc = subprocess.Popen([_chrome_path(), "--user-data-dir=" + os.path.abspath(profile), "--remote-debugging-port=" + port,
                      "--no-first-run", "--no-default-browser-check", "--window-size=1400,1000"]
                     + (["--disable-features=LocalNetworkAccessChecks"] if site in LOCAL_DAEMON else []) + ["about:blank"])
    def kill():
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    try:
        end = time.time() + 20
        while not _port_alive(port):
            if proc.poll() is not None or time.time() > end:
                raise RuntimeError("크롬 창이 열리지 않았습니다.")
            time.sleep(0.5)
        browser = p.chromium.connect_over_cdp("http://127.0.0.1:" + port)
        s = browser.new_browser_cdp_session()
        pids = [i["id"] for i in s.send("SystemInfo.getProcessInfo")["processInfo"] if i["type"] == "browser"]
        if pids != [proc.pid]:  # 거의 동시에 뜬 다른 크롬이 이 포트를 잡았다 — 그 창은 건드리지 않는다
            raise RuntimeError("다른 크롬이 같은 포트를 쓰고 있습니다.")
        ctx = browser.contexts[0]
    except BaseException:
        kill()
        raise

    def close():
        try:
            s.send("Browser.close")
            proc.wait(5)
        except Exception:  # noqa: BLE001 — 이미 닫힌 창이거나 닫기에 답이 없다
            if proc.poll() is None:
                kill()
    return ctx, close


_numbers: set[str] = set()


def _hide(text: str) -> str:
    """이번 실행에서 꺼내 쓴 비밀값을 글에서 지운다. Playwright 는 입력에 실패하면 넣으려던 값을 오류에 적고, 사이트 알림이 되풀이할 수도 있다."""
    for v in secret_store.USED:
        for s in {v, repr(v)[1:-1], json.dumps(v)[1:-1], json.dumps(v, ensure_ascii=False)[1:-1]}:
            text = text.replace(s, "●●●")
    for number in sorted(_numbers, key=len, reverse=True):
        # 사업자번호 뒤에 한 자리가 붙은 사업장관리번호(11자리)도 가린다. 더 긴 숫자는 다른 번호라 둔다
        text = re.sub(rf"(?<!\d){'-?'.join(number)}(?:-?\d)?(?!\d)", "●●●", text)
    return text


def print(*args, **kw):  # noqa: A001 — 이 파일의 모든 출력은 실행 기록에 남는다
    builtins.print(*(_hide(str(a)) for a in args), **kw)


def _stdin_key() -> bytes:
    try:
        if sys.stdin is None:
            with os.fdopen(app_link._pipe(0), "rb") as stream:
                line = stream.readline(47)
        else:
            line = sys.stdin.buffer.readline(47)
        key = base64.b64decode(line.removesuffix(b"\n").removesuffix(b"\r"), validate=True)
        if len(key) != 32:
            raise ValueError
        return key
    except (ValueError, OSError, pywintypes.error):
        raise secret_store.VaultError("보관함 열쇠를 전달받지 못했습니다.") from None


def _hello_notice() -> None:
    answer = ctypes.windll.user32.MessageBoxTimeoutW(
        None, "저장된 비밀번호를 쓰려면 윈도우 헬로 확인이 필요합니다.",
        "공단 로그인", 0x40000 | 0x40 | 1, 0, 120_000)
    if answer != 1:
        raise secret_store.HelloCancelled()


def _prepare_vault(from_stdin: bool) -> None:
    if from_stdin:
        key = _stdin_key()
        try:
            secret_store.use_key(key)
            return
        except secret_store.VaultBroken:
            raise
        except secret_store.VaultError:
            secret_store.forget_key()
            print("보관함 열쇠가 바뀌어 다시 확인합니다.")
    if secret_store.needs_hello():
        _hello_notice()
        secret_store.use_key(secret_store.unlock())


def _vault_check(from_stdin: bool) -> bool:
    original = secret_store.HOME
    chip = None
    ok = False
    try:
        with tempfile.TemporaryDirectory() as home:
            secret_store.HOME = home
            key = _stdin_key() if from_stdin else None
            with secret_store._locked():
                h, _ = secret_store._new({"probe": "synthetic"}, False, key)
            chip = h["chip"]
            if key is not None:
                secret_store.use_key(key)
            ok = secret_store.get("probe") == "synthetic"
    except (secret_store.VaultError, OSError):
        ok = False
    finally:
        secret_store.forget_key()
        secret_store.USED.discard("synthetic")
        secret_store.HOME = original
        if chip:
            try:
                secret_store.CHIP.delete(chip["kind"], chip["name"])
            except (OSError, KeyError):
                print("Temporary key cleanup failed", file=sys.stderr)
                ok = False
    print("chip", chip["kind"] if chip else "unavailable")
    print("roundtrip", "ok" if ok else "failed")
    packages = secret_store.HELLO.packages()
    print("hello_packages", packages)
    return ok and packages


def login(target: str, cert_idx: int | None, keep: bool, dry: bool = False, restart: bool = False,
          vault_key_stdin: bool = False) -> bool:
    progress = _Progress(None if dry else target)
    token = _progress.set(progress)
    ok = False
    try:
        progress.mark("starting", first=True)
        ok = _login(target, cert_idx, keep, dry, restart, progress, vault_key_stdin)
        return ok
    except secret_store.VaultError as exc:
        progress.reason = "no_password"
        print(str(exc))
        return False
    finally:
        secret_store.forget_key()
        _numbers.clear()
        progress.mark("done" if ok else "failed")
        _progress.reset(token)


def _login(target: str, cert_idx: int | None, keep: bool, dry: bool, restart: bool, progress: _Progress,
           vault_key_stdin: bool = False) -> bool:
    site, site_cfg, profile, port, tag = _resolve(target)
    for field in ("mng_no", "bizno"):
        if digits := accounts._digits(site_cfg.get(field)):
            _numbers.add(digits)
    progress.reason = "no_certificate"
    cert = _pick_cert(site_cfg, cert_idx)
    progress.reason = "no_password"
    if not dry or site == "comwel":  # 토탈 개인 탭은 --dry 도 저장된 값을 읽는다
        _prepare_vault(vault_key_stdin)
    pw = None if dry else _secret(cert["cn"])
    progress.reason = "no_chrome"
    print(time.strftime("%Y-%m-%d %H:%M:%S"), f"공단 로그인 {__version__}", "시작", target, "포트", port)
    _clear_stale_profile(profile, port, force=restart)
    with sync_playwright() as p:
        def _open():
            if site in PLAIN_CHROME:
                return _open_plain(p, profile, port, site)
            c = p.chromium.launch_persistent_context(profile, channel="chrome", headless=False,
                                                        ignore_default_args=["--disable-extensions"],  # 프로필에 올린 확장(4대보험 처리결과 등)이 돌게 — Playwright 기본값은 확장 끔(261128)
                                                        viewport={"width": 1400, "height": 900},
                                                        args=["--remote-debugging-port=" + port]  # 로그인 뒤 다른 스크립트가 connect_over_cdp 로 붙는다
                                                        + (["--disable-features=LocalNetworkAccessChecks"] if site in LOCAL_DAEMON else []))
            return c, c.close
        try:
            ctx, close = _open()
        except Exception as e:  # noqa: BLE001 — 남은 크롬이 프로필을 쥐고 있던 경우 한 번만 다시 연다
            print("창 열기 실패 — 남은 크롬을 정리하고 한 번 더 엽니다:", type(e).__name__, str(e).splitlines()[0][:200])
            _clear_stale_profile(profile, port)
            time.sleep(2)
            ctx, close = _open()
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            progress.reason = "login_failed"
            msgs = []
            # 「키보드보안 설치·적용」 권유 확인창은 취소(설치·다운로드로 빠지지 않게), 나머지는 확인
            page.on("dialog", lambda d: (msgs.append(_hide(d.message)[:200]),
                                         d.dismiss() if (d.type == "confirm" and "키보드보안" in d.message) else d.accept()))
            try:
                ok = SITES[site](page, site_cfg, cert, pw)
            except BaseException as e:  # noqa: BLE001 — 예외여도 창을 남기고 사유를 파일로 남긴다
                ok = False
                if isinstance(e, (TimeoutError, PlaywrightTimeout)):
                    progress.reason = "timeout"
                elif isinstance(e, secret_store.VaultError):
                    progress.reason = "no_password"
                msgs.append("예외: " + type(e).__name__ + " " + _hide(str(e))[:300])
                try:
                    page.screenshot(path=logkeep.stamped(_logs(), "fail", tag, "png"))
                except Exception:  # noqa: BLE001
                    pass
            pw = None
            secret_store.forget_key()
            expires = cert.get("not_after") or "?"
            if (not ok and progress.reason == "login_failed" and expires != "?"
                    and expires < datetime.now(timezone.utc).date().isoformat()):
                progress.reason = "no_certificate"
            progress.mark("done" if ok else "failed")
            with open(os.path.join(_logs(), f"last_{tag}.txt"), "w", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + ("로그인 성공" if ok else "로그인 실패") + " | " + _hide(" / ".join(msgs[-4:])) + "\n")
            print("로그인 성공" if ok else "로그인 실패", "| 알림:", " / ".join(msgs[-3:]) or "없음")
            secret_store.USED.clear()  # 창을 열어 두는 동안 들고 있지 않는다. 뒤늦은 사이트 알림은 가릴 수 없으니 적지 않는다
            _numbers.clear()
            if keep:  # 실패해도 창을 남겨 사용자가 직접 마무리할 수 있게
                print("브라우저를 열어 둡니다. 끝내려면 창을 닫으세요.")
                closed = []
                ctx.on("close", lambda _c: closed.append(1))
                # 창이 닫혀도 ctx.pages 가 안 비는 경우가 있어(프로세스가 남는다, 261104 실측 10개) 포트 응답도 본다
                try:
                    dead = 0  # PC 가 바쁘면 멀쩡한 창도 응답이 늦는다 — 한 번 늦었다고 닫지 않는다(261224 홈택스 작업 중 창이 두 번 닫힘)
                    while ctx.pages and not closed and dead < 5:
                        time.sleep(3)
                        dead = 0 if _port_alive(port) else dead + 1
                except Exception:  # noqa: BLE001
                    pass
        finally:
            close()
    return ok


if __name__ == "__main__":
    if sys.stdout is None and "vault-check" in sys.argv:
        sys.stdout = os.fdopen(app_link._pipe(1), "w", encoding="utf-8", buffering=1)
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("certs")
    s = sub.add_parser("store")
    s.add_argument("idx", type=int)
    r = sub.add_parser("store-rrn")
    r.add_argument("site", help="저장 이름(accounts.json 의 secret_id)")
    sp_ = sub.add_parser("store-sitepw")
    sp_.add_argument("site", help="저장 이름(accounts.json 의 secret_id)")
    lg = sub.add_parser("login")
    check = sub.add_parser("vault-check")
    for parser in (lg, check):
        parser.add_argument("--vault-key-stdin", action="store_true")
    lg.add_argument("site", help="키 id — 계정id:사이트 (accounts.json)")
    lg.add_argument("--cert", type=int)
    lg.add_argument("--keep", action="store_true")
    lg.add_argument("--dry", action="store_true", help="암호 입력 직전까지만")
    lg.add_argument("--restart", action="store_true", help="이 계정 창이 떠 있어도 닫고 다시 로그인(로그아웃된 창)")
    a = ap.parse_args()
    if a.cmd == "vault-check":
        sys.exit(0 if _vault_check(a.vault_key_stdin) else 1)
    elif a.cmd == "certs":
        for i, c in enumerate(certs()):
            print(i, c["cn"], c["issuer"], c["not_after"])
    elif a.cmd == "store-sitepw":
        store_sitepw(a.site)
    elif a.cmd == "store-rrn":
        store_rrn(a.site)
    elif a.cmd == "store":
        store(a.idx)
    else:
        sys.exit(0 if login(a.site, a.cert, a.keep, a.dry, a.restart, a.vault_key_stdin) else 1)
