# 비밀번호 보관함 (secret_store 2판)

인증서 비밀번호, 주민등록번호, 연금 사업장 비밀번호를 세 겹으로 잠근다.

| 겹 | 잠그는 것 | 켜짐 |
|---|---|---|
| 안쪽 | 보관함 열쇠(무작위 32바이트)로 AES-256-GCM. 그 열쇠는 PC 보안 칩(TPM) 안의 꺼낼 수 없는 RSA 열쇠로 감싼다 | 항상 |
| 바깥쪽 | 파일 전체를 DPAPI(윈도우 계정)로 | 항상 |
| 확인 | 보관함 열쇠를 감쌀 때 윈도우 헬로 서명에서 뽑은 열쇠를 한 겹 더한다 | 사용자가 켤 때 |

## 막는 것과 못 막는 것

- 파일만 가져간 사람은 DPAPI 를 풀어도 보안 칩이 없어 열지 못한다.
- 헬로를 끈 상태에서는 같은 윈도우 계정의 악성 프로그램이 칩에 풀기를 부탁할 수 있다. 헬로를 켜면 사람이 확인해야 열린다.
- 헬로를 켜도, 열린 동안의 메모리와 로그인된 크롬 창은 지키지 못한다.
- 칩이 없으면 윈도우 소프트웨어 열쇠를 쓴다. 이때 안쪽 겹은 DPAPI 보다 나을 것이 없으므로 화면에 그렇게 적는다.

## 파일

`%LOCALAPPDATA%/gov-cert-login/vault.json` = `{"v":2,"data":"<base64(DPAPI(머리와 본문))>"}`.
DPAPI 를 푼 안쪽 JSON:

- `names`: 저장된 이름 목록. `has()` 가 헬로 확인 없이 답하려고 여기 둔다. 이름은 DPAPI 로만 잠긴다.
- `chip`: `{"kind":"tpm"|"software","name":"gov-cert-login-<무작위>","wrapped":"…"}`
- `hello`: 끄면 `null`, 켜면 `{"name":"…","challenge":"<무작위 32바이트>"}`
- `nonce`, `ct`: `{이름: 값}` JSON 을 AES-256-GCM 으로 잠근 것. `names`·`chip`·`hello` 를 추가 인증 자료(AAD)로 묶어, 머리를 바꾸면 열리지 않는다. nonce 는 쓸 때마다 새로 만든다.

보관함 열쇠를 감싸는 순서: 헬로 끔 = `칩(열쇠)`. 헬로 켬 = `칩(AES-GCM(HKDF-SHA256(헬로 서명), 열쇠))`. 헬로의 「확인됨」 답만 믿고 여는 길은 두지 않는다.

정해 둔 값(다른 프로그램이 같은 방식으로 옮길 수 있게 바이트까지 적는다):

- DPAPI: 추가 엔트로피 `gov-cert-login/v2`(UTF-8), 창을 띄우지 않는 플래그(`CRYPTPROTECT_UI_FORBIDDEN`).
- 본문: AES-256-GCM, nonce 12바이트, 태그 16바이트는 `ct` 끝에 붙인다. 평문은 `{이름: 값}` 의 UTF-8 JSON.
- 본문 AAD: `{"chip":…,"hello":…,"names":…,"v":2}` 를 `json.dumps(…, ensure_ascii=False, sort_keys=True, separators=(",", ":"))` 로 적은 UTF-8 바이트. `names` 는 정렬해 둔다.
- 헬로 열쇠: HKDF-SHA256, 입력 = 서명 바이트 그대로, salt = `challenge` 32바이트, info = `gov-cert-login/v2/hello`, 길이 32.
- 헬로 겹: `nonce 12바이트 + AES-256-GCM(헬로 열쇠, 보관함 열쇠 32바이트)`, AAD = `gov-cert-login/v2/wrap`.
- 칩 겹: RSA-2048 OAEP, 해시와 MGF1 모두 SHA-256, label 없음.
- 안쪽 JSON 의 바이트 값은 모두 표준 base64.

## 함수 (`secret_store`)

