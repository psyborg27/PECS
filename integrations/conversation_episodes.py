"""Bounded, provenance-backed conversation episode discovery.

Similarity and transcript order are retrieval signals only.  User feedback is
retained as a source report; neither a semantic match nor a nearby assistant
message establishes implementation causality or functional success.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
from copy import deepcopy
from bisect import bisect_right
from collections import Counter, defaultdict
from functools import lru_cache
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

_WORD = re.compile(r"[a-z][a-z0-9_'-]{2,}", re.I)
_STOP = {
    "about", "after", "again", "also", "been", "before", "being", "could",
    "does", "from", "have", "into", "just", "need", "should", "that",
    "their", "them", "there", "these", "they", "this", "those", "very",
    "were", "what", "when", "where", "which", "while", "with", "would",
}
_SYNONYMS = {
    "broke": "regression", "broken": "regression", "breaks": "regression",
    "regressed": "regression", "regression": "regression", "failing": "failure",
    "failed": "failure", "failure": "failure", "works": "working",
    "worked": "working", "working": "working", "fixed": "fix", "fixes": "fix",
    "rejected": "reject", "rejecting": "reject", "refused": "reject",
    "undo": "rollback", "reverted": "rollback", "restore": "rollback",
    "restored": "rollback", "rollback": "rollback", "accepted": "accept",
    "approved": "accept", "approval": "accept", "constraint": "constraint",
    "must": "constraint", "never": "constraint", "architecture": "constraint",
}
_REACTION_RULES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("regression_report", (
        "regression", "broke", "broken", "used to work", "worked earlier",
        "previously worked", "working before", "no longer works", "stopped working",
    )),
    ("failure_report", (
        "fails to", "failed to", "is failing to", "still fails", "keeps failing",
        "does not work", "doesn't work", "not working", "cannot detect",
        "can't detect", "cannot extract", "can't extract",
    )),
    ("rejection", (
        "reject", "rejected", "rejection", "do not use", "don't use", "undo this", "revert",
        "not acceptable", "bad implementation", "incomplete implementation",
    )),
    ("acceptance_report", (
        "works now", "working now", "fixed", "confirmed working", "looks good",
        "that works", "accepted",
    )),
    ("architectural_constraint", (
        "must not", "must only", "never modify", "do not change", "keep unchanged",
        "architectural constraint", "only modify",
    )),
    ("correction_or_direction", (
        "instead", "correct location", "wrong location", "should be", "the fix is",
        "restore", "keep the existing",
    )),
)
_TECHNICAL_OUTCOME_CONTEXT = re.compile(
    r"\b(?:candidate(?:\s+page)?\s+values?|rows?|page[- ]tokens?|tokens?|"
    r"sequences?|serials?|grid candidates?)\b[^.!?;]{0,80}"
    r"\b(?:may|can|could|will|are|were|is|was)?\s*(?:be\s+)?"
    r"(?:reject(?:ed|s)?|defer(?:red|s)?|accept(?:ed|s)?)\b",
    re.I,
)
_INVESTIGATIVE_WORKING_NOW = re.compile(
    r"\b(?:how|whether|if)\b[^.!?]{0,100}\bworking now\b", re.I
)
_ACCEPTANCE_INQUIRY_PREFIX = re.compile(
    r"\b(?:test(?:ing)?|check(?:ing)?|see|determine|find out|verify|confirm)\b"
    r"[^.!?;]{0,100}\b(?:if|whether|how)\b[^.!?;]{0,100}$", re.I
)
_ACCEPTANCE_CLAUSE_BREAK = re.compile(
    r"[.!?;\n]|\b(?:but|however|although|though|yet|whereas)\b", re.I,
)
_ACCEPTED_CONDITIONAL_SUFFIX = re.compile(
    r"\s+(?:(?:only|just)\s+)?(?:if|when|unless|provided(?:\s+that)?)\b",
)
_FIX_REQUEST_PREFIX = re.compile(
    r"\b(?:need(?:s)?|must|should|have to|has to|want(?:s)? to|going to|will)\b"
    r"[^.!?;]{0,80}\b(?:be|get)?\s*$"
    r"|\b(?:was|were|is|are|has|have|would)\s+"
    r"(?:(?:still|already|supposed|expected|meant|planned|scheduled)\s+)?"
    r"to\s+be\s*$"
    r"|\b(?:was|were|is|are)\s+(?:not\s+)?(?:even\s+)?"
    r"(?:attempted|tried|planned|scheduled)\s+to\s+be\s*$", re.I
)
_NEGATED_ACCEPTANCE_PREFIX = re.compile(
    r"\b(?:not|never|no longer|isn't|aren't|wasn't|weren't|doesn't|don't|didn't|"
    r"cannot|can't|couldn't)\s*$", re.I
)
_MAX_EPISODES = 12
_MAX_EPISODE_EVENTS = 8
_MAX_PAIR_GAP = 6
_PAIR_THRESHOLD = 0.055
# Consecutive user turns whose subject-only similarity falls below this value are
# annotated as a subject transition.  This is a retrieval signal that helps keep
# episodes subject-local; it never blocks pairing and never binds a candidate.
_SUBJECT_SHIFT_THRESHOLD = 0.34
# Words describing the *state* of work rather than the subject of work.  They are
# excluded from subject similarity so that two turns about completely different
# subjects cannot look similar merely because both say "broken" or "working".
_STATUS_VOCAB = frozenset({
    "regression", "failure", "working", "fix", "fixes", "reject", "rollback",
    "accept", "constraint", "broken", "broke", "breaks", "still", "again",
    "now", "back", "wrong", "right", "good", "bad", "partially", "half",
    "closer", "progress", "started", "stopped", "later", "earlier", "before",
    "after", "separately", "issue", "issues", "bug", "bugs",
})
# Progress cues are weaker user-reported status markers than the strong outcome
# reactions above.  They are preserved separately and never assert success.
_PROGRESS_PHRASES: Tuple[str, ...] = (
    "making progress", "made progress", "getting closer", "closer now",
    "one step closer", "partially working", "half working", "better than before",
    "now it fails on", "fails later", "further than before", "no luck yet",
    "progress has been made",
)
# Bounded quality adjectives a user may use to describe the *state* of work.
# A qualifier is a source report about wording, never a functional verdict: it
# does not establish causality, acceptance, runtime fact, or code locality.
# Ambiguous adverb forms that change meaning ("roughly" = approximately) are
# deliberately excluded rather than guessed.
_QUALITY_LEXICON: Tuple[Tuple[str, str, Tuple[str, ...]], ...] = (
    ("rough", "negative", ("rough", "rougher", "roughest", "roughness")),
    ("incomplete", "negative", ("incomplete", "incompletely", "incompleteness")),
    ("fragile", "negative", ("fragile", "fragility")),
    ("broken", "negative", ("broken", "breakage")),
    ("buggy", "negative", ("buggy", "buggier", "buggiest")),
    ("flaky", "negative", ("flaky", "flakey", "flakier", "flakiest")),
    ("unstable", "negative", ("unstable", "instability")),
    ("brittle", "negative", ("brittle", "brittleness")),
    ("janky", "negative", ("janky", "jankiness")),
    ("messy", "negative", ("messy", "messier", "messiest", "messiness")),
    ("crude", "negative", ("crude", "cruder", "crudest")),
    ("patchy", "negative", ("patchy", "patchiness")),
    ("unreliable", "negative", ("unreliable", "unreliably", "unreliability")),
    ("inconsistent", "negative", ("inconsistent", "inconsistently", "inconsistency")),
    ("sloppy", "negative", ("sloppy", "sloppier", "sloppiest")),
    ("unfinished", "negative", ("unfinished",)),
    ("half-baked", "negative", ("half-baked",)),
    ("clean", "positive", ("clean", "cleaner", "cleanest", "cleanly", "cleanliness")),
    ("complete", "positive", ("complete", "completely", "completeness")),
    ("stable", "positive", ("stable", "stabler", "stablest", "stably", "stability")),
    ("solid", "positive", ("solid", "solidly", "solidness")),
    ("polished", "positive", ("polished", "polish")),
    ("reliable", "positive", ("reliable", "reliably", "reliability")),
    ("consistent", "positive", ("consistent", "consistently", "consistency")),
    ("tidy", "positive", ("tidy", "tidier", "tidiest", "tidiness")),
    ("robust", "positive", ("robust", "robustly", "robustness")),
    ("smooth", "positive", ("smooth", "smoother", "smoothest", "smoothly")),
    ("thorough", "positive", ("thorough", "thoroughly", "thoroughness")),
    ("finished", "positive", ("finished",)),
)
_QUALITY_SURFACE = {
    surface: (canonical, polarity)
    for canonical, polarity, surfaces in _QUALITY_LEXICON
    for surface in surfaces
}
_QUALITY_TOKEN = re.compile(r"[A-Za-z][A-Za-z'\-]*")
_CLAUSE_BREAK = re.compile(
    r";|\.(?=\s|$)|\?|!|\b(?:but|however|although|though|yet|whereas)\b", re.I,
)
_QUOTED = re.compile(r"\"[^\"]*\"|'[^']*'|`[^`]*`")
_NEGATORS = frozenset({
    "not", "never", "no", "isn't", "aren't", "wasn't", "weren't", "doesn't",
    "don't", "didn't", "cannot", "can't", "couldn't", "hardly", "barely",
    "without", "lacks", "lacking",
})
_NEGATOR_PHRASES = ("far from", "anything but", "nowhere near", "no longer", "not even")
_COPULA = frozenset({
    "is", "are", "was", "were", "be", "been", "being", "seems", "seem",
    "seemed", "looks", "look", "looked", "feels", "feel", "felt", "remains",
    "remain", "remained", "stays", "stay", "stayed", "gets", "get", "got",
})
_DEGREE = frozenset({
    "very", "quite", "too", "pretty", "really", "so", "rather", "extremely",
    "fairly", "somewhat", "still", "now", "mostly", "partially", "more", "less",
    "completely", "fully", "highly", "slightly", "kind", "sort", "almost",
})
_HYPOTHETICAL = frozenset({
    "if", "unless", "whether", "suppose", "supposing", "imagine", "could",
    "might", "maybe", "perhaps", "would", "should", "hypothetically",
})
_FUTURE = frozenset({"will", "soon", "next", "going", "gonna", "eventually", "later"})
_PAST = frozenset({
    "previously", "earlier", "before", "yesterday", "originally", "initially",
    "used", "formerly",
})
_MAX_QUALIFIERS_PER_EVENT = 6
_MAX_QUALIFIERS_PER_EPISODE = 8


def _normalize_tokens(text: str) -> List[str]:
    tokens = []
    for token in _WORD.findall(str(text or "").lower()):
        if token in _STOP:
            continue
        tokens.append(_SYNONYMS.get(token, token))
    return tokens


class SemanticSimilarityEngine:
    """Local semantic matcher with an opt-in cached embedding backend.

    Set ``PECS_CONVERSATION_EMBEDDING_MODEL`` to a locally cached
    sentence-transformers model to enable embeddings.  The engine never downloads
    a model.  The deterministic TF-IDF/synonym backend is the offline fallback.
    """

    def __init__(self) -> None:
        self.backend = "tfidf_synonym_fallback"
        self._model = None
        model_name = os.environ.get("PECS_CONVERSATION_EMBEDDING_MODEL", "").strip()
        if model_name:
            try:
                from sentence_transformers import SentenceTransformer
                self._model = SentenceTransformer(model_name, local_files_only=True)
                self.backend = "local_sentence_transformer"
            except Exception:
                self._model = None
        self._vectors: Dict[str, Any] = {}
        self._idf: Dict[str, float] = {}
        self._norms: Dict[str, float] = {}

    def fit(self, texts: Sequence[str]) -> None:
        self._norms = {}
        if self._model is not None:
            vectors = self._model.encode(
                list(texts), normalize_embeddings=True, show_progress_bar=False,
            )
            self._vectors = {text: vectors[i] for i, text in enumerate(texts)}
            return
        docs = [_normalize_tokens(text) for text in texts]
        document_frequency: Counter[str] = Counter()
        for tokens in docs:
            document_frequency.update(set(tokens))
        count = max(1, len(docs))
        self._idf = {
            term: math.log(1.0 + count / (1.0 + frequency)) + 1.0
            for term, frequency in document_frequency.items()
        }
        self._vectors = {}
        for text, tokens in zip(texts, docs):
            frequencies = Counter(tokens)
            vector = {
                term: (1.0 + math.log(freq)) * self._idf.get(term, 1.0)
                for term, freq in frequencies.items()
            }
            self._vectors[text] = vector
            self._norms[text] = math.sqrt(sum(value * value for value in vector.values()))

    def similarity(self, left: str, right: str) -> float:
        if self._model is not None:
            a, b = self._vectors.get(left), self._vectors.get(right)
            if a is None or b is None:
                return 0.0
            return max(0.0, min(1.0, float(a @ b)))
        a = self._vectors.get(left, {})
        b = self._vectors.get(right, {})
        if not a or not b:
            return 0.0
        dot = sum(value * b.get(term, 0.0) for term, value in a.items())
        norm_a = self._norms.get(left)
        if norm_a is None:
            norm_a = math.sqrt(sum(value * value for value in a.values()))
        norm_b = self._norms.get(right)
        if norm_b is None:
            norm_b = math.sqrt(sum(value * value for value in b.values()))
        return max(0.0, min(1.0, dot / (norm_a * norm_b))) if norm_a and norm_b else 0.0


def _acceptance_hits(text: str) -> List[str]:
    """Return user-phrased positive outcomes, excluding tests, requests and negation.

    Generic words such as ``works`` and ``fixed`` are meaningful only in context:
    asking to test whether something works or saying it needs to get fixed is not
    a report that the implementation works.
    """
    folded = str(text or "").casefold()
    phrases = (
        "works now", "working now", "fixed", "confirmed working", "looks good",
        "that works", "accepted", "works",
    )
    hits: List[str] = []
    if not any(phrase in folded for phrase in phrases):
        return hits
    clause_ends = [match.end() for match in _ACCEPTANCE_CLAUSE_BREAK.finditer(folded)]
    for phrase in phrases:
        if phrase not in folded:
            continue
        matcher = r"(?<![\w])" + re.escape(phrase) + r"(?![\w])"
        for match in re.finditer(matcher, folded):
            # The old path split the whole prefix for every match. Index the
            # same clause delimiters once, then inspect only the current clause.
            last_clause_end = bisect_right(clause_ends, match.start()) - 1
            prefix_start = clause_ends[last_clause_end] if last_clause_end >= 0 else 0
            prefix = folded[prefix_start:match.start()]
            if _ACCEPTANCE_INQUIRY_PREFIX.search(prefix):
                continue
            if _NEGATED_ACCEPTANCE_PREFIX.search(prefix):
                continue
            if phrase == "fixed" and _FIX_REQUEST_PREFIX.search(prefix):
                continue
            if phrase == "accepted" and _ACCEPTED_CONDITIONAL_SUFFIX.match(
                folded, match.end(),
            ):
                # “A candidate was only accepted if …” describes a technical
                # acceptance condition, not a user accepting an implementation.
                continue
            hits.append(phrase)
            break
    return hits


_EMBEDDED_MATERIAL_START = re.compile(
    r"(?im)^\s{0,3}(?:"
    r">\s*\*\*PROJECT\s+BINDING\s*[—–-]\s*READ\s+FIRST\.\*\*"
    r"(?:[ \t]*[.!?])?(?:[ \t]+.*)?$"
    r"|"
    r"#{1,6}\s*(?:report|response summary|forensic result|pecs query|pecs decision|"
    r"verification|results|test results|files changed|completion status|key findings|"
    r"evidence summary)\b"
    r"|PECS\s+(?:Query|Response Summary|Decision)\s*:"
    r"|Compacted conversation\s*$"
    r"|Files pasted by the user\s*:"
    r"|(?:completion status|key findings|evidence summary)\s*$"
    r"|Pasted text contains the user's request\.?\s*$"
    r")"
)
_STRUCTURED_REPORT_HEADINGS = re.compile(
    r"(?im)^\s*(?:"
    r"\d+[.)]\s+(?:files changed|final architecture|actual results|test results|"
    r"verification|regression results|successful vs failed use|results|status)\b"
    r"|#{1,4}\s*(?:\d+[.)]\s*)?(?:results|verification|test results|files changed|status|summary|"
    r"findings|conclusions|final conclusions|analysis|completion status|key findings|"
    r"evidence summary|next steps)\b"
    r"|(?:files changed|test results|regression results|verification|completion status|"
    r"key findings|evidence summary):?\s*$"
    r")"
)
_ASSISTANT_TRANSCRIPT_ACTIVITY = re.compile(
    r"(?im)^\s*(?:READ|EDIT|SEARCH|SHELL)\s+\["
)
_EMBEDDED_LOG_LINE = re.compile(
    r"(?im)^\s*(?:"
    r"\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\s+-\s+[^\n]{1,180}?\s+-\s+"
    r"(?:DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+-"
    r"|"
    r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\s+"
    r"(?:\[(?:DEBUG|INFO|WARNING|ERROR|CRITICAL)\]|"
    r"(?:DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+-)"
    r")"
)


def _has_structured_agent_report_preamble(text: str) -> bool:
    """Recognize pasted worker reports with a title and explicit metadata."""
    lines = str(text or "").splitlines()
    if not lines:
        return False
    title = lines[0].strip()
    if len(title) < 24 or not title.isupper():
        return False
    fields = set()
    for line in lines[1:8]:
        match = re.match(
            r"\s*(Implementation Agent|Repository|Date|Scope)\s*:", line, re.I,
        )
        if match:
            fields.add(match.group(1).casefold())
    return fields == {"implementation agent", "repository", "date", "scope"}


def _user_feedback_text(event: Dict[str, Any]) -> Tuple[str, str]:
    """Keep copied reports/instructions from becoming user reaction evidence.

    When a message has an explicit leading report boundary, only prose before
    that boundary can count as the user's feedback. The embedded material stays
    available through its original message pointer but is not treated as the
    user's own wording.
    """
    if event.get("role") != "user":
        return "", "not_user_authored"
    text = str(event.get("text") or "")
    if _has_structured_agent_report_preamble(text):
        # A worker report may be pasted as a user message. Its test status,
        # acceptance wording and regression labels describe the report, not
        # necessarily the user's reaction to an implementation.
        return "", "embedded_material_unattributed"
    boundary = _EMBEDDED_MATERIAL_START.search(text)
    if boundary is None:
        # ChatGPT/IDE transcript paste: a short authored preface may precede
        # an assistant trace. Exclude the pasted trace from reaction matching,
        # while retaining any user-authored direction after its report footer.
        assistant_trace = re.search(r"(?im)^\s*(?:Thought for \d+ seconds|⠶\s+)", text)
        if assistant_trace:
            tail = text[assistant_trace.end():]
            footer = re.search(r"(?im)^\s*(?:The detailed trace|Files Involved|Recommendation for Repair)\b", tail)
            if footer:
                tail = tail[:footer.start()]
                closing = re.search(r"(?im)^\s*(?:plz|please)\s+(?:leave|keep|focus|stop)\b", text[assistant_trace.end():])
                if closing:
                    end = assistant_trace.end() + closing.start()
                    return (text[:assistant_trace.start()] + "\n" + text[end:]).strip(), "user_text_around_embedded_report"
            activity_markers = list(_ASSISTANT_TRANSCRIPT_ACTIVITY.finditer(text))
            if assistant_trace.start() <= 1200 and len(activity_markers) >= 2:
                # Some pasted worker responses have no summary footer: they
                # end after a transcript/tool log. A leading thought marker
                # plus multiple tool records is a strong transcript boundary.
                # Preserve any authored preface, but do not treat the report
                # body as user outcome language.
                preface = text[:assistant_trace.start()].strip()
                return preface, (
                    "user_preface_before_embedded_material"
                    if preface else "embedded_material_unattributed"
                )
    if boundary is None:
        log_boundary = _EMBEDDED_LOG_LINE.search(text)
        if log_boundary and log_boundary.start() <= 1200:
            # A user may introduce a bug report and paste timestamped logs
            # directly, without an assistant transcript marker. Keep the
            # authored report and exclude diagnostic payload from reaction and
            # adjective extraction.
            preface = text[:log_boundary.start()].strip()
            return preface, (
                "user_preface_before_embedded_material"
                if preface else "embedded_material_unattributed"
            )
    if boundary is None and len(text) >= 1200:
        # Imported chat turns can be pasted status reports without a wrapper
        # heading. Repeated structured report sections are a safer boundary
        # than treating technical words such as "rejection traces" or
        # "regression tests" as the user's reaction. Preserve only any short
        # user-authored preface before the first report section.
        report_markers = list(_STRUCTURED_REPORT_HEADINGS.finditer(text))
        if len(report_markers) >= 2:
            boundary = report_markers[0]
    if boundary:
        preface = text[:boundary.start()].strip()
        return preface, (
            "user_preface_before_embedded_material"
            if preface else "embedded_material_unattributed"
        )
    return text, "unsegmented_user_turn"


def cited_user_matches(index: dict, query: str) -> dict:
    """Rank only original user wording and only for a hash-bound message."""
    from pecs_query.behavior_grounding import behavior_terms, query_behavior, supported_behavior
    from pecs_query.query_parser import QueryParser, query_term_roles

    roles = query_term_roles(QueryParser.parse(query).terms, raw_query=query)
    query_subjects = behavior_terms(" ".join(roles["positive_functional_subjects"]))
    requirements, excluded = query_behavior(query)
    result = {}
    threads = index.get("threads", {}) if isinstance(index, dict) else {}
    if not isinstance(threads, dict):
        return result
    for thread_id, thread in threads.items():
        if not isinstance(thread, dict):
            continue
        for event in thread.get("events") or []:
            if not isinstance(event, dict) or event.get("role") != "user":
                continue
            text = str(event.get("text") or "")
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if event.get("sha256") != digest:
                continue
            feedback, _state = _user_feedback_text(event)
            clauses = [behavior_terms(clause) for clause in re.split(r"(?<=[.!?])\s+|[;\n]", feedback)]
            for terms in clauses:
                if "atwp" in terms:
                    terms.add("package")
            matches = supported_behavior(requirements, clauses)
            subjects = sorted((query_subjects - excluded) & behavior_terms(feedback))
            if not subjects and not matches:
                continue
            key = (thread_id, event.get("turn_id"), event.get("message_id"), digest)
            result[key] = ((len(matches), len(subjects)), matches or subjects[:3])
    return result


def citation_key(pointer: dict) -> tuple:
    return tuple(pointer.get(field) for field in ("thread_id", "turn_id", "message_id", "text_sha256"))


_STRUCTURED_TASK_DIRECTIVE = re.compile(
    r"(?im)^\s*(?:(?:[-*+]\s+)|(?:\d+[.)]\s+))?"
    r"(?:do not|don't|must(?: not)?|should(?: not)?|ensure|compare|trace|list|"
    r"report|determine|identify|show|run|use|answer|stop|find|inspect|"
    r"verify|provide|record|state)\b"
)
_STRUCTURED_TASK_MARKER = re.compile(
    r"\b(?:forensic|comparison|investigation|audit|objective|required investigation|"
    r"final conclusion|test plan|no code changes|stop after the report|important rules)\b"
    r"|\bobjective\s*:", re.I
)


def _is_structured_task_prompt(text: str) -> bool:
    """Recognize long, sectioned user task prompts as instructions, not outcomes.

    Outcome adjectives and verbs often appear in audit questions, acceptance
    criteria, and forensic constraints. A sufficiently structured task prompt
    is still a user-authored source, but those words alone are not a report that
    an implementation worked or failed. Explicit constraints and directions
    remain extractable through their separate signal types.
    """
    source = str(text or "")
    if len(source) < 500:
        return False
    directives = len(_STRUCTURED_TASK_DIRECTIVE.findall(source))
    explicit_objective_and_rules = bool(
        re.search(r"(?im)^\s*objective\s*:", source)
        and re.search(r"(?im)^\s*important rules\s*:", source)
    )
    if explicit_objective_and_rules and directives >= 3:
        return True
    if not _STRUCTURED_TASK_MARKER.search(source):
        return False
    headings = len(re.findall(r"(?im)^\s*#{1,6}\s+", source))
    numbered_sections = len(re.findall(r"(?im)^\s*\d+[.)]\s+[A-Z][^\n]{2,100}$", source))
    return headings + numbered_sections >= 3 and directives >= 4


@lru_cache(maxsize=128)
def _feedback_phrase_matcher(phrases: Tuple[str, ...]) -> re.Pattern:
    alternatives = "|".join(re.escape(phrase) for phrase in sorted(
        set(phrases), key=lambda phrase: (-len(phrase), phrase),
    ))
    return re.compile(r"(?=(?<![\w])(" + alternatives + r")(?![\w]))", re.I)


def _feedback_phrases_present(text: str, phrases: Iterable[str]) -> set[str]:
    """Find whole-word cue phrases with one scan while retaining overlaps."""
    choices = tuple(dict.fromkeys(str(phrase) for phrase in phrases if phrase))
    if not choices:
        return set()
    found: set[str] = set()
    for match in _feedback_phrase_matcher(choices).finditer(text):
        matched = match.group(1).casefold()
        start = match.start(1)
        for phrase in choices:
            folded_phrase = phrase.casefold()
            if not matched.startswith(folded_phrase):
                continue
            end = start + len(folded_phrase)
            if end == len(text) or re.match(r"\w", text[end]) is None:
                found.add(phrase)
    return found


def _feedback_phrase_present(text: str, phrase: str) -> bool:
    """Match a cue phrase as a whole word, not inside prose or identifiers."""
    return phrase in _feedback_phrases_present(text, (phrase,))


FeedbackContext = Tuple[str, str, bool]


def _feedback_context(event: Dict[str, Any]) -> FeedbackContext:
    text, state = _user_feedback_text(event)
    structured_task_prompt = _is_structured_task_prompt(text)
    if (
        state not in {"not_user_authored", "embedded_material_unattributed"}
        and not structured_task_prompt
        and _TECHNICAL_OUTCOME_CONTEXT.search(text)
    ):
        state = "technical_description"
    return text, state, structured_task_prompt


def _reaction_attribution(
    event: Dict[str, Any], *, feedback_context: Optional[FeedbackContext] = None,
) -> Dict[str, Any]:
    text, state, structured_task_prompt = feedback_context or _feedback_context(event)
    if state == "embedded_material_unattributed":
        return {
            "state": state,
            "basis": "leading_markdown_or_report_boundary",
            "uncertainty": "embedded report content is source-cited but not attributed as user feedback",
        }
    if state == "user_preface_before_embedded_material":
        return {
            "state": state,
            "basis": "user_preface_only_before_embedded_material",
            "uncertainty": "only the preface is eligible for reaction classification",
        }
    if structured_task_prompt:
        return {
            "state": "source_role_user",
            "basis": "structured_user_task_prompt",
            "uncertainty": (
                "user-authored task instructions are retained; outcome wording "
                "inside the task is not classified as implementation feedback"
            ),
        }
    return {
        "state": state,
        "basis": "source_role_user",
        "uncertainty": "the imported user turn may contain unmarked quoted material",
    }


def _reaction_signals(
    event: Dict[str, Any], *, feedback_context: Optional[FeedbackContext] = None,
) -> List[Dict[str, Any]]:
    if event.get("role") != "user":
        return []
    text, attribution_state, structured_task_prompt = feedback_context or _feedback_context(event)
    if attribution_state in {
        "not_user_authored", "embedded_material_unattributed", "technical_description",
    }:
        return []
    folded = text.casefold()
    investigative_working_now = bool(_INVESTIGATIVE_WORKING_NOW.search(text))
    # Weak progress wording ("partially working now", "getting closer") must not
    # be reported as acceptance.  A user saying work is *partly* working has not
    # reported a fix, so the strong acceptance/rejection labels are suppressed
    # when the message only expresses partial progress.
    all_phrases = tuple(
        phrase for _label, phrases in _REACTION_RULES for phrase in phrases
    ) + _PROGRESS_PHRASES
    present = _feedback_phrases_present(folded, all_phrases)
    weak_progress = any(phrase in present for phrase in _PROGRESS_PHRASES)
    signals = []
    for label, phrases in _REACTION_RULES:
        if (
            structured_task_prompt
            or attribution_state == "technical_description"
        ) and label in {
            "regression_report", "failure_report", "rejection", "acceptance_report",
        }:
            continue
        if weak_progress and label in {"acceptance_report", "rejection"}:
            continue
        hits = [phrase for phrase in phrases if phrase in present]
        if label == "failure_report" and re.search(
            r"\b(?:whether|if)\b[^.!?]{0,120}\b(?:fail(?:s|ed)? to|not working|does not work|doesn't work)\b",
            text, re.I,
        ):
            # A question about whether a feature fails is not itself a report
            # that it did.
            hits = []
        if label == "acceptance_report":
            hits = _acceptance_hits(text)
            if investigative_working_now:
                # Preserve unrelated explicit positive reports in the same message.
                hits = [phrase for phrase in hits if phrase != "working now"]
        if hits:
            signals.append({
                "type": label,
                "basis": "explicit_user_text_pattern",
                "matched_phrases": hits[:3],
                "source_reported": True,
                "independent_verification": "not_established",
            })
    return signals


def _reaction_dimensions(
    event: Dict[str, Any],
    signals: List[Dict[str, Any]],
    *,
    quality: Optional[Dict[str, Any]] = None,
    feedback_context: Optional[FeedbackContext] = None,
) -> Dict[str, Any]:
    """Express a reaction as bounded quality/behavior dimensions.

    Dimensions are an orthogonal view of the same user wording that produced the
    reaction labels; they add no new authority.  Each dimension records:

    * ``quality``     - what the user said about the work (broken, incomplete,
                        raw/poor, working/accepted, unknown)
    * ``polarity``    - negative / positive / mixed / unclassified
    * ``target``      - which behaviour the wording describes, only when the user
                        named it; otherwise ``unspecified``

    Quoted, hypothetical and interrogative wording stays ``unclassified``.
    A dimension never asserts that a change caused the observation: without an
    exact pairing it remains ``not_established``.
    """
    if event.get("role") != "user":
        return {
            "state": "not_applicable",
            "dimensions": [],
            "uncertainty": "reaction dimensions are extracted from user wording only",
        }
    text, attribution_state, structured_task_prompt = feedback_context or _feedback_context(event)
    if attribution_state in {"not_user_authored", "embedded_material_unattributed", "technical_description"}:
        return {
            "state": attribution_state,
            "dimensions": [],
            "uncertainty": "technical outcome wording is not attributed as user feedback",
        }
    if structured_task_prompt:
        return {
            "state": "instruction_context",
            "dimensions": [],
            "dimension_count": 0,
            "truncated": False,
            "mixed_feedback": False,
            "uncertainty": (
                "quality words inside a structured user task prompt are retained "
                "as source text but are not implementation-reaction dimensions"
            ),
        }
    folded = text.casefold()
    types = {signal.get("type") for signal in signals}

    dimensions: List[Dict[str, Any]] = []

    def add(quality: str, polarity: str, basis: str, term: Optional[str]) -> None:
        dimensions.append({
            "quality": quality,
            "polarity": polarity,
            "target": _reaction_target(text),
            "basis": basis,
            "source_term": term,
            "source_reported": True,
            "causal_attribution": "not_established",
        })

    break_terms = (
        "broke", "broken", "regression", "regressed", "no longer works",
        "stopped working", "used to work", "worked earlier",
    )
    incomplete_terms = (
        "incomplete", "unfinished", "partial", "partially", "half", "not done",
        "missing", "still need",
    )
    raw_terms = (
        "rough", "crude", "raw", "poor", "sloppy", "messy", "janky", "unpolished",
        "needs work", "needs polish",
    )
    present = _feedback_phrases_present(folded, break_terms + incomplete_terms + raw_terms)
    has_break = any(term in present for term in break_terms)
    has_incomplete = any(term in present for term in incomplete_terms)
    has_raw = any(term in present for term in raw_terms)
    working_phrases = _acceptance_hits(text)
    if _INVESTIGATIVE_WORKING_NOW.search(text):
        working_phrases = [term for term in working_phrases if term != "working now"]
    has_working = bool(working_phrases)

    if has_break:
        add("broken_or_regressed", "negative", "explicit_user_text_pattern", "broke/broken/regression")
    if "failure_report" in types:
        add("reported_failure", "negative", "reaction_label", "failure_report")
    if has_incomplete:
        add("incomplete", "negative", "explicit_user_text_pattern", "incomplete/partial")
    if has_raw:
        add("raw_or_poor", "negative", "explicit_user_text_pattern", "rough/poor/unpolished")
    if has_working:
        add("working_or_accepted", "positive", "explicit_user_text_pattern", "works/fixed/accepted")

    # Reuse classified quality adjectives, which already handle quotation,
    # hypothetical contexts, and negation polarity.
    if quality is None:
        quality = _quality_qualifiers(event, feedback_context=feedback_context)
    for qualifier in quality.get("qualifiers", []) or []:
        dimensions.append({
            "quality": f"adjective:{qualifier.get('quality')}",
            "polarity": qualifier.get("polarity"),
            "target": qualifier.get("subject_scope") or "unspecified",
            "basis": "explicit_user_quality_wording",
            "source_term": qualifier.get("surface_form"),
            "context": qualifier.get("context"),
            "negated": qualifier.get("negated"),
            "subject_scope_omitted": qualifier.get("subject_scope_omitted"),
            "source_reported": True,
            "causal_attribution": "not_established",
        })

    if "rejection" in types and not any(d["quality"] == "rejected" for d in dimensions):
        add("rejected", "negative", "reaction_label", "rejection")
    if "acceptance_report" in types and not any(
        d["quality"] == "working_or_accepted" for d in dimensions
    ):
        add("working_or_accepted", "positive", "reaction_label", "acceptance_report")

    polarities = {d["polarity"] for d in dimensions if d["polarity"] in {"positive", "negative"}}
    if not dimensions:
        state = "none_observed"
    elif {"positive", "negative"} <= polarities:
        state = "mixed"
    else:
        state = "available"
    return {
        "state": state,
        "dimensions": dimensions[:8],
        "dimension_count": len(dimensions),
        "truncated": len(dimensions) > 8,
        "mixed_feedback": {"positive", "negative"} <= polarities,
        "uncertainty": (
            "user wording only; no causal attribution without exact pairing"
        ),
    }


_REACTION_TARGETS: Tuple[str, ...] = (
    "notes", "note", "ocr", "table", "annotation", "sidebar", "export", "import",
    "send", "delivery", "panel", "workspace", "detection", "extraction",
    "toolbar", "menu", "search", "render", "layout", "theme",
)


def _reaction_target(text: str) -> str:
    """Name the behaviour the wording is about, only if the user named it."""
    folded = str(text or "").casefold()
    for target in _REACTION_TARGETS:
        if re.search(rf"\b{re.escape(target)}\b", folded):
            return target
    return "unspecified"


def _subject_transition(
    engine: "SemanticSimilarityEngine",
    current: str,
    previous: Optional[str],
) -> Tuple[str, Optional[float]]:
    """Classify subject continuity between consecutive user turns.

    Similarity is computed over *subject* vocabulary only.  A generic status word
    ("broken", "working") must not make two unrelated subjects look continuous,
    and it must not hide a genuine subject change.  This is a retrieval signal
    that keeps an episode subject-local; it never binds a candidate, ranks a
    locality, or asserts that a request caused a change.  A thread's first user
    turn has no prior subject and is reported as
    ``thread_start_no_prior_subject`` rather than a fabricated continuity.
    """
    if not previous:
        return "thread_start_no_prior_subject", None
    current_subject = _subject_terms(current)
    previous_subject = _subject_terms(previous)
    if not current_subject or not previous_subject:
        return "subject_unavailable_for_comparison", None
    similarity = len(current_subject & previous_subject) / len(
        current_subject | previous_subject
    )
    if similarity < _SUBJECT_SHIFT_THRESHOLD:
        return "subject_shift_within_thread", round(similarity, 4)
    return "same_subject_continuation", round(similarity, 4)


def _subject_terms(text: str) -> set:
    """Subject words only: normalized tokens minus status/state vocabulary."""
    return {token for token in _normalize_tokens(text) if token not in _STATUS_VOCAB}


def _progress_cues(
    event: Dict[str, Any], *, feedback_context: Optional[FeedbackContext] = None,
) -> List[Dict[str, Any]]:
    """Preserve weak user-reported progress wording without implying success.

    Progress cues are deliberately separate from ``_REACTION_RULES``: a user
    saying work is "partially working" is a status report, not an acceptance,
    and it must never be aggregated into an outcome or a locality decision.
    """
    if event.get("role") != "user":
        return []
    text, attribution_state, structured_task_prompt = feedback_context or _feedback_context(event)
    if attribution_state in {"not_user_authored", "embedded_material_unattributed", "technical_description"}:
        return []
    if structured_task_prompt:
        return []
    folded = text.casefold()
    present = _feedback_phrases_present(folded, _PROGRESS_PHRASES)
    hits = [phrase for phrase in _PROGRESS_PHRASES if phrase in present]
    if not hits:
        return []
    return [{
        "type": "progress_report",
        "basis": "explicit_user_text_pattern",
        "matched_phrases": hits[:3],
        "source_reported": True,
        "independent_verification": "not_established",
    }]


def _clauses(text: str) -> List[Tuple[int, int]]:
    """Split into (start, end) clause spans without altering the original text.

    The span includes its trailing delimiter so a clause-final ``?`` remains
    visible to context classification; otherwise a question would be read as an
    asserted statement.
    """
    spans: List[Tuple[int, int]] = []
    start = 0
    for match in _CLAUSE_BREAK.finditer(text):
        spans.append((start, match.end()))
        start = match.end()
    spans.append((start, len(text)))
    return [(a, b) for a, b in spans if text[a:b].strip()]


def _quality_context(tokens: List[str], clause_text: str) -> str:
    """Classify the assertion context of a clause, conservatively."""
    if any(token in _HYPOTHETICAL for token in tokens):
        return "hypothetical_or_uncertain"
    if any(token in _FUTURE for token in tokens) and not any(
        token in _PAST for token in tokens
    ):
        return "forward_looking"
    if any(token in _PAST for token in tokens):
        return "reported_past_state"
    return "asserted_present_state"


def _is_question(text: str, absolute_end: int) -> bool:
    """True when the clause containing this adjective is interrogative.

    The surrounding clause can contain several adjectives ("is it clean or
    stable?"), so the check looks at the text after the adjective rather than at
    the whole clause.
    """
    remainder = text[absolute_end:]
    for delimiter in ("?", ".", ";", "!", "\n"):
        position = remainder.find(delimiter)
        if position != -1:
            return delimiter == "?"
    return False


def _negation_before(tokens: List[str], position: int, window: int = 4) -> Optional[str]:
    """Return the negator that scopes this adjective, if one applies."""
    start = max(0, position - window)
    preceding = " " + " ".join(tokens[start:position]) + " "
    for phrase in _NEGATOR_PHRASES:
        if f" {phrase} " in preceding:
            return phrase
    for token in reversed(tokens[start:position]):
        if token in _NEGATORS:
            return token
        # A degree word does not break negation scope ("not very clean").
        if token in _DEGREE:
            continue
        break
    return None


def _subject_scope(
    tokens: List[str], position: int,
) -> Tuple[Optional[str], Optional[str]]:
    """Capture the bounded noun phrase this adjective describes.

    Returns ``(scope, omission_reason)``.  Only a copula-adjacent adjective is
    attributed to a preceding subject.  An unattached adjective ("clean up the
    file") yields ``None`` rather than a guessed subject, because subject
    attribution must not be invented.

    A bounded phrase that is a pronoun/object fragment ("them darker" from
    "making them darker is broken") is *not* a confident noun phrase, so it is
    omitted with an explicit reason instead of being retained as a hint.  A
    known-bad fragment is worse than no scope: the consumer must fall back to
    reading the cited source message.
    """
    index = position - 1
    while index >= 0 and tokens[index] in _DEGREE:
        index -= 1
    if index < 0 or tokens[index] not in _COPULA:
        return None, "no_copula_attachment"
    cursor = index - 1
    collected: List[str] = []
    while cursor >= 0 and len(collected) < _SUBJECT_MAX_TOKENS:
        token = tokens[cursor]
        if token in _COPULA or token in _NEGATORS:
            break
        # Reporting verbs, modals, clause boundaries and prepositions end the
        # noun phrase.  Without part-of-speech analysis, walking further would
        # span a verb phrase and attribute the adjective to the wrong subject
        # (real data produced "switched to workspace mode the selection").
        if (token in _CLAUSE_BREAK_STOP or token in _SUBJECT_BOUNDARY
                or token in _SUBJECT_STOP):
            break
        # A determiner closes the phrase: everything to its left starts a
        # different noun phrase, so continuing would merge two subjects
        # (real data produced "workspace mode the selection").  The determiner
        # that directly introduces this phrase is retained below.
        if collected and token in _DETERMINERS:
            break
        collected.append(token)
        cursor -= 1
    if not collected:
        # Nothing between the copula and a phrase boundary: report whether a
        # boundary token intervened (e.g. "this will be stable") so the omission
        # reason describes the actual cause.
        if 0 <= cursor < index:
            return None, "subject_phrase_boundary_intervened"
        return None, "no_preceding_content_token"
    # An object pronoun cannot head a noun phrase.  Reject the whole fragment
    # rather than keeping the remaining tokens as a partial hint.
    if any(token in _OBJECT_PRONOUNS for token in collected):
        return None, "pronoun_or_object_fragment"
    # A comparative modifier without a noun anchor ("darker") does not identify
    # a subject either.
    if all(token in _SUBJECT_MODIFIERS for token in collected):
        return None, "modifier_only_no_noun_anchor"
    # Retain the introducing determiner when it sits at the phrase boundary.
    if cursor >= 0 and tokens[cursor] in _DETERMINERS:
        collected.append(tokens[cursor])
    return " ".join(reversed(collected)), None


# A short noun phrase is the safe ceiling for a subject hint.
_SUBJECT_MAX_TOKENS = 4
# Object pronouns cannot head a noun phrase.  A phrase containing one is a
# fragment such as "them darker", not a subject.
_OBJECT_PRONOUNS = frozenset({
    "me", "you", "him", "her", "it", "us", "them", "themselves", "himself",
    "herself", "itself", "yourself", "yourselves", "ourselves", "myself",
    "something", "anything", "everything", "nothing", "one", "ones",
})
# Comparative/degree modifiers alone ("darker", "cleaner") name no subject.
_SUBJECT_MODIFIERS = frozenset({
    "darker", "lighter", "better", "worse", "bigger", "smaller", "faster",
    "slower", "cleaner", "rougher", "harder", "easier", "quicker", "more",
    "less", "much", "many", "few", "fewer",
})
# Determiners start a new noun phrase; encountering one while scanning leftwards
# means the current phrase is complete.
_DETERMINERS = frozenset({
    "the", "a", "an", "this", "that", "these", "those", "my", "your", "our",
    "their", "its", "his", "her", "some", "any", "each", "every", "all", "both",
})
# Prepositions and common verbs that terminate a subject noun phrase.
_SUBJECT_STOP = frozenset({
    "to", "in", "on", "at", "for", "from", "with", "by", "into", "onto",
    "of", "about", "after", "before", "during", "over", "under", "through",
    "switched", "switch", "switches", "making", "made", "make", "makes",
    "moved", "move", "moves", "added", "add", "adds", "changed", "change",
    "changes", "removed", "remove", "removes", "using", "used", "use",
    "when", "once", "since", "against", "between", "without", "within",
})


# Tokens that terminate a subject noun phrase when scanning backwards.
_CLAUSE_BREAK_STOP = frozenset({
    "and", "but", "or", "however", "although", "though", "yet", "whereas",
    "which", "that", "who", "whose", "because", "while", "when", "if",
})
_SUBJECT_BOUNDARY = frozenset({
    "said", "says", "say", "asked", "asks", "wrote", "writes", "reported",
    "reports", "mentioned", "mentions", "thinks", "thought", "claims",
    "claimed", "will", "would", "should", "could", "might", "may", "must",
    "can", "cannot", "now", "still", "also", "then", "just", "really",
})


def _quality_qualifiers(
    event: Dict[str, Any], *, feedback_context: Optional[FeedbackContext] = None,
) -> Dict[str, Any]:
    """Extract bounded, source-backed quality adjectives from user wording.

    A qualifier records that the user *described* the work with a quality word.
    It is not a functional verdict: it establishes no causality, no acceptance,
    no runtime fact and no code locality.  Negation flips polarity, quoted and
    hypothetical wording is preserved but marked ``not_classified``, and an
    adjective without a copula-attached subject carries no subject scope.
    """
    if event.get("role") != "user":
        return {
            "state": "not_applicable",
            "reason": "quality qualifiers are extracted from user wording only",
            "qualifiers": [],
            "mixed_feedback": False,
        }
    text, attribution_state, structured_task_prompt = feedback_context or _feedback_context(event)
    if attribution_state in {"not_user_authored", "embedded_material_unattributed", "technical_description"}:
        return {
            "state": attribution_state,
            "reason": "technical or embedded content is not attributed as user feedback",
            "qualifiers": [],
            "mixed_feedback": False,
        }
    if structured_task_prompt:
        return {
            "state": "instruction_context",
            "reason": "structured user task prompt, not an implementation reaction",
            "qualifiers": [],
            "mixed_feedback": False,
            "uncertainty": (
                "quality wording remains source-cited but is not classified as "
                "feedback about an implementation attempt"
            ),
        }
    if not text.strip():
        return {
            "state": "none_observed",
            "reason": "empty user message",
            "qualifiers": [],
            "mixed_feedback": False,
        }

    qualifiers: List[Dict[str, Any]] = []
    for clause_index, (start, end) in enumerate(_clauses(text)):
        clause = text[start:end]
        tokens = [match.group(0).casefold() for match in _QUALITY_TOKEN.finditer(clause)]
        context = _quality_context(tokens, clause)
        quoted_spans = [(m.start(), m.end()) for m in _QUOTED.finditer(clause)]
        for position, match in enumerate(_QUALITY_TOKEN.finditer(clause)):
            surface = match.group(0).casefold()
            entry = _QUALITY_SURFACE.get(surface)
            if entry is None:
                continue
            canonical, polarity = entry
            negator = _negation_before(tokens, position)
            absolute_start = start + match.start()
            absolute_end = start + match.end()
            in_quote = any(a <= match.start() < b for a, b in quoted_spans)
            effective_context = "quoted_text" if in_quote else (
                "hypothetical_or_uncertain"
                if _is_question(text, absolute_end) else context
            )
            if negator:
                polarity = "positive" if polarity == "negative" else "negative"
            classified = effective_context in {"asserted_present_state", "reported_past_state"}
            subject_scope, subject_omitted = _subject_scope(tokens, position)
            qualifier = {
                "quality": canonical,
                "polarity": polarity if classified else "unclassified",
                "surface_form": match.group(0),
                "negated": bool(negator),
                "negation_marker": negator,
                "context": effective_context,
                "clause_index": clause_index,
                "text_span": {"start": absolute_start, "end": absolute_end},
                "basis": "explicit_user_quality_wording",
                "source_reported": True,
                "independent_verification": "not_established",
                "establishes_causality": False,
                "establishes_acceptance": False,
                "establishes_runtime_fact": False,
                "establishes_locality": False,
            }
            if subject_scope:
                qualifier["subject_scope"] = subject_scope
            else:
                # Omission is recorded, not hidden: a consumer must read the
                # cited source message rather than trust a guessed subject.
                qualifier["subject_scope_omitted"] = subject_omitted
            qualifiers.append(qualifier)

    qualifiers = qualifiers[:_MAX_QUALIFIERS_PER_EVENT]
    polarities = {
        item["polarity"] for item in qualifiers
        if item["polarity"] in {"positive", "negative"}
    }
    return {
        "state": "available" if qualifiers else "none_observed",
        "reason": (
            "explicit user quality wording" if qualifiers
            else "no quality adjective in user wording"
        ),
        "qualifiers": qualifiers,
        "mixed_feedback": {"positive", "negative"} <= polarities,
        "uncertainty": (
            "adjective wording only; not a verified functional outcome"
        ),
    }


def _episode_quality_summary(episode_events: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Roll up per-event quality qualifiers into one bounded episode view.

    Event pointers are retained so the consumer can drill down to the exact
    source message.  The summary never promotes a qualitative description into
    an outcome, and mixed positive/negative wording is reported as mixed rather
    than resolved.
    """
    collected: List[Dict[str, Any]] = []
    total = 0
    for event in episode_events:
        if not isinstance(event, dict):
            continue
        block = event.get("quality_qualifiers")
        if not isinstance(block, dict):
            continue
        event_qualifiers = [
            item for item in block.get("qualifiers", []) or []
            if isinstance(item, dict)
        ]
        total += len(event_qualifiers)
        for item in event_qualifiers:
            collected.append({**item, "source_pointer": event.get("source_pointer")})
    collected = collected[:_MAX_QUALIFIERS_PER_EPISODE]

    polarities = {
        item.get("polarity") for item in collected
        if item.get("polarity") in {"positive", "negative"}
    }
    unclassified = [item for item in collected if item.get("polarity") == "unclassified"]
    if not collected:
        state, reason = "none_observed", "no quality adjective in episode wording"
    elif unclassified and len(unclassified) == len(collected):
        state = "unclassified_only"
        reason = "quality wording appears only in quoted or hypothetical context"
    else:
        state, reason = "available", "explicit user quality wording"
    if {"positive", "negative"} <= polarities:
        reason = "mixed positive and negative quality wording; no precedence inferred"

    return {
        "state": state,
        "reason": reason,
        "qualifiers": collected,
        "qualifier_count": len(collected),
        "truncated": total > len(collected),
        "polarity_counts": {
            polarity: sum(1 for item in collected if item.get("polarity") == polarity)
            for polarity in ("positive", "negative", "unclassified")
        },
        "mixed_feedback": {"positive", "negative"} <= polarities,
        "uncertainty": "adjective wording only; not a verified functional outcome",
        "establishes_causality": False,
        "establishes_acceptance": False,
        "establishes_runtime_fact": False,
        "establishes_locality": False,
    }


def _pointer(thread_id: str, event: Dict[str, Any]) -> Dict[str, Any]:
    pointer = {
        "artifact": ".pecs/continuity/conversation_history_index.json",
        "thread_id": thread_id,
        "turn_id": str(event.get("turn_id") or ""),
        "message_id": str(event.get("message_id") or ""),
        "event_id": str(event.get("event_id") or "") or None,
        "text_sha256": str(event.get("sha256") or "") or None,
        "thread_coverage": (
            "complete" if event.get("thread_complete") is True else
            "partial" if event.get("thread_complete") is False else "unknown"
        ),
    }
    if event.get("text_truncated") is True:
        pointer["text_truncated"] = True
        pointer["text_hash_scope"] = "retrieved_text"
    if event.get("source_text_sha256"):
        pointer["text_hash_scope"] = "source_text"
        pointer["source_text_sha256"] = str(event["source_text_sha256"])
    return pointer


def _thread_coverage(rows: List[Tuple[str, str, int, Dict[str, Any], str]]) -> str:
    flags = [row[3].get("thread_complete") for row in rows]
    if flags and all(flag is True for flag in flags):
        return "complete"
    if flags and all(flag is False for flag in flags):
        return "partial"
    return "partial_or_unknown"


def _episode_event(
    thread_id: str,
    row: Tuple[str, str, int, Dict[str, Any], str],
    include_reaction_signals: bool = True,
    feedback_context: Optional[FeedbackContext] = None,
    feedback_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    event = row[3]
    correlation = event.get("correlation")
    if not isinstance(correlation, dict):
        correlation = {}
    source_hashes = correlation.get("source_hashes")
    if not isinstance(source_hashes, dict):
        source_hashes = {}
    object_ids = list(correlation.get("object_ids", []))[:8]
    return {
        "role": event.get("role"),
        "timestamp": event.get("ts"),
        "source_pointer": _pointer(thread_id, event),
        "reaction_signals": (
            feedback_data["reaction_signals"]
            if feedback_data is not None and include_reaction_signals else
            _reaction_signals(event, feedback_context=feedback_context)
            if include_reaction_signals else []
        ),
        "progress_cues": (
            feedback_data["progress_cues"] if feedback_data is not None else
            _progress_cues(event, feedback_context=feedback_context)
        ),
        "quality_qualifiers": (
            _quality_qualifiers(event, feedback_context=feedback_context)
        ),
        "source_object_ids": object_ids,
        "source_hashes": {
            str(object_id): str(source_hashes[str(object_id)])
            for object_id in object_ids
            if str(object_id) in source_hashes
            and isinstance(source_hashes[str(object_id)], str)
            and source_hashes[str(object_id)]
        },
    }


def _candidate_binding(episode_events: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "state": (
            "exact_object_ids_present"
            if any(event["source_object_ids"] for event in episode_events)
            else "unbound"
        ),
        "revision_state": (
            "exact_source_hash_present"
            if any(event["source_hashes"] for event in episode_events)
            else "unavailable"
        ),
        "object_ids": sorted({
            str(object_id) for event in episode_events
            for object_id in event["source_object_ids"]
        })[:8],
        "object_revisions": sorted({
            (object_id, source_hash)
            for event in episode_events
            for object_id, source_hash in event["source_hashes"].items()
        }),
        "semantic_similarity_is_not_locality_attribution": True,
    }


def _event_text(event: Dict[str, Any], title: str) -> str:
    # Thread titles often stay unchanged for hundreds of turns.  Excluding
    # them from the pair vector prevents a shared title from creating fake
    # semantic similarity between distant subjects inside that thread.
    return str(event.get("text") or "").strip()


def _episode_id(thread_id: str, event_ids: Iterable[str]) -> str:
    material = "\0".join([thread_id, *sorted(str(item) for item in event_ids)])
    return "conv-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def build_conversation_episodes(
    index: Dict[str, Any],
    query: str = "",
    limit: Optional[int] = _MAX_EPISODES,
    min_similarity: float = _PAIR_THRESHOLD,
) -> Dict[str, Any]:
    """Build compact likely exchange episodes; never claim causal truth.

    Pairing uses same-thread turns, explicit reply links, adjacency and semantic
    similarity. Reported user reactions remain quotations-by-pointer, not facts.
    """
    if limit is not None and (
        not isinstance(limit, int) or isinstance(limit, bool) or limit < 1
    ):
        raise ValueError("limit must be a positive integer or None")
    threads = index.get("threads", {}) if isinstance(index, dict) else {}
    if not isinstance(threads, dict):
        threads = {}
    query = str(query or "")
    engine = SemanticSimilarityEngine()
    typed_evidence_by_turn: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for evidence in (index.get("evidence_events", []) if isinstance(index, dict) else []) or []:
        if not isinstance(evidence, dict):
            continue
        pairing = evidence.get("exact_pairing")
        pairing = pairing if isinstance(pairing, dict) else {}
        turn_id = str(evidence.get("turn_id") or "")
        if (pairing.get("state") == "exact_content_match"
                and pairing.get("basis") == "exact_prompt_completion_content_hash"
                and turn_id):
            typed_evidence_by_turn[turn_id].append(evidence)
    texts: List[str] = []
    event_rows: List[Tuple[str, str, int, Dict[str, Any], str]] = []
    for thread_id, thread in threads.items():
        if not isinstance(thread, dict):
            continue
        title = str(thread.get("title") or "")
        for position, event in enumerate(thread.get("events", []) or []):
            if not isinstance(event, dict) or event.get("role") not in {"user", "assistant"}:
                continue
            text = _event_text(event, title)
            texts.append(text)
            event_rows.append((str(thread_id), title, position, event, text))
    if query:
        texts.append(query)
    engine.fit(texts)
    query_text = query

    by_thread: Dict[str, List[Tuple[str, str, int, Dict[str, Any], str]]] = defaultdict(list)
    for row in event_rows:
        by_thread[row[0]].append(row)

    feedback_contexts: Dict[int, FeedbackContext] = {}
    feedback_classifications: Dict[int, Dict[str, Any]] = {}

    def feedback_context_for(event: Dict[str, Any]) -> FeedbackContext:
        key = id(event)
        if key not in feedback_contexts:
            feedback_contexts[key] = _feedback_context(event)
        return feedback_contexts[key]

    def feedback_data_for(event: Dict[str, Any]) -> Dict[str, Any]:
        key = id(event)
        cached = feedback_classifications.get(key)
        if cached is None:
            context = feedback_context_for(event)
            cached = {
                "reaction_signals": _reaction_signals(
                    event, feedback_context=context,
                ),
                "progress_cues": _progress_cues(
                    event, feedback_context=context,
                ),
            }
            feedback_classifications[key] = cached
        return deepcopy(cached)

    proposed: List[Dict[str, Any]] = []
    for thread_id, rows in by_thread.items():
        # Index order is already source timestamp/turn/message order.
        assistant_rows_by_turn: Dict[str, List[Tuple[str, str, int, Dict[str, Any], str]]] = defaultdict(list)
        previous_user_by_index: List[Optional[Tuple[str, str, int, Dict[str, Any], str]]] = []
        previous_user_row: Optional[Tuple[str, str, int, Dict[str, Any], str]] = None
        for row in rows:
            previous_user_by_index.append(previous_user_row)
            role = row[3].get("role")
            if role == "user":
                previous_user_row = row
            elif role == "assistant":
                assistant_turn_id = str(row[3].get("turn_id") or "")
                if assistant_turn_id:
                    assistant_rows_by_turn[assistant_turn_id].append(row)

        for user_i, user_row in enumerate(rows):
            if user_row[3].get("role") != "user":
                continue
            user_event = user_row[3]
            turn_id = str(user_event.get("turn_id") or "")
            same_turn_assistants = assistant_rows_by_turn.get(turn_id, []) if turn_id else []
            exact_assistant_row = (
                same_turn_assistants[0] if len(same_turn_assistants) == 1 else None
            )
            if exact_assistant_row is not None:
                pair_rows = sorted(
                    [user_row, exact_assistant_row],
                    key=lambda row: (
                        0 if row[3].get("role") == "user" else 1,
                        row[2],
                        str(row[3].get("message_id") or ""),
                    ),
                )
                pair_events = [
                    _episode_event(
                        thread_id, row,
                        feedback_context=feedback_context_for(row[3]),
                        feedback_data=feedback_data_for(row[3]),
                    )
                    for row in pair_rows
                ]
                user_feedback_context = feedback_context_for(user_event)
                user_feedback_data = feedback_data_for(user_event)
                reactions = user_feedback_data["reaction_signals"]
                reported_outcome = next((
                    kind for kind in (
                        "regression_report", "failure_report", "rejection", "acceptance_report",
                        "architectural_constraint", "correction_or_direction",
                    )
                    if any(item["type"] == kind for item in reactions)
                ), "")
                outcome_state = {
                    "regression_report": "user_reported_regression",
                    "failure_report": "user_reported_failure",
                    "rejection": "user_reported_rejection",
                    "acceptance_report": "user_reported_acceptance",
                    "architectural_constraint": "user_stated_architectural_constraint",
                    "correction_or_direction": "user_stated_correction_or_direction",
                }.get(reported_outcome, "association_only")
                previous_user = previous_user_by_index[user_i]
                subject_transition, subject_shift = _subject_transition(
                    engine, user_row[4], previous_user[4] if previous_user else None,
                )
                query_similarity = max(
                    (engine.similarity(query_text, row[4]) for row in pair_rows),
                    default=0.0,
                ) if query_text else 0.0
                pair_similarity = engine.similarity(
                    user_row[4], exact_assistant_row[4],
                )
                pair_ids = [
                    str(row[3].get("message_id") or row[3].get("event_id") or "")
                    for row in pair_rows
                ]
                proposed.append({
                    "episode_id": _episode_id(thread_id, pair_ids),
                    "thread_id": thread_id,
                    "subject": user_row[1],
                    "pairing": {
                        "basis": "explicit_reply_or_same_turn",
                        "semantic_backend": engine.backend,
                        "pair_similarity": round(pair_similarity, 4),
                        "query_similarity": round(query_similarity, 4),
                        "message_gap": abs(user_i - exact_assistant_row[2]),
                        "subject_transition": subject_transition,
                        "subject_similarity_to_prior_user_turn": subject_shift,
                    },
                    "events": pair_events,
                    # Keep imported reactions/outcomes as typed, source-backed
                    # sidecars. They describe the exact prompt+completion pair,
                    # but do not establish which code object changed or why.
                    "typed_evidence_events": typed_evidence_by_turn.get(turn_id, [])[:8],
                    "reaction_signals": reactions,
                    "reaction_attribution": _reaction_attribution(
                        user_event, feedback_context=user_feedback_context,
                    ),
                    "reaction_dimensions": _reaction_dimensions(
                        user_event,
                        reactions,
                        quality=next(
                            item["quality_qualifiers"] for item in pair_events
                            if item.get("role") == "user"
                        ),
                        feedback_context=user_feedback_context,
                    ),
                    "progress_cues": user_feedback_data["progress_cues"],
                    "quality_qualifiers": _episode_quality_summary(pair_events),
                    "causality_assessment": {
                        "state": outcome_state,
                        "reported_outcome": reported_outcome or "none_classified",
                        "basis": "explicit_user_wording" if reported_outcome else "semantic_or_transcript_association",
                        "claim_status": "source_reported_not_independently_verified",
                        "implementation_causality": "not_established",
                        "independent_verification": "not_established",
                    },
                    "candidate_binding": _candidate_binding(pair_events),
                    "thread_coverage": _thread_coverage(pair_rows),
                })
            # The exact user/assistant exchange above is already retained even
            # when the user reports no outcome. The nearby fallback below can
            # only emit an additional episode for reaction/progress messages;
            # skip its semantic neighbor scan when neither cue is present.
            if (
                exact_assistant_row is not None
                and not user_feedback_data["reaction_signals"]
                and not user_feedback_data["progress_cues"]
            ):
                continue
            pair_candidates = []
            start = max(0, user_i - _MAX_PAIR_GAP)
            stop = min(len(rows), user_i + _MAX_PAIR_GAP + 1)
            for other_i in range(start, stop):
                if other_i == user_i:
                    continue
                other = rows[other_i]
                if other[3].get("role") == user_event.get("role"):
                    continue
                if (
                    exact_assistant_row is not None
                    and other[3].get("message_id")
                    == exact_assistant_row[3].get("message_id")
                ):
                    continue
                similarity = engine.similarity(user_row[4], other[4])
                gap = abs(other_i - user_i)
                explicit_reply = (
                    str(user_event.get("reply_to_message_id") or "")
                    == str(other[3].get("message_id") or "")
                    or str(other[3].get("reply_to_message_id") or "")
                    == str(user_event.get("message_id") or "")
                )
                same_turn = bool(
                    user_event.get("turn_id")
                    and user_event.get("turn_id") == other[3].get("turn_id")
                )
                adjacent_context = gap <= 2
                if similarity < min_similarity and not explicit_reply and not same_turn and not adjacent_context:
                    continue
                pair_candidates.append((
                    (1.0 if explicit_reply else 0.0, 1.0 if same_turn else 0.0,
                     similarity, -gap), other, similarity, explicit_reply, same_turn,
                ))
            if not pair_candidates:
                continue
            pair_candidates.sort(key=lambda item: item[0], reverse=True)
            # Retain one likely assistant/user pair per user reaction; messages
            # can still appear in multiple episode candidates before deduping.
            _, paired, similarity, explicit_reply, same_turn = pair_candidates[0]
            ordered = sorted([user_row, paired], key=lambda row: (row[2], str(row[3].get("message_id") or "")))
            user_feedback_context = feedback_context_for(user_event)
            user_feedback_data = feedback_data_for(user_event)
            reactions = user_feedback_data["reaction_signals"]
            if not reactions and not user_feedback_data["progress_cues"]:
                continue
            combined = ordered
            # Add one adjacent correction/response message as a pointer when it
            # is same-thread and shares the pair's subject; keep its role clear.
            for _, title, pos, event, text in rows[max(0, user_i - 1):min(len(rows), user_i + 3)]:
                if event.get("role") == "assistant" and all(
                    event.get("message_id") != present[3].get("message_id") for present in combined
                ) and engine.similarity(user_row[4], text) >= min_similarity:
                    combined.append((thread_id, title, pos, event, text))
            unique: Dict[str, Tuple[str, str, int, Dict[str, Any], str]] = {}
            for row in combined:
                unique[str(row[3].get("message_id") or row[3].get("event_id") or row[2])] = row
            combined = sorted(unique.values(), key=lambda row: (row[2], str(row[3].get("message_id") or "")))
            query_similarity = max(
                (engine.similarity(query_text, row[4]) for row in combined), default=0.0,
            ) if query_text else 0.0
            # Subject continuity: compare this user turn with the previous user
            # turn in the same thread.  Thread titles stay unchanged for hundreds
            # of turns, so the title alone cannot show that the subject changed.
            previous_user = previous_user_by_index[user_i]
            subject_transition, subject_shift = _subject_transition(
                engine, user_row[4], previous_user[4] if previous_user else None,
            )
            progress_cues = user_feedback_data["progress_cues"]
            episode_events = [
                _episode_event(
                    thread_id, row,
                    feedback_context=feedback_context_for(row[3]),
                    feedback_data=feedback_data_for(row[3]),
                )
                for row in combined[:_MAX_EPISODE_EVENTS]
            ]
            event_ids = [str(row[3].get("message_id") or row[3].get("event_id") or "") for row in combined]
            reported_outcome = next((
                kind for kind in (
                    "regression_report", "failure_report", "rejection", "acceptance_report",
                    "architectural_constraint", "correction_or_direction",
                )
                if any(item["type"] == kind for item in reactions)
            ), "")
            outcome_state = {
                "regression_report": "user_reported_regression",
                "failure_report": "user_reported_failure",
                "rejection": "user_reported_rejection",
                "acceptance_report": "user_reported_acceptance",
                "architectural_constraint": "user_stated_architectural_constraint",
                "correction_or_direction": "user_stated_correction_or_direction",
            }.get(reported_outcome, "association_only")
            proposed.append({
                "episode_id": _episode_id(thread_id, event_ids),
                "thread_id": thread_id,
                "subject": user_row[1],
                "pairing": {
                    "basis": (
                    "explicit_reply_or_same_turn"
                        if explicit_reply or same_turn else
                        "same_thread_semantic_similarity_and_proximity"
                        if similarity >= min_similarity else "adjacent_transcript_context_only"
                    ),
                    "semantic_backend": engine.backend,
                    "pair_similarity": round(similarity, 4),
                    "query_similarity": round(query_similarity, 4),
                    "message_gap": abs(user_i - paired[2]),
                    "subject_transition": subject_transition,
                    "subject_similarity_to_prior_user_turn": subject_shift,
                },
                "events": episode_events,
                "reaction_signals": reactions,
                "reaction_attribution": _reaction_attribution(
                    user_event, feedback_context=user_feedback_context,
                ),
                "reaction_dimensions": _reaction_dimensions(
                    user_event,
                    reactions,
                    quality=next(
                        item["quality_qualifiers"] for item in episode_events
                        if item.get("role") == "user"
                    ),
                    feedback_context=user_feedback_context,
                ),
                "progress_cues": progress_cues,
                "quality_qualifiers": _episode_quality_summary(episode_events),
                "causality_assessment": {
                    "state": outcome_state,
                    "reported_outcome": reported_outcome or "none_classified",
                    "basis": "explicit_user_wording" if reported_outcome else "semantic_or_transcript_association",
                    "claim_status": "source_reported_not_independently_verified",
                    "implementation_causality": "not_established",
                    "independent_verification": "not_established",
                },
                "candidate_binding": _candidate_binding(episode_events),
                "thread_coverage": _thread_coverage(combined),
            })

    # Collapse repeated discoveries for the same exact episode and prefer a
    # query-relevant, explicit-reply, higher-similarity report.
    deduped: Dict[str, Dict[str, Any]] = {}
    for episode in proposed:
        key = episode["episode_id"]
        previous = deduped.get(key)
        rank = (
            episode["pairing"]["query_similarity"],
            episode["pairing"]["pair_similarity"],
            episode["causality_assessment"]["state"] == "user_reported_regression",
        )
        if previous is None or rank > (
            previous["pairing"]["query_similarity"],
            previous["pairing"]["pair_similarity"],
            previous["causality_assessment"]["state"] == "user_reported_regression",
        ):
            deduped[key] = episode
    ordered = sorted(
        deduped.values(),
        key=lambda item: (
            item["pairing"]["query_similarity"],
            item["pairing"]["pair_similarity"],
            item["causality_assessment"]["state"] == "user_reported_regression",
            item["thread_id"], item["episode_id"],
        ), reverse=True,
    )
    return {
        "schema": "pecs.conversation_episodes.v1",
        "source_state": "ingested" if threads else "no_conversations_ingested",
        "thread_count": len(threads),
        "message_count": int(index.get("message_count", 0)) if isinstance(index, dict) else 0,
        "episode_candidate_count": len(ordered),
        "episodes_truncated": limit is not None and len(ordered) > limit,
        "episodes": ordered if limit is None else ordered[:limit],
        "semantic_backend": engine.backend,
        "causality_policy": "semantic similarity discovers context; it does not establish implementation causality",
    }
