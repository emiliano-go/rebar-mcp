# ruff: noqa: F401  # legacy re-exports of shared symbols
"""Generic tool layer - controller-side tool routing and execution.

TOOL CONTRACT (what a registry entry in tools_registry.json must declare;
every entry is validated at load by validate_tool() - a malformed entry
refuses to load rather than failing silently at runtime):

REQUIRED KEYS
  name         unique tool name (str)
  keywords     routing keywords: non-empty list of lowercase strings,
               matched on word boundaries against the request; tools tied
               on hit count abstain with 'tool_ambiguous'
  archive      filename of the tool's JSON record list, inside tool_data/
               (file must exist at load time)
  actions      allowed CRUD actions, a subset of create/edit/delete/query;
               a request that classifies to a disallowed action abstains
               with 'action_not_allowed'
  fields       object mapping field name -> generic TYPE, one of:
               date, time, person, place, money, number, boolean, keyword
               - at most one field of each type: queries sum the money
                 field, day-part filtering reads the time field
               - the single keyword-type field is the tool's name field and
                 MUST be called 'item' or 'title'; it is never regex-
                 extracted - creates fill it from the tool's specific nouns
                 (or '<generic noun> with <person>')
  id_prefix    record id prefix (str), unique per tool

OPTIONAL KEYS
  strong_keywords  subset of keywords, counted twice in routing
                   (tool-signature words like 'spend' break noun ties)
  required         field names a create must state before it can act
                   (the engine's required-field gate)
  hard_fields      field names where an explicit mismatch EXCLUDES a record
                   from resolution ('remove the 1:1 with Marta' must never
                   touch Ana's); must be declared fields
  person_fields    field names that hold a person's name; extraction snaps
                   and fuzzy-matches them against the records already held
  surname_after_noun
                   true when a create may state "First Last" after this
                   tool's noun, so the surname is kept instead of dropped
  on_hand          {"label", "preposition", "quantity_fields"}: a list-like
                   tool that can answer "how many X do I have" from its rows
  unique_topic     one value per topic, corrected rather than duplicated;
                   the engine's topic teaching/recall reads this contract
  set_like         rows are a set: adding the same item twice leaves one row
  confirm_create   true to put creates behind the confirmation gate
  nouns            {"specific": [...], "generic": [...]} domain nouns;
                   specific nouns identify records (matched against the
                   name field) and title new records; generic nouns alone
                   never identify a record - resolution abstains
                   'ambiguous' instead of acting

ENGINE BEHAVIOUR EVERY TOOL INHERITS
  - edits/deletes always pass a confirmation gate: handle() answers
    'pending_confirm'; any non-confirm input declines with no mutation
  - every mutation journals its before/after state (tool_data/journal_<tool>)
  - relative dates resolve against BASE_DATE; relative day parts
    (morning/afternoon/evening) filter on the time field
  - queries are read-only, list matching records, and sum the money field
  - resolution: unique match acts; ties or a margin < 2 abstain 'ambiguous'
    with the candidate list; zero matches abstain 'nonexistent'; no
    identifying field at all means 'all records' (which abstains for
    destructive actions and lists for queries)

ADDING A TOOL = one registry entry + one archive file. Zero engine changes.
"""

import collections
import contextlib
import hashlib
import json
import os
import re
import sys
import threading
import time

