"""Windows acceptance tests for secret_store v2. No desktop or live credentials."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import multiprocessing
import os
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from multiprocessing.synchronize import Barrier
from pathlib import Path
from types import ModuleType
from uuid import uuid4

import pytest
import pywintypes
import win32crypt
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


CN = "CN=QA-ONLY-CERT-ZEBRA"
SITE = "site:QA-ONLY-POLAR"
RRN = "rrn:QA-ONLY-ORCHID"
PASSWORD = "QA!!SYNTHETIC-CERT-PASSWORD!!"
NEW = "QA!!REPLACEMENT-PASSWORD!!"
VALUES = {CN: PASSWORD, SITE: "QA!!연금-TEST!!", RRN: "991399" + "9" * 7}
SPEC_VALUES = {"site:QA-한글": "QA-가나다", RRN: VALUES[RRN], CN: PASSWORD}
WRONG = b"QA-WRONG-KEY!".ljust(32, b"X")
NO_UI = 1  # CRYPTPROTECT_UI_FORBIDDEN
ENTROPY = b"gov-cert-login/v2"
WRAP_AAD = b"gov-cert-login/v2/wrap"
_protect = win32crypt.CryptProtectData
_unprotect = win32crypt.CryptUnprotectData
_replace = os.replace


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def unb64(value: str) -> bytes:
    raw = base64.b64decode(value, validate=True)
    assert b64(raw) == value
    return raw


def write_v1(home: Path, values: dict[str, str], *, bad: str | None = None) -> bytes:
    descriptions = {"rrn:": "gov-cert-login-rrn", "site:": "gov-cert-login-site"}
    entries = {}
    for name, value in values.items():
        desc = next((d for p, d in descriptions.items() if name.startswith(p)), "gov-cert-login")
        entries[name] = b64(_protect(value.encode(), desc, b"gov-cert-login/v1", None, None, NO_UI))
    if bad is not None:
        entries[bad] = b64(b"QA-NOT-A-DPAPI-BLOB")
    raw = json.dumps(entries, ensure_ascii=False).encode()
    (home / "secrets.json").write_bytes(raw)
    return raw


class FakeChip:
    """Share only key-existence markers across Windows spawn workers."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        directory.mkdir(exist_ok=True)
        self.kind = "tpm"
        self.aliases: dict[str, str] = {}
        self.busy: str | None = None
        self.fail_wrap = False
        self.wrap_failed = False
        self.slow = False

    def create(self) -> tuple[str, str]:
        name = f"gov-cert-login-{uuid4().hex}"
        (self.directory / name).touch(exist_ok=False)
        return self.kind, name

    def _entropy(self, kind: str, name: str) -> bytes:
        original = self.aliases.get(name, name)
        if not (self.directory / original).is_file():
            raise KeyError(name)
        return f"QA-CHIP/{kind}/{original}".encode()

    def wrap(self, kind: str, name: str, data: bytes) -> bytes:
        if self.fail_wrap:
            self.wrap_failed = True
            raise OSError("QA chip wrap failed")
        return _protect(data, "QA chip", self._entropy(kind, name), None, None, NO_UI)

    def unwrap(self, kind: str, name: str, blob: bytes) -> bytes:
        if self.busy is not None:
            raise OSError(self.busy)
        if self.slow:
            time.sleep(0.15)
        entropy = self._entropy(kind, name)
        try:
            return _unprotect(blob, entropy, None, None, NO_UI)[1]
        except win32crypt.error as exc:
            raise OSError("QA invalid chip blob") from exc

    def delete(self, kind: str, name: str) -> None:
        (self.directory / name).unlink(missing_ok=True)


class RsaChip:
    """In-memory chip for wire-format tests only. No hardware or key files."""

    def __init__(self) -> None:
        self.keys: dict[tuple[str, str], rsa.RSAPrivateKey] = {}
        self.oaep = padding.OAEP(
            mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None
        )

    def create(self) -> tuple[str, str]:
        ident = ("tpm", f"gov-cert-login-{uuid4().hex}")
        self.keys[ident] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        return ident

    def wrap(self, kind: str, name: str, data: bytes) -> bytes:
        return self.keys[kind, name].public_key().encrypt(data, self.oaep)

    def unwrap(self, kind: str, name: str, blob: bytes) -> bytes:
        try:
            return self.keys[kind, name].decrypt(blob, self.oaep)
        except ValueError as exc:
            raise OSError("QA invalid RSA blob") from exc

    def delete(self, kind: str, name: str) -> None:
        self.keys.pop((kind, name), None)


