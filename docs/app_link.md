# 다른 프로그램의 로그인 부탁 받기 (app_link)

이 PC 의 다른 프로그램이 공단 로그인 창을 부탁하고, 로그인된 창의 포트를 받아 간다. 네트워크 포트는 열지 않는다.
`GovLogin.exe --run app_link`(개발본 `python app_link.py`)를 띄워 표준입력에 JSON 하나를 쓰고 닫으면 표준출력에 JSON 하나를 UTF-8 한 줄로 내고 0 으로 끝난다. 보통 5초 안에 답한다. PC 가 바쁘면 더 걸릴 수 있으니 부탁하는 쪽은 15초까지 기다린다. 로그인은 뒤에서 이어진다. 런처 화면이 떠 있지 않아도 된다.

## 부탁
```json
{"v": 1, "do": "open", "insurer": "nps", "site": "00000000000", "account": null, "restart": false}
{"v": 1, "do": "state", "account": "a1:nps"}
```
- 키는 위에 적은 것이 모두 있어야 하고 다른 키가 있으면 안 된다. `v` 는 정수 1, `insurer` 는 `nps`·`nhis`·`comwel`, `site` 는 숫자만(`nps`·`comwel` 11자리, `nhis` 8자리), `account` 는 문자열 또는 `null`(`state` 에서는 문자열), `restart` 는 참·거짓이다. 어긋나거나 JSON 이 아니거나 64KiB 를 넘으면 `failed`/`bad_request` 다. 참·거짓을 정수로 보지 않는다. 숫자는 `0`~`9` 만이고, 같은 키가 두 번 나오면 값이 같아도 거절한다.
- `account` 의 기관이 `insurer` 와 다르면 `bad_request`. 이름이 맞아도 런처에 없거나 부탁을 받는 세 기관이 아니면 `unknown_account`.

## 계정 고르기 (`open` 에서 `account` 가 `null` 일 때)
그 기관의 계정만 본다. `ready` 가 거짓인 계정은 없는 것으로 본다(직접 지정해도 `unknown_account`).
1. 설정된 번호가 `site` 와 같은 계정이 하나면 그것. 연금은 설정 `mng_no` 의 숫자 11자리, 토탈은 설정 `bizno` 의 숫자 10자리와 `site` 의 앞 10자리를 견준다. 건보는 견줄 번호가 없다.
2. 아니면 그 기관 계정이 하나뿐일 때 그것.
3. 계정이 없으면 `failed`/`no_account`, 그 밖에는 `choose_account`. 순서는 런처 설정의 순서다.

## 답
키와 순서는 예와 같다. 없는 키는 넣지 않는다.
```json
{"v": 1, "state": "ready", "account": "a1:nps", "label": "우리 사무소", "port": 9400}
{"v": 1, "state": "starting", "account": "a1:nps", "label": "우리 사무소"}
{"v": 1, "state": "choose_account", "accounts": [{"account": "a1:nps", "label": "우리 사무소"}]}
{"v": 1, "state": "failed", "account": "a1:nps", "label": "우리 사무소", "reason": "timeout", "window": true}
{"v": 1, "state": "failed", "reason": "no_account"}
```
`waiting_user`, `signed_out`, `closed` 의 모양은 `starting` 과 같다. 계정을 정하지 못한 `failed`(`no_account`, `unknown_account`, `bad_request`)에는 `account`, `label`, `window` 가 없다.

| `reason` | 뜻 |
|---|---|
| `no_account` / `unknown_account` | 그 기관 계정이 없다 / 준 계정이 없다 |
| `no_password` / `no_certificate` | 저장된 인증서 암호가 없다 / 인증서를 찾지 못했거나 기한이 지났다 |
| `no_chrome` | 크롬이 없거나 열리지 않았다 |
| `port_taken` | 그 계정의 포트를 다른 프로그램이 쓴다 |
| `login_failed` | 로그인을 받아 주지 않았거나 화면이 바뀌었다 |
| `timeout` | 시간 안에 끝나지 않았다 |
| `bad_request` | 부탁의 모양이 틀렸다 |

## 상태 정하기
로그인 과정은 계정마다 진행 기록 하나를 남긴다: `{"state", "reason", "pid", "since"}`. `state` 는 `starting`·`waiting_user`·`done`·`failed`, `reason` 은 `failed` 일 때 위 이름이고 아니면 `null`, `since` 는 그 `state` 가 된 때(초)다.
창은 `free`(그 포트를 아무도 안 씀), `ours`(그 계정의 크롬), `other`(다른 프로그램) 가운데 하나다.
「진행 중」은 기록이 `starting` 이나 `waiting_user` 이고 그 `pid` 가 살아 있으며 `starting` 은 240초, `waiting_user` 는 300초를 넘지 않은 것이다. 정확히 그 초까지는 진행 중이다.