from core_py import capture
from core_py import shared as _shared
from tools import db_tool
from core_py import jsonl
from core_py import rebar_access
from core_py import rebar_window
from tools.crud import CrudMixin
from tools.db_cmd import DbMixin
from tools.currency_cmd import CurrencyMixin
from tools.calculator_cmd import CalculatorMixin
from tools.routines import JOBS_MAX_PER_USER, RoutinesMixin  # noqa: F401
from tools.docs_layer import DOCS_MAX_FILES, JOIN_STOP  # noqa: F401
from core_py.handle_core import HandleCoreMixin
from core_py.handle_exec import HandleExecMixin
from core_py.handle_gates import HandleGatesMixin
from core_py.elaboration import ElaborationMixin
from tools.wordbanks import WordbanksMixin
from core_py.hooks import HookRegistryMixin, normalise_hooks
from tools.learn_cmd import LearnCmdMixin
from core_py.fallback import FallbackMixin
from core_py.registry_api import RegistryApiMixin
from tools.jobs import JobsMixin
from tools.learning import LearningMixin
from tools.orgs_cmd import OrgsMixin
from core_py.routing import RoutingMixin
from core_py.extraction import ExtractionMixin
from tools.docs_layer import DOCS_NO, DOCS_YES, DocsMixin
from tools.plan_layer import COND_STOP, COND_TAIL_RE, PLAN_CMD, PlanMixin
from tools.research_cmd import ResearchMixin
from tools.goal_layer import GoalReconcileMixin
from core_py.shared_words import _kw_rx, _name_forms, asks_on_hand, corrected_statement, declares_stock  # noqa: F401
from core_py.shared import (WEB_RE, _lesson_subject_phrase,
                     BUILTIN_SPECS, CREATE_VERBS, DELETE_VERBS, EDIT_VERBS,
                     QUERY_VERBS, QUESTION_SHAPE, RE_ISO, RE_TIME, _MODEL_DIR,
                     _ABSENT, _cond_writes, _verb_hit, _verb_tokens,
                     ASK_STOP, DAY_PARTS, LEARN_STOP, NONAME_GEN, NUM_WORDS,
                     QUANTITY_RX, RE_MONEY, RE_MONEY_BARE, RE_NUM,
                     RE_PERSON, RE_PERSON_ANY, RE_PLACE,
                     STATED_MONTHS, STATED_SINCE_RE, _NOT_A_PERSON,
                     _RX_CACHE, _noun_rx, _one_slip, possessive_tail,
                     BASE_DATE, WEEK, _one_edit,
                     _now_iso, HOSTILE_RE, LEARN_DECLINE, NO_STOCK_ADVICE,
                     REQ_FIELDS, _slip, store_forms, validate_tool,
                     SECRET_RE, _vocabulary, aggregate_plan, names_the_store,
                     qualifier_word, subject_word)

HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(HERE)

from rebar_mcp_server.engine_base import (
    DATA,
    _PendingDict,
    _org_of_workspace,
    _tenant,
    user_dir_name,
)



#: Attributes that belong to one conversation, not to the workspace
#: controller. One controller serves every conversation of a member (and, in
#: an organisation, every member), so state left on the instance is state the
#: next conversation inherits: the last record list an export replays, the
#: question a correction attaches to, the offer a bare "yes" accepts. Each
#: turn swaps in its own session's values and puts them back afterwards.
SESSION_STATE_ATTRS = (
    "_last_export", "_last_list", "docs_cta", "_docs_note", "_docs_last",
    "_docs_last_data", "_docs_topic", "_last_question", "_last_tool",
    "_last_ask", "_web_offer", "_route_correction", "docs_shown",
    "plan", "_plan_base",
)
#: The value each attribute has when a conversation has not set it. Only
#: docs_shown is a container; it is copied per turn so two conversations
#: never append to the same list.
SESSION_STATE_DEFAULTS = {name: None for name in SESSION_STATE_ATTRS}
SESSION_STATE_DEFAULTS["docs_shown"] = ()
#: Conversations whose state is kept between turns. Bounded like the pending
#: slots: an old conversation loses its carry-over, never another one's.
MAX_SESSION_STATES = 32