class FakeHello:
    def __init__(self, cancelled: type[Exception]) -> None:
        self.cancelled = cancelled
        self.enabled = True
        self.cancel = False
        self.change_second = False
        self.keys: dict[str, bytes] = {}
        self.calls: list[tuple[str, bytes]] = []

    def available(self) -> bool:
        return self.enabled

    def create(self, name: str) -> None:
        self.keys[name] = os.urandom(32)

    def sign(self, name: str, challenge: bytes) -> bytes:
        self.calls.append((name, challenge))
        if self.cancel:
            raise self.cancelled("QA cancelled")
        assert isinstance(challenge, bytes) and len(challenge) == 32
        signature = hmac.digest(self.keys[name], challenge, hashlib.sha512)
        if self.change_second and len(self.calls) == 2:
            return bytes([signature[0] ^ 1]) + signature[1:]
        return signature

    def delete(self, name: str) -> None:
        self.keys.pop(name, None)


def check_dpapi_flags(args: tuple[object, ...], kwargs: dict[str, object], index: int) -> None:
    options = {k.lower(): v for k, v in kwargs.items()}
    entropy = args[index] if len(args) > index else options.get("optionalentropy", options.get("entropy"))
    if entropy == ENTROPY:
        flags = args[index + 3] if len(args) > index + 3 else options.get("flags", 0)
        assert isinstance(flags, int) and flags & NO_UI


class Files:
    """Inject write failures while retaining real Windows DPAPI."""

    def __init__(self, home: Path) -> None:
        self.vault = home / "vault.json"
        self.legacy = home / "secrets.json"
        self.substitute: bytes | None = None
        self.substituted = False
        self.fail_replace = False
        self.replace_failed = False

    def protect(self, *args: object, **kwargs: object) -> bytes:
        check_dpapi_flags(args, kwargs, 2)
        blob = _protect(*args, **kwargs)
        if self.substitute is not None:
            self.substituted = True
            return self.substitute
        return blob

    def unprotect(self, *args: object, **kwargs: object) -> tuple[str, bytes]:
        check_dpapi_flags(args, kwargs, 1)
        return _unprotect(*args, **kwargs)

    def replace(self, src: str, dst: str, **kwargs: object) -> None:
        if self.fail_replace and Path(dst).resolve() == self.vault.resolve():
            self.replace_failed = True
            raise PermissionError("QA replace denied")
        _replace(src, dst, **kwargs)

    def blob(self) -> bytes:
        outer = json.loads(self.vault.read_text(encoding="utf-8"))
        assert type(outer["v"]) is int and outer["v"] == 2
        return unb64(outer["data"])

    def contents(self) -> bytes:
        return _unprotect(self.blob(), ENTROPY, None, None, NO_UI)[1]

    def header(self) -> dict:
        return json.loads(self.contents().decode("utf-8"))

    def rewrite(self, inner: dict) -> None:
        blob = self.blob()
        desc, _ = _unprotect(blob, ENTROPY, None, None, NO_UI)
        changed = _protect(json.dumps(inner).encode(), desc, ENTROPY, None, None, NO_UI)
        self.vault.write_text(json.dumps({"v": 2, "data": b64(changed)}), encoding="utf-8")


@dataclass
class Rig:
    store: ModuleType
    home: Path
    files: Files
    chip: FakeChip
    hello: FakeHello

    def enable(self) -> None:
        self.store.put(CN, PASSWORD)
        self.store.set_hello(True)
        self.cold()

    def cold(self) -> None:
        self.store.forget_key()
        self.hello.calls.clear()


def install(home: Path, patch: pytest.MonkeyPatch) -> Rig:
    for var in ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOME"):
        patch.setenv(var, str(home))
    files = Files(home)
    patch.setattr(win32crypt, "CryptProtectData", files.protect)
    patch.setattr(win32crypt, "CryptUnprotectData", files.unprotect)
    patch.setattr(os, "replace", files.replace)
    import secret_store

    chip = FakeChip(home / "qa-chip")
    hello = FakeHello(secret_store.HelloCancelled)
    patch.setattr(secret_store, "HOME", str(home))
    patch.setattr(secret_store, "CHIP", chip)
    patch.setattr(secret_store, "HELLO", hello)
    return Rig(secret_store, home, files, chip, hello)


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    # Isolate process state and imports of DPAPI / replace by value.
    previous = sys.modules.pop("secret_store", None)
    try:
        yield install(tmp_path, monkeypatch)
    finally:
        sys.modules.pop("secret_store", None)
        if previous is not None:
            sys.modules["secret_store"] = previous


@pytest.fixture
def rsa_chip(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> RsaChip:
    chip = RsaChip()
    monkeypatch.setattr(rig.store, "CHIP", chip)
    return chip


def body_aad(header: dict) -> bytes:
    fields = {k: header[k] for k in ("chip", "hello", "names")}
    fields["v"] = 2
    return json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def hello_cipher(hello: FakeHello, info: dict[str, str]) -> AESGCM:
    challenge = unb64(info["challenge"])
    assert len(challenge) == 32
    signature = hello.sign(info["name"], challenge)
    kdf = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=challenge, info=b"gov-cert-login/v2/hello"
    )
    return AESGCM(kdf.derive(signature))


