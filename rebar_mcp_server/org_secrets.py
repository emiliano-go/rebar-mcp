"""Organisation secrets at rest: one authenticated envelope, one key source.

``orgs/<id>/secrets.json`` used to hold every value verbatim, protected only by
mode 0600. That protects against another OS user, not against the server's own
account, a backup, or any path bug that can read the file. Values are now
sealed with an HMAC-SHA256 encrypt-then-MAC envelope (stdlib only, so the
deployment gains no dependency):

    enc_key, mac_key = HMAC-SHA256(master, "enc"), HMAC-SHA256(master, "mac")
    keystream_i      = HMAC-SHA256(enc_key, nonce || counter_i)
    ct               = plaintext XOR keystream
    mac              = HMAC-SHA256(mac_key, header || aad || nonce || ct)

The associated data binds an envelope to its organisation and secret name, so a
ciphertext copied onto another name does not decrypt. The MAC is checked before
any plaintext is produced, and a value that is not an envelope is refused
rather than read as plaintext: after migration there is no plaintext path.

Key sources, first configured wins:
  REBAR_ORG_SECRET_KEY        the key itself (hex:..., base64:... or raw 32B)
  REBAR_ORG_SECRET_KMS        "module:function" - a KMS/HSM hook returning 32B
  REBAR_ORG_SECRET_KEY_FILE   a key file (default <root>/keys/org-secrets.key)
The default key file is created 0600 in a 0700 directory; an existing key file
that is group/other readable, or owned by another user, is refused instead of
used.
"""
import base64
import hashlib
import hmac
import importlib
import os
import secrets as _random

KEY_ENV = "REBAR_ORG_SECRET_KEY"
KMS_ENV = "REBAR_ORG_SECRET_KMS"
KEY_FILE_ENV = "REBAR_ORG_SECRET_KEY_FILE"
DEFAULT_KEY_REL = os.path.join("keys", "org-secrets.key")
ALG = "hmac-sha256-ctr"
VERSION = 1
_HEADER = b"rebar-org-secret\x00v1"


