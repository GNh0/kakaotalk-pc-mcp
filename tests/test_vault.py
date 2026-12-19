import io
import os

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from offline import PASSWORD


def test_record_and_token_binding(env):
    v = env.acc.key_ready()
    blob = v.seal(b"moon", b"101")
    assert v.seal(b"moon", b"101") != blob
    reopened = env.vault.Vault(v.key_path)
    assert reopened.open(blob, b"101") == b"moon"
    assert reopened.token("room", 101) == v.token("room", "101")
    assert v.token("room", 101) != v.token("msg", 101)
    with pytest.raises(InvalidTag):
        reopened.open(blob, b"102")
    with pytest.raises(InvalidTag):
        reopened.open(blob[:-1], b"101")


@pytest.mark.parametrize("length", [0, 1 << 20, (2 << 20) + 7])
def test_chunked_files(env, length):
    v = env.acc.key_ready()
    src, sealed = env.root / "file", env.root / "sealed"
    src.write_bytes(b"x" * length)
    v.seal_file(src, sealed, b"room")
    assert sealed.read_bytes().startswith(b"KTF1")
    dest = io.BytesIO()
    v.open_file(sealed, dest, b"room")
    assert dest.getvalue() == src.read_bytes()
    with pytest.raises(InvalidTag):
        v.open_file(sealed, io.BytesIO(), b"other")
    sealed.write_bytes(sealed.read_bytes()[:-1])
    with pytest.raises(InvalidTag):
        v.open_file(sealed, io.BytesIO(), b"room")


@pytest.mark.parametrize("password", ["", PASSWORD])
def test_current_recovery(env, password):
    v = env.acc.key_ready()
    blob = v.export_recovery(password, ["b", "a", "a"])
    assert blob.startswith(b"KTRK2" + bytes([bool(password)]))
    master, accounts = v.read_recovery(blob, password)
    assert accounts == ["a", "b"]
    restored = env.vault.Vault(str(env.root / "copy"))
    assert restored.restore(master).check_value() == v.check_value()
    with pytest.raises(FileExistsError):
        restored.restore(master)
    if password:
        with pytest.raises(ValueError, match="needs its password"):
            v.read_recovery(blob)
        with pytest.raises(ValueError, match="Wrong password"):
            v.read_recovery(blob, "not-the-password")


def test_legacy_recovery(env):
    salt, nonce, master = os.urandom(16), os.urandom(12), os.urandom(32)
    key = Scrypt(salt=salt, length=32, n=32768, r=8, p=1).derive(PASSWORD.encode())
    blob = b"KTRK1" + salt + nonce + AESGCM(key).encrypt(nonce, master, b"KTRK1")
    assert env.vault.Vault.read_recovery(blob, PASSWORD) == (master, None)


def test_invalid_recovery(env):
    v = env.acc.key_ready()
    with pytest.raises(ValueError, match="at least 8"):
        v.export_recovery("short")
    with pytest.raises(ValueError, match="Not a recovery"):
        v.read_recovery(b"no")
    with pytest.raises(ValueError, match="damaged"):
        v.read_recovery(b'KTRK2\x00{"key":"abcd"}')