def read_spec(files: Files, chip: RsaChip, hello: FakeHello, on: bool) -> dict[str, str]:
    header = files.header()
    meta = header["chip"]
    assert meta["kind"] == "tpm" and meta["name"].startswith("gov-cert-login-")
    wrapped = unb64(meta["wrapped"])
    assert len(wrapped) == 256
    key = chip.unwrap(meta["kind"], meta["name"], wrapped)
    if on:
        assert len(key) == 12 + 32 + 16
        cipher = hello_cipher(hello, header["hello"])
        key = cipher.decrypt(key[:12], key[12:], WRAP_AAD)
    else:
        assert header["hello"] is None
    assert len(key) == 32
    nonce, ct = unb64(header["nonce"]), unb64(header["ct"])
    assert len(nonce) == 12 and len(ct) >= 16
    plaintext = AESGCM(key).decrypt(nonce, ct, body_aad(header))
    values = json.loads(plaintext.decode("utf-8"))
    assert header["names"] == sorted(values)
    return values


def write_spec(files: Files, chip: RsaChip, hello: FakeHello, on: bool) -> bytes:
    key = os.urandom(32)
    payload = key
    info = None
    if on:
        info = {"name": f"QA-hello-{uuid4().hex}", "challenge": b64(os.urandom(32))}
        hello.create(info["name"])
        iv = os.urandom(12)
        payload = iv + hello_cipher(hello, info).encrypt(iv, key, WRAP_AAD)
    kind, name = chip.create()
    nonce = os.urandom(12)
    header = {
        "names": sorted(SPEC_VALUES),
        "chip": {"kind": kind, "name": name, "wrapped": b64(chip.wrap(kind, name, payload))},
        "hello": info,
        "nonce": b64(nonce),
    }
    plaintext = json.dumps(SPEC_VALUES, ensure_ascii=False).encode()
    header["ct"] = b64(AESGCM(key).encrypt(nonce, plaintext, body_aad(header)))
    blob = _protect(json.dumps(header).encode(), "QA", ENTROPY, None, None, NO_UI)
    files.vault.write_text(json.dumps({"v": 2, "data": b64(blob)}), encoding="utf-8")
    return key


@pytest.mark.parametrize("on", [False, True])
def test_spec_reads_store_file(rig: Rig, rsa_chip: RsaChip, on: bool) -> None:
    for name, value in SPEC_VALUES.items():
        rig.store.put(name, value)
    if on:
        rig.store.set_hello(True)
    assert read_spec(rig.files, rsa_chip, rig.hello, on) == SPEC_VALUES


@pytest.mark.parametrize("on", [False, True])
def test_store_reads_spec_file(rig: Rig, rsa_chip: RsaChip, on: bool) -> None:
    key = write_spec(rig.files, rsa_chip, rig.hello, on)
    rig.cold()
    assert rig.store.unlock() == key
    assert len(rig.hello.calls) == int(on)
    rig.cold()
    for name, value in SPEC_VALUES.items():
        assert rig.store.get(name) == value


@pytest.mark.parametrize("kind", ["tpm", "software"])
def test_round_trip(rig: Rig, kind: str) -> None:
    s = rig.store
    rig.chip.kind = kind
    assert s.status() == dict(chip=None, hello=False, hello_available=True, broken=False)
    assert s.get(CN) is None and not s.has(CN)
    for name, value in VALUES.items():
        s.put(name, value)
    rig.cold()
    assert s.status() == dict(chip=kind, hello=False, hello_available=True, broken=False)
    for name, value in VALUES.items():
        assert s.has(name) and s.get(name) == value
    s.put(CN, NEW)
    rig.cold()
    assert s.get(CN) == NEW
    assert s.get(SITE) == VALUES[SITE]


def test_used_records_only_nonempty_retrieved_values(rig: Rig) -> None:
    s = rig.store
    s.put(CN, PASSWORD)
    s.put(SITE, NEW)
    s.put(RRN, "")
    assert s.has(SITE) and s.get("missing") is None and s.get(RRN) == ""
    assert not s.USED
    assert s.get(CN) == s.get(CN) == PASSWORD
    assert s.USED == {PASSWORD}


@pytest.mark.parametrize("on", [False, True])
def test_disk_and_dpapi_boundaries(rig: Rig, on: bool) -> None:
    s, f = rig.store, rig.files
    s.put(CN, PASSWORD)
    if on:
        s.set_hello(True)
    disk, inner = f.vault.read_bytes(), f.contents()
    for text in (CN, PASSWORD):
        for encoded in (text.encode(), text.encode("utf-16le"), base64.b64encode(text.encode())):
            assert encoded not in disk
            if text == PASSWORD:
                assert encoded not in inner
    header = json.loads(inner)
    assert header["names"] == [CN]
    assert header["chip"]["kind"] == "tpm" and header["chip"]["wrapped"]
    assert header["chip"]["name"].startswith("gov-cert-login-")
    assert header["ct"] and header["nonce"]
    if on:
        assert header["hello"]["name"] and header["hello"]["challenge"]
    else:
        assert header["hello"] is None
    rig.cold()
    key = s.unlock()
    assert isinstance(key, bytes) and len(key) == 32
    assert key not in inner and b64(key).encode() not in inner
    chip = header["chip"]
    chip_output = rig.chip.unwrap(chip["kind"], chip["name"], unb64(chip["wrapped"]))
    if on:
        assert len(chip_output) > len(key) and key not in chip_output
    else:
        assert chip_output == key