class SecretError(Exception):
    """A secrets store operation that must fail closed."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message

    def payload(self):
        return {"ok": False, "code": self.code, "error": self.message}


def _decode_key(text, where):
    raw = str(text or "").strip()
    if not raw:
        raise SecretError("secret_key_invalid", "%s is empty" % where)
    try:
        if raw.startswith("hex:"):
            key = bytes.fromhex(raw[4:])
        elif raw.startswith("base64:"):
            key = base64.urlsafe_b64decode(raw[7:] + "=" * (-len(raw[7:]) % 4))
        elif len(raw) == 64:
            key = bytes.fromhex(raw)
        else:
            key = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    except (ValueError, TypeError):
        raise SecretError("secret_key_invalid",
                          "%s is not a key" % where) from None
    if len(key) != 32:
        raise SecretError("secret_key_invalid",
                          "%s must be 32 bytes, got %d" % (where, len(key)))
    return key


def _read_key_file(path, create):
    if not os.path.exists(path):
        if not create:
            raise SecretError("secret_key_missing",
                              "the organisation secrets key is missing at %s"
                              % path)
        parent = os.path.dirname(path) or "."
        os.makedirs(parent, mode=0o700, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass  # another process won the race: read its key
        else:
            with os.fdopen(fd, "w") as fh:
                fh.write(_random.token_hex(32) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
    try:
        st = os.stat(path)
    except OSError:
        raise SecretError("secret_key_missing",
                          "the organisation secrets key is unreadable") from None
    if st.st_uid != os.geteuid():
        raise SecretError("secret_key_permissions",
                          "the organisation secrets key is owned by another user")
    if st.st_mode & 0o077:
        raise SecretError(
            "secret_key_permissions",
            "the organisation secrets key must be 0600 (is %04o)"
            % (st.st_mode & 0o777))
    try:
        with open(path, encoding="utf-8") as fh:
            return _decode_key(fh.read(), "the organisation secrets key file")
    except OSError:
        raise SecretError("secret_key_missing",
                          "the organisation secrets key is unreadable") from None


def _kms_key(root, org):
    spec = str(os.environ.get(KMS_ENV) or "").strip()
    if not spec:
        return None
    mod_name, _, attr = spec.partition(":")
    if not mod_name or not attr:
        raise SecretError("kms_invalid",
                          "%s must be module:function" % KMS_ENV)
    try:
        fn = getattr(importlib.import_module(mod_name), attr)
        key = fn(root=root, org=org, purpose="org-secrets")
    except SecretError:
        raise
    except Exception as exc:  # noqa: BLE001 - a KMS failure is a refusal
        raise SecretError("kms_unavailable",
                          "the KMS key hook failed (%s)"
                          % type(exc).__name__) from None
    if isinstance(key, str):
        key = _decode_key(key, "the KMS key")
    if not isinstance(key, (bytes, bytearray)) or len(key) != 32:
        raise SecretError("kms_invalid", "the KMS hook must return 32 bytes")
    return bytes(key)


def load_machine_key(root, env_name, file_env_name, default_rel):
    """A 32-byte key from an env value or a permissioned file.

    Shared with the audit anchor, which must use a key separate from the one
    that protects secrets: a compromised secrets key should not also let an
    attacker forge the evidence that the secrets were read.
    """
    env = os.environ.get(env_name)
    if env:
        return _decode_key(env, env_name)
    configured = os.environ.get(file_env_name)
    path = (os.path.abspath(configured) if configured
            else os.path.join(os.path.abspath(root), default_rel))
    return _read_key_file(path, create=not configured)


def load_key(root, org=None):
    """The 32-byte organisation-secrets key for this data root."""
    if not os.environ.get(KEY_ENV):
        kms = _kms_key(root, org)
        if kms is not None:
            return kms
    return load_machine_key(root, KEY_ENV, KEY_FILE_ENV, DEFAULT_KEY_REL)


def _subkeys(key):
    return (hmac.new(key, b"rebar-org-secrets-enc", hashlib.sha256).digest(),
            hmac.new(key, b"rebar-org-secrets-mac", hashlib.sha256).digest())


def _keystream(enc_key, nonce, size):
    out = bytearray()
    counter = 0
    while len(out) < size:
        out += hmac.new(enc_key, nonce + counter.to_bytes(8, "big"),
                        hashlib.sha256).digest()
        counter += 1
    return bytes(out[:size])


def _xor(data, stream):
    return bytes(a ^ b for a, b in zip(data, stream))


def aad(org, name):
    """Bind an envelope to its organisation and secret name."""
    return ("%s\x00%s" % (org, name)).encode("utf-8", "replace")


def is_envelope(value):
    return (isinstance(value, dict) and value.get("alg") == ALG
            and int(value.get("v") or 0) == VERSION)


def seal(key, value, aad_bytes=b""):
    """The envelope for one secret value."""
    if not isinstance(value, str):
        raise SecretError("secret_invalid", "a secret value must be text")
    nonce = os.urandom(16)
    enc_key, mac_key = _subkeys(key)
    raw = value.encode("utf-8")
    ct = _xor(raw, _keystream(enc_key, nonce, len(raw)))
    tag = hmac.new(mac_key, _HEADER + b"\x00" + aad_bytes + b"\x00"
                   + nonce + ct, hashlib.sha256).digest()
    return {"v": VERSION, "alg": ALG, "nonce": nonce.hex(),
            "ct": ct.hex(), "mac": tag.hex()}


def unseal(key, envelope, aad_bytes=b""):
    """The plaintext of one envelope; a refusal on anything else."""
    if not is_envelope(envelope):
        raise SecretError("secret_plaintext",
                          "the secret is not encrypted; refusing to read it")
    try:
        nonce = bytes.fromhex(str(envelope.get("nonce")))
        ct = bytes.fromhex(str(envelope.get("ct")))
        tag = bytes.fromhex(str(envelope.get("mac")))
    except (TypeError, ValueError):
        raise SecretError("secret_corrupt",
                          "the secret envelope is malformed") from None
    enc_key, mac_key = _subkeys(key)
    want = hmac.new(mac_key, _HEADER + b"\x00" + aad_bytes + b"\x00"
                    + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, want):
        raise SecretError("secret_unreadable",
                          "the secret cannot be decrypted with this key")
    try:
        return _xor(ct, _keystream(enc_key, nonce, len(ct))).decode("utf-8")
    except UnicodeDecodeError:
        raise SecretError("secret_corrupt",
                          "the secret envelope is malformed") from None
