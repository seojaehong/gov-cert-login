"""Local Windows vault for certificate, personal and site credentials."""
from __future__ import annotations

import asyncio
import base64
import ctypes as ct
import json
import logging
import os
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pywintypes
import win32crypt
import win32event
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
        try:
            return asyncio.run(self._request(operation, name, challenge))
        except asyncio.CancelledError:
            raise HelloCancelled() from None
        except (VaultError, KeyError):
            raise
        except Exception:
            raise HelloUnavailable() from None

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
    mutex = win32event.CreateMutex(None, False, r"Local\gov-cert-login-vault")
    try:
        win32event.WaitForSingleObject(mutex, win32event.INFINITE)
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


def _replace_file(filename: str, data: bytes) -> None:
    f = tempfile.NamedTemporaryFile(dir=HOME, delete=False)
    try:
        with f:
            f.write(data)
        os.replace(f.name, Path(HOME) / filename)
    finally:
        Path(f.name).unlink(missing_ok=True)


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


def _new(values: dict[str, str], on: bool, key: bytes | None = None) -> tuple[dict, bytes]:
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
        h = {"chip": chip, "hello": hello}
        _write(h, key, values, fresh=True)
        return h, key
    except BaseException as exc:
        _discard(chip, hello)
        if isinstance(exc, (KeyError, OSError)):
            raise VaultError("보관함 열쇠를 만들지 못했습니다.") from None
        raise


def _legacy() -> dict[str, str]:
    try:
        data = json.loads((Path(HOME) / "secrets.json").read_bytes())
        if not isinstance(data, dict):
            raise ValueError
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise VaultError("이전 비밀번호 파일을 읽지 못했습니다.") from None


def _old_value(blob: str) -> str:
    try:
        return win32crypt.CryptUnprotectData(_decode(blob), b"gov-cert-login/v1", None, None, NO_UI)[1].decode()
    except (pywintypes.error, ValueError, TypeError):
        raise VaultError("이전 비밀번호를 열지 못했습니다.") from None


def _load(*, confirm: bool = False, lookup: str | None = None,
          writing: bool = False, replacing: str | None = None) -> tuple[dict | None, bytes | None, dict[str, str]]:
    """Caller owns the mutex. Merge v1 once, reusing the authenticated v2 key."""
    h = _header(Path(HOME) / "vault.json")
    if h:
        key, values = _open(h, None if confirm else _key)
    else:
        key, values = None, {}
    old = _legacy()
    if old or (Path(HOME) / "secrets.json").exists():
        unread = {}
        try:
            moved = {}
            for name, blob in old.items():
                try:
                    moved[name] = _old_value(blob)
                except VaultError:
                    if not writing:
                        raise
                    if name != replacing:
                        unread[name] = blob
            merged = values | moved
            if h and key:
                _write(h, key, merged)
            else:
                h, key = _new(merged, False)
        except VaultError:
            logging.warning("Vault migration incomplete; retaining v1")
            if writing or (lookup is None and key is None):
                raise
            if lookup is not None and lookup in old:
                values[lookup] = _old_value(old[lookup])
        else:
            values = merged
            try:
                if unread:  # 못 읽은 값은 지우지 않고 이름만 줄여 남긴다
                    _replace_file("secrets.json", _json(unread))
                else:
                    (Path(HOME) / "secrets.json").unlink()
            except OSError:
                logging.warning("Could not remove v1 after migration")
                if writing:
                    raise VaultError("이전 비밀번호 파일을 정리하지 못했습니다.") from None
    return h, key, values


def has(name: str) -> bool:
    h = _header(Path(HOME) / "vault.json")
    if (Path(HOME) / "secrets.json").exists() and not (h and h["hello"]):
        with _locked():
            h = _header(Path(HOME) / "vault.json")
            if not (h and h["hello"]):
                try:
                    return name in _load(lookup=name)[2] or name in _legacy()
                except VaultError:
                    logging.warning("Using names from both vaults")
    return bool(h and name in h["names"]) or name in _legacy()


def get(name: str) -> str | None:
    with _locked():
        value = _load(lookup=name)[2].get(name)
    if value:
        USED.add(value)
    return value


def put(name: str, value: str) -> None:
    with _locked():
        h, key, values = _load(writing=True, replacing=name)
        values[name] = value
        if h and key:
            _write(h, key, values)
        else:
            _new(values, False)


def unlock() -> bytes:
    with _locked():
        _, key, _ = _load(confirm=True)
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


def set_hello(on: bool) -> None:
    with _locked():
        h = _header(Path(HOME) / "vault.json")
        if bool(h and h["hello"]) == on and not (Path(HOME) / "secrets.json").exists():
            return
        if on and not HELLO.available():
            raise HelloUnavailable()
        h, _, values = _load(confirm=True, writing=True)
        if bool(h and h["hello"]) == on:
            return
        _new(values, on)
        forget_key()
        if h:
            _discard(h["chip"], h["hello"])


def status() -> dict[str, str | bool | None]:
    result = dict(chip=None, hello=False, hello_available=HELLO.available(), broken=False)
    try:
        h = _header(Path(HOME) / "vault.json")
        if h:
            result.update(chip=h["chip"]["kind"], hello=bool(h["hello"]))
            _unwrap(h["chip"])
    except VaultBroken:
        result["broken"] = True
    except VaultError:
        logging.warning("Vault temporarily unavailable")
    return result


def reset() -> None:
    with _locked():
        forget_key()
        path = Path(HOME) / "vault.json"
        if path.exists():
            os.replace(path, path.with_name(f"vault.json.old-{time.time_ns()}"))