위에서부터 처음 맞는 것이다.
1. 창이 `other` → `failed`/`port_taken`, `window: false`.
2. 진행 중 → 기록의 `state` 그대로. 화면에 로그인된 것처럼 보여도 아직 `ready` 가 아니다.
3. 창이 `ours` 이고 로그인되어 보임 → `ready`. 기록이 실패여도 사람이 직접 로그인했을 수 있으므로 `ready` 다.
   - 창이 `ours` 이고 기록이 `done` 이 된 지 30초를 넘지 않았는데 로그인되어 보이지 않음 → `starting`. 화면이 아직 뜨는 중이다.
4. 기록이 `failed` → 그 `reason`. `window` 는 창이 `ours` 인지다.
5. 기록이 `starting`·`waiting_user` 인데 진행 중이 아님 → `pid` 가 살아 있으면 `failed`/`timeout`, 죽었으면 `failed`/`login_failed`. `window` 는 창이 `ours` 인지다.
6. 창이 `ours` → `signed_out`.
7. 그 밖 → `closed`.

`open` 은 위 결과를 보고 다음만 한다.
| 결과 | `restart: false` | `restart: true` |
|---|---|---|
| `port_taken` | 그대로 답함 | 그대로 답함 |
| 진행 중 | 그대로 답함 | 그대로 답함. 두 번 띄우지 않는다 |
| `done` 뒤 30초 안이라 `starting` | 그대로 답함 | 창을 닫고 다시 로그인 → `starting` |
| `ready` | 그대로 답함 | 창을 닫고 다시 로그인 → `starting` |
| 창이 `ours` 인 나머지 | `signed_out` 으로 답함. 창을 건드리지 않는다 | 창을 닫고 다시 로그인 → `starting` |
| 창이 `free` 인 나머지 | 로그인을 시작 → `starting` | 로그인을 시작 → `starting` |

- `state` 는 아무것도 띄우거나 닫지 않는다. 실패해도 저절로 다시 하지 않는다. 암호를 거듭 틀리면 인증서가 잠길 수 있다.
- 두 부탁이 동시에 와도 한 계정의 로그인은 하나만 띄운다. 띄우지 못하면 `failed`/`no_chrome`. 다른 부탁이 그 계정을 다루고 있어 잠금을 제때 얻지 못하면 `starting` 으로 답한다. 부탁한 쪽은 `state` 로 이어서 본다.
- 런처 단추나 크롬 확장으로 시작한 로그인과도 겹치지 않는다. 로그인 과정은 시작할 때 진행 기록을 보고, 다른 과정이 진행 중이면 창을 건드리지 않고 끝난다. 이어받은 뒤에는 앞 과정이 늦게 끝나도 기록을 바꾸지 못한다.
- 부탁하는 쪽은 사람이 눌렀을 때만 `open` 을 보낸다. 실패를 보고 저절로 다시 보내면 안 된다.
- 암호, 인증서 이름, 설정된 번호, 공단이 띄운 문장, `site` 는 답에 싣지 않는다. `site` 와 번호는 실행 기록에도 남기지 않는다.
- 부탁한 프로그램이 꺼져도 로그인 창은 남는다.

## 로그인되어 보임
그 기관의 주소(`nps.or.kr`, `nhis.or.kr`, `comwel.or.kr` 와 그 아래)인 탭에 `login_state.logged_in` 이 보는 글자가 있을 때만이다. 다른 사이트 탭은 보지 않는다. 토탈은 설정에 `account_hint` 가 있으면 화면 위의 계정 이름이 거기에 맞아야 한다. 시간 안에 알 수 없으면 로그인되지 않은 것으로 본다.
런처에서 계정의 인증서를 바꾸거나 계정을 지우고 새로 만들었는데 앞 창이 남아 있으면 그 창을 새 계정의 것으로 본다. 런처가 창을 닫으라고 알린다. 부탁한 쪽은 받은 창의 사업장 번호를 스스로 확인한다.

## 코드의 이음매
`app_link.py` 의 `answer(raw: bytes, deps) -> dict` 가 부탁 하나를 답으로 바꾼다. 바깥일은 `deps` 만 한다.
- `keys()`: `accounts.keys()` 와 같은 목록(`id`, `site`, `acct_label`, `port`, `ready`, `cfg` …)
- `window(key) -> "free"|"ours"|"other"`, `logged_in(key) -> bool`(창이 `ours` 일 때만 부른다)
- `progress(key_id) -> dict|None`, `running(pid) -> bool`, `now() -> float`
- `spawn(key_id, restart: bool)`: 로그인 과정을 띄우고 진행 기록을 `starting` 으로 남긴다. 못 띄우면 `OSError`. `restart` 는 창이 `ours` 일 때만 참으로 준다.
- `lock(key_id)`: `with` 로 쓰는 잠금. `open` 은 이 안에서 상태를 보고 띄운다. `state` 는 잠그지 않는다. 제때 얻지 못하면 들어갈 때 `TimeoutError` 를 낸다.

`key` 는 `keys()` 의 항목이고 `key_id` 는 그 `id` 다.