def test_successful_hello_with_different_signature_cannot_unlock(rig: Rig) -> None:
    rig.enable()
    s, h = rig.store, rig.hello
    assert s.get(CN) == PASSWORD
    name, challenge = h.calls[-1]
    original = h.keys[name]
    h.keys[name] = os.urandom(32)
    rig.cold()
    with pytest.raises(s.VaultError):
        s.get(CN)
    assert (name, challenge) in h.calls
    h.keys[name] = original
    rig.cold()
    assert s.get(CN) == PASSWORD


@pytest.mark.parametrize("field", ["names", "chip", "hello", "remove_hello"])
def test_header_is_authenticated_even_with_correct_key(rig: Rig, field: str) -> None:
    rig.enable()
    s, f = rig.store, rig.files
    key = s.unlock()
    rig.cold()
    inner = f.header()
    # Aliases keep the underlying chip key and signature unchanged.
    if field == "names":
        inner["names"].append(SITE)
    elif field == "chip":
        alias = f"gov-cert-login-{uuid4().hex}"
        rig.chip.aliases[alias] = inner["chip"]["name"]
        inner["chip"]["name"] = alias
    elif field == "hello":
        alias = f"QA-hello-{uuid4().hex}"
        rig.hello.keys[alias] = rig.hello.keys[inner["hello"]["name"]]
        inner["hello"]["name"] = alias
    else:
        inner["hello"] = None
    f.rewrite(inner)
    with pytest.raises(s.VaultError):
        s.use_key(key)
        s.get(CN)


def test_nonce_changes_on_every_write(rig: Rig) -> None:
    seen = set()
    for value in (PASSWORD, NEW, PASSWORD, NEW, PASSWORD):
        rig.store.put(CN, value)
        nonce = json.dumps(rig.files.header()["nonce"])
        assert nonce not in seen
        seen.add(nonce)


def test_status_and_has_do_not_prompt(rig: Rig) -> None:
    rig.enable()
    rig.hello.cancel = True
    assert rig.store.has(CN) and not rig.store.has(SITE)
    assert rig.store.status() == dict(chip="tpm", hello=True, hello_available=True, broken=False)
    assert not rig.hello.calls


def test_use_key_and_forget_key(rig: Rig) -> None:
    rig.enable()
    s = rig.store
    key = s.unlock()
    assert len(rig.hello.calls) == 1
    rig.cold()
    rig.hello.cancel = True
    s.use_key(key)
    assert s.get(CN) == PASSWORD
    s.put(SITE, NEW)
    assert s.get(SITE) == NEW
    assert not rig.hello.calls
    s.forget_key()
    with pytest.raises(s.HelloCancelled):
        s.get(SITE)
    assert rig.hello.calls


def assert_redacted(error: Exception, *keys: bytes) -> None:
    forbidden = [PASSWORD, NEW]
    for key in keys:
        forbidden.extend([repr(key)[2:-1], key.hex(), key.hex().upper(), b64(key)])
    for message in (str(error), repr(error)):
        assert all(token not in message for token in forbidden)


def test_wrong_key_is_rejected_without_prompt_or_disclosure(rig: Rig) -> None:
    rig.enable()
    s = rig.store
    original = rig.files.vault.read_bytes()
    with pytest.raises(s.VaultError) as exc:
        s.use_key(WRONG)
        s.get(CN)
    assert_redacted(exc.value, WRONG)
    assert not rig.hello.calls
    assert rig.files.vault.read_bytes() == original


@pytest.mark.parametrize("operation", ["get", "put", "unlock", "enable", "disable"])
def test_cancel_preserves_vault(rig: Rig, operation: str) -> None:
    s = rig.store
    if operation == "enable":
        s.put(CN, PASSWORD)
        rig.cold()
    else:
        rig.enable()
    before = rig.files.vault.read_bytes()
    rig.hello.cancel = True
    with pytest.raises(s.HelloCancelled) as exc:
        if operation == "get":
            s.get(CN)
        elif operation == "put":
            s.put(CN, NEW)
        elif operation == "unlock":
            s.unlock()
        else:
            s.set_hello(operation == "enable")
    assert isinstance(exc.value, s.VaultError)
    assert_redacted(exc.value)
    assert rig.hello.calls and rig.files.vault.read_bytes() == before
    rig.hello.cancel = False
    rig.cold()
    assert s.get(CN) == PASSWORD


