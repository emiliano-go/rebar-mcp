#!/usr/bin/env python3
"""Organisation secrets at rest: sealed, migrated, and refused when unreadable.

Gates:
  A at rest        no plaintext value (or its encoding) in secrets.json; the
                   key file is 0600 in a 0700 directory; a restart decrypts
  B migration      a legacy plaintext store is sealed on first use, and the
                   value survives
  C no fallback    a wrong key refuses; it never returns a ciphertext as text
  D key sources    env key and the KMS hook both work; a hook leaves no key
                   file behind
  E tamper / AAD   a modified envelope, or one moved to another name, refuses
  F permissions    a group/other-readable key file is refused, not used

Run: python3 tests/test_org_secrets.py
Needs the rebar checkout for core_py (REBAR_HOME, else sibling ../rebar).
Hermetic: temp data root under TMPDIR, no network.
"""
import json
import os
import stat
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
for _p in (ROOT, REBAR_HOME):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ["REBAR_TOTEM"] = "0"
BASE = tempfile.mkdtemp(prefix="rebar_org_secrets_")

from rebar_mcp_server.orgs import OrgStore  # noqa: E402

FAILS = []


def gate(name, cond, detail=""):
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(detail)[:200]),
          flush=True)
    if not cond:
        FAILS.append(name)


class Env:
    """Save and restore the environment names one gate touches."""

    NAMES = ("REBAR_ORG_SECRET_KEY", "REBAR_ORG_SECRET_KEY_FILE",
             "REBAR_ORG_SECRET_KMS")

    def __enter__(self):
        self.saved = {k: os.environ.get(k) for k in self.NAMES}
        for k in self.NAMES:
            os.environ.pop(k, None)
        return self

    def __exit__(self, *exc):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def fresh(tag):
    root = os.path.join(BASE, tag)
    os.makedirs(root)
    store = OrgStore(root)
    org = store.create("Secrets Org", "owner")["org"]["id"]
    return store, root, org


def secrets_file(root, org):
    return os.path.join(root, "orgs", org, "secrets.json")


def test_at_rest():
    with Env():
        store, root, org = fresh("atrest")
        value = "sk-live-very-secret-value"
        gate("A the secret is accepted",
             store.secret_set(org, "owner", "API_KEY", value).get("ok") is True)
        raw = open(secrets_file(root, org), encoding="utf-8").read()
        gate("A the value is not on disk", value not in raw, raw[:120])
        gate("A nor is any simple encoding of it",
             not any(enc in raw for enc in
                     (value.encode().hex(),)))
        doc = json.loads(raw)
        gate("A every stored entry is an envelope",
             all(isinstance(v, dict) and v.get("alg") for v in doc.values()),
             doc)
        gate("A secrets.json is 0600",
             stat.S_IMODE(os.stat(secrets_file(root, org)).st_mode) == 0o600)
        key = os.path.join(root, "keys", "org-secrets.key")
        gate("A the key file is 0600",
             stat.S_IMODE(os.stat(key).st_mode) == 0o600,
             oct(os.stat(key).st_mode))
        gate("A the key directory is 0700",
             stat.S_IMODE(os.stat(os.path.dirname(key)).st_mode) == 0o700,
             oct(os.stat(os.path.dirname(key)).st_mode))
        gate("A a restart decrypts",
             OrgStore(root).secret_value(org, "owner", "API_KEY").get(
                 "value") == value)
        listed = store.secrets_list(org, "owner")
        gate("A the list names the secret without its value",
             listed.get("secrets") == [{"name": "API_KEY", "set": True,
                                        "length": len(value)}], listed)
        lease = store.secret_lease(org, "owner", "API_KEY", audience="docs",
                                   ttl_s=30)
        gate("A a lease returns the value with an expiry",
             lease.get("value") == value and lease.get("expires") > 0,
             lease)
        events = [r.get("event") for r in store._audit_rows(org, 100)]
        gate("A set, access and lease are audited",
             {"secret.set", "secret.access", "secret.lease"} <= set(events),
             events)


def test_migration():
    with Env():
        store, root, org = fresh("migration")
        path = secrets_file(root, org)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"LEGACY": "plain-old-value"}, fh)
        os.chmod(path, 0o600)
        gate("B a legacy plaintext secret is still readable",
             store.secret_value(org, "owner", "LEGACY").get(
                 "value") == "plain-old-value")
        raw = open(path, encoding="utf-8").read()
        gate("B it was sealed in place", "plain-old-value" not in raw, raw)
        gate("B the migration is audited",
             "secret.migrate" in
             [r.get("event") for r in store._audit_rows(org, 100)])


