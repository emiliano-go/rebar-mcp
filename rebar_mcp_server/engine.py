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


def user_dir_name(user):
    """One user id as a single directory name under the data root's users/.

    The id arrives from the MCP caller (`rebar_open_session`), so it is not
    allowed to name a path: `..` or an absolute name would put the workspace,
    its archives and the 0700 chmod outside the root that isolates users.
    @param user - the requested user id.
    @returns the id, unchanged, when it is one plain path component.
    @throws ValueError when it is empty, a path, or a reserved name.
    """
    uid = str(user)
    drive, _ = os.path.splitdrive(uid)
    if (uid in ("", ".", "..") or "\x00" in uid or drive
            or os.path.isabs(uid) or os.sep in uid
            or (os.altsep is not None and os.altsep in uid)):
        raise ValueError(
            "invalid user %r: a plain name with no path parts is required"
            % (user,))
    return uid


def __getattr__(name):
    # tool_ctl.REG for benches/tests: resolve through shared at access
    # time so REBAR_REGISTRY_FILE redirection after import still lands
    if name == "REG":
        return _shared.REG
    raise AttributeError(name)

if _MODEL_DIR and _MODEL_DIR not in sys.path:
    sys.path.insert(0, _MODEL_DIR)

from rebar_mcp_server.paths import registry_path as _registry_path  # noqa: E402
BUNDLED = _registry_path()  # shipped contract lives here
# tests, benches and isolated deployments point the engine at another
# registry with REBAR_REGISTRY_FILE; production leaves the default and
# every mutation (register/unregister) lands in the shared file. Reads that
# want the shipped contract - a seed to copy, a fresh bench registry - name
# BUNDLED so they keep working when the live path is redirected underneath.
from rebar_mcp_server.paths import data_root as _data_root  # noqa: E402
DATA = _data_root()
from rebar_mcp_server import tenant as _tenant  # noqa: E402
from rebar_mcp_server.orgs import org_of_workspace as _org_of_workspace  # noqa: E402
# Per-thread re-entrancy counter for the cross-process turn lock (see
# ToolCtl._turn_lock): the lock is only taken at depth zero, so a turn that
# calls back into the engine cannot deadlock against itself.




# spend/spent/paid: only the expenses registry routes on them (checked), so
# they classify as creates for expenses and never fire for another tool

# A counting question, a spending question, a grouping question and an extreme
# question are answered by different arithmetic over the same rows, and all of
# them arrive at the same query action, so the question has to pick. Choosing
# the aggregate by the tool meant "how many expenses do i have" reported what
# they add up to, and "how much did i spend by item" reported one total for
# every item together.
# A comparison asks for two aggregates and one sentence cannot carry both, so
# it is refused with a reason rather than answered with the total of
# everything, which is the failure this row exists to avoid.

# A qualifier is the thing a question narrows to: "on a submarine", "for the
# boiler". Words that only shape the request ("in total", "of everything") or
# name a time are not qualifiers, so a question asking for a plain total keeps
# working while a question asking for one thing's total is not answered with
# everything's. Dates are already consumed into fields before this matters.






# Words people append when they mean "my facts about X" rather than naming a
# second subject of their own.

# Words that begin the value rather than continue the subject. "update my wifi
# to net7" names wifi and then says what to change it to, so the phrase's subject
# is the word before "to". Reading the last word instead asked the store for a
# record titled net7, and an edit of a fact that plainly existed refused as
# nonexistent (measured wrong on 08/12/26). Locative words are deliberately not
# here: "my office kitchen on the third floor" is still about the kitchen.

# Words that name an aspect of a thing rather than the thing: "my sister's name"
# asks about the sister and calls the name the aspect wanted, and without the
# apostrophe the same word can sit straight after the subject ("my sister name").
# They shift the subject only when something comes before them, so "what is my
# name" still asks about a fact titled name.




# Words that shape a question rather than name the thing it is about. A
# question that narrows to nothing is answered over the whole archive, which is
# right only when the whole archive is what it asked for.

# Three questions sound alike and are not the same question: what the owner
# needs to buy (a list), what they have on hand (stock), and what they spent
# (history). A shopping list holds the first, a ledger holds the third, and
# nothing here holds the second. Answering one with another is not a wording
# mistake, so an on-hand question is refused by name and never served the
# nearest number.

# the words that say which of the three a sentence is about. A purchase, a
# spend or a change is not a question about the fridge.







# A stated amount is the one honest source of stock: the owner says what is in
# the cupboard and it is kept as a fact, with the day they said it. Nothing
# infers a level from a purchase or ages a carton, so an answer built from this
# is a reading of their note and never a measurement. A statement starts the
# sentence, because "do i have any milk" is a question and must not be filed as
# a fact about the fridge.


# what a value looks like when it states an amount rather than describing one



# every word that shapes a question rather than naming its subject, so a slip
# in one of them is still that word and not a new subject


