def test_toggle_rotates_keys_and_same_state_is_noop(rig: Rig) -> None:
    s = rig.store
    s.put(CN, PASSWORD)
    keys = [s.unlock()]
    for on in (True, False):
        rig.cold()
        s.set_hello(on)
        if on:
            info = rig.files.header()["hello"]
            assert rig.hello.calls == [(info["name"], unb64(info["challenge"]))] * 2
        else:
            assert len(rig.hello.calls) == 1
        rig.cold()
        before = rig.files.vault.read_bytes()
        s.set_hello(on)
        assert not rig.hello.calls and rig.files.vault.read_bytes() == before
        assert s.status()["hello"] is on
        key = s.unlock()
        assert len(key) == 32 and key not in keys
        keys.append(key)
        rig.cold()
        assert s.get(CN) == PASSWORD
        assert bool(rig.hello.calls) is on


def test_changed_second_signature_aborts_enable(rig: Rig) -> None:
    s, h = rig.store, rig.hello
    s.put(CN, PASSWORD)
    rig.cold()
    before = rig.files.vault.read_bytes()
    h.change_second = True
    with pytest.raises(s.HelloUnavailable) as exc:
        s.set_hello(True)
    assert isinstance(exc.value, s.VaultError)
    assert_redacted(exc.value)
    assert len(h.calls) == 2 and h.calls[0] == h.calls[1]
    assert rig.files.vault.read_bytes() == before
    rig.cold()
    assert s.status()["hello"] is False and not s.status()["broken"]
    assert s.get(CN) == PASSWORD and not h.calls


@pytest.mark.parametrize("on", [True, False])
@pytest.mark.parametrize("fault", ["write", "verify", "chip"])
def test_failed_toggle_keeps_previous_vault_usable(rig: Rig, on: bool, fault: str) -> None:
    s, f = rig.store, rig.files
    if on:
        s.put(CN, PASSWORD)
    else:
        rig.enable()
    rig.cold()
    original = f.vault.read_bytes()
    if fault == "write":
        f.fail_replace = True
    elif fault == "verify":
        f.substitute = _protect(b"QA invalid candidate", "QA", ENTROPY, None, None, NO_UI)
    else:
        rig.chip.fail_wrap = True
    with pytest.raises((s.VaultError, OSError)):
        s.set_hello(on)
    assert {"write": f.replace_failed, "verify": f.substituted, "chip": rig.chip.wrap_failed}[fault]
    f.fail_replace = rig.chip.fail_wrap = False
    f.substitute = None
    assert f.vault.read_bytes() == original
    rig.cold()
    assert s.status()["hello"] is not on and not s.status()["broken"]
    assert s.get(CN) == PASSWORD
    assert bool(rig.hello.calls) is not on


@pytest.mark.parametrize("existing", [False, True])
def test_unavailable_hello_cannot_enable(rig: Rig, existing: bool) -> None:
    s = rig.store
    rig.hello.enabled = False
    if existing:
        s.put(CN, PASSWORD)
        before = rig.files.vault.read_bytes()
    rig.cold()
    assert s.status()["hello_available"] is False
    with pytest.raises(s.HelloUnavailable) as exc:
        s.set_hello(True)
    assert isinstance(exc.value, s.VaultError)
    assert not rig.hello.calls
    if existing:
        assert rig.files.vault.read_bytes() == before
    rig.cold()
    assert s.status()["hello"] is False
    assert s.get(CN) == (PASSWORD if existing else None)


@pytest.mark.parametrize("failure", ["missing_chip", "unreadable_file"])
def test_broken_vault(rig: Rig, failure: str) -> None:
    s = rig.store
    s.put(CN, PASSWORD)
    rig.cold()
    if failure == "missing_chip":
        chip = rig.files.header()["chip"]
        rig.chip.delete(chip["kind"], chip["name"])
    else:
        rig.files.vault.write_bytes(b"QA invalid vault")
    with pytest.raises(s.VaultBroken) as exc:
        s.get(CN)
    assert isinstance(exc.value, s.VaultError)
    assert s.status()["broken"] is True


def test_busy_chip_is_recoverable_and_errors_are_redacted(rig: Rig) -> None:
    s = rig.store
    s.put(CN, PASSWORD)
    key = s.unlock()
    rig.cold()
    rig.chip.busy = f"QA busy {PASSWORD} {key!r} {key.hex()} {b64(key)}"
    with pytest.raises(s.VaultError) as exc:
        s.get(CN)
    assert not isinstance(exc.value, s.VaultBroken)
    assert_redacted(exc.value, key)
    assert s.status()["broken"] is False
    rig.chip.busy = None
    rig.cold()
    assert s.get(CN) == PASSWORD


def test_reset_archives_and_starts_empty(rig: Rig) -> None:
    rig.enable()
    s = rig.store
    before = rig.files.vault.read_bytes()
    s.reset()
    archive, = rig.home.glob("vault.json.old-*")
    assert archive.read_bytes() == before
    assert not s.has(CN) and s.get(CN) is None
    assert s.status()["broken"] is False
    s.put(SITE, NEW)
    rig.cold()
    assert s.get(SITE) == NEW and s.get(CN) is None


