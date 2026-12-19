"""Per-install DPAPI key. Never replace a missing key while encrypted chats exist.
Bind records to their location and authenticate files in bounded chunks."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import hashlib
import hmac
import json
import os
import struct
import tempfile

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

FILE_MAGIC = b"KTF1"
RECOVERY_MAGIC = b"KTRK1"          # 1.1.0: password only, no account list
RECOVERY_MAGIC2 = b"KTRK2"
CHUNK = 1 << 20
_ENTROPY = b"kakaotalk-pc-mcp/v1"
_NONCE = 12


class KeyMissing(RuntimeError):
    pass


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data):
    buf = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _dpapi(data, protect):
    crypt32 = ctypes.windll.crypt32
    src, _keep1 = _blob(data)
    ent, _keep2 = _blob(_ENTROPY)
    out = _Blob()
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    # (in, description, entropy, reserved, prompt, CRYPTPROTECT_UI_FORBIDDEN, out)
    if not fn(ctypes.byref(src), None, ctypes.byref(ent), None, None, 0x1,
              ctypes.byref(out)):
        raise OSError("Windows could not %s the key (error %d). Only the Windows "
                      "user that created it can open it; on another user or after "
                      "reinstalling Windows, restore it from the recovery file."
                      % ("protect" if protect else "open", ctypes.GetLastError()))
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


def _derive(master, label):
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                info=b"kakaotalk-pc-mcp/" + label).derive(master)


def _write_key(path, data, replace=False, keep_existing=False):
    """Write `path` atomically. An existing file is replaced only with
    `replace`; with `keep_existing` it wins silently (a concurrent first start
    keeps the key written first), otherwise FileExistsError is raised."""
    tmp = tempfile.NamedTemporaryFile(dir=os.path.dirname(path) or ".", delete=False)
    try:
        with tmp:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        (os.replace if replace else os.rename)(tmp.name, path)
    except OSError as e:
        os.remove(tmp.name)
        if not (keep_existing and isinstance(e, FileExistsError)):
            raise


class Vault:
    def __init__(self, key_path):
        self.key_path = key_path
        self._aes = None
        self._mac = None

    def exists(self):
        return os.path.exists(self.key_path)

    def create(self):
        """Make a new key. Callers must first make sure no encrypted data
        exists (see Accounts)."""
        try:
            _write_key(self.key_path, _dpapi(os.urandom(32), True), keep_existing=True)
        except FileExistsError:
            pass                      # another process made it first: use theirs
        self._aes = None
        return self.load()

    def load(self):
        if self._aes is None:
            if not self.exists():
                raise KeyMissing(
                    "The encryption key (%s) is missing, so saved chats cannot be "
                    "opened. Restore it with the recovery file (restore_key)."
                    % self.key_path)
            with open(self.key_path, "rb") as f:
                self._use(_dpapi(f.read(), False))
        return self

    def _use(self, master):
        self._aes = AESGCM(_derive(master, b"enc"))
        self._mac = _derive(master, b"mac")
        self._master = master

    def token(self, *parts) -> str:
        """Stable, non-reversible name for e.g. a room id."""
        self.load()
        msg = "\x1f".join(str(p) for p in parts).encode("utf-8")
        return hmac.new(self._mac, msg, hashlib.sha256).hexdigest()[:32]

    def check_value(self) -> str:
        """Identifies the key (stored with the data to detect a wrong key)."""
        return self.token("key-check")

    def seal(self, data: bytes, aad: bytes = b"") -> bytes:
        self.load()
        nonce = os.urandom(_NONCE)
        return nonce + self._aes.encrypt(nonce, data, aad)

    def open(self, blob: bytes, aad: bytes = b"") -> bytes:
        self.load()
        return self._aes.decrypt(bytes(blob[:_NONCE]), bytes(blob[_NONCE:]), aad)

    def seal_file(self, src, dst, aad: bytes = b""):
        self.load()
        with open(src, "rb") as fi, open(dst, "wb") as fo:
            fo.write(FILE_MAGIC)
            i = 0
            chunk = fi.read(CHUNK)
            while True:
                nxt = fi.read(CHUNK)
                last = not nxt
                ad = aad + struct.pack(">QB", i, last)
                sealed = self.seal(chunk, ad)
                fo.write(struct.pack(">I", len(sealed)) + sealed)
                if last:
                    break
                chunk, i = nxt, i + 1
            fo.flush()
            os.fsync(fo.fileno())

    def open_file(self, src, out, aad: bytes = b""):
        """Decrypt file `src`, writing plaintext to the open binary file
        `out`. Raises if anything was altered, truncated or reordered."""
        self.load()
        with open(src, "rb") as fi:
            if fi.read(len(FILE_MAGIC)) != FILE_MAGIC:
                raise ValueError("not an encrypted attachment: %s" % src)
            i = 0
            while True:
                head = fi.read(4)
                if len(head) != 4:
                    raise ValueError("encrypted attachment is truncated: %s" % src)
                sealed = fi.read(struct.unpack(">I", head)[0])
                last = fi.peek(1)[:1] == b""
                ad = aad + struct.pack(">QB", i, last)
                out.write(self.open(sealed, ad))
                if last:
                    return
                i += 1

    def open_legacy_line(self, line: str) -> str:
        """A log line written by the short-lived file-based version
        ("E1:" + base64, master key used directly, no associated data)."""
        import base64
        self.load()
        blob = base64.b64decode(line[3:])
        return AESGCM(self._master).decrypt(blob[:_NONCE], blob[_NONCE:], None).decode("utf-8")

    def export_recovery(self, password: str = "", accounts=()) -> bytes:
        """A recovery file for the master key. With `password` the content
        is wrapped (scrypt + AES-GCM); without one the file itself is the
        key, so whoever holds it can open the logs. `accounts` (KakaoTalk
        account ids) are recorded so restoring can require one of them to
        be logged in (a guard against mix-ups, not a protection: the format
        is public)."""
        if password and len(password) < 8:
            raise ValueError("Use a password of at least 8 characters.")
        self.load()
        payload = json.dumps({"key": self._master.hex(),
                              "accounts": sorted(set(accounts))}).encode()
        if not password:
            return RECOVERY_MAGIC2 + b"\x00" + payload
        salt = os.urandom(16)
        k = Scrypt(salt=salt, length=32, n=2 ** 15, r=8, p=1).derive(password.encode())
        nonce = os.urandom(_NONCE)
        return RECOVERY_MAGIC2 + b"\x01" + salt + nonce + AESGCM(k).encrypt(
            nonce, payload, RECOVERY_MAGIC2)

    @staticmethod
    def read_recovery(blob: bytes, password: str = ""):
        """(master key, account ids or None) from a recovery file."""
        def unwrap(body, aad):
            if not password:
                raise ValueError("This recovery file needs its password.")
            salt, nonce, ct = body[:16], body[16:16 + _NONCE], body[16 + _NONCE:]
            k = Scrypt(salt=salt, length=32, n=2 ** 15, r=8, p=1).derive(password.encode())
            try:
                return AESGCM(k).decrypt(nonce, ct, aad)
            except Exception:
                raise ValueError("Wrong password for this recovery file.")

        if blob.startswith(RECOVERY_MAGIC2):
            mode, body = blob[len(RECOVERY_MAGIC2):][:1], blob[len(RECOVERY_MAGIC2) + 1:]
            data = body if mode == b"\x00" else unwrap(body, RECOVERY_MAGIC2)
            try:
                d = json.loads(data)
                master = bytes.fromhex(d["key"])
            except Exception:
                raise ValueError("The recovery file is damaged.")
            if len(master) != 32:
                raise ValueError("The recovery file is damaged.")
            return master, d.get("accounts") or None
        if blob.startswith(RECOVERY_MAGIC):            # made by version 1.1.0
            return unwrap(blob[len(RECOVERY_MAGIC):], RECOVERY_MAGIC), None
        raise ValueError("Not a recovery file.")

    def restore(self, master: bytes, checks=(), registry=None, legacy=None):
        """Replace only a nonworking key, with proof from the saved data."""
        def matches(v):
            for check in checks:
                yield v.check_value() == check
            if registry is not None:
                try:
                    v.open(registry, b"accounts")
                    yield True
                except (InvalidTag, ValueError):
                    yield False
            if legacy:
                yield legacy(v)

        replace = self.exists()
        if replace:
            current = Vault(self.key_path)  # ignore any cached key
            with open(self.key_path, "rb") as f:
                protected = f.read()
            try:
                current._use(_dpapi(protected, False))
            except (OSError, ValueError):
                pass  # a different Windows installation
            if (not checks and registry is None and not legacy) or (current._aes and any(matches(current))):
                raise FileExistsError("A key already exists; it was not replaced.")
        recovered = Vault(self.key_path)
        recovered._use(master)
        if not all(matches(recovered)):
            raise KeyMissing("This recovery file does not match the saved chats.")
        _write_key(self.key_path, _dpapi(master, True), replace)
        self._aes = None
        return self.load()