- `put(name, value)`, `get(name)`(없으면 `None`), `has(name)`, `USED`: 1판과 같은 뜻. `has` 는 헬로를 부르지 않는다.
- `status()` → `{"chip":"tpm"|"software"|None,"hello":bool,"hello_available":bool,"broken":bool}`. 헬로를 부르지 않는다. 보관함이 없으면 chip 은 `None`. `broken` 은 파일 머리를 읽지 못하거나 칩 열쇠가 사라진 것이 확실할 때만 참이다.
- `set_hello(on)`: 켜거나 끈다. 새 보관함 열쇠로 다시 잠근 뒤, 새 파일이 실제로 열리는지 확인하고 나서 바꿔 쓴다. 켤 때의 확인은 들고 있는 열쇠를 다시 쓰지 않고 `HELLO.sign` 을 한 번 더 불러 처음부터 연다. 두 서명이 달라 열리지 않으면 `HelloUnavailable` 로 끝내고 앞의 파일을 그대로 둔다. 이미 그 상태면 아무 일도 하지 않는다. 헬로를 쓸 수 없는 PC 에서 켜면 `HelloUnavailable`. 끌 때도 헬로 확인이 필요하다.
- `unlock()` → 보관함 열쇠 32바이트. `use_key(key)`: 이 과정에서 그 열쇠를 쓴다(헬로를 다시 부르지 않는다). `forget_key()`: 지운다. 열쇠가 맞지 않으면 `VaultError`.
- `reset()`: 지금 보관함을 `vault.json.old-<시각>` 으로 치우고 빈 상태로 만든다. 사용자가 누를 때만 부른다. 아직 옮기지 않은 `secrets.json` 은 건드리지 않는다.
- 오류: `VaultError`(아버지) ← `HelloCancelled`(사용자가 취소), `HelloUnavailable`, `VaultBroken`(칩 열쇠가 사라졌거나 파일이 상해 다시 넣어야 함). 칩이 잠깐 바쁜 것은 `VaultError` 이지 `VaultBroken` 이 아니다. 문구에 비밀값과 열쇠를 넣지 않는다.

바꿔 끼우는 자리(시험용): `secret_store.CHIP` 과 `secret_store.HELLO`.

- `CHIP.create() -> (kind, name)`, `CHIP.wrap(kind, name, data) -> bytes`, `CHIP.unwrap(kind, name, blob) -> bytes`(열쇠가 없으면 `KeyError`, 그 밖은 `OSError`), `CHIP.delete(kind, name)`
- `CHIP.create()` 는 만든 직후 감싸고 푸는 왕복까지 해 본다. TPM 에서 실패하면 그 열쇠를 지우고 소프트웨어 열쇠로 내려간다.
- `HELLO.available() -> bool`, `HELLO.create(name)`, `HELLO.sign(name, challenge) -> bytes`(취소 `HelloCancelled`, 열쇠 없음 `KeyError`), `HELLO.delete(name)`
- 파일 자리는 모듈 변수 `HOME`. 부를 때마다 읽는다.

## 1판에서 옮기기

- `secrets.json` 이 있으면 `has`·`get`·`put`·`set_hello`·`unlock` 이 먼저 옮긴다. `get`·`put`·`set_hello`·`unlock` 에서 헬로가 켜져 있으면 한 번 확인한다. `has` 는 옮기지 못하면 두 파일의 이름을 합쳐 답한다.
- 모두 풀어 새 보관함에 쓰고, 새 파일에서 하나씩 다시 읽어 같을 때만 `secrets.json` 을 지운다. 하나라도 풀리지 않거나 다르면 `secrets.json` 을 그대로 두고 1판 값으로 계속 일한다. 다만 `put`·`set_hello` 는 못 푸는 값 때문에 막히지 않는다. 풀리는 이름은 옮기고 `secrets.json` 에는 못 푼 이름만 남기며, `put` 으로 다시 넣은 이름은 거기서도 뺀다.
- 새 보관함이 이미 있는데 `secrets.json` 이 또 생기면(옛 판을 쓴 경우) **이름마다** 합친다. `secrets.json` 에 있는 이름은 그 값으로 바꾸고, 거기 없는 이름은 보관함의 값을 그대로 둔다.
- 비밀번호를 담은 다른 사본은 만들지 않는다.

