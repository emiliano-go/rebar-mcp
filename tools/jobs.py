"""Jobs (ToolCtl mixin)."""
import json
import os
import re

from core_py import jsonl# noqa: F401
from core_py.shared import BUILTIN_SPECS


class JobsMixin:
    def _jobs_pend(self, spec):
        spec["budget"] = 12  # max runs per day, the standing-trust cap
        self.pending = {"action": "job_create", "spec": spec}
        return {"status": "pending_confirm", "tool": "jobs",
                "note": "create a standing job - %s. It runs by itself "
                        "(budget %d runs/day), every run is journaled, "
                        "results land under your workspace digests/. "
                        "Reply confirm to activate."
                        % (self._jobs_desc(spec), spec["budget"])}

    @staticmethod
    def _job_due(job, now):
        sch = job["schedule"]
        last = job.get("last_run_ts") or 0
        if sch["kind"] == "once":
            return (not job.get("done")) and now.timestamp() >= sch["ts"]
        if sch["kind"] == "interval":
            return now.timestamp() >= last + sch["minutes"] * 60
        t = now.replace(hour=sch.get("hh", 8), minute=sch.get("mm", 0),
                        second=0, microsecond=0)
        if sch["kind"] == "weekdays" and now.weekday() >= 5:
            return False
        return now >= t and last < t.timestamp()

    def _job_budget_ok(self, job, now):
        jp = os.path.join(self.data, "jobs_journal.jsonl")
        if not os.path.exists(jp):
            return True
        day = now.strftime("%Y-%m-%d")
        n = 0
        with open(jp, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("job") == job["id"] and r.get("ts", "").startswith(day):
                    n += 1
        return n < job.get("budget", 12)

    def _job_render(self, job, now):
        if job["kind"] == "remind":
            return "Reminder: %s" % job["note"]
        if job["kind"] == "docs":
            # The policy can change after the job was created (and a job row
            # can be imported), so the walk is authorised again when it runs.
            ok, _note = self.policy.allowed(self.user, {
                "kind": "docs", "tool": "docs", "action": "ingest",
                "mutation": False, "path": job.get("target"),
                "spec": BUILTIN_SPECS["docs"]})
            if not ok:
                return ("Docs digest skipped: the access policy does not "
                        "allow that folder.")
            snap = job.get("snapshot") or {}
            cur = {}
            for root, dirs, files in os.walk(job["target"]):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                for fn in files:
                    fp = os.path.join(root, fn)
                    try:
                        cur[fp] = os.path.getmtime(fp)
                    except OSError:
                        pass
            new = sorted(set(cur) - set(snap))
            chg = sorted(f for f in set(cur) & set(snap)
                         if cur[f] != snap[f])
            gone = sorted(set(snap) - set(cur))
            # staged, not committed: the tick advances the snapshot only
            # after delivery succeeds, or a failed run marks the changes
            # seen and the next digest reports "no changes"
            job["_snap_cur"] = cur
            if not (new or chg or gone):
                return "Docs digest %s - no changes since the last run." \
                       % now.strftime("%d/%m/%y")
            lines = ["Docs digest %s - %s" % (now.strftime("%d/%m/%y"),
                                              job["target"])]
            lines += ["+ new: %s" % f for f in new]
            lines += ["~ changed: %s" % f for f in chg]
            lines += ["- removed: %s" % f for f in gone]
            return "\n".join(lines)
        # morning digest: render existing archives, never generate
        lines = ["Morning digest - %s" % now.strftime("%d/%m/%y")]
        for tool, label in (("meetings", "Meetings"),
                            ("meds", "Meds logged"),
                            ("expenses", "Expenses"),
                            ("shopping", "Shopping")):
            # Read the archive through the ToolCtl API, never the old
            # <tool>.json file: storage is SQLite now, so the file path is
            # empty and the digest silently rendered nothing.
            try:
                recs = self._read(tool)
            except ValueError:
                continue
            if not recs:
                continue
            if label == "Shopping":
                unbought = [r for r in recs if not r.get("bought")]
                if unbought:
                    lines.append("%s: %s" % (
                        label, ", ".join("%s (%s)" % (r.get("item", "?"),
                                                      r["id"])
                                         for r in unbought)))
            elif label == "Expenses":
                tot = sum(r.get("amount") or 0 for r in recs)
                lines.append("%s: %d records, total %g" % (
                    label, len(recs), tot))
            else:
                lines.append("%s: %s" % (label, "; ".join(
                    "%s (%s)" % (r.get("title") or r.get("who") or r.get("item") or "?", r["id"])
                    for r in recs[:6])))
        lines.append("(archives as stored - create records so this fills)")
        return "\n".join(lines)

    def _job_deliver(self, job, text, now):
        # the id normally comes from _jobs_next_id ("j3"), but the archive is
        # a file a person can edit or import: a name with a separator in it
        # must not choose a directory outside this workspace
        jid = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(job.get("id") or ""))[:64]
        ddir = os.path.join(self.data, "digests", jid or "job")
        os.makedirs(ddir, exist_ok=True)
        fp = os.path.join(ddir, now.strftime("%Y-%m-%d_%H%M") + ".txt")
        with open(fp, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        jsonl.append(os.path.join(self.data, "jobs_journal.jsonl"),
                     {"ts": now.isoformat(timespec="seconds"),
                      "job": job["id"], "kind": job["kind"], "file": fp})
        return fp

    def run_due_jobs(self, now=None):
        """Execute due standing jobs once, under the turn lock.

        The tick runs in its own thread here and, through jobs_tick.py, in
        its own process, both mutating the same archives as a chat turn;
        without this lock a tick and a turn interleave a read-modify-write
        and one of them vanishes. Deterministic, budgeted, journaled; one
        record per attempted run."""
        with self._lock, self._turn_lock():
            return self._run_due_jobs(now)

    def _run_due_jobs(self, now=None):
        from datetime import datetime
        now = now or datetime.now()
        out = []
        for job in self._jobs_standing():
            if not job.get("enabled", True):
                continue
            rec = {"job": job["id"], "kind": job.get("kind"),
                   "ts": now.isoformat(timespec="seconds")}
            try:
                # Inside the guard, because a scheduled record whose schedule
                # is unusable is one failed job and not a dead scheduler: the
                # due check used to sit outside it and one such record took
                # every standing job with it.
                if not self._job_due(job, now):
                    continue
                if not self._job_budget_ok(job, now):
                    rec["status"] = "budget_exhausted"
                    out.append(rec)
                    continue
                rec["file"] = self._job_deliver(
                    job, self._job_render(job, now), now)
                if "_snap_cur" in job:
                    job["snapshot"] = job.pop("_snap_cur")
                rec["status"] = "done"
                job["last_run_ts"] = now.timestamp()
                if job["schedule"]["kind"] == "once":
                    job["enabled"] = False
                    job["done"] = True
            except Exception as e:  # a failed job never kills the tick
                job.pop("_snap_cur", None)
                rec["status"] = "failed"
                rec["error"] = "%s" % e
            out.append(rec)
        self._jobs_save()
        return {"status": "done", "tool": "jobs", "action": "tick",
                "runs": out}
