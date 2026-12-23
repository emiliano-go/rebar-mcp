"""Research reports: docs first, then research (ToolCtl mixin)."""
import os
import re

from core_py.shared import BUILTIN_SPECS
from tools.lexicon import NUMBER_WORD_ALT, NUMBER_WORD_VALUES

_COUNT_WORD_ALT = "a|an|%s" % NUMBER_WORD_ALT
_COUNT_WORD_VALUES = dict(NUMBER_WORD_VALUES, a=1, an=1)


class ResearchMixin:
    def _research_module(self):
        try:
            import research_loop
            return research_loop
        except Exception:
            pass
        here = os.path.dirname(os.path.abspath(__file__))
        cand = os.path.normpath(os.path.join(
            here, "..", "..", "rebar", "tool_system", "research_loop.py"))
        if os.path.exists(cand):
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "research_loop", cand)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
        return None

    def _local_material(self, topic, rl):
        """Sentences about `topic` already on this install: the owner's
        documents folder first, then documentary memory. Each carries the
        file it came from, so a report cites the folder it read."""
        if rl is not None:
            want = set(rl.terms(topic))
            sents = rl.sentences
        else:
            want = {w for w in re.findall(r"[a-z][a-z'-]{3,}", topic.lower())}
            sents = lambda t: [s.strip() for s in  # noqa: E731
                               re.split(r"(?<=[.!?])\s+", t or "")
                               if len(s.split()) >= 8]
        picked = []
        # the filed-documents tree is where production writes; the legacy
        # data/docs folder is read too (fixtures and any files filed there)
        for docs_dir in (self._docs_tree(), os.path.join(self.data, "docs")):
          if os.path.isdir(docs_dir):
            for root, _dirs, files in os.walk(docs_dir):
                for fn in sorted(files):
                    if not fn.lower().endswith((".md", ".txt")):
                        continue
                    try:
                        body = open(os.path.join(root, fn),
                                    encoding="utf-8", errors="replace").read()
                    except OSError:
                        continue
                    for s in sents(body):
                        hit = len(want & {w.lower() for w in
                                          re.findall(r"[a-z][a-z'-]+", s.lower())})
                        if hit:
                            picked.append({"text": s, "url": fn,
                                           "title": fn, "score": hit,
                                           "local": True})
        try:
            client = self._totem()
        except Exception:
            client = None
        if client is not None:
            try:
                for item in client.memory_search(
                        topic, tags=["rebar", "memory:documentary"],
                        limit=10) or []:
                    # documentary rows name their owner in metadata, not in
                    # the tags this search matches on
                    if ((item.get("metadata") or {}).get("rebar_user")
                            != self.user):
                        continue
                    body = item.get("statement") or ""
                    for s in sents(body):
                        hit = len(want & {w.lower() for w in
                                          re.findall(r"[a-z][a-z'-]+", s.lower())})
                        if hit:
                            picked.append({"text": s,
                                           "url": item.get("id") or "memory",
                                           "title": "documentary memory",
                                           "score": hit, "local": True})
            except Exception:
                pass
        seen, uniq = set(), []
        for c in picked:
            if c["text"] in seen:
                continue
            seen.add(c["text"])
            uniq.append(c)
        uniq.sort(key=lambda c: -c["score"])
        return uniq

    def _do_research(self, topic, target_words):
        """The web half, injected in tests. Default: research_loop over the
        local search proxy; every failure degrades to an empty, named gap
        rather than prose of our own."""
        if self._research_run is not None:
            return self._research_run(topic, target_words)
        rl = self._research_module()
        if rl is None:
            return {"claims": [], "sources": [], "words": 0,
                    "blocked": "research loop unavailable in this build"}
        try:
            got = rl.run(topic, rl.searx_search, rl.page_text,
                         target_words=int(target_words))
            return {"claims": got.get("claims") or [],
                    "sources": got.get("sources") or [],
                    "words": got.get("words") or 0,
                    "blocked": got.get("blocked")}
        except Exception as exc:
            return {"claims": [], "sources": [], "words": 0,
                    "blocked": "%s: %s" % (exc.__class__.__name__, exc)}

    def _research_command(self, text, low):
        if not (re.search(r"\breport\b", low) or low.startswith("research")):
            return None
        # A question that merely mentions the word "report" ("What is
        # Report Schema?") is a docs lookup, not a request to write a
        # research report.  Require an explicit research/authoring shape.
        if re.match(r"^(?:what|who|where|when|why|how|is|are|was|were|"
                    r"does|do|did|can|should|explain|define|describe)\b",
                    low) and not re.search(
                        r"\b(?:research|write|produce|prepare|compose|"
                        r"give me|make me|create)\b", low):
            return None
        rl = self._research_module()
        pages = int(getattr(rl, "WORDS_PER_PAGE", 500) or 500)
        target = 2 * pages
        m = re.search(r"(\d+)\s*(pages?|words?)\b", low)
        numword = _COUNT_WORD_VALUES
        mw = re.search(r"\b(%s)\s+(pages?|words?)\b" % _COUNT_WORD_ALT, low)
        if m:
            target = int(m.group(1)) * (pages if m.group(2).startswith("page") else 1)
        elif mw:
            n = numword[mw.group(1)]
            target = n * (pages if mw.group(2).startswith("page") else 1)
        # topic extraction: cut the imperative tail first, then the lead verb
        s = text.strip()
        tail = re.search(r"\s+(?:and\s+)?(?:give me|write|produce|compose)\b.*$",
                         s, re.I)
        if tail and tail.start() > 0:
            s = s[:tail.start()].strip()
        s2 = re.sub(r"^research\s+(?:about\s+|on\s+)?", "", s, flags=re.I)
        if s2 != s:
            s = s2
        else:
            m2 = re.search(r"\b(?:about|on)\s+(.+)$", s, re.I)
            if m2:
                s = m2.group(1)
        s = re.sub(r"\s*(?:\d+|%s)?\s*(?:pages?|words?|report|summary)\s*$"
                   % _COUNT_WORD_ALT, "", s.strip(), flags=re.I)
        s = re.sub(r"^(?:give me|write|produce|compose|prepare)\b[^,]*?\b(?:about|on)\s+",
                   "", s, flags=re.I)
        topics = [t.strip().strip(".,;:!?")
                  for t in re.split(r"\s+and\s+", s) if t.strip()]
        topics = [t for t in topics
                  if t.lower() not in ("report", "summary")]
        if not topics:
            return {"status": "abstain", "reason": "no_tool",
                    "detail": "research what? Name the subject, e.g.: "
                              "research about tide clocks, 500 words"}
        ok, _note = self.policy.allowed(self.user, {
            "kind": "docs", "tool": "docs", "action": "query",
            "mutation": False, "spec": BUILTIN_SPECS["docs"]})
        if not ok:
            return {"status": "abstain", "reason": "access_denied",
                    "tool": "docs", "action": "query"}
        web_ok, _wnote = self.policy.allowed(self.user, {
            "kind": "web", "tool": "web", "action": "query",
            "mutation": False, "spec": BUILTIN_SPECS["web"]})
        per_topic = max(50, target // max(1, len(topics)))
        sections, gaps = [], []
        words_total = local_total = web_total = 0
        for topic in topics:
            local = self._local_material(topic, rl)
            picked, used = [], 0
            for c in local:
                w = len(c["text"].split())
                if used and used + w > per_topic:
                    continue
                picked.append(dict(c, cited=c["url"]))
                used += w
            blocked = None
            if used * 2 < per_topic:
                if web_ok:
                    got = self._do_research(topic, per_topic - used)
                    blocked = got.get("blocked")
                    for c in got.get("claims") or []:
                        w = len(c["text"].split())
                        if used and used + w > per_topic:
                            continue
                        picked.append({"text": c["text"], "url": c["url"],
                                       "title": c.get("title") or c["url"],
                                       "cited": c["url"], "local": False})
                        used += w
                else:
                    blocked = "web research denied by the access policy"
            if not picked:
                gaps.append("%s: no local material%s" % (
                    topic, (" and research unavailable (%s)" % blocked)
                    if blocked else " and research found nothing usable"))
            sections.append((topic, picked, blocked))
            words_total += used
            local_total += sum(len(c["text"].split()) for c in picked
                               if c.get("local"))
            web_total += sum(len(c["text"].split()) for c in picked
                             if not c.get("local"))
        slug = re.sub(r"[^a-z0-9]+", "-",
                      "-".join(topics).lower()).strip("-")[:60] or "report"
        rdir = os.path.join(self.data, "reports")
        os.makedirs(rdir, exist_ok=True)
        path = os.path.join(rdir, "%s-%d.md" % (slug, target))
        lines = ["# Research report: %s" % " and ".join(topics), "",
                 "*%d of %d words sought (%d pages at 500 words/page). "
                 "%d words from your documents, %d from research.*"
                 % (words_total, target, round(target / 500.0, 1),
                    local_total, web_total), ""]
        composed = None
        picked_sections = [(topic.capitalize(),
                            ["%s [%s]" % (c["text"], c["cited"]) for c in picked])
                           for topic, picked, blocked in sections if picked]
        if len(picked_sections) >= 2:
            try:
                from organ.compose import compose_sections
                from organ.decoder import runnable
                if runnable():
                    composed = compose_sections(picked_sections) or None
            except Exception:
                composed = None
        if composed:
            lines.append(composed)
            lines.append("")
            for topic, picked, blocked in sections:
                if picked:
                    continue
                lines.append("## %s" % topic.capitalize())
                lines.append("")
                lines.append("Nothing usable was found locally"
                             + ((" and research was unavailable (%s)."
                                 % blocked) if blocked
                                else "."))
                lines.append("")
        else:
            for topic, picked, blocked in sections:
                lines.append("## %s" % topic.capitalize())
                lines.append("")
                if picked:
                    lines.append(" ".join("%s [%s]" % (c["text"], c["cited"])
                                          for c in picked))
                else:
                    lines.append("Nothing usable was found locally"
                                 + ((" and research was unavailable (%s)."
                                     % blocked) if blocked
                                    else "."))
                lines.append("")
        if gaps:
            lines.append("## Gaps")
            lines.append("")
            lines.append("\n".join("- %s" % g for g in gaps))
            lines.append("")
        body = "\n".join(lines)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
        answer = ("Report written to %s: %d of %d words about %s. "
                  "%d words from your documents, %d researched."
                  % (path, words_total, target, " and ".join(topics),
                     local_total, web_total))
        if gaps:
            answer += " Gaps: %s" % "; ".join(gaps)
        return {"status": "done", "tool": "documents", "action": "query",
                "answer": answer,
                "evidence": [{"tool": "documents", "kind": "research-report",
                              "file": path, "words": words_total,
                              "target_words": target, "topics": topics,
                              "local_words": local_total,
                              "researched_words": web_total,
                              "gaps": gaps}]}