@pytest.mark.parametrize("entry", ["has", "get", "put", "set_hello", "unlock"])
def test_v1_migration_entry_points(rig: Rig, entry: str) -> None:
    s = rig.store
    write_v1(rig.home, VALUES)
    if entry == "has":
        assert s.has(CN)
    elif entry == "get":
        assert s.get(CN) == PASSWORD
    elif entry == "put":
        s.put("QA-extra", NEW)
    elif entry == "set_hello":
        s.set_hello(True)
    else:
        assert len(s.unlock()) == 32
    assert rig.files.vault.is_file() and not rig.files.legacy.exists()
    assert not list(rig.home.glob("secrets.json*"))
    rig.cold()
    for name, value in VALUES.items():
        assert s.get(name) == value
    if entry == "put":
        assert s.get("QA-extra") == NEW
    if entry == "set_hello":
        assert s.status()["hello"] is True


def test_partial_v1_preserves_every_byte_and_uses_readable_entries(rig: Rig) -> None:
    s = rig.store
    s.put(SITE, NEW)
    original = write_v1(rig.home, {CN: PASSWORD}, bad=RRN)
    assert s.has(CN) and s.has(SITE) and s.has(RRN)
    assert s.get(CN) == PASSWORD and s.get(SITE) == NEW
    assert rig.files.legacy.read_bytes() == original


def test_unreadable_v1_entry_does_not_block_saving(rig: Rig) -> None:
    s, f = rig.store, rig.files
    original = write_v1(rig.home, {CN: PASSWORD}, bad=RRN)
    s.put(SITE, NEW)
    assert f.legacy.read_bytes() == original
    rig.cold()
    assert s.get(CN) == PASSWORD and s.get(SITE) == NEW and s.has(RRN)
    with pytest.raises(s.VaultError):
        s.get(RRN)
    s.put(CN, NEW)
    assert s.get(CN) == NEW  # the kept v1 file must not win again
    f.fail_replace = True
    with pytest.raises(s.VaultError):
        s.put(RRN, VALUES[RRN])
    f.fail_replace = False
    assert f.legacy.read_bytes() == original
    s.put(RRN, VALUES[RRN])
    assert s.get(RRN) == VALUES[RRN] and s.get(CN) == NEW and not f.legacy.exists()