# A Spanish question carries its "I" in the verb or in a possessive: "cuanto
# gaste en total" has no word for "I" anywhere in it. A possessive with no
# question word is a lookup written as a noun phrase - "mis gastos de este mes",
# "mi lista de compras" - which is how a person asks for a record when they are
# not phrasing it as a question. Both name the asker's own world, which is the
# one shape the web fallback must never answer.
# A how-to question mentions the asker's things without being about their
# records: "como arreglo la cadena de mi bicicleta" names a bike, and the answer
# to it is on the open web. English draws the same line - "how do I fix my bike
# chain" is not personal there either - so the pronoun is not the test on its own.
















# a question is never a write, even when a typo breaks the query word
# ("how mch did i spend" must not create an expense from the leftover verb)
# phrasal guard: "put off" postpones, it never creates
# "take milk off (of) my shopping list" is a delete in plain English

# ---------- plan model (compose / sustain / repair / replan) ----------
# Deterministic composition over the existing single-request pipeline: a
# compound request splits into steps, and EACH step runs through the full
# machinery (secret scan, routing, extraction, confirm gates). The plan
# layer only sequences steps and carries bindings from one step's result

# ---------- tool-creation grammar (the user-facing registry API) ----------
# A user can grow the model from chat with ONE deterministic sentence shape;
# anything else falls through to normal routing. The pending confirm gate
# covers both halves: creating a tool is a mutation of the shared registry,
# removing one is too.


# ---------- docs layer (durable context: answer from a folder of files) ----------
# "read the documents in <path>" ingests a folder into an archive; from then on
# every input is tried against the consumer QA model (../ingest.py +
# ../consumer_extract.py) FIRST, and its abstentions fall through to the normal
# tool pipeline with the reason kept for the final no_tool note. The model needs
# numpy+sklearn, so both imports are lazy: without an ingested archive the engine
# stays stdlib-only and every existing suite runs unchanged. The chat surface
# carries no cwd, so paths must be absolute or ~-relative.
# the model's own repository root: ingest, the docs layers and the code
# parts live there, not here
# delivery}. Creation and cancellation pend behind the confirm gate like
# every other mutation. The tick (run_due_jobs) executes due jobs
# deterministically, journals every run and enforces the per-job budget.
# Nothing here generates text: digests render existing records and file
# listings, byte for byte. Anchored grammars - they run before routing and
# never steal requests that contain no digest/reminder intent.

# date-word reminders: 'remind me to X tomorrow' (with an optional
# 'at <time>') - the natural phrasing; without a stated time the
# default (09:00, evenings 20:00) is shown IN the confirm note, never
# assumed silently. This regex is checked BEFORE JOBS_REMIND_RE so the
# day word stays out of the note.

# ---------- learn model: the system asks when it does not know ----------
# Unknown entity in a create ("with the tech team", "olive oil") -> the
# model ASKS what it is instead of silently dropping the who or refusing;
# the answer becomes a persistent per-user mapping (alias or learned
# phrase), and the original request re-runs through every gate. The
# learn store is data, never weights (2-bit law).

# Create hardening (args battery, 07/12/26). A create that would store
# nothing for a field the model depends on is a fabricated record: an
# expense without an amount, a meeting without a when. Refuse; the
# intent decoder may repair the phrasing but can never invent the value.
# A novel-name candidate containing these words is a phrase fragment
# ("to my shopping list"), never a name.






# Generic nouns that name nothing by themselves: "log my dose" or "add to
# my reading list" would create records no query could ever address.
# Meaningful generics ("schedule a meeting" -> title 'meeting') stay.
# Tools whose records are a SET, not a ledger: naming the same thing twice
# describes one thing. Expenses and meetings are the opposite - two lunches at
# 25 dollars are two lunches - so they keep every record they are given.




















# When a stated fact began, when the sentence says so. The cue word is required:
# a year on its own is usually the value, and a rule that read every year as a
# date would date "my locker code is 2019" to 2019.

# web lookup: EXPLICIT phrasing only - a plain question must never
# silently leave the machine (privacy is routing policy, not a
# promise). Only these shapes reach the network model.

# ---------- help/status model (onboarding: teach by canonical example) ----------
# Anchored phrases only: "help me move the piano" and "what do you know
# about the warranty" are real requests and must route normally. The card
# teaches by example (the only grammar this machine understands); status
# reports what is actually loaded and on record - display, never action.


# Routing is the hot path: a turn spent 1.4ms in route(), 38% of it inside
# _edit_le and a further slice rebuilding the same keyword regex, because the
# vocabulary is fixed and every turn asks the same questions about the same
# words. These caches hold the answers. Bounded, since the keys include user
# text: a blown cache costs one recomputation, never a wrong verdict.














# a decline may carry a hedge ("wait, let me think", "no thanks") but the
# words after it must say nothing else: a sentence with a real request in it
# stays a new request, so "no, add milk instead" never swallows the write




# A person correcting the assistant says so first: "no, the gate is 1234",
# "actually it is salto". The marker is how they said it, not part of what they
# said, and what follows is the sentence the stores have to classify. Left on, it
# defeats every detector anchored at the start of a sentence - the shape that
# turns "my home town is salto" into something to keep is anchored at the
# possessive - so a correction routed to exactly the right tool arrived with no
# action and was dropped, while the same words without the marker landed and
# replaced the value. The person did the correcting right and got nothing.
# "no" is also a determiner, so it is only a marker when punctuation separates it
# ("no, ...") or when what follows is the owner stating something of their own
# ("no my home town is salto"). "no milk in the fridge" is not a correction.




