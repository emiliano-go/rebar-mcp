"""The databases layer: connect a file, ask it questions (ToolCtl mixin)."""
import os
import re

from tools import db_tool
from core_py.shared import BUILTIN_SPECS


class DbMixin:
    def _database_path_check(self, path, action="query"):
        """Authorise one concrete database file for this user.

        The manifest is re-read at every open, so this is the check that a
        path edited into databases.json (or a policy that changed after
        connect) has to pass again.
        """
        req = {
            "kind": "databases", "tool": "databases", "action": action,
            "mutation": action == "connect",
            "spec": BUILTIN_SPECS["databases"]}
        if path:
            req["path"] = path
        ok, note = self.policy.allowed(self.user, req)
        return ok, note

    def _database_command(self, text, low):
        """Connect/list a sqlite database, or answer a question over one.

        Questions are answered only when they map onto declared roles in a
        connected database's manifest (db_tool); anything else falls through
        to normal routing untouched, so an expenses question that happens to
        contain the word "sales" is never hijacked by a database that cannot
        answer it.
        """
        layer = self.databases
        if re.match(r"connect\s+(?:the\s+)?database\b", low):
            path = None
            for tok in text.split():
                t = tok.strip("\"'`,;:")
                if "/" in t or "~" in t or t.lower().endswith(
                        (".db", ".sqlite", ".sqlite3", ".db3")):
                    path = t
                    break
            if not path:
                return {"status": "abstain", "reason": "no_database",
                        "detail": "connect which file? Say: connect "
                                  "database <path-to-sqlite-file>"}
            if not os.path.exists(os.path.expanduser(path)):
                for cand in (os.path.join(self.data, path),
                             os.path.join(self.data, "docs",
                                          os.path.basename(path))):
                    if os.path.exists(cand):
                        path = cand
                        break
            mname = re.search(r"\bas\s+([a-z0-9_-]+)\s*$", low)
            ok, note = self._database_path_check(path, "connect")
            if not ok:
                return {"status": "abstain", "reason": "access_denied",
                        "tool": "databases", "action": "connect",
                        "note": note}
            name, err = layer.connect(path, mname.group(1) if mname else None)
            if err:
                return {"status": "abstain", "reason": "no_database",
                        "detail": err}
            return {"status": "done", "tool": "databases",
                    "action": "connect", "database": name,
                    "answer": "Connected %s:\n%s" % (name, layer.describe(name)),
                    "evidence": [{"tool": "databases", "database": name,
                                  "path": layer.dbs[name]["path"],
                                  "tables": sorted(layer.dbs[name]["tables"])}]}
        if re.match(r"(list|show)\s+databases?\b", low):
            if not layer.names():
                return {"status": "abstain", "reason": "no_database",
                        "detail": "no database is connected. Say: connect "
                                  "database <path-to-sqlite-file>"}
            return {"status": "done", "tool": "databases",
                    "action": "query",
                    "answer": "\n".join(layer.describe(n)
                                        for n in layer.names()),
                    "evidence": [{"tool": "databases",
                                  "databases": layer.names()}]}
        dlm = re.match(r"(?:download|export|send(?: me)?|give me)?\s*"
                       r"(?:the\s+)?(?:last\s+(?:list|result|answer)\s+)?"
                       r"(?:as\s+)?(csv|xlsx)\b", low) \
            or re.match(r"^(csv|xlsx)\s*$", low)
        yes = low.strip().strip(".!") in ("yes", "yeah", "yep", "sure",
                                          "ok", "okay", "please", "go ahead")
        if dlm or yes:
            if not getattr(self, "_last_export", None):
                if dlm:
                    return {"status": "abstain", "reason": "no_record",
                            "detail": "nothing to export yet: ask for a "
                                      "list first, then ask for the file"}
                return None
            fmts = [dlm.group(1)] if dlm else ["csv", "xlsx"]
            files = [self._write_export(f) for f in fmts]
            return {"status": "done", "tool": "databases",
                    "answer": "Here is the file: %s"
                              % ", ".join(f["path"] for f in files),
                    "downloads": files,
                    "evidence": [{"tool": "databases", "kind": "export",
                                  "downloads": files}]}
        if not layer.names():
            return None
        dbish = bool(re.search(r"\bdatabase\b|\btable\b", low)) \
            or low.strip().startswith(("select ", "with ")) \
            or any(re.search(r"\b%s\b" % re.escape(t.lower()), low)
                   for db in layer.dbs.values() for t in db["tables"])
        if db_tool.WRITE_RE.search(low) and not dbish:
            return None
        if not (dbish or self._database_intent(low)):
            return None
        ok, note = self._database_path_check(None, "query")
        if not ok:
            return {"status": "abstain", "reason": "access_denied",
                    "tool": "databases", "action": "query", "note": note}
        got = layer.ask(text)
        intent = got.pop("db_intent", False)
        if got.get("status") == "done" or intent \
                or got.get("reason") in ("read_only", "no_rows", "no_record"):
            got.setdefault("tool", "databases")
            exp = got.pop("export", None)
            if exp:
                # a grouped database answer is a summary, not the raw rows:
                # "export all" must not mistake it for the full data
                exp["summary"] = True
                self._last_export = exp
                self._last_list = exp
                fmt_req = re.search(r"\b(csv|xlsx)\b", low)
                if fmt_req:
                    got["downloads"] = [self._write_export(fmt_req.group(1))]
                else:
                    got["export_offer"] = True
                    if "Want a CSV or XLSX?" not in got["answer"]:
                        got["answer"] += "\nWant a CSV or XLSX?"
            return got
        return None

    def _database_intent(self, low):
        """Looks like a question over connected data, before parsing it."""
        if re.search(r"\b(roi|margin|roas|profit|share|growth|markup|churn|retention|nrr|grr|cac|ltv|payback|median|percentile|cumulative|nps|runway|burn|conversion)\b", low) or re.search(r"\bwin\s*rate\b", low):
            return True
        if re.match(r"compare\b", low):
            return True
        if re.match(r"(which|what|how much|how many|top|bottom|give me|show me|list)\b", low) and \
                (db_tool.QUARTER_RE.search(low)
                 or re.search(r"\b(sales|revenue|amount|quarter|money|month)\b", low)
                 or "last quarter" in low or "this quarter" in low):
            return True
        return False