def test_wrong_key():
    with Env() as env:
        store, root, org = fresh("wrongkey")
        store.secret_set(org, "owner", "K", "value-one")
        os.environ["REBAR_ORG_SECRET_KEY"] = "hex:" + "11" * 32
        out = store.secrets_list(org, "owner")
        gate("C a wrong key refuses the list",
             out.get("ok") is False and out.get("code") in
             ("secret_unreadable", "secret_key_invalid"), out)
        out = store.secret_value(org, "owner", "K")
        gate("C a wrong key refuses the value",
             out.get("ok") is False and "value" not in out, out)
        out = store.secret_set(org, "owner", "K2", "value-two")
        gate("C a wrong key refuses a write instead of discarding the store",
             out.get("ok") is False, out)


def test_key_sources():
    with Env():
        root = os.path.join(BASE, "envkey")
        os.makedirs(root)
        os.environ["REBAR_ORG_SECRET_KEY"] = "hex:" + "22" * 32
        store = OrgStore(root)
        org = store.create("Env Key Org", "owner")["org"]["id"]
        gate("D the env key seals",
             store.secret_set(org, "owner", "K", "env-value").get("ok") is True)
        gate("D no key file is written when the key is supplied",
             not os.path.exists(os.path.join(root, "keys", "org-secrets.key")))
        gate("D the same env key reads",
             store.secret_value(org, "owner", "K").get("value") == "env-value")
        os.environ.pop("REBAR_ORG_SECRET_KEY")
        gate("D without the key the value refuses rather than guesses",
             store.secret_value(org, "owner", "K").get("ok") is False)

    with Env():
        root = os.path.join(BASE, "kmskey")
        os.makedirs(root)
        mod = types.ModuleType("phase0_fake_kms")

        def get_key(root=None, org=None, purpose=None):
            assert purpose == "org-secrets", purpose
            return b"k" * 32

        mod.get_key = get_key
        sys.modules["phase0_fake_kms"] = mod
        os.environ["REBAR_ORG_SECRET_KMS"] = "phase0_fake_kms:get_key"
        try:
            store = OrgStore(root)
            org = store.create("KMS Org", "owner")["org"]["id"]
            gate("D the KMS hook seals",
                 store.secret_set(org, "owner", "K", "kms-value").get("ok")
                 is True)
            gate("D the KMS hook reads",
                 store.secret_value(org, "owner", "K").get("value")
                 == "kms-value")
            gate("D the KMS hook leaves no local key file",
                 not os.path.exists(os.path.join(root, "keys",
                                                 "org-secrets.key")))
        finally:
            sys.modules.pop("phase0_fake_kms", None)


def test_tamper_and_aad():
    with Env():
        store, root, org = fresh("tamper")
        store.secret_set(org, "owner", "A", "value-a")
        store.secret_set(org, "owner", "B", "value-b")
        path = secrets_file(root, org)
        doc = json.load(open(path, encoding="utf-8"))
        doc["A"], doc["B"] = doc["B"], doc["A"]
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        out = store.secret_value(org, "owner", "A")
        gate("E an envelope moved to another name refuses",
             out.get("ok") is False, out)
        doc = json.load(open(path, encoding="utf-8"))
        ct = doc["A"]["ct"]
        doc["A"]["ct"] = ("0" if ct[0] != "0" else "1") + ct[1:]
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        out = store.secret_value(org, "owner", "A")
        gate("E a modified envelope refuses", out.get("ok") is False, out)

    with Env():
        store, root, org = fresh("mixed")
        store.secret_set(org, "owner", "A", "value-a")
        path = secrets_file(root, org)
        doc = json.load(open(path, encoding="utf-8"))
        doc["INJECTED"] = "plaintext-claim"
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        out = store.secrets_list(org, "owner")
        gate("E a mixed plaintext/encrypted store refuses",
             out.get("ok") is False and out.get("code") == "store_corrupt",
             out)


def test_key_permissions():
    with Env():
        store, root, org = fresh("perms")
        store.secret_set(org, "owner", "K", "v")
        key = os.path.join(root, "keys", "org-secrets.key")
        os.chmod(key, 0o644)
        out = store.secrets_list(org, "owner")
        gate("F a world-readable key is refused",
             out.get("ok") is False
             and out.get("code") == "secret_key_permissions", out)
        os.chmod(key, 0o600)
        gate("F a 0600 key is used again",
             store.secrets_list(org, "owner").get("ok") is True)


def main():
    for fn in (test_at_rest, test_migration, test_wrong_key, test_key_sources,
               test_tamper_and_aad, test_key_permissions):
        print("\n--- %s ---" % fn.__name__, flush=True)
        fn()
    print("\n%d gate(s) failed" % len(FAILS))
    print("ORG-SECRETS-%s" % ("OK" if not FAILS else "FAILED"))
    import shutil
    shutil.rmtree(BASE, ignore_errors=True)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
