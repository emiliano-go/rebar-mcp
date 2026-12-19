"""The canonical citation digest, ``rebar-evidence-v2``.

An answer cites a record by ``(tool, id, digest)``.  The digest has to be
recomputable by anyone holding the answer and the archive, so the encoding is
fixed here and mirrored by rebar's independent checker
(``tool_system/verify_answer.py``, ``digest_of``).  The two implementations
deliberately share no code - a bug in one must not hide by agreeing with the
other - so this module and its cross-repo test are the contract:

  * the whole record is hashed, not the registry-declared projection: a field
    the registry did not declare can still change after the citation was
    made, and that change must invalidate it;
  * ``sort_keys`` makes mapping order irrelevant while list order stays
    significant;
  * ``separators=(",", ":")`` and ``ensure_ascii=False`` fix whitespace and
    Unicode escaping;
  * ``default=str`` gives non-JSON values (dates, decimals) one stable text
    form, and JSON's own typing keeps ``1``, ``1.0``, ``true`` and ``"1"``
    distinct.

The schema name is part of the hashed body, so a v1 projection digest can
never collide with a v2 full-record digest.
"""
import hashlib
import json

DIGEST_SCHEMA = "rebar-evidence-v2"


def digest_body(tool, rec):
    """The exact object that is hashed for one citation."""
    return {"schema": DIGEST_SCHEMA, "tool": str(tool),
            "id": str(rec.get("id")), "record": rec}


def digest_of(tool, rec):
    """SHA-256 over ``digest_body`` in canonical JSON, as a hex string.

    ``rec`` must be the record as the archive stores it: the verifier reads
    the archive again and hashes that row, so a digest over an answer-side
    enrichment (a joined field, a recomputed total) is not reproducible.
    """
    body = json.dumps(digest_body(tool, rec), sort_keys=True,
                      separators=(",", ":"), default=str,
                      ensure_ascii=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()
