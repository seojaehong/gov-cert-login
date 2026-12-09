npm 으로도 런처를 설치하게 한다 — 261209 재홍님 지시 「npm으로 설치하는것도 되게 — 클로드 쓰는 사람들은」. .git 은 읽기 전용이라 커밋하지 않는다(파일만). 결과 보고는 docs/HANDOFF_npm.md.

## 목표
Claude Code 를 쓰는 사람이 터미널에서 `npx gov-cert-login` 한 줄로 공단 로그인 런처를 설치·갱신한다. 런처 본체는 지금처럼 GitHub Releases 의 Inno 설치 파일(GovLogin_setup_<판>.exe)이고, npm 패키지는 그것을 받아 설치하는 얇은 설치기다. 파이썬·런처 코드는 건드리지 않는다.

## 만들 것 (새 폴더 `npm/`)
1. `npm/package.json` — name `gov-cert-login`, bin `gov-cert-login` → `bin/gov-cert-login.js`, `engines.node >=18`, `os: ["win32"]`, 의존성 0개, license MIT, repository = github.com/seojaehong/gov-cert-login, files 허용목록. **version 은 루트 `version.py` 의 `__version__` 과 같아야 한다**(시험으로 강제).
2. `npm/bin/gov-cert-login.js` — 하위 명령
   - (인자 없음) 또는 `install`: GitHub API `repos/seojaehong/gov-cert-login/releases/latest` → 자산 중 `GovLogin_setup_*.exe` 하나 → 임시 폴더로 내려받기 → 자산의 `digest`(sha256:…)가 있으면 sha256 대조, 다르면 지우고 실패(종료코드 1) → `/VERYSILENT /SUPPRESSMSGBOXES /NORESTART` 로 실행(사용자 권한 설치, 경로 %LOCALAPPDATA%\Programs\GovLogin) → 종료코드 0 이면 「설치 완료 <판>」과 실행 방법 한 줄 출력, 임시 파일 삭제.
   - `check`: 설치된 판(설치 폴더의 판 정보를 읽을 수 있으면) 과 최신 판을 보여 주기만 한다. 설치 판을 못 읽으면 「확인 불가」.
   - `--help`, `--version`(npm 패키지 판).
   - 윈도우가 아니면 설치하지 않고 안내 후 종료코드 2. 네트워크·API 실패는 원인 한 줄 + 종료코드 1. 런처가 실행 중이면 설치가 실패할 수 있으니 실패 시 「런처를 닫고 다시」 안내.
   - 비밀값·인증서·토큰을 다루지 않는다. 내려받는 주소는 github.com 의 그 저장소 releases 만 허용(다른 호스트로 넘어가는 리다이렉트는 GitHub 객체 저장소 `objects.githubusercontent.com`·`release-assets.githubusercontent.com` 만).
3. `npm/README.md` — 설치·갱신 방법(`npx gov-cert-login`), 요구사항(윈도우·공동인증서), 사용설명서 링크 https://yellowenvelope.kr/howto/gov-login .
4. `.github/workflows/release.yml` — 기존 설치 파일 빌드가 성공하고 Releases 에 올라간 **뒤** 이어지는 단계로 `npm/` 을 npm 에 게시: `permissions: id-token: write`, `actions/setup-node` registry-url, `npm publish --provenance --access public`, 이미 같은 판이 있으면 건너뜀. **신뢰 게시(OIDC) 전제라 NPM_TOKEN 을 쓰지 않는다.** 첫 게시는 사람이 수동으로 하므로, 패키지가 아직 없을 때 이 단계가 실패해도 설치 파일 릴리스는 성공으로 남게 `continue-on-error` 또는 별도 job 으로 둔다.
5. 루트 README 에 「npm 으로 설치」 3줄.

## 시험 먼저 (node:test, `npm/test/`)
- fetch·spawn·파일쓰기를 주입 가능하게 짜서 네트워크 없이 시험한다.
- 최신 릴리스 응답에서 setup 자산을 고른다 / 자산이 없으면 실패
- digest 불일치 → 파일 삭제 + 종료코드 1, 일치 → 설치 실행 인자가 `/VERYSILENT /SUPPRESSMSGBOXES /NORESTART`
- 허용 호스트 밖 리다이렉트 거부
- win32 아닐 때 종료코드 2
- package.json version == version.py `__version__`
- 구현 전에 시험이 실패하는 것을 확인하고 로그를 evaluation/ 에 남긴다.
- 끝에 `cd npm && npm.cmd test` exit 0, 루트 `python -m pytest -q -p no:cacheprovider --basetemp <새 임시>` exit 0.

## 하지 않는 것
- 실제 npm 게시·실제 설치 파일 실행 금지(시험은 전부 주입). 파이썬 런처 코드 수정 금지.
