"""Structured goal reconciliation for record tools (ToolCtl mixin).

A goal is the complete visible record set a tool should hold. The controller
reads explicit state, asks a tool to create/edit/delete what is needed, and
then re-reads the archive to verify the goal independently of the action trace.
It never executes a mutation until `confirm=True`; a preview stores the goal as
the controller's pending change so the ordinary `confirm`/`decline` turn works.
"""
from core_py.shared import SECRET_RE

NAME_FIELDS = ("item", "title")


def _name_field(spec):
    fields = spec.get("fields") or {}
    for name in NAME_FIELDS:
        if name in fields:
            return name
    return None


def _scalar(value):
    return isinstance(value, (str, int, float, bool)) and not isinstance(
        value, (dict, list))


def validate_goal(spec, goal):
    """Return the reason a goal cannot be compared against this tool."""
    name = _name_field(spec)
    if name is None:
        return "tool has no item/title name field"
    if not isinstance(goal, list):
        return "goal must be a list of records"
    fields = set((spec.get("fields") or {}).keys())
    seen = set()
    for index, rec in enumerate(goal):
        if not isinstance(rec, dict):
            return "goal record %d must be an object" % index
        unknown = set(rec) - fields
        if unknown:
            return "goal record %d has unknown field(s): %s" % (
                index, ", ".join(sorted(unknown)))
        if name not in rec or not isinstance(rec[name], str) or not rec[name]:
            return "goal record %d needs a non-empty %s" % (index, name)
        if rec[name] in seen:
            return "goal has more than one record named %r" % rec[name]
        seen.add(rec[name])
        for field, value in rec.items():
            if not _scalar(value) or value is None:
                return "goal field %s must be a scalar" % field
            if spec.get("secret_scan") and isinstance(value, str) \
                    and SECRET_RE.search(value):
                return "goal field %s looks like a secret" % field
    return None


def _group(records, name):
    out = {}
    for rec in records:
        out.setdefault(rec.get(name), []).append(rec)
    return out


def plan_goal(spec, current, goal):
    """Return (plan, error) for changing visible current records into goal."""
    error = validate_goal(spec, goal)
    if error:
        return [], error
    name = _name_field(spec)
    actions = set(spec.get("actions") or ())
    cur = _group(current, name)
    want = {rec[name]: rec for rec in goal}
    plan = []
    for title, target in want.items():
        rows = cur.get(title, [])
        if not rows:
            if "create" not in actions:
                return [], "tool cannot create %r" % title
            plan.append({"op": "create", "fields": dict(target)})
            continue
        if len(rows) != 1:
            return [], "state has %d records named %r; use a cleanup first" % (
                len(rows), title)
        row = rows[0]
        changes = {k: v for k, v in target.items() if row.get(k) != v}
        if changes:
            if "edit" not in actions:
                return [], "tool cannot edit %r" % title
            plan.append({"op": "edit", "id": row.get("id"), "name": title,
                         "record": row, "changes": changes})
    for title, rows in cur.items():
        if title in want:
            continue
        if "delete" not in actions:
            return [], "tool cannot delete %r" % title
        for row in rows:
            plan.append({"op": "delete", "id": row.get("id"),
                         "name": title, "record": row})
    return plan, None


def matches_goal(spec, current, goal):
    """Whether visible current records are exactly the goal on its fields."""
    error = validate_goal(spec, goal)
    if error:
        return False
    name = _name_field(spec)
    cur = _group(current, name)
    want = {rec[name]: rec for rec in goal}
    for title, target in want.items():
        rows = cur.get(title, [])
        if len(rows) != 1:
            return False
        if any(rows[0].get(k) != v for k, v in target.items()):
            return False
    return not (set(cur) - set(want))


def public_plan(plan):
    """A JSON-safe preview; the live record objects stay internal."""
    out = []
    for op in plan:
        kind = op["op"]
        if kind == "create":
            out.append({"action": "create", "fields": dict(op["fields"])})
        elif kind == "edit":
            out.append({"action": "edit", "id": op["id"], "name": op["name"],
                        "changes": dict(op["changes"])})
        else:
            out.append({"action": "delete", "id": op["id"],
                        "name": op["name"]})
    return out


class GoalReconcileMixin:
    def _goal_error(self, tool, reason, detail):
        return {"status": "abstain", "tool": tool, "action": "reconcile",
                "reason": reason, "detail": detail}

    def _goal_plan(self, tool, goal):
        spec = self.tools.get(tool) if isinstance(tool, str) else None
        if spec is None:
            return None, None, self._goal_error(
                tool, "no_tool", "unknown record tool %r" % (tool,))
        error = validate_goal(spec, goal)
        if error:
            return spec, None, self._goal_error(tool, "bad_goal", error)
        current = self._read(tool)
        plan, error = plan_goal(spec, current, goal)
        if error:
            reason = "ambiguous_state" if "records named" in error else \
                "unsupported_action"
            return spec, None, self._goal_error(tool, reason, error)
        return spec, plan, None

    def _goal_execute(self, tool, goal):
        spec, plan, error = self._goal_plan(tool, goal)
        if error:
            return error
        preview = public_plan(plan or [])
        if plan:
            try:
                for op in plan:
                    if op["op"] == "create":
                        made = self.do_create(tool, dict(op["fields"]))
                        if made is None:
                            raise ValueError("create returned no record")
                    elif op["op"] == "edit":
                        changed = self.do_edit(
                            tool, op["record"], dict(op["changes"]))
                        if changed is None:
                            raise ValueError("edit returned no record")
                    else:
                        if not self.do_delete(tool, op["record"]):
                            raise ValueError("delete removed no record")
            except Exception as exc:
                return {"status": "abstain", "tool": tool,
                        "action": "reconcile", "reason": "reconcile_failed",
                        "detail": "%s: %s" % (type(exc).__name__, exc),
                        "verified": False, "plan": preview}
        final = self._read(tool)
        if not matches_goal(spec, final, goal):
            return {"status": "abstain", "tool": tool,
                    "action": "reconcile", "reason": "verify_failed",
                    "verified": False, "plan": preview}
        result = {"status": "done", "tool": tool, "action": "reconcile",
                  "verified": True, "changed": bool(plan),
                  "plan": preview, "count": len(final), "records": final}
        return self._with_evidence(result)

    def reconcile_goal(self, tool, goal, confirm=False):
        """Preview or apply a complete visible-record goal.

        Preview stores the goal as this controller's pending change, so a
        later bare `confirm` through handle() applies it and a `decline`
        drops it. A caller that has already obtained consent can pass
        confirm=True. Pending work for another request is never overwritten.
        """
        with self._turn_scope():
            pending = getattr(self, "pending", None)
            same = (isinstance(pending, dict)
                    and pending.get("action") == "reconcile_goal"
                    and pending.get("tool") == tool
                    and pending.get("goal") == goal)
            if pending is not None and not same:
                return self._goal_error(
                    tool, "pending_exists",
                    "another change is waiting for confirm or decline")
            if confirm:
                if same:
                    self.pending = None
                return self._goal_execute(tool, goal)
            _spec, plan, error = self._goal_plan(tool, goal)
            if error:
                return error
            if not plan:
                return self._goal_execute(tool, goal)
            self.pending = {"action": "reconcile_goal", "tool": tool,
                            "goal": goal}
            preview = public_plan(plan)
            return {"status": "pending_confirm", "tool": tool,
                    "action": "reconcile", "plan": preview,
                    "count": len(preview),
                    "note": "say confirm to apply the goal"}
