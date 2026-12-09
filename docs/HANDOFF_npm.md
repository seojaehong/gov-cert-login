# 공단 로그인 npm 설치기 인계 · 2026-12-09

**패키지 판은 `0.1.9`입니다.** 최초 수동 게시 후 Windows 터미널에서 `npx gov-cert-login`으로 최신 런처를 설치하거나 갱신할 수 있습니다. `npx gov-cert-login check`는 설치된 판과 GitHub의 최신 판을 보여 줍니다. [사용설명서](https://yellowenvelope.kr/howto/gov-login)

## 설치와 판 조회

- Node.js 18 이상에서 동작하며 외부 패키지 의존성은 0개입니다. 설치기는 지정된 저장소의 최신 릴리스에서 설치 파일 하나를 선택합니다. GitHub 객체 저장소 두 곳으로 향하는 HTTPS 리다이렉트만 추가로 허용합니다.
- 자산에 SHA256이 있으면 내려받은 바이트와 대조합니다. 값이 다르거나 형식이 잘못되면 설치를 중단합니다. 자산에 digest가 없으면 요청한 동작대로 설치를 진행합니다.
- 현재 사용자 권한으로 Inno 설치기를 실행합니다. 기본 경로는 `%LOCALAPPDATA%\Programs\GovLogin`이며, 시작 메뉴의 **공단 로그인**으로 실행합니다. 설치 프로세스가 종료된 뒤 임시 다운로드를 정리합니다.
- 기존 설치본은 별도의 판 정보 파일을 배포하지 않아, `check`는 Inno가 현재 사용자의 제거 정보에 기록한 `DisplayVersion`을 읽습니다. 읽을 수 없으면 **확인 불가**를 표시합니다. `--version`은 npm 패키지 자체의 판을 출력합니다.
- Windows 외 환경에서 CLI의 설치 명령은 종료코드 2를 반환합니다. npm이 패키지를 받는 단계에서도 `os: ["win32"]` 제한을 적용합니다.

## 최초 게시와 다음 릴리스

1. 패키지 소유자가 `npm/` 디렉터리에서 첫 판을 수동 게시합니다. 이번 작업의 범위는 로컬 파일과 오프라인 검증까지입니다.
2. npm의 Trusted Publisher 설정에서 GitHub Actions의 소유자 `seojaehong`, 저장소 `gov-cert-login`, 워크플로 파일명 `release.yml`을 지정하고 직접 게시 권한을 설정합니다. [npm 신뢰 게시 문서](https://docs.npmjs.com/trusted-publishers/)
3. 다음 판부터 `version.py`와 `npm/package.json`의 판을 함께 올리고 같은 `v<판>` 태그로 릴리스합니다. Windows 설치 파일을 GitHub Releases에 올리는 작업이 성공하면 별도 게시 작업이 설치기 시험을 실행합니다.
4. npm에 패키지가 없거나 같은 판이 이미 있으면 건너뜁니다. 기존 패키지에 새 판을 추가할 때만 OIDC로 공개 게시하고 provenance를 첨부합니다. 레지스트리 조회 오류는 게시 작업의 오류로 기록합니다.

## 검증 기록

| 확인 항목 | 결과 | 로컬 근거 |
| --- | --- | --- |
| 구현 전 오프라인 시험 | 패키지와 CLI 부재로 17개 실패, 종료코드 1 | [실패 로그](../evaluation/npm-red.log) |
| 리다이렉트 프로토콜 검사 | 추가 경계 시험에서 실패를 확인한 뒤 HTTPS 검사 보강 | [보강 전 로그](../evaluation/npm-redirect-red.log) |
| `npm/`에서 `npm.cmd test` | 22개 통과, 종료코드 0 | [Node 시험 로그](../evaluation/npm-test.log) |
| 루트 `python -m pytest -q -p no:cacheprovider --basetemp <새 임시 경로>` | 48개 통과, 종료코드 0 | [Python 시험 로그](../evaluation/npm-pytest.log) |
| npm 배포물 미리보기 | 파일 4개 확인. CLI, 패키지 정보, 사용 안내, MIT 라이선스 | [패키지 파일 목록](../evaluation/npm-pack.json) |
| 로컬 패키지를 지정한 오프라인 npx 실행 | Windows 명령 진입점에서 `--version` 출력 `0.1.9`, 종료코드 0 | [npx 실행 로그](../evaluation/npm-npx.log) |
| 게시 워크플로 | YAML 구조 확인. 최초·중복 건너뜀, 새 판 게시 분기, HTTP 오류 처리 검증 | [모의 레지스트리 결과](../evaluation/npm-release-check.log) |

시험에서 GitHub 응답, 설치 파일 쓰기, 설치 프로그램 실행, 설치 판 조회를 주입했습니다. 실제 GitHub Actions 게시와 Windows 설치 프로그램 실행은 검증 범위 밖입니다.

## 변경 파일

| 파일 | 변경 내용 |
| --- | --- |
| [npm/package.json](../npm/package.json), [CLI](../npm/bin/gov-cert-login.js) | 패키지 정보, 배포 파일 허용목록, 설치·갱신·조회 명령 |
| [설치기 시험](../npm/test/installer.test.js) | 다운로드·해시·리다이렉트·종료코드·판 일치 검증 |
| [npm 사용 안내](../npm/README.md), [npm 라이선스](../npm/LICENSE) | 설치 명령과 요구사항, 루트 MIT 라이선스 사본 |
| [릴리스 워크플로](../.github/workflows/release.yml) | 설치 파일 릴리스 후 npm 신뢰 게시 |
| [루트 사용 안내](../README.md), [Git 허용목록](../.gitignore) | npm 설치 안내와 판 갱신 절차, 새 소스 및 인계 문서 경로 허용 |
| [이 인계 문서](HANDOFF_npm.md) | 적용 범위와 검증 근거 |

작업 결과는 로컬 파일로 남겼습니다. 시험 원본 로그는 기존 저장소 정책에 따라 로컬 `evaluation/`에 보관합니다.
