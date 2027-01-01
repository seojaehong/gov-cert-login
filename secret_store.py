"""Local Windows vault for certificate, personal and site credentials."""
from __future__ import annotations

import asyncio
import base64
import ctypes as ct
import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pywintypes
import win32con
import win32crypt
import win32event
import win32file
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

HOME = os.path.join(os.environ["LOCALAPPDATA"], "gov-cert-login")
ENTROPY = b"gov-cert-login/v2"
WRAP_AAD = ENTROPY + b"/wrap"
NO_UI = 1
USED: set[str] = set()
_key: bytes | None = None
_lost: set[str] = set()  # 이 과정에서 사라진 것을 확인한 헬로 열쇠 이름
HELLO_WAIT = 60  # 초. 가려진 헬로 창 때문에 끝없이 기다리지 않는다
LOCK_WAIT = 20  # 안내 120 + 헬로 60 + 잠금 20×2(열기·첫 조회) < 앱 연동의 진행 기한 240(app_link)


class VaultError(Exception):
    """Safe to show without exposing provider errors or secret data."""


class HelloCancelled(VaultError):
    def __init__(self, message: str = "윈도우 헬로 확인을 취소했습니다.") -> None:
        super().__init__(message)


class HelloUnavailable(VaultError):
    def __init__(self) -> None:
        super().__init__("윈도우 헬로를 사용할 수 없습니다. 로그인 옵션을 확인해 주세요.")


class VaultBroken(VaultError):
    def __init__(self) -> None:
        super().__init__("저장된 비밀번호를 열 수 없습니다. 설정에서 비밀번호 보호를 확인해 주세요.")


class _OAEP(ct.Structure):
    _fields_ = [("algorithm", ct.c_wchar_p), ("label", ct.c_void_p), ("size", ct.c_uint32)]


_ncrypt = ct.WinDLL("ncrypt.dll")
_SILENT = 0x40
_PROVIDERS = {"tpm": "Microsoft Platform Crypto Provider",
              "software": "Microsoft Software Key Storage Provider"}


def _check(code: int) -> None:
    if code:
        raise OSError(f"NCrypt 0x{code & 0xffffffff:08x}")


@contextmanager
def _rsa(kind: str, name: str, *, create: bool = False) -> Iterator[ct.c_void_p]:
    provider, key = ct.c_void_p(), ct.c_void_p()
    _check(_ncrypt.NCryptOpenStorageProvider(ct.byref(provider), _PROVIDERS[kind], 0))
    try:
        if create:
            _check(_ncrypt.NCryptCreatePersistedKey(provider, ct.byref(key), "RSA", name, 0, 0))
            try:
                bits = ct.c_uint32(2048)
                _check(_ncrypt.NCryptSetProperty(key, "Length", ct.byref(bits), 4, 0))
                if kind == "software":
                    policy = ct.c_uint32(0)
                    _check(_ncrypt.NCryptSetProperty(key, "Export Policy", ct.byref(policy), 4, 0))
                _check(_ncrypt.NCryptFinalizeKey(key, _SILENT))
            except OSError:
                if not _ncrypt.NCryptDeleteKey(key, 0):
                    key.value = None
                raise
        else:
            code = _ncrypt.NCryptOpenKey(provider, ct.byref(key), name, 0, _SILENT)
            if (code & 0xffffffff) in (0x80090016, 0x80090011):  # NTE_BAD_KEYSET, NTE_NOT_FOUND
                raise KeyError
            _check(code)
        yield key
    finally:
        if key.value:
            _ncrypt.NCryptFreeObject(key)
        _ncrypt.NCryptFreeObject(provider)