@pytest.mark.parametrize("entry", ["get", "put"])
def test_v1_saved_by_old_version_during_migration_survives(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    s, f = rig.store, rig.files
    write_v1(rig.home, {CN: PASSWORD})
    real = os.replace

    def replace(src: str, dst: str, **kwargs: object) -> None:
        real(src, dst, **kwargs)
        monkeypatch.setattr(os, "replace", real)
        write_v1(rig.home, {CN: NEW, RRN: VALUES[RRN]})  # old program saves right here

    monkeypatch.setattr(os, "replace", replace)
    if entry == "get":
        s.get(CN)
    else:
        s.put(SITE, NEW)
    assert f.legacy.exists()
    rig.cold()
    assert s.get(CN) == NEW and s.get(RRN) == VALUES[RRN] and not f.legacy.exists()


@pytest.mark.parametrize("on", [True, False])
def test_interrupt_right_after_replace_keeps_vault(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, on: bool
) -> None:
    s = rig.store
    if on:
        s.put(CN, PASSWORD)
    else:
        rig.enable()
    real = os.replace

    def replace(src: str, dst: str, **kwargs: object) -> None:
        real(src, dst, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(KeyboardInterrupt):
        s.set_hello(on)
    monkeypatch.setattr(os, "replace", real)
    rig.cold()
    assert s.get(CN) == PASSWORD and not s.status()["broken"]


@pytest.mark.parametrize("state", ["locked", "malformed"])
def test_bad_v1_file_does_not_block_vault(rig: Rig, state: str) -> None:
    s, f = rig.store, rig.files
    s.put(CN, PASSWORD)
    original = write_v1(rig.home, {SITE: NEW}) if state == "locked" else b"{broken"
    f.legacy.write_bytes(original)
    if state == "locked":
        import win32con
        import win32file
        handle = win32file.CreateFile(str(f.legacy), win32con.GENERIC_READ, 0, None, win32con.OPEN_EXISTING, 0, None)
        assert s.get(CN) == PASSWORD and not s.has("missing")
        handle.Close()
        assert s.get(SITE) == NEW and not f.legacy.exists()
    else:
        assert s.get(CN) == PASSWORD and s.has(CN)
        s.put(SITE, NEW)
        assert s.get(SITE) == NEW and f.legacy.read_bytes() == original


def test_old_program_changing_one_entry_keeps_newer_vault_values(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    s, f = rig.store, rig.files
    write_v1(rig.home, {CN: PASSWORD}, bad=RRN)
    s.put(SITE, "QA-site")
    s.put(CN, NEW)
    old = json.loads(f.legacy.read_bytes())
    write_v1(rig.home, {"QA-added": "QA-c"})
    f.legacy.write_text(json.dumps(old | json.loads(f.legacy.read_bytes())), encoding="utf-8")
    rig.cold()
    assert s.get("QA-added") == "QA-c" and s.get(CN) == NEW
    s.put(SITE, NEW)
    assert s.get(CN) == NEW and s.get("QA-added") == "QA-c" and f.legacy.exists()


@pytest.mark.parametrize("known", [True, False])
def test_temporarily_unreadable_v1_entry_is_retried(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, known: bool
) -> None:
    s, f = rig.store, rig.files
    if known:
        s.put(CN, PASSWORD)
    original = write_v1(rig.home, {CN: NEW})
    blob = base64.b64decode(json.loads(original)[CN])
    real = win32crypt.CryptUnprotectData

    def flaky(data: bytes, *args: object) -> tuple[str, bytes]:
        if data == blob:
            raise pywintypes.error(5, "QA", "temporary")
        return real(data, *args)

    monkeypatch.setattr(win32crypt, "CryptUnprotectData", flaky)
    s.put(SITE, "QA-site")
    assert f.legacy.read_bytes() == original
    with pytest.raises(s.VaultError):
        s.get(CN)
    monkeypatch.setattr(win32crypt, "CryptUnprotectData", real)
    assert s.get(CN) == NEW and not f.legacy.exists() and s.get(SITE) == "QA-site"


def test_cached_key_does_not_write_when_chip_key_is_gone(rig: Rig) -> None:
    rig.enable()
    s = rig.store
    s.use_key(s.unlock())
    original, before = write_v1(rig.home, {SITE: NEW}), rig.files.vault.read_bytes()
    chip = rig.files.header()["chip"]
    rig.chip.delete(chip["kind"], chip["name"])
    with pytest.raises(s.VaultBroken):
        s.put(CN, NEW)
    assert rig.files.legacy.read_bytes() == original and rig.files.vault.read_bytes() == before


def test_hello_enabled_while_waiting_is_not_prompted_under_lock(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.enable()
    s = rig.store
    monkeypatch.setattr(s, "_authorize", lambda: None)  # saw "off" just before another process enabled it
    with pytest.raises(s.VaultError):
        s.get(CN)
    assert not rig.hello.calls


def test_reset_only_broken_keeps_healthy_vault(rig: Rig) -> None:
    s = rig.store
    s.put(CN, PASSWORD)
    with pytest.raises(s.VaultError):
        s.reset(only_broken=True)
    assert s.get(CN) == PASSWORD
    rig.files.vault.write_bytes(b"broken")
    s.reset(only_broken=True)
    assert not rig.files.vault.exists()


def test_stale_v1_value_from_slow_old_program_does_not_return(rig: Rig) -> None:
    s, f = rig.store, rig.files
    first = write_v1(rig.home, {CN: PASSWORD}, bad=RRN)
    s.put(SITE, "QA-site")
    write_v1(rig.home, {CN: "QA-b"}, bad=RRN)
    assert s.get(CN) == "QA-b"
    s.put(SITE, "QA-site2")  # b is now merged
    s.put(CN, NEW)
    f.legacy.write_bytes(first)  # a slow old program writes the first value back
    rig.cold()
    assert s.get(CN) == NEW
    s.put(SITE, "QA-site3")
    assert s.get(CN) == NEW


def test_leftover_v1_is_kept_when_chip_key_is_gone(rig: Rig) -> None:
    s, f = rig.store, rig.files
    original = write_v1(rig.home, {CN: PASSWORD})
    s.get(CN)
    rig.enable()
    s.use_key(s.unlock())
    f.legacy.write_bytes(original)
    chip = f.header()["chip"]
    rig.chip.delete(chip["kind"], chip["name"])
    s.get(CN)
    assert f.legacy.read_bytes() == original


def test_malformed_v1_text_does_not_block_vault(rig: Rig) -> None:
    s, f = rig.store, rig.files
    s.put(CN, PASSWORD)
    f.legacy.write_text(json.dumps({SITE: "\ud800"}), encoding="utf-8")
    assert s.get(CN) == PASSWORD and s.has(CN) and f.legacy.exists()
    with pytest.raises(s.VaultError):
        s.get(SITE)


def test_has_sees_names_moved_while_waiting(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import contextmanager
    s, f = rig.store, rig.files
    write_v1(rig.home, {CN: PASSWORD})
    real = s._locked

    @contextmanager
    def locked():
        monkeypatch.setattr(s, "_locked", real)
        s.set_hello(True)
        with real():
            yield

    monkeypatch.setattr(s, "_locked", locked)
    assert s.has(CN) and not f.legacy.exists()


def test_busy_chip_still_reads_unmoved_v1(rig: Rig) -> None:
    s = rig.store
    s.put(CN, PASSWORD)
    original = write_v1(rig.home, {SITE: NEW})
    rig.chip.busy = "QA busy"
    assert s.get(SITE) == NEW and rig.files.legacy.read_bytes() == original


def test_lost_hello_key_is_reported_broken(rig: Rig) -> None:
    rig.enable()
    rig.hello.keys.clear()
    with pytest.raises(rig.store.VaultBroken):
        rig.store.get(CN)
    assert rig.store.status()["broken"] is True


def test_waiting_for_hello_does_not_block_others(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    rig.enable()
    s = rig.store
    key = s.unlock()
    rig.cold()
    entered, release = threading.Event(), threading.Event()
    sign = rig.hello.sign

    def wait(name: str, challenge: bytes) -> bytes:
        entered.set()
        assert release.wait(10)
        return sign(name, challenge)

    monkeypatch.setattr(rig.hello, "sign", wait)
    monkeypatch.setattr(s, "LOCK_WAIT", 2)
    waiter = threading.Thread(target=s.unlock, daemon=True)
    waiter.start()
    assert entered.wait(5)
    try:
        s.use_key(key)
        assert s.get(CN) == PASSWORD
        s.put(SITE, NEW)
    finally:
        release.set()
        waiter.join(5)
    assert s.get(SITE) == NEW


def test_unanswered_hello_returns(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    s = rig.store
    hello = s._Hello()

    async def never(*_: object) -> bytes:
        await asyncio.sleep(3)
        return b""

    monkeypatch.setattr(hello, "_request", never)
    monkeypatch.setattr(s, "HELLO_WAIT", 0.2)
    started = time.monotonic()
    with pytest.raises(s.HelloCancelled):
        hello.sign("QA", b"x" * 32)
    assert time.monotonic() - started < 2


@pytest.mark.parametrize("on", [False, True])
@pytest.mark.parametrize("entry", ["has", "get", "put", "unlock", "set_hello"])
def test_reappearing_v1_wins_and_preserves_unrelated_values(
    rig: Rig, on: bool, entry: str
) -> None:
    s = rig.store
    write_v1(rig.home, {CN: PASSWORD})
    assert s.get(CN) == PASSWORD and not rig.files.legacy.exists()
    # SITE exists only in v2. The returning v1 updates CN and adds RRN.
    s.put(SITE, VALUES[SITE])
    if on:
        s.set_hello(True)
    rig.cold()
    original = write_v1(rig.home, {CN: NEW, RRN: VALUES[RRN]})
    if entry == "has":
        assert s.has(RRN) and s.has(SITE) and s.has(CN) and not s.has("missing")
        assert not rig.hello.calls
        if on:
            assert rig.files.legacy.read_bytes() == original
            assert s.get(CN) == NEW
    elif entry == "put":
        s.put("QA-extra", PASSWORD)
    elif entry == "unlock":
        assert len(s.unlock()) == 32
    elif entry == "set_hello":
        s.set_hello(not on)
    else:
        assert s.get(CN) == NEW
    enabling = entry == "set_hello" and not on
    assert len(rig.hello.calls) == (2 if enabling else int(on))
    assert not rig.files.legacy.exists()
    rig.cold()
    assert s.status()["hello"] is (not on if entry == "set_hello" else on)
    expected = {**VALUES, CN: NEW}
    if entry == "put":
        expected["QA-extra"] = PASSWORD
    assert rig.files.header()["names"] == sorted(expected)
    for name, value in expected.items():
        assert s.has(name) and s.get(name) == value


def test_migration_readback_mismatch_keeps_v1(rig: Rig) -> None:
    s, f = rig.store, rig.files
    s.put(CN, PASSWORD)
    s.put(SITE, VALUES[SITE])
    rig.cold()
    # A readable candidate with both names, but only the first value matches.
    f.substitute = f.blob()
    original = write_v1(rig.home, {CN: PASSWORD, SITE: NEW})
    assert s.get(SITE) == NEW
    assert f.substituted and f.legacy.read_bytes() == original
    f.substitute = None
    rig.cold()
    assert s.get(SITE) == NEW and not f.legacy.exists()
    assert s.get(CN) == PASSWORD


def _writer(home: Path, ready: Barrier, name: str, value: str) -> None:
    with pytest.MonkeyPatch.context() as patch:
        child = install(home, patch)
        child.chip.slow = True
        ready.wait(timeout=8)
        child.store.put(name, value)


def test_two_processes_keep_both_puts(rig: Rig) -> None:
    rig.store.put(CN, PASSWORD)
    rig.cold()
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Barrier(2)
    writers = [
        ctx.Process(target=_writer, args=(rig.home, ready, name, VALUES[name]))
        for name in (SITE, RRN)
    ]
    deadline = time.monotonic() + 14
    try:
        for process in writers:
            process.start()
        for process in writers:
            process.join(max(0.0, deadline - time.monotonic()))
        assert [process.exitcode for process in writers] == [0, 0]
    finally:
        for process in writers:
            if process.is_alive():
                process.terminate()
                process.join(timeout=1)
    rig.cold()
    for name, value in VALUES.items():
        assert rig.store.get(name) == value