class ToolCtl(DocsMixin, PlanMixin, DbMixin, CurrencyMixin, CalculatorMixin,
              ResearchMixin,
              CrudMixin, ExtractionMixin, RoutingMixin, LearningMixin,
              RoutinesMixin, JobsMixin, LearnCmdMixin, HandleCoreMixin,
              RegistryApiMixin, FallbackMixin, HandleGatesMixin,
              HandleExecMixin, WordbanksMixin, HookRegistryMixin,
              GoalReconcileMixin, ElaborationMixin, OrgsMixin):
    # pending confirms survive across fresh ToolCtl instances: the LRU
    # evicts instances between turns, so in-memory-only pending was lost
    # and "click Confirm" typed as a new turn found nothing to confirm.
    # They are also per conversation: the file holds one slot per session,
    # so two sessions interleaved never confirm, decline or overwrite each
    # other's undecided write. A caller with no session keeps the anonymous
    # slot, and a file written before sessions existed is read as that slot.
    # The file is the source of truth; _pending_cache mirrors this session.
    MAX_PENDING_SESSIONS = 16
    #: A slot names its principal and its session. The separator cannot
    #: appear in a workspace id, so ("alice", "s1") can never read
    #: ("alice\x1fs1", "").
    _PENDING_SEP = "\x1f"

    def _pending_principal(self):
        """The person a pending belongs to: the turn's actor, else the owner.

        An organisation's shared workspace is one controller for every
        member, so the workspace id alone is not a person: without the actor
        two members with the same conversation id shared one pending slot.
        """
        return str(getattr(self, "actor", None)
                   or getattr(self, "user", "default") or "default")[:64]

    def _pending_sid(self):
        sid = getattr(self, "session_id", None)
        return str(sid)[:64] if sid else ""

    def _pending_slot(self):
        return "%s%s%s" % (self._pending_principal(), self._PENDING_SEP,
                           self._pending_sid())

    def _legacy_pending_ok(self):
        """Whether a pre-scoping slot may be read as this caller's.

        A bare session id (and the anonymous slot) was written before slots
        named their principal. A person's own workspace has one person in
        it, so such a slot is still theirs. An organisation's shared
        workspace has several members and there is no honest way to
        attribute it: it is left unread rather than handed to whoever asks
        first.
        """
        return not str(getattr(self, "user", "")).startswith("org-")

    def _pending_lookup(self, slots, slot, sid):
        value = slots.get(slot)
        if value is not None or not self._legacy_pending_ok():
            return value
        if sid and slots.get(sid) is not None:
            return slots.get(sid)
        return slots.get("")

    @property
    def pending(self):
        slot = self._pending_slot()
        key = self._pending_file_key()
        if key != getattr(self, "_pending_seen", None) \
                or slot != getattr(self, "_pending_seen_slot", None):
            # another instance or process wrote (or consumed) the file:
            # this mirror is stale and the file is the truth. The slot is
            # part of the key because one instance serves many conversations
            # and many members: the file can be unchanged while the slot to
            # read is another one.
            slots = self._pending_read_all()
            value = self._pending_lookup(slots, slot, self._pending_sid())
            self._pending_cache = self._pending_dict(value)
            self._pending_seen = key
            self._pending_seen_slot = slot
        return getattr(self, "_pending_cache", None)

    @pending.setter
    def pending(self, value):
        if value is not None:
            value = dict(value)
            sid = self._pending_sid()
            if sid:
                value.setdefault("session", sid)
        self._pending_cache = self._pending_dict(value)
        self._pending_save()

    def _pending_path(self):
        return os.path.join(self.data, "pending.json")

    def _pending_dict(self, value):
        if not isinstance(value, dict) or not value.get("action"):
            return None
        pd = _PendingDict(value)
        object.__setattr__(pd, "_owner", self)
        return pd

    def _pending_file_key(self):
        try:
            st = os.stat(self._pending_path())
            return (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _pending_read_all(self):
        """Every session's pending, keyed by session ('' = anonymous).

        A pre-session file is a single pending dict; it is read as the
        anonymous slot so an upgrade never drops a write the owner had
        already been asked to confirm.
        """
        try:
            with open(self._pending_path()) as fh:
                raw = json.load(fh)
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        if isinstance(raw.get("sessions"), dict):
            return {str(k): v for k, v in raw["sessions"].items()
                    if isinstance(v, dict) and v.get("action")}
        if raw.get("action"):
            return {"": raw}
        return {}

    def _pending_write_all(self, slots):
        slots = {k: v for k, v in (slots or {}).items()
                 if isinstance(v, dict) and v.get("action")}
        if len(slots) > self.MAX_PENDING_SESSIONS:
            slot = self._pending_slot()
            others = [k for k in slots if k != slot]
            keep = ([slot] if slot in slots else []) + \
                others[-(self.MAX_PENDING_SESSIONS - (1 if slot in slots else 0)):]
            slots = {k: slots[k] for k in keep}
        try:
            self._mark_write()
            with self._write_guard():
                p = self._pending_path()
                if not slots:
                    if os.path.exists(p):
                        os.remove(p)
                    return
                tmp = p + ".tmp"
                with open(tmp, "w") as fh:
                    json.dump({"version": 2, "sessions": slots}, fh)
                os.replace(tmp, p)
        except Exception as e:
            sys.stderr.write("rebar pending save failed: %s\n" % e)

    def _pending_save(self):
        slots = self._pending_read_all()
        slot = self._pending_slot()
        sid = self._pending_sid()
        cache = getattr(self, "_pending_cache", None)
        if cache is None:
            slots.pop(slot, None)
        else:
            slots[slot] = dict(cache)
        if sid and self._legacy_pending_ok():
            # in a one-person workspace an anonymous pending is that
            # person's; the first session to act on it owns it. A shared
            # workspace keeps it untouched: it cannot be attributed.
            slots.pop("", None)
        self._pending_write_all(slots)
        self._pending_seen = self._pending_file_key()
        self._pending_seen_slot = slot
    # -- per-conversation state -------------------------------------------
    def _session_state_key(self):
        """The conversation this turn belongs to, or None for no session.

        The principal is part of it for the same reason it is part of a
        pending slot: an organisation's workspace is shared, so a session
        id alone is not an identity.
        """
        sid = self._pending_sid()
        if not sid:
            return None
        return "%s%s%s" % (self._pending_principal(), self._PENDING_SEP, sid)

    def _session_state_enter(self):
        """Load this conversation's state, returning its key (or None).

        Called at the outermost turn only, under the controller lock, so no
        other conversation can observe the swapped-in values.
        """
        key = self._session_state_key()
        if key is None:
            return None
        store = getattr(self, "_session_states", None)
        if store is None:
            store = self._session_states = collections.OrderedDict()
        saved = store.pop(key, None)
        for name in SESSION_STATE_ATTRS:
            default = SESSION_STATE_DEFAULTS.get(name)
            value = saved.get(name, default) if saved else default
            setattr(self, name, list(value) if isinstance(value, (list, tuple))
                    else value)
        if saved is None and hasattr(self, "_plan_load"):
            # a plan persists per principal on disk; the first turn of a
            # conversation loads it, later ones keep their own copy
            self._plan_load()
        return key

    def _session_state_exit(self, key):
        """Keep this conversation's state and clear the instance again."""
        if key is None:
            return
        store = getattr(self, "_session_states", None)
        if store is None:
            return
        store[key] = {name: getattr(self, name, None)
                      for name in SESSION_STATE_ATTRS}
        store.move_to_end(key)
        while len(store) > MAX_SESSION_STATES:
            store.popitem(last=False)
        for name in SESSION_STATE_ATTRS:
            default = SESSION_STATE_DEFAULTS.get(name)
            setattr(self, name, list(default) if isinstance(default, tuple)
                    else default)

    def __init__(self, user="default", data=None, registry=None,
                 policy=None, hooks=(), on_turn_start=None,
                 on_turn_end=None, hooks_raise=True,
                 cross_user_allowed=True, settings_root=None, org=None,
                 actor=None):
        # registry: benches inject a generated registry (enterprise scale
        # tests); production passes None and loads tools_registry.json
        # multi-user: every user gets an isolated workspace under
        # <data_root>/users/<uid>/ - one instance NEVER touches another
        # user's files. the uid comes from the server (init), never from
        # message text, so no request can switch users.
        # policy: the harness's access-control plug-in (rebar_access).
        # None = default open (workspace isolation is the boundary);
        # anything injected is wrapped fail-closed by SafePolicy.
        self.user = user_dir_name(user)
        # The person behind this workspace, when it is not the workspace
        # itself: an organisation's shared workspace is served on behalf of
        # one member, and the ACL asks about that person, never the org id.
        self.actor = str(actor) if actor else None
        # the root holds users/ and orgs/: keeping it addressable is what lets
        # the organisation layer live beside the workspaces it is shared by
        self.root = os.path.abspath(data or DATA)
        # A person's workspace stays users/<uid>. An organisation's shared
        # workspace is one tenant under orgs/<org>/data (see tenant.py): the
        # principal is still org-<org>, so every subsystem keeps working, but
        # a 400-member org scan touches one store instead of 400 directories
        # and one SQLite handle each. The legacy users/org-<org> tree is
        # migrated by copy and kept for rollback.
        self.data = _tenant.resolve_cached(self.root, self.user)
        # An organisation's shared workspace keeps its settings in the org
        # directory, not in the workspace, so one organisation has one set of
        # caps however many processes serve it. A person's workspace leaves
        # this None and keeps settings beside its own records.
        self.settings_root = None
        if settings_root:
            settings_root = os.path.abspath(settings_root)
            if os.path.commonpath([settings_root, self.root]) != self.root:
                raise ValueError(
                    "settings_root %r leaves the data root" % (settings_root,))
            self.settings_root = settings_root
        # A workspace named org-<id> is an organisation's shared workspace:
        # the organisation layer reads orgs/<id>/ rather than an env binding,
        # so a turn there cannot drift to another organisation's data.
        self._org_scope = None
        if self.user.startswith("org-"):
            candidate = self.user[len("org-"):]
            if candidate:
                self._org_scope = candidate
        # An explicit organisation for this controller's turns. It is
        # instance state (one session, one turn at a time), never a
        # process-wide binding: a server that serves two organisations from
        # one process cannot leak one into the other's turn.
        self._turn_org = str(org).strip() if org else None
        # Belt and braces for the rule above: a platform whose separator is
        # not the one we checked still cannot resolve outside the data root,
        # and a symlinked workspace must not make the textual prefix true.
        data_abs = os.path.realpath(self.data)
        root_real = os.path.realpath(self.root)
        if os.path.commonpath([data_abs, root_real]) != root_real:
            raise ValueError("invalid user %r: it leaves the data root" % (user,))
        org_of_user = _org_of_workspace(self.user)
        if org_of_user:
            allowed = os.path.join(self.root, "orgs", org_of_user)
        else:
            allowed = os.path.join(self.root, "users")
        if os.path.commonpath([data_abs, allowed]) != allowed:
            raise ValueError("invalid user %r: it leaves its workspace root"
                             % (user,))
        os.makedirs(self.data, exist_ok=True)
        try:
            os.chmod(self.data, 0o700)
        except OSError:
            pass
        if registry is not None:
            self.registry = registry
            # an injected registry is a bench: it never touches the shared
            # registry file, so runtime registration must refuse there
            self._injected = True
        else:
            with open(_shared.REG) as fh:
                self.registry = json.load(fh)
            self._injected = False
        # auto-provision: a new user starts with empty archives for every
        # registered tool - first use requires no admin step
        for t in self.registry["tools"]:
            _arch = t.get("archive") or ""
            if _arch != os.path.basename(_arch):
                continue  # validate_tool below refuses it; never provision outside
            ap = os.path.join(self.data, _arch)
            if not os.path.exists(ap):
                try:
                    fd = os.open(ap, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                                 0o600)
                except FileExistsError:
                    pass
                else:
                    with os.fdopen(fd, "w") as fh:
                        json.dump([], fh)
        errs_all = {}
        names = []
        for t in self.registry["tools"]:
            names.append(t.get("name", "?"))
            e = validate_tool(t, self.data)
            if e:
                errs_all[t.get("name", "?")] = e
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            errs_all["__duplicate_names__"] = dupes
        if errs_all:
            raise ValueError("registry invalid: %s" % json.dumps(errs_all))
        self.tools = {t["name"]: t for t in self.registry["tools"]}
        self._dkw = None  # distinctive-keyword cache (route v2)
        self._pending_cache = None  # lazy-loads pending.json: survives LRU eviction
        # one shared model serves concurrent HTTP turns: every state
        # transition (pendings, journals, archives) is serialized so two
        # parallel requests can never interleave a read-modify-write
        self._lock = threading.RLock()
        self._hooks = tuple(normalise_hooks(hooks, on_turn_start,
                                            on_turn_end))
        self._hooks_raise = bool(hooks_raise)
        # One MCP session is one workspace: organisation-wide reads and
        # promotions stay off unless the deployment says it is an org server.
        self.cross_user_allowed = bool(cross_user_allowed)
        self._hooks_lock = threading.Lock()
        self._call_hooks = None
        self._active_ctx = None
        self.docs = None        # loaded document archive (see docs layer)
        self.databases = db_tool.DatabaseLayer(
            self.data, path_check=self._database_path_check)
        self._research_run = None  # tests inject a fake research loop
        self._last_export = None   # last list answer a download can replay
        self._last_list = None     # last plain record list an export can replay
        self._docs_note = None  # last docs abstain reason, for the no_tool note
        self._docs_last = None  # last docs-answered question, for depth follow-ups
        self._docs_last_data = None  # source of the last data-file answer
        self._docs_topic = None  # bare subject of that question, for "diagram it"
        self.docs_cta = None    # pending ask-back topic ("Want to know about X?")
        self._in_fallback = False  # intent-decoder replay guard (no recursion)
        self._last_question = None  # last question-shaped turn (pronoun binding)
        self._last_tool = None      # the tool that answered it, for corrections
        # the text that was actually answered, which is not the same as the
        # last question-shaped turn: "bread total" is a request and is still
        # the thing a correction is about, and a correction that attaches to
        # an older ask teaches the wrong question
        self._last_ask = None
        # the question a web offer is waiting on (see _web_offer_gate)
        self._web_offer = None
        self._route_correction = None  # correction applied to the current turn
        # last-resort web search: when routing and the decoder both find
        # nothing, the question may leave for the web instead of a
        # dead-end refusal. The switch is runtime (the composer chip and the
        # typed command flip it) and persists in the settings file - env
        # REBAR_AUTO_WEB only seeds a fresh install. A network lookup is
        # never fired on the user's behalf by default.
        self._auto_web = self._autoweb_initial()
        self._on_event = None  # live per-event observer (streaming trace)
        self._gram_cache = None    # registry grammar tokens for _copy_ok
        self.docs_shown = []    # terms already answered this session - the
        # ask-back never re-proposes one, so R104 -> R099 -> R104 ping-pong dies
        self.plan = None        # active plan (see plan model); persisted at
        # <data>/plan.json per user so a plan survives restarts (sustain)
        self._in_plan = False   # step-execution guard: a plan step runs the
        # pipeline with the plan layer disabled - no nested plan detection
        self._plan_load()
        # access control: enforcement lives at the choke points, the
        # policy decides. SafePolicy fails closed on any misbehavior.
        self.policy = rebar_access.SafePolicy(policy)
        try:
            if (self._settings_load() or {}).get("rebar_record") is True:
                self.ensure_record_hook()
        except Exception:
            pass
        # Opt-in: if the registry changed while the process was down, let the
        # trained router catch up in the background. The env guard runs first
        # so the default path imports nothing and stays exactly as fast.
        if os.environ.get("REBAR_SEMANTIC_AUTOROUTE") == "1":
            self._semantic_autotrain_init()

    def _cross_user_refusal(self, what):
        """Why one session cannot run a cross-workspace operation, or None.

        The same guard covers every route - a direct engine call, a CLI verb or
        a sentence the turn routes - because it lives in the operation itself
        rather than in the caller's allowlist.
        @param what - short operation name for the refusal.
        @returns a refusal payload, or None when the deployment allows it.
        """
        if getattr(self, "cross_user_allowed", True):
            return None
        return {"status": "abstain", "reason": "cross_user_denied",
                "detail": ("%s reads every workspace under this root; one "
                           "MCP session serves one workspace. Set "
                           "REBAR_MCP_ALLOW_CROSS_USER=1 on an organisation "
                           "server." % what)}

    def handle(self, text, files=None, on_event=None, hooks=None,
               on_turn_start=None, on_turn_end=None, hooks_raise=None,
               session_id=None, on_token=None, actor=None, space=None):
        """Run one turn and optionally tag it with decision provenance.

        Provenance is opt-in (REBAR_PROVENANCE=1) and never changes the
        answer.  The stack keeps recursive handle() calls (compound
        clauses, confirmation replay) on their own frames.

        `session_id` names the conversation the turn belongs to (the HTTP
        surface stamps one per harness session); the memory lane records the
        turn there and reads that session's log for referents. A caller that
        omits it keeps the old behaviour, where the log is keyed on a hash of
        the first user message.
        """
        # session_id is turn state on the instance and the pending gates, the
        # memory lane and the referent log all read it. Setting it outside the
        # turn lock let two concurrent turns of one user swap it between the
        # set and the read: the second turn's session id answered the first
        # turn's pending confirm. The lock is the one _turn_scope takes (an
        # RLock), so this serializes the same turns it already serializes and
        # re-enters cleanly for a nested clause.
        with self._lock:
            prev_session = getattr(self, "session_id", None)
            prev_actor = getattr(self, "actor", None)
            prev_space = getattr(self, "_space", None)
            # A nested call (a compound clause, a confirmation replay) is
            # part of the same turn: it must keep the conversation and the
            # member it belongs to. Assigning None here moved the nested
            # clause into the anonymous no-session slot, where its pending
            # write could be confirmed by another conversation.
            if session_id is not None:
                self.session_id = session_id
            if actor:
                self.actor = str(actor)
            if space:
                chosen = self.set_space(space)
                if not chosen.get("ok"):
                    self.actor = prev_actor
                    self._space = prev_space
                    return {"status": "abstain", "reason": "space_denied",
                            "detail": chosen.get("error")
                            or "you cannot write in that space"}
            stack = getattr(self, "_prov_stack", None)
            if stack is None:
                stack = self._prov_stack = []
            fresh = not stack
            state_key = self._session_state_enter() if fresh else None
            prov = {"route": "rules", "action": "rules",
                    "fields": "extractor", "gate": "none"}
            stack.append(prov)
            try:
                r = super().handle(
                    text, files=files, on_event=on_event, hooks=hooks,
                    on_turn_start=on_turn_start, on_turn_end=on_turn_end,
                    hooks_raise=hooks_raise, on_token=on_token)
                if isinstance(r, dict):
                    self._remember_list(r)
                if os.environ.get("REBAR_PROVENANCE") == "1" \
                        and isinstance(r, dict):
                    if r.get("status") == "pending_confirm":
                        prov["gate"] = "confirm"
                    r.setdefault("provenance", dict(prov))
                return r
            finally:
                stack.pop()
                self.session_id = prev_session
                self.actor = prev_actor
                self._space = prev_space
                if fresh:
                    self._session_state_exit(state_key)

    def _remember_list(self, r):
        """Keep the last plain record list, so a later export can replay it.

        A separate slot from _last_export on purpose: that one drives the
        download-confirm gate, and a chatty "yes" after any list must not
        start writing files.
        """
        if r.get("status") != "done" or r.get("action") != "query":
            return
        recs = r.get("records")
        if not isinstance(recs, list) or not recs:
            return
        headers = []
        for rec in recs:
            if not isinstance(rec, dict):
                continue
            for k, v in rec.items():
                if k not in headers and not isinstance(v, (dict, list)):
                    headers.append(k)
        if not headers:
            return
        self._last_list = {
            "title": "%s list" % (r.get("tool") or "record"),
            "headers": headers,
            "rows": [[rec.get(h, "") for h in headers]
                     for rec in recs if isinstance(rec, dict)],
            "summary": False}

    def ensure_record_hook(self):
        """Install the pipeline recorder once recording is requested.

        The hook itself checks `rebar_record` on every turn, so enabling it is
        enough; disabling the setting leaves the hook inert without requiring
        a controller restart.
        """
        try:
            import pipeline as _pipeline
        except Exception:
            return False
        if any(type(h).__name__ == "_Recorder"
               for h in (self._hooks or ())):
            return True
        try:
            with self._hooks_lock:
                if not any(type(h).__name__ == "_Recorder"
                           for h in (self._hooks or ())):
                    self._hooks = tuple(self._hooks or ()) + (
                        _pipeline.record_hook(self),)
            return True
        except Exception:
            return False

    # ---------- runtime settings ------------------------------------
    # One small JSON file next to the data root: the choices that must
    # outlive a process (the auto-web switch today). Reads are per-call and
    # cheap; writes are atomic so a crash never leaves half a file.

    # ---------- access control --------------------------------------
    # Every mutation funnels through do_create/do_edit/do_delete; every
    # record read goes through _read; admin and docs gate at their own
    # entries. Chat, MCP, the intent-decoder replay and plan steps all
    # pass through these same functions - there is no bypass surface.

    # ---------- archive helpers ----------

    # ---------- registry API: users grow the model at runtime ----------
    # Model: tool DEFINITIONS are shared (one registry file, every user
    # routes on them), tool DATA is isolated (users/<uid>/<archive>). A
    # registered tool reaches every workspace on its next start; the
    # creating user gets it immediately. Validation is the executable
    # contract (validate_tool) plus the routing-safety rules the loader
    # cannot see: unique name, unique id_prefix, unique archive file and
    # ZERO keyword collisions - a colliding keyword would make two tools
    # tie and both abstain, so registration refuses with the clash list.

    # ---------- routing ----------


# Constants owned by the tool implementations, published on the engine's MCP
# attribute surface (rebar_engine_attr). The rebar proxy names these instead of
# importing tools; docs_layer still reads a patched tool_ctl.DOCS_MAX_FILES for
# in-process suites, so the class attribute is the same object, not a copy.
ToolCtl.JOIN_STOP = JOIN_STOP
ToolCtl.DOCS_MAX_FILES = DOCS_MAX_FILES
ToolCtl.JOBS_MAX_PER_USER = JOBS_MAX_PER_USER


if __name__ == "__main__":
    ctl = ToolCtl()
    print(json.dumps(ctl.handle("What do I have on Friday?"), indent=1))