class _Chip:
    def create(self) -> tuple[str, str]:
        for kind in _PROVIDERS:
            name = f"gov-cert-login-{uuid4().hex}"
            try:
                with _rsa(kind, name, create=True):
                    pass
                try:
                    sample = os.urandom(60)
                    if self.unwrap(kind, name, self.wrap(kind, name, sample)) != sample:
                        raise OSError("RSA round trip failed")
                    return kind, name
                except (OSError, KeyError):
                    self.delete(kind, name)
                    raise
            except (OSError, KeyError):
                logging.warning("Vault RSA provider unavailable: %s", kind)
        raise OSError("No usable RSA provider")

    @staticmethod
    def _crypt(kind: str, name: str, data: bytes, decrypt: bool) -> bytes:
        op = _ncrypt.NCryptDecrypt if decrypt else _ncrypt.NCryptEncrypt
        padding = _OAEP("SHA256", None, 0)
        output, size = ct.create_string_buffer(256), ct.c_uint32()
        with _rsa(kind, name) as key:
            _check(op(key, data, len(data), ct.byref(padding), output, len(output), ct.byref(size), 4))
        return output.raw[:size.value]

    def wrap(self, kind: str, name: str, data: bytes) -> bytes:
        return self._crypt(kind, name, data, False)

    def unwrap(self, kind: str, name: str, blob: bytes) -> bytes:
        return self._crypt(kind, name, blob, True)

    def delete(self, kind: str, name: str) -> None:
        with _rsa(kind, name) as key:
            _check(_ncrypt.NCryptDeleteKey(key, 0))  # TPM 은 SILENT 를 거절한다(NTE_BAD_FLAGS)
            key.value = None  # NCryptDeleteKey frees the handle.


class _Hello:
    @staticmethod
    def packages() -> bool:
        try:
            import winrt.windows.foundation.collections
            import winrt.windows.storage.streams
            from winrt.windows.security.credentials import KeyCredentialManager
            from winrt.windows.security.cryptography import CryptographicBuffer
        except (ImportError, OSError, RuntimeError):
            return False
        return True

    @staticmethod
    async def _request(operation: str, name: str, challenge: bytes) -> bytes:
        from winrt.windows.security.credentials import (
            KeyCredentialCreationOption, KeyCredentialManager as Manager, KeyCredentialStatus as Status,
        )
        from winrt.windows.security.cryptography import CryptographicBuffer

        def check(status: Status) -> None:
            if status == Status.NOT_FOUND:
                raise KeyError
            if status in (Status.USER_CANCELED, Status.USER_PREFERS_PASSWORD):
                raise HelloCancelled()
            if status != Status.SUCCESS:
                raise HelloUnavailable()

        if operation == "available":
            return b"yes" if await Manager.is_supported_async() else b""
        if operation == "delete":
            await Manager.delete_async(name)
        elif operation == "create":
            result = await Manager.request_create_async(name, KeyCredentialCreationOption.FAIL_IF_EXISTS)
            check(result.status)
        else:
            result = await Manager.open_async(name)
            check(result.status)
            buffer = CryptographicBuffer.create_from_byte_array(challenge)
            signed = await result.credential.request_sign_async(buffer)
            check(signed.status)
            signature = bytes(signed.result)
            if not signature:
                raise HelloUnavailable()
            return signature
        return b""

    def _run(self, operation: str, name: str = "", challenge: bytes = b"") -> bytes:
        box: list[bytes | BaseException] = []

        def work() -> None:
            try:
                box.append(asyncio.run(self._request(operation, name, challenge)))
            except BaseException as exc:  # noqa: BLE001 - 기다리는 쪽에서 가려 낸다
                box.append(exc)

        # 윈도우는 떠 있는 헬로 창의 취소를 들어주지 않는다(실측). 기한이 지나면 두고 돌아온다.
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        asking = operation in ("create", "sign")
        thread.join(HELLO_WAIT if asking else 5)
        if not box:
            raise HelloCancelled("윈도우 헬로 확인 시간이 지났습니다.") if asking else HelloUnavailable()
        result = box[0]
        if isinstance(result, asyncio.CancelledError):
            raise HelloCancelled() from None
        if isinstance(result, (VaultError, KeyError)):
            raise result from None
        if isinstance(result, BaseException):
            raise HelloUnavailable() from None
        return result

    def available(self) -> bool:
        try:
            return self.packages() and bool(self._run("available"))
        except (VaultError, KeyError):
            return False

    def create(self, name: str) -> None:
        self._run("create", name)

    def sign(self, name: str, challenge: bytes) -> bytes:
        return self._run("sign", name, challenge)

    def delete(self, name: str) -> None:
        self._run("delete", name)


