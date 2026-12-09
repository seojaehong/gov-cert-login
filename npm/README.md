# 공단 로그인 설치기

Windows 10·11 64비트 PC에 Node.js 18 이상이 있으면 Claude Code를 사용하는 터미널이나 PowerShell에서 다음 명령을 실행하세요.

```powershell
npx gov-cert-login
```

처음에는 npx가 패키지를 받아도 되는지 물을 수 있습니다. 설치기는 GitHub Releases에서 최신 설치 파일을 받아 현재 Windows 사용자 계정에 설치합니다. 갱신할 때도 같은 명령을 실행하세요. 설치가 실패하면 실행 중인 공단 로그인 런처를 닫고 다시 실행하세요.

설치 후 시작 메뉴에서 **공단 로그인**을 엽니다. 기본 설치 위치는 `%LOCALAPPDATA%\Programs\GovLogin`입니다. 사이트 로그인에는 구글 크롬과 본인의 공동인증서가 필요합니다. [사용설명서](https://yellowenvelope.kr/howto/gov-login)

| 명령 | 용도 |
| --- | --- |
| `npx gov-cert-login install` | 최신 런처 설치 또는 갱신 |
| `npx gov-cert-login check` | 설치된 런처 판과 GitHub의 최신 판 조회 |
| `npx gov-cert-login --version` | npm 설치기 자체의 판 조회 |
| `npx gov-cert-login --help` | 명령 안내 |