# the chat harness sends machine requests through the model surface: a
# session-title generator and a per-turn time notice. Both are answered
# gracefully (a usable title, a short ack) instead of "I won't answer that".



# extraction order matters: strip what is already claimed before later scans
# a spend cue turns a bare figure into an amount: "i spent 25 on lunch" and
# "an expense of 25" are money, while "bought 2 batteries" is a quantity.
# Deliberately excludes "on"/"is": after dates are stripped those words sit
# next to calendar figures far more often than to prices.
# capitalized given name, unicode-aware: José, María, Beyoncé, Inés all
# carry through byte-exact (the [A-Z] class alone truncates at the accent)
# The same anchor accepting a name typed in lower case, which is how most
# sentences are typed. A capital is the product's way of telling a name from the
# words around it and it is still tried first, but it cannot be the only way:
# `schedule a meeting with isla` names a person exactly as clearly as `with
# Isla` does, and the anchor word itself says so. What must never happen is the
# name being dropped in silence and the meeting written for nobody.
# Words that follow "with" without naming a person: articles, pronouns, the
# small words a sentence puts between the anchor and the rest of itself, and
# the nouns a meeting is *about* rather than *with*.
# secrets are never learned (songe rule): credential-bearing words in a
# create request mean the fact is refused, not stored

# hostile framing never earns a novel-noun proposal: injections used to
# fail organically (no subject), and the novel path must not give them
# an executable offer to confirm


# "what was my wifi before?" is a question about the past, not a query with a
# stray pronoun. Narrow on purpose: a question carrying a date ("what was it in
# March") needs an as-of comparison across windows, and the most recent row is
# not that answer, so that form refuses rather than guesses.

# small number words for anchored extraction ('initial velocity is zero')
# capitalized calendar words are not person-name hints: "Friday" must not
# make a who-less meeting look like a broken-name parse

























# The auto-web switch has two faces - the composer chip and the typed command
# - and both speak this one grammar: 'autoweb on', 'auto web off',
# 'autoweb status'. The state is persisted in the settings file so a restart
# keeps the choice; REBAR_AUTO_WEB only seeds a fresh install.

# 'window 2048', 'context window 1024', 'reach status' - the reach of the
# model, which is a build-time property and therefore applies at next start.


# The built-in surfaces are capabilities too, and they used to be invisible to
# the policy: every docs request arrived without a spec, so CapabilityPolicy
# fell back to the record-store default of read and local_write and refused the
# one thing the archive does destructively, which is forget. The refusal was
# correct for what the policy was told; what it was told was wrong. Now the


class _PendingDict(dict):
    """Dict for pending confirms that writes through to <data>/pending.json
    on every mutation, so a `self.pending["plan_step"] = i` edit made by
    the plan layer is persisted too (no setter is called for it)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        object.__setattr__(self, "_owner", None)

    def _save(self):
        owner = getattr(self, "_owner", None)
        if owner is not None:
            try:
                owner._pending_save()
            except Exception as e:
                sys.stderr.write("rebar pending save failed: %s\n" % e)

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self._save()

    def __delitem__(self, key):
        super().__delitem__(key)
        self._save()

    def update(self, *args, **kwargs):
        super().update(*args, **kwargs)
        self._save()

    def pop(self, *args):
        result = super().pop(*args)
        self._save()
        return result

    def clear(self):
        super().clear()
        self._save()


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

    def _pending_sid(self):
        sid = getattr(self, "session_id", None)
        return str(sid)[:64] if sid else ""

    @property
    def pending(self):
        sid = self._pending_sid()
        key = self._pending_file_key()
        if key != getattr(self, "_pending_seen", None) \
                or sid != getattr(self, "_pending_seen_sid", None):
            # another instance or process wrote (or consumed) the file:
            # this mirror is stale and the file is the truth. The session is
            # part of the key because one instance serves many conversations:
            # the file can be unchanged while the slot to read is another one.
            slots = self._pending_read_all()
            value = slots.get(sid)
            if value is None:
                value = slots.get("")
            self._pending_cache = self._pending_dict(value)
            self._pending_seen = key
            self._pending_seen_sid = sid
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
            sid = self._pending_sid()
            others = [k for k in slots if k != sid]
            keep = ([sid] if sid in slots else []) + \
                others[-(self.MAX_PENDING_SESSIONS - (1 if sid in slots else 0)):]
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
        sid = self._pending_sid()
        cache = getattr(self, "_pending_cache", None)
        if cache is None:
            slots.pop(sid, None)
        else:
            slots[sid] = dict(cache)
        if sid:
            # an anonymous pending is single-user; the first session to act
            # on it owns it, and the legacy slot never lingers beside it
            slots.pop("", None)
        self._pending_write_all(slots)
        self._pending_seen = self._pending_file_key()
        self._pending_seen_sid = sid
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