## 함께 쓰기

여러 과정이 같이 쓴다. 옮기기와 쓰기는 이름 있는 뮤텍스 안에서 하고, 파일은 같은 폴더의 임시 파일에 쓴 뒤 `os.replace` 로 바꾼다. 쓰다가 실패하면 앞의 파일이 그대로 남는다.

## 런처와 로그인

- 헬로가 켜져 있으면 런처가 첫 로그인 때 한 번 `unlock()` 하고 마지막 사용 뒤 10분 동안 열쇠를 들고 있는다. 10분이 지나거나 런처를 닫으면 지운다. 「모두 열기」도 확인은 한 번이다. 설정을 바꾸거나 보관함을 비우면 들고 있던 열쇠를 바로 지운다. 들고 있던 열쇠가 맞지 않으면 「비밀번호 없음」으로 알리지 않고, 버린 뒤 한 번 다시 연다.
- 로그인 과정에는 `--vault-key-stdin` 과 표준 입력 한 줄(base64)로 넘긴다. 명령줄, 환경 변수, 파일, 기록에는 적지 않는다.
- `gov_login.py login` 을 바로 부르면 그 과정이 헬로를 부른다. 취소하면 창을 열지 않고 실패로 끝내며 사유는 `no_password` 다.
- 헬로 창은 **사용자가 방금 누른 창이 있는 과정**에서 부른다. 배경 과정이 부르면 다른 창 뒤에 깔릴 수 있고, 밖에서 앞으로 가져오거나 닫지 못한다(윈도우 11 에서 실측). 런처는 키를 누른 자기 과정에서 부른다. 런처를 거치지 않은 로그인(`gov_login.py login` 직접, 크롬 확장, 다른 프로그램)은 먼저 「저장된 비밀번호를 쓰려면 윈도우 헬로 확인이 필요합니다」 알림 상자를 맨 위에 띄우고, 확인을 누르면 헬로를 부른다. 2분 안에 누르지 않거나 취소하면 `HelloCancelled`.
- 같은 내용에 같은 서명이 나오는 것은 PIN 으로 두 번 확인했다. 지문과 얼굴, 그리고 방식을 바꿔 가며 쓰는 경우는 확인하지 않았다.
- `gov_login.py vault-check`: 임시 폴더에서 합성값 하나를 넣고 꺼내 본 뒤 칩 종류, 왕복 성공 여부, 헬로 패키지를 불러올 수 있는지를 한 줄씩 적는다. `--vault-key-stdin` 을 같이 주면 표준 입력의 열쇠로 연다. 헬로를 부르지 않고 사용자 보관함을 건드리지 않으며 만든 열쇠를 지운다. 설치본이 제대로 묶였는지 확인하는 데 쓴다. 실패하면 0이 아닌 값으로 끝난다.
- 헬로용 패키지가 없거나 윈도우가 지원하지 않으면 `hello_available` 이 거짓일 뿐 나머지는 그대로 된다.

## 화면 (설정 창 맨 아래 「비밀번호 보호」)

- 상태 한 줄: 「이 PC의 보안 칩으로 잠가 둡니다」 또는 「이 PC에서 보안 칩을 쓸 수 없어 윈도우 계정으로 잠가 둡니다」
- 켜고 끄기: 「로그인할 때 윈도우 헬로로 확인」. 설명: 「지문, 얼굴 또는 PIN으로 확인해야 저장된 비밀번호를 씁니다. 한 번 확인하면 10분 동안 다시 묻지 않습니다.」 못 쓰는 PC 에서는 누를 수 없고 까닭을 적는다.
- `broken` 이면 「저장된 비밀번호를 열 수 없습니다. 보안 칩이나 윈도우가 초기화되면 생길 수 있습니다.」와 단추 「지우고 다시 넣기」(두 번 눌러야 실행). 계정 정보는 지우지 않는다.