CHIP = _Chip()
HELLO = _Hello()


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _decode(text: str) -> bytes:
    return base64.b64decode(text, validate=True)


def _json(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _aad(header: dict) -> bytes:
    return _json({k: header[k] for k in ("chip", "hello", "names")} | {"v": 2})


@contextmanager
def _locked() -> Iterator[None]:
    name = hashlib.sha256(os.path.abspath(HOME).casefold().encode("utf-8")).hexdigest()
    mutex = win32event.CreateMutex(None, False, f"Global\\GovLogin-vault-{name}")
    try:
        if win32event.WaitForSingleObject(mutex, LOCK_WAIT * 1000) == win32event.WAIT_TIMEOUT:
            raise VaultError("다른 창이 비밀번호 보관함을 쓰고 있습니다. 잠시 뒤 다시 시도해 주세요.")
        try:
            yield
        finally:
            win32event.ReleaseMutex(mutex)
    finally:
        mutex.Close()


def _header(path: Path) -> dict | None:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        raise VaultError("보관함 파일을 읽을 수 없습니다.") from None
    try:
        outer = json.loads(raw)
        if outer["v"] != 2:
            raise ValueError
        data = win32crypt.CryptUnprotectData(_decode(outer["data"]), ENTROPY, None, None, NO_UI)[1]
        h = json.loads(data)
        chip, hello, names = h["chip"], h["hello"], h["names"]
        if (not isinstance(names, list) or not all(isinstance(n, str) for n in names)
                or names != sorted(set(names)) or chip["kind"] not in _PROVIDERS
                or not chip["name"].startswith("gov-cert-login-") or not _decode(chip["wrapped"])
                or len(_decode(h["nonce"])) != 12 or len(_decode(h["ct"])) < 16):
            raise ValueError
        if hello is not None and (not isinstance(hello["name"], str) or not hello["name"]
                                  or len(_decode(hello["challenge"])) != 32):
            raise ValueError
        return h
    except (ValueError, KeyError, TypeError, AttributeError, pywintypes.error):
        raise VaultBroken() from None


def _hello_cipher(info: dict) -> AESGCM:
    challenge = _decode(info["challenge"])
    try:
        signature = HELLO.sign(info["name"], challenge)
    except KeyError:
        _lost.add(info["name"])
        raise VaultBroken() from None
    kdf = HKDF(algorithm=hashes.SHA256(), length=32, salt=challenge, info=ENTROPY + b"/hello")
    return AESGCM(kdf.derive(signature))


def _unwrap(chip: dict) -> bytes:
    try:
        return CHIP.unwrap(chip["kind"], chip["name"], _decode(chip["wrapped"]))
    except KeyError:
        raise VaultBroken() from None
    except OSError:
        raise VaultError("보관함 열쇠를 사용할 수 없습니다. 잠시 뒤 다시 시도해 주세요.") from None


def _open(h: dict, key: bytes | None = None) -> tuple[bytes, dict[str, str]]:
    if key is None:
        key = _unwrap(h["chip"])
        if h["hello"]:
            try:
                key = _hello_cipher(h["hello"]).decrypt(key[:12], key[12:], WRAP_AAD)
            except (InvalidTag, ValueError):
                raise HelloUnavailable() from None
    try:
        if len(key) != 32:
            raise ValueError
        plain = AESGCM(key).decrypt(_decode(h["nonce"]), _decode(h["ct"]), _aad(h))
        values = json.loads(plain)
        if not isinstance(values, dict) or sorted(values) != h["names"] or not all(
                isinstance(v, str) for v in values.values()):
            raise ValueError
        return key, values
    except (InvalidTag, ValueError, TypeError):
        raise VaultError("보관함 열쇠 또는 파일이 맞지 않습니다.") from None


def _write(h: dict, key: bytes, values: dict[str, str], *, fresh: bool = False) -> None:
    nonce = os.urandom(12)
    h = dict(h, names=sorted(values), nonce=_b64(nonce))
    h["ct"] = _b64(AESGCM(key).encrypt(nonce, _json(values), _aad(h)))
    try:
        blob = win32crypt.CryptProtectData(_json(h), "gov-cert-login", ENTROPY, None, None, NO_UI)
        Path(HOME).mkdir(parents=True, exist_ok=True)
        f = tempfile.NamedTemporaryFile(dir=HOME, delete=False)
        temp = Path(f.name)
        try:
            with f:
                f.write(_json({"v": 2, "data": _b64(blob)}))
                f.flush()
                os.fsync(f.fileno())
            candidate = _header(temp)
            if candidate != h or _open(candidate, None if fresh else key) != (key, values):
                raise VaultError("새 보관함을 확인하지 못했습니다.")
            os.replace(temp, Path(HOME) / "vault.json")
        finally:
            temp.unlink(missing_ok=True)
    except (OSError, pywintypes.error):
        raise VaultError("보관함을 저장하지 못했습니다.") from None


def _discard(chip: dict | None, hello: dict | None) -> None:
    if chip:
        try:
            CHIP.delete(chip["kind"], chip["name"])
        except (OSError, KeyError):
            logging.warning("Could not remove the unused RSA key")
    if hello:
        try:
            HELLO.delete(hello["name"])
        except (VaultError, OSError, KeyError):
            logging.warning("Could not remove the unused Hello credential")


def _new(values: dict[str, str], on: bool, key: bytes | None = None,
         merged: dict[str, list[str]] | None = None) -> tuple[dict, bytes]:
    key = key if key is not None else os.urandom(32)
    payload = key
    chip = hello = None
    try:
        if on:
            name = f"gov-cert-login-{uuid4().hex}"
            HELLO.create(name)
            hello = {"name": name, "challenge": _b64(os.urandom(32))}
            nonce = os.urandom(12)
            payload = nonce + _hello_cipher(hello).encrypt(nonce, key, WRAP_AAD)
        kind, name = CHIP.create()
        chip = {"kind": kind, "name": name}
        chip["wrapped"] = _b64(CHIP.wrap(kind, name, payload))
        h = {"chip": chip, "hello": hello, "merged": merged}
        _write(h, key, values, fresh=True)
        return h, key
    except BaseException as exc:
        try:
            active = _header(Path(HOME) / "vault.json")
            if not active or active["chip"]["name"] != (chip or {}).get("name"):
                _discard(chip if chip and "name" in chip else None, hello)
        except VaultError:
            logging.warning("Keeping new keys; the active vault could not be checked")
        if isinstance(exc, (KeyError, OSError)):
            raise VaultError("보관함 열쇠를 만들지 못했습니다.") from None
        raise


def _legacy() -> tuple[bytes | None, dict[str, str]]:
    """1판 파일의 바이트와 내용. 모양이 깨진 파일은 빈 것으로 보고 지우지 않는다."""
    try:
        raw = (Path(HOME) / "secrets.json").read_bytes()
    except FileNotFoundError:
        return None, {}
    except OSError:
        raise VaultError("이전 비밀번호 파일을 읽지 못했습니다. 잠시 뒤 다시 시도해 주세요.") from None
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
        return raw, data
    except ValueError:
        logging.warning("The v1 file is malformed; keeping it untouched")
        return raw, {}


def _old_value(blob: str) -> str:
    try:
        return win32crypt.CryptUnprotectData(_decode(blob), b"gov-cert-login/v1", None, None, NO_UI)[1].decode()
    except (pywintypes.error, ValueError, TypeError):
        raise VaultError("이전 비밀번호를 열지 못했습니다.") from None


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _remove_legacy(raw: bytes) -> None:
    """읽었던 그 파일일 때만 지운다. 손잡이를 쥔 동안 옛 판은 이 파일을 바꿔 끼우지 못한다."""
    try:
        handle = win32file.CreateFile(str(Path(HOME) / "secrets.json"), win32con.GENERIC_READ | win32con.DELETE,
                                      win32con.FILE_SHARE_READ, None, win32con.OPEN_EXISTING, 0, None)
        try:
            if win32file.ReadFile(handle, len(raw) + 1)[1] == raw:
                win32file.SetFileInformationByHandle(handle, win32file.FileDispositionInfo, True)
        finally:
            handle.Close()
    except pywintypes.error:
        logging.warning("Could not remove v1 after migration")


def _authorize() -> bytes | None:
    """헬로가 켜져 있으면 잠금 밖에서 먼저 확인받는다. 기다리는 동안 다른 과정을 막지 않는다."""
    if _key is not None:
        return _key
    h = _header(Path(HOME) / "vault.json")
    return _open(h)[0] if h and h["hello"] else None


@dataclass
class _Old:
    """아직 지우지 않은 1판 파일. marks = 항목별 암호문 지문, unread = 새로 바뀌었지만 못 푼 이름."""
    raw: bytes
    marks: dict[str, str]
    unread: set[str]
    fresh: bool


def _load(key: bytes | None, *, lookup: str | None = None, writing: bool = False,
          ) -> tuple[dict | None, bytes | None, dict[str, str], _Old | None]:
    """잠금 안에서 부른다. 1판에서 지난번과 달라진 항목만 합쳐 돌려준다(저장은 하지 않는다)."""
    h = _header(Path(HOME) / "vault.json")
    if h and h["hello"] and key is None:  # 기다리는 사이 켜졌다. 잠금을 쥔 채 사람을 기다리지 않는다
        raise VaultError("비밀번호 보호 설정이 방금 바뀌었습니다. 다시 시도해 주세요.")
    try:
        raw, old = _legacy()
    except VaultError:
        if writing or not h:
            raise
        logging.warning("v1 is unavailable; using the vault")
        raw, old = None, {}
    marks = {name: _digest(str(blob).encode("utf-8", "surrogatepass")) for name, blob in old.items()}
    seen = (h or {}).get("merged") or {}
    # DPAPI 암호문은 저장할 때마다 다르다. 전에 본 지문이 또 나오면 옛 판이 늦게 쓴 지난 값이다.
    fresh = [name for name in old if marks[name] not in seen.get(name, [])]
    try:
        values = {}
        if h:
            key, values = _open(h, key)
        else:
            key = None
    except VaultError as exc:
        # 칩이 잠깐 바쁠 때, 아직 옮기지 않은 1판 값은 1판처럼 읽는다(헬로를 켠 보관함은 제외)
        if isinstance(exc, VaultBroken) or writing or h["hello"] or lookup not in fresh:
            raise
        return h, None, {lookup: _old_value(old[lookup])}, None
    unread = set()
    for name in fresh:
        try:
            values[name] = _old_value(old[name])
        except VaultError:
            if lookup == name:
                raise
            unread.add(name)
    return h, key, values, _Old(raw, marks, unread, bool(fresh)) if old else None


def _save(h: dict | None, key: bytes | None, values: dict[str, str], old: _Old | None, *,
          on: bool | None = None, entered: str | None = None) -> bytes:
    """한 번의 교체로 저장하고, 그 뒤에만 1판을 정리한다. 못 푼 이름이 남으면 1판을 그대로 둔다."""
    merged = dict((h or {}).get("merged") or {})
    unread = old.unread - {entered} if old else set()
    if old:
        for name, mark in old.marks.items():
            if name not in unread and mark not in merged.get(name, []):
                merged[name] = [*merged.get(name, []), mark]
    if on is None and h and key:
        if h["hello"]:
            _unwrap(h["chip"])  # 들고 있던 열쇠로 썼다가 다시 못 여는 일이 없게 칩 열쇠가 살아 있는지 본다
        _write(dict(h, merged=merged), key, values)
    else:
        key = _new(values, bool(on), merged=merged)[1]
    if old and not unread:
        _remove_legacy(old.raw)
    return key


def _migrate(h: dict | None, key: bytes | None, values: dict[str, str], old: _Old | None) -> bytes | None:
    """읽기에서의 옮기기. 모두 풀렸을 때만 하고, 실패해도 읽은 값은 그대로 쓴다."""
    if old and not old.unread:
        try:
            if not old.fresh:  # 지난번에 합쳤지만 지우지 못한 파일
                if h:
                    _unwrap(h["chip"])  # 보관함을 다시 열 수 있을 때만 원본을 지운다
                _remove_legacy(old.raw)
                return key
            return _save(h, key, values, old)
        except VaultError:
            logging.warning("Vault migration incomplete; retaining v1")
    return key


def has(name: str) -> bool:
    h = _header(Path(HOME) / "vault.json")
    if (Path(HOME) / "secrets.json").exists() and not (h and h["hello"]):
        try:
            with _locked():
                h, key, values, old = _load(None)
                _migrate(h, key, values, old)
                return name in values or bool(old and name in old.marks)
        except VaultError:
            logging.warning("Using names from both vaults")
            h = _header(Path(HOME) / "vault.json")  # 기다리는 사이 바뀌었을 수 있다
    if h and name in h["names"]:
        return True
    try:
        return name in _legacy()[1]
    except VaultError:
        if not h:
            raise
        return False


def get(name: str) -> str | None:
    key = _authorize()
    with _locked():
        h, key, values, old = _load(key, lookup=name)
        _migrate(h, key, values, old)
    value = values.get(name)
    if value:
        USED.add(value)
    return value


def put(name: str, value: str) -> None:
    key = _authorize()
    with _locked():
        h, key, values, old = _load(key, writing=True)
        values[name] = value
        _save(h, key, values, old, entered=name)


def unlock() -> bytes:
    forget_key()
    key = _authorize()
    with _locked():
        h, key, values, old = _load(key)
        key = _migrate(h, key, values, old)
        if key is None:
            raise VaultError("저장된 비밀번호가 없습니다.")
        return key


def use_key(key: bytes) -> None:
    global _key
    forget_key()
    h = _header(Path(HOME) / "vault.json")
    if not h or not isinstance(key, bytes) or len(key) != 32:
        raise VaultError("보관함 열쇠가 맞지 않습니다.")
    _open(h, key)
    _key = key


def forget_key() -> None:
    global _key
    _key = None


def needs_hello() -> bool:
    """로그인 전에 헬로 확인이 필요한가. 칩과 헬로를 부르지 않는다."""
    h = _header(Path(HOME) / "vault.json")
    return bool(h and h["hello"])


def set_hello(on: bool) -> None:
    if needs_hello() == on:
        return
    if on and not HELLO.available():
        raise HelloUnavailable()
    forget_key()
    key = _authorize()
    with _locked():
        if needs_hello() == on:
            return
        h, _, values, old = _load(key, writing=True)
        _save(h, None, values, old, on=on)
    forget_key()
    # 쓰던 칩·헬로 열쇠는 지우지 않는다. 남아도 풀 파일이 없고, 지우다 어긋나면 보관함을 잃는다.


def _check_broken(h: dict) -> None:
    if h["hello"] and h["hello"]["name"] in _lost:
        raise VaultBroken()
    _unwrap(h["chip"])


def status() -> dict[str, str | bool | None]:
    result = dict(chip=None, hello=False, hello_available=HELLO.available(), broken=False)
    try:
        h = _header(Path(HOME) / "vault.json")
        if h:
            result.update(chip=h["chip"]["kind"], hello=bool(h["hello"]))
            _check_broken(h)
    except VaultBroken:
        result["broken"] = True
    except VaultError:
        logging.warning("Vault temporarily unavailable")
    return result


def reset(*, only_broken: bool = False) -> None:
    with _locked():
        path = Path(HOME) / "vault.json"
        if only_broken:  # 확인하고 누르는 사이 다른 과정이 새로 만든 보관함은 치우지 않는다
            try:
                h = _header(path)
                if h:
                    _check_broken(h)
                raise VaultError("보관함 상태가 바뀌었습니다. 설정을 다시 열어 주세요.")
            except VaultBroken:
                pass
        forget_key()
        if path.exists():
            os.replace(path, path.with_name(f"vault.json.old-{time.time_ns()}"))
