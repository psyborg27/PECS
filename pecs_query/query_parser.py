"""Deterministic query parser for PECS.

Tokenizes a raw prompt into clean search terms by:
- Removing stop words (English + prompt-structure noise)
- Stripping punctuation-only tokens
- Preserving file paths, PECS_ID references, task IDs, quoted identifiers
- Detecting semantic sections from line-oriented structure

This module is the single source of truth for query preprocessing
across all PECS query entry points (explain-query, consult, compare-query).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, List


# ---------------------------------------------------------------------------
# Stop words
# ---------------------------------------------------------------------------

_STOP_WORDS: FrozenSet[str] = frozenset({
    # articles
    "a", "an", "the",
    # pronouns
    "i", "you", "he", "she", "it", "we", "they",
    "me", "him", "her", "us", "them",
    "my", "your", "his", "its", "our", "their",
    "mine", "yours", "hers", "ours", "theirs",
    "myself", "yourself", "himself", "herself", "itself",
    "ourselves", "yourselves", "themselves",
    "this", "that", "these", "those",
    "who", "whom", "which", "what", "whose", "how", "why",
    "someone", "something", "everyone", "everything",
    "anyone", "anything", "nothing", "nobody",
    # prepositions
    "about", "above", "across", "after", "against", "along", "among",
    "around", "at", "before", "behind", "below", "beneath", "beside",
    "between", "beyond", "by", "down", "during", "except", "for",
    "from", "in", "inside", "into", "near", "of", "off", "on",
    "onto", "out", "outside", "over", "past", "through", "throughout",
    "to", "toward", "under", "underneath", "until", "up", "upon",
    "with", "within", "without",
    # conjunctions
    "and", "but", "or", "nor", "for", "yet", "so",
    "because", "since", "although", "though", "while",
    "if", "unless", "once", "when", "where", "whereas",
    "whether", "until", "as",
    # modals / auxiliaries
    "can", "could", "may", "might", "will", "would", "shall", "should",
    "must", "need", "dare", "ought",
    "am", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "having",
    "do", "does", "did", "doing",
    # common verbs
    "get", "got", "gets", "getting",
    "make", "makes", "made", "making",
    "take", "takes", "took", "taking",
    "use", "uses", "used", "using",
    "see", "sees", "saw", "seen",
    "know", "knows", "knew", "known",
    "think", "thinks", "thought",
    "want", "wants", "wanted",
    "give", "gives", "gave", "given",
    "find", "finds", "found", "finding",
    "tell", "tells", "told",
    "ask", "asks", "asked",
    "work", "works", "worked", "working",
    "call", "calls", "called", "calling",
    "try", "tries", "tried", "trying",
    "let", "lets",
    "begin", "begins", "began", "begun",
    "keep", "keeps", "kept",
    "put", "puts",
    "set", "sets",
    "run", "runs", "ran",
    "go", "goes", "went", "gone", "going",
    "come", "comes", "came", "coming",
    "look", "looks", "looked", "looking",
    "show", "shows", "showed", "shown",
    "help", "helps", "helped",
    "start", "starts", "started",
    "stop", "stops", "stopped",
    "seem", "seems", "seemed",
    "say", "says", "said",
    "write", "writes", "wrote", "written",
    "add", "adds", "added",
    "change", "changes", "changed", "changing",
    "update", "updates", "updated",
    "remove", "removes", "removed",
    "check", "checks", "checked",
    # common adverbs
    "very", "really", "quite", "almost", "just", "only",
    "also", "too", "still", "already", "yet",
    "even", "then", "now", "here", "there",
    "always", "never", "often", "sometimes", "usually",
    "well", "so", "much", "more", "most", "less",
    "again", "ever", "once", "twice",
    "rather", "enough", "thus", "hence",
    "anyway", "somehow", "however", "therefore",
    "otherwise", "nonetheless", "nevertheless",
    "indeed", "instead", "perhaps", "maybe",
    # prompt-structure noise (also used as section markers)
    "mandatory", "read", "objective", "task", "id",
    "deliverables", "deliverable",
    "constraints", "constraint",
    "investigation", "investigate",
    "files",
    "requested",
    "architecture", "documents", "documentation",
    "return", "returns",
    "context", "additional",
    "background", "overview", "summary",
    "details", "detail", "description",
    "note", "notes",
    "example", "examples",
    "usage",
    "steps", "step",
    "status",
    "result", "results",
    "expected", "actual", "behavior",
    "reproduction", "reproduce",
    "acceptance", "criteria",
    "prerequisites", "prerequisite",
    "instructions",
    "questions", "question",
    "audit",
    # generic technical noise (overly broad)
    "method", "function", "class", "module",
    "file", "folder", "directory", "path",
    "route", "endpoint", "handler",
    "provider", "service", "manager", "factory", "builder",
    "config", "configuration",
    "setting", "settings",
    "property", "properties",
    "attribute", "attributes",
    "parameter", "parameters", "argument", "arguments",
    "variable", "constant",
    "value", "values",
    "type", "types",
    "data", "info", "information",
    "utils", "utility", "helper",
    "common", "shared", "base", "core", "main", "root",
    "default", "general", "standard", "normal",
    "simple", "complex", "advanced",
    # code keywords (useless as search terms)
    "def", "self", "cls", "super",
    "yield", "raise", "assert", "pass", "break", "continue",
    "true", "false", "none",
    "not", "and", "or", "in", "is",
    "if", "else", "elif",
    "for", "while",
    "try", "except", "finally",
    "with", "async", "await", "lambda",
    "global", "nonlocal", "del", "print",
    # boilerplate
    "please", "kindly",
    "thank", "thanks", "regards",
    "sincerely", "best", "cheers",
    "hello", "hi", "hey", "dear",
    "sure", "yes", "no", "ok", "okay", "well",
    # version / quantity
    "one", "two", "three", "four", "five",
    "six", "seven", "eight", "nine", "ten",
    "first", "second", "third",
    "last", "next", "previous",
    "few", "many", "several", "multiple",
    "all", "every", "each", "both",
    "some", "any",
    # length / scale
    "big", "small", "large", "tiny", "huge",
    "short", "long", "high", "low",
    "fast", "slow",
    "full", "partial",
    "new", "old",
    # relative / ordinal
    "top", "bottom", "left", "right",
    "front", "back", "side",
    "inner", "outer",
    "above", "below",
    "previous", "following",
    "current", "existing",
    # time
    "now", "today", "yesterday", "tomorrow",
    "recent", "recently",
    "early", "earlier", "late", "later",
    # prompt meta
    "action", "item", "items",
    "part", "parts",
    "section", "sections", "subsection",
    "list", "lists",
    "bullet", "point", "points",
    "key", "keys",
    "rule", "rules",
    "policy", "policies",
    "todo", "fixme", "xxx", "hack",
    "bug", "fix", "issue", "ticket",
    "story", "epic",
})

# Function actions are useful for code locality even when they are common
# English verbs. Normalize verb inflections and direct action nominalizations;
# do not infer broader synonyms or outcomes.
_ACTION_TERM_CANONICAL: Dict[str, str] = {
    "add": "add", "adds": "add", "added": "add", "adding": "add",
    "create": "create", "creates": "create", "created": "create", "creating": "create",
    "complete": "complete", "completes": "complete", "completed": "complete", "completing": "complete",
    "remove": "remove", "removes": "remove", "removed": "remove", "removing": "remove",
    "delete": "delete", "deletes": "delete", "deleted": "delete", "deleting": "delete",
    "update": "update", "updates": "update", "updated": "update", "updating": "update",
    "restore": "restore", "restores": "restore", "restored": "restore", "restoring": "restore",
    "fix": "fix", "fixes": "fix", "fixed": "fix", "fixing": "fix",
    "correct": "correct", "corrects": "correct", "corrected": "correct", "correcting": "correct",
    "correction": "correct", "corrections": "correct",
    "repair": "repair", "repairs": "repair", "repaired": "repair", "repairing": "repair",
    "revise": "revise", "revises": "revise", "revised": "revise", "revising": "revise",
    "revision": "revise", "revisions": "revise",
    "accept": "accept", "accepts": "accept", "accepted": "accept", "accepting": "accept",
    "reject": "reject", "rejects": "reject", "rejected": "reject", "rejecting": "reject",
    "break": "break", "breaks": "break", "broke": "break", "broken": "break", "breaking": "break",
    "implement": "implement", "implements": "implement", "implemented": "implement", "implementing": "implement",
    "enable": "enable", "enables": "enable", "enabled": "enable", "enabling": "enable",
    "disable": "disable", "disables": "disable", "disabled": "disable", "disabling": "disable",
    "scan": "scan", "scans": "scan", "scanned": "scan", "scanning": "scan",
    "select": "select", "selects": "select", "selected": "select", "selecting": "select",
    "paste": "paste", "pastes": "paste", "pasted": "paste", "pasting": "paste",
    "insert": "insert", "inserts": "insert", "inserted": "insert", "inserting": "insert",
    "insertion": "insert", "insertions": "insert",
    "extract": "extract", "extracts": "extract", "extracted": "extract", "extracting": "extract",
    "normalize": "normalize", "normalizes": "normalize", "normalized": "normalize", "normalizing": "normalize",
    "validate": "validate", "validates": "validate", "validated": "validate", "validating": "validate",
    "validation": "validate", "validations": "validate", "validator": "validate", "validators": "validate",
    "sanitize": "sanitize", "sanitizes": "sanitize", "sanitized": "sanitize", "sanitizing": "sanitize",
    "sanitization": "sanitize", "sanitizations": "sanitize", "sanitizer": "sanitize", "sanitizers": "sanitize",
    "enqueue": "enqueue", "enqueues": "enqueue", "enqueued": "enqueue", "enqueuing": "enqueue",
}

_SELECTED_OBJECT_MODIFIER = re.compile(
    r"\bselected\s+(?!a\b|an\b|the\b|to\b|by\b|from\b|via\b|into\b)"
    r"[A-Za-z][A-Za-z0-9_-]*\b",
    re.IGNORECASE,
)
_SELECTED_AFTER_DETERMINER = re.compile(
    r"\b(?:a|an|the|this|that|these|those|my|your|our|their)\s+"
    r"selected\s+[A-Za-z][A-Za-z0-9_-]*\b",
    re.IGNORECASE,
)


_SCOPE_CONTEXT = re.compile(
    r"\b(?:in|within|under|across|from)\s+"
    r"(?:(?:the|this|that|my|our|their|current)\s+)*"
    r"([A-Za-z][A-Za-z0-9_-]*)\s+"
    r"(module|package|directory|folder|workspace|repository|repo)\b",
    re.IGNORECASE,
)
_WORKSPACE_CONTEXT = re.compile(
    r"\b(?:in|within|under|across|from)\s+"
    r"(?:(?:the|this|that|my|our|their|current)\s+)*"
    r"(workspace|repository|repo)\b",
    re.IGNORECASE,
)
_QUALIFIED_WORKSPACE_CONTEXT = re.compile(
    r"\b(?P<modifier>live|main|primary|secondary|active|test|beta|"
    r"production|development)\s+(?P<scope>workspace|branch|copy|build|version)\b",
    re.IGNORECASE,
)
_PLATFORM_CONTEXT = re.compile(
    r"\b(?:on|for|under|within)\s+(?P<platform>windows|mac(?:os)?|linux)\b",
    re.IGNORECASE,
)
_SOURCE_LOOKUP_CONTEXT = re.compile(
    r"\b(?:source|files?|implementation|code)\s+(?:for|of|behind)\b",
    re.IGNORECASE,
)
_COMPONENT_OWNERSHIP_LOOKUP = re.compile(
    r"\b(?:where|which|what)\b.{0,120}\b"
    r"(?:implemented|defined|located|handled|owned|lives|resides)\b"
    r"|\b(?:find|locate|show|identify|trace)\b.{0,60}\b"
    r"(?:implementation|source|definition|owner|module|component)\b"
    r"(?:.{0,80}\b(?:for|of|behind)\b)?",
    re.IGNORECASE,
)
_NEGATIVE_EXISTENCE = re.compile(
    r"\b(?P<subject>[A-Za-z][A-Za-z0-9_-]*(?:\s+[A-Za-z][A-Za-z0-9_-]*)*)\s+"
    r"(?:that\s+|which\s+)?(?:does\s+not|doesn't|do\s+not|don't|"
    r"did\s+not|didn't|never)\s+exist\b",
    re.IGNORECASE,
)
_NEGATIVE_EXISTENCE_CLAUSE = re.compile(
    r"\b(?:does\s+not|doesn't|do\s+not|don't|did\s+not|didn't|never)\s+exist"
    r"(?:\s+[A-Za-z][A-Za-z0-9_-]*)?",
    re.IGNORECASE,
)


def query_requests_component_ownership(query: str) -> bool:
    """Identify source-location questions, distinct from requests to build code."""
    return bool(_COMPONENT_OWNERSHIP_LOOKUP.search(str(query or "")))


def query_term_roles(query_terms: List[str], *, raw_query: str = "") -> Dict[str, object]:
    """Separate functional anchors from scope and source-lookup context.

    Stop words and task-structure terms are excluded from concepts. The helper
    does not globally discard generic words or infer synonyms/outcomes. It
    labels context only when the original query places a term in a scope or
    source-lookup phrase. Action canonicalization is limited to recognized
    inflections; implementation wording in a source-location question is
    treated as lookup intent rather than an application action.
    """
    normalized = {
        str(term or "").strip().casefold()
        for term in query_terms
        if str(term or "").strip()
    }
    actions = {
        _ACTION_TERM_CANONICAL[term]
        for term in normalized
        if term in _ACTION_TERM_CANONICAL
    }
    if "correct" in actions and raw_query:
        # A branch-neutrality instruction uses "correct" as an adjective.
        action_text = re.sub(
            r"\bdo not choose which (?:branch|path|implementation) is correct\b",
            "", raw_query, flags=re.IGNORECASE,
        )
        if action_text != raw_query and not any(
            _ACTION_TERM_CANONICAL.get(word) == "correct"
            for word in re.findall(r"[a-z]+", action_text.casefold())
        ):
            actions.discard("correct")
    # Treat "map" as a functional action only when the query explicitly
    # describes printed-to-physical page mapping. In unrelated contexts it
    # remains an ordinary lexical concept.
    page_mapping_context = bool(
        raw_query
        and re.search(r"\bmap(?:s|ped|ping)?\b", raw_query, re.IGNORECASE)
        and re.search(r"\bprinted\b", raw_query, re.IGNORECASE)
        and re.search(r"\bphysical\b", raw_query, re.IGNORECASE)
        and re.search(r"\bpages?\b", raw_query, re.IGNORECASE)
    )
    if page_mapping_context:
        actions.add("map")
    if (
        "select" in actions
        and raw_query
        and not re.search(r"\bselect(?:s|ing)?\b", raw_query, re.IGNORECASE)
        and (
            bool(_SELECTED_AFTER_DETERMINER.search(raw_query))
            or (
                bool(actions - {"select"})
                and bool(_SELECTED_OBJECT_MODIFIER.search(raw_query))
            )
        )
    ):
        # In phrases such as "paste a selected annotation", selected describes
        # the input object; it is not a second requested action. Keep the
        # genuine past-tense verb form ("we selected an annotation") because
        # it is followed by an article and does not match the modifier pattern.
        actions.discard("select")
        normalized.discard("select")
    ownership_lookup = query_requests_component_ownership(raw_query)
    ownership_intent_terms = set()
    if ownership_lookup:
        actions.discard("implement")
        ownership_intent_terms = normalized.intersection({
            "implement", "implemented", "implementation",
        })
    concepts = normalized - _STOP_WORDS - actions - ownership_intent_terms
    contextual_terms = set(ownership_intent_terms)
    negated_subject_terms = set()
    negative_existence = False
    if raw_query:
        context_patterns = (_SCOPE_CONTEXT, _WORKSPACE_CONTEXT, _SOURCE_LOOKUP_CONTEXT)
        for pattern in context_patterns:
            for match in pattern.finditer(raw_query):
                contextual_terms.update(
                    part.casefold()
                    for part in re.findall(r"[A-Za-z][A-Za-z0-9_-]*", match.group(0))
                )
        for pattern in (_QUALIFIED_WORKSPACE_CONTEXT, _PLATFORM_CONTEXT):
            for match in pattern.finditer(raw_query):
                contextual_terms.update(
                    part.casefold()
                    for part in re.findall(r"[A-Za-z][A-Za-z0-9_-]*", match.group(0))
                )
        # QueryParser canonicalizes "note" to "notes".
        if "note" in contextual_terms:
            contextual_terms.add("notes")
        negative_match = _NEGATIVE_EXISTENCE.search(raw_query)
        if negative_match:
            negative_existence = True
            negated_subject_terms.update(
                part.casefold()
                for part in re.findall(r"[A-Za-z][A-Za-z0-9_-]*", negative_match.group("subject"))
            )
            clause_match = _NEGATIVE_EXISTENCE_CLAUSE.search(raw_query)
            if clause_match:
                contextual_terms.update(
                    part.casefold()
                    for part in re.findall(r"[A-Za-z][A-Za-z0-9_-]*", clause_match.group(0))
                )
    context_terms = normalized.intersection(contextual_terms)
    functional_subjects = concepts - contextual_terms
    negated_subjects = functional_subjects.intersection(negated_subject_terms)
    positive_functional_subjects = functional_subjects - negated_subjects
    return {
        "concepts": sorted(concepts),
        "actions": sorted(actions),
        "context_terms": sorted(context_terms),
        "functional_subjects": sorted(functional_subjects),
        "negative_existence": negative_existence,
        "negated_subjects": sorted(negated_subjects),
        "positive_functional_subjects": sorted(positive_functional_subjects),
        "requires_functional_grounding": bool(actions or positive_functional_subjects),
    }


def query_requests_callable_locality(query: str) -> bool:
    """Return whether the query asks for behavior at callable granularity.

    Explicit function/method wording and recognized action verbs require a
    function or method candidate. A class-only lexical hit cannot satisfy an
    action request such as "add an annotation".
    """
    parsed = QueryParser.parse(str(query or ""))
    terms = {str(term).casefold() for term in parsed.terms if term}
    roles = query_term_roles(parsed.terms, raw_query=query)
    return bool(roles["actions"] or terms.intersection({
        "function", "functions", "method", "methods", "callable", "callables",
    }))

# ---------------------------------------------------------------------------
# Compiled patterns
# ---------------------------------------------------------------------------

# File path: absolute, relative, with known extensions
_RE_FILE_PATH = re.compile(
    r"(?:"
    r"/\S+"                                     # Unix absolute /a/b/c.py
    r"|"
    r"(?:\.\.?/)\S+"                            # Relative ./ ../ path/to/file
    r"|"
    r"\S+\.(?:py|js|ts|rs|go|cpp|h|hpp|java|kt|swift|rb|php|md)"  # known ext
    r")",
    re.IGNORECASE,
)

def query_file_paths(query: str) -> List[str]:
    """Return file paths explicitly written in a query, without trailing punctuation."""
    return [
        _strip_trailing_punctuation(match.group(0).strip())
        for match in _RE_FILE_PATH.finditer(str(query or ""))
    ]

# PECS_ID reference
_RE_PECS_ID = re.compile(r"PECS_ID:[A-Za-z_][A-Za-z0-9_.]*")

# Task / RFC / ADR / ARCH IDs
_RE_TASK_ID = re.compile(
    r"(?:"
    r"[A-Z]+-\d+"                               # TASK-123, PROJ-42
    r"|"
    r"RFC[- ]?\d+"                              # RFC 042, RFC-042
    r"|"
    r"ADR[- ]?\d+"                              # ADR-007
    r"|"
    r"ARCH[- ]?\d+"                             # ARCH-99
    r")",
    re.IGNORECASE,
)

# Quoted identifiers (preserve the content inside quotes)
_RE_QUOTED = re.compile(r"""["']([^"']+)["']""")

# Punctuation-only or mostly-punctuation tokens
_RE_PUNCT_ONLY = re.compile(r"^[^a-zA-Z0-9_]+$")

# ---------------------------------------------------------------------------
# Section detection
# ---------------------------------------------------------------------------

_SECTION_HEADERS: Dict[str, str] = {
    # ChatGPT exports commonly wrap their actual user prompt in a "My request"
    # heading after attachment metadata. Keep that request as the retrieval
    # signal while retaining the complete raw prompt and all other sections.
    "my request": "request",
    "task id": "task_id",
    "task": "task_id",
    "mandatory read": "mandatory_reads",
    "mandatory reads": "mandatory_reads",
    "mandatory": "mandatory_reads",
    "constraints": "constraints",
    "constraint": "constraints",
    "objective": "objective",
    "investigation": "investigation",
    "deliverables": "deliverables",
    "deliverable": "deliverables",
    "files": "files",
    "architecture documents": "architecture_docs",
    "architecture document": "architecture_docs",
    "requested output": "requested_output",
    "background": "background",
    "overview": "overview",
    "summary": "summary",
    "notes": "notes",
    "note": "notes",
    "description": "description",
    "examples": "examples",
    "example": "examples",
    "usage": "usage",
    "steps to reproduce": "reproduction",
    "expected behavior": "expected",
    "actual behavior": "actual",
    "acceptance criteria": "acceptance",
    "acceptance": "acceptance",
    "prerequisites": "prerequisites",
    "prerequisite": "prerequisites",
    "context": "context",
    "additional context": "context",
    "questions": "questions",
    "question": "questions",
    "return": "return_info",
    "audit": "audit",
}


# ---------------------------------------------------------------------------
# Result type
# ---------------------------------------------------------------------------


@dataclass
class QueryParseResult:
    """Result of parsing a raw query into structured search terms."""

    terms: List[str] = field(default_factory=list)
    """Cleaned, deduplicated search terms (lowercased)."""

    sections: Dict[str, List[str]] = field(default_factory=dict)
    """Detected semantic sections: section_name -> list of raw items."""

    semantic_hints: Dict[str, bool] = field(default_factory=dict)
    """Boolean flags indicating what the query contains."""

    raw_query: str = ""
    """The original query string."""

    acronym_compounds: Dict[str, List[str]] = field(default_factory=dict)
    """Whole acronym compounds and their parser-added fragments for retrieval."""

    def to_dict(self) -> Dict[str, object]:
        return {
            "terms": self.terms,
            "sections": self.sections,
            "semantic_hints": self.semantic_hints,
            "term_count": len(self.terms),
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _strip_trailing_punctuation(token: str) -> str:
    """Remove common trailing punctuation from a regular token (not a file path)."""
    return token.rstrip(".,:;!?)]}>\"'·↓↑←→•◦·‣–—")


def _is_junk_token(token: str) -> bool:
    """True if token is only punctuation, digits, and separators (e.g. '1.', '-', '↓', '3.')."""
    return bool(re.match(r"^[\d.,:;!?\-_/()'\"·↓↑←→•◦·‣–—]+$", token))


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


class QueryParser:
    """Deterministic query parser that produces cleaned search terms."""

    MIN_TERM_LENGTH = 2

    @classmethod
    def parse(cls, query: str) -> QueryParseResult:
        """Parse a raw query into structured search terms."""
        result = QueryParseResult(raw_query=query or "")

        if not query or not query.strip():
            return result

        # 1. Detect sections from line-oriented structure
        sections = cls._detect_sections(query)
        # A wrapped chat prompt can contain attachment titles, temporary
        # screenshot paths, and tool boilerplate before its actual request.
        # Those remain available in ``raw_query`` and ``sections`` as evidence,
        # but must not compete equally with the user's request for locality.
        # Prompts without this explicit wrapper retain the legacy whole-prompt
        # behavior.
        request_items = sections.get("request")
        term_source = "\n".join(request_items) if request_items else query
        result.acronym_compounds = cls._acronym_compounds(term_source)

        # 2. Extract preserved patterns (before tokenization of remaining text)
        preserved_terms: List[str] = []

        # File paths
        for match in _RE_FILE_PATH.finditer(term_source):
            preserved_terms.append(match.group(0).strip().lower())

        # PECS_ID references
        for match in _RE_PECS_ID.finditer(term_source):
            preserved_terms.append(match.group(0).lower())

        # Task IDs
        for match in _RE_TASK_ID.finditer(term_source):
            preserved_terms.append(match.group(0).lower().replace(" ", "-"))

        # Quoted identifiers
        for match in _RE_QUOTED.finditer(term_source):
            inner = match.group(1).strip()
            if inner:
                preserved_terms.append(inner.lower())

        # 3. Tokenize remaining text
        tokens = cls._tokenize(term_source)

        # 4. Filter tokens
        clean_terms: List[str] = []
        seen: set = set()

        for token in tokens:
            # Remove trailing punctuation
            token = _strip_trailing_punctuation(token)
            if not token:
                continue
            token = _ACTION_TERM_CANONICAL.get(token, token)
            # Skip punctuation/numbered-only tokens
            if _is_junk_token(token):
                continue
            # Skip punctuation-only tokens
            if _RE_PUNCT_ONLY.match(token):
                continue
            # Skip short tokens
            if len(token) < cls.MIN_TERM_LENGTH:
                continue
            # Skip stop words
            if token in _STOP_WORDS and token not in {
                "note", "notes", "manager", "provider", "service", "factory", "builder",
                "add", "create", "remove", "delete", "update", "restore", "fix",
                "complete", "accept", "reject", "break", "implement", "enable", "disable",
            }:
                continue
            if token not in seen:
                seen.add(token)
                clean_terms.append(token)

        # 5. Add preserved terms (with dedup)
        for term in preserved_terms:
            if term not in seen:
                seen.add(term)
                clean_terms.append(term)

        # 6. Populate result
        result.terms = clean_terms
        result.sections = sections
        result.semantic_hints = {
            "has_file_paths": bool(_RE_FILE_PATH.search(query)),
            "has_pecs_ids": bool(_RE_PECS_ID.search(query)),
            "has_task_ids": bool(_RE_TASK_ID.search(query)),
            "has_quoted_identifiers": bool(_RE_QUOTED.search(query)),
            "has_sections": bool(sections),
        }

        return result

    @classmethod
    def search_terms(cls, query: str) -> List[str]:
        """Return retrieval terms without treating acronym parts as synonyms.

        ``parse`` keeps its expanded terms for source-symbol discovery and
        compatibility. Broad correlation uses this narrower view so a library
        name such as ``OpenCV`` remains one concept instead of ``open`` + ``cv``.
        """
        parsed = cls.parse(query)
        fragments = {
            fragment
            for values in parsed.acronym_compounds.values()
            for fragment in values
        }
        return [term for term in parsed.terms if term not in fragments]

    @classmethod
    def _acronym_compounds(cls, text: str) -> Dict[str, List[str]]:
        compounds: Dict[str, List[str]] = {}
        for raw in str(text or "").split():
            token = _strip_trailing_punctuation(raw.strip())
            if not token:
                continue
            expanded = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", token)
            expanded = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", expanded)
            parts = expanded.split()
            acronym_parts = [
                part.casefold() for part in parts
                if len(part) >= 2 and part.isupper()
            ]
            if acronym_parts:
                compounds[token.casefold()] = [
                    part.casefold() for part in parts
                    if part.casefold() != token.casefold()
                ]
        return compounds

    @classmethod
    def _detect_sections(cls, query: str) -> Dict[str, List[str]]:
        """Parse line-oriented sections from the query.

        Only lines that start with a markdown header prefix (``#``/``##``/``###``)
        are treated as section headers.  Plain content lines that happen to start
        with a section keyword (e.g. "Audit ...") are *not* interpreted as headers.
        """
        sections: Dict[str, List[str]] = {}
        current_section: str | None = None
        current_items: List[str] = []

        for raw_line in query.split("\n"):
            line = raw_line.strip()
            if not line:
                continue

            # Only treat markdown header lines as section boundaries
            if line.startswith("#") or line.startswith("*"):
                stripped = line.strip("*# \t").rstrip(":").strip().lower()

                matched_section = None
                for header_key, section_name in _SECTION_HEADERS.items():
                    if (
                        stripped == header_key
                        or stripped.startswith(header_key + " ")
                        or stripped == header_key + ":"
                    ):
                        matched_section = section_name
                        break

                if matched_section:
                    # Flush previous section
                    if current_section and current_items:
                        sections[current_section] = current_items
                    current_section = matched_section
                    current_items = []
                    # Check if content follows on the same line after header
                    after_header = raw_line.strip()
                    after_header = after_header.strip("*# \t")
                    lower_line = after_header.lower()
                    for header_key in _SECTION_HEADERS:
                        if (
                            lower_line.startswith(header_key)
                            or lower_line.startswith(header_key.rstrip("s"))
                        ):
                            after_header = after_header[len(header_key) :].strip().lstrip(": ").strip()
                            if after_header:
                                current_items.append(after_header)
                            break
                    continue

            # Non-header line — add to current section if inside one
            if current_section:
                current_items.append(line)

        # Flush last section
        if current_section and current_items:
            sections[current_section] = current_items

        return sections

    @classmethod
    def _tokenize(cls, text: str) -> List[str]:
        """Split text into lowercase tokens, preserving and expanding identifiers."""
        tokens: List[str] = []
        for part in text.split():
            stripped = part.strip()
            if not stripped:
                continue
            tokens.append(stripped.lower())
            # The source index tokenizes CamelCase identifiers into words. Keep
            # the original query token for compatibility, and add the same
            # identifier parts so exact names can meet the index directly.
            expanded = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", stripped)
            expanded = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", expanded)
            tokens.extend(token.lower() for token in expanded.split() if token != stripped)
        return tokens
