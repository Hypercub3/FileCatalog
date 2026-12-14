"""Unified search query parser, evaluator, relevance scorer, and field-aware highlighter.

Designed to stay 100% behaviorally identical to the client-side JavaScript engine
embedded in src/filecatalog/export/template.html.
"""

from __future__ import annotations

import html
import unicodedata
from dataclasses import dataclass
from typing import Iterable, Mapping, Optional, Sequence, Union

from filecatalog.config import provider_display_name

# Canonical field names and accepted user-typed aliases
FIELD_ALIASES: dict[str, str] = {
    "path": "path",
    "name": "name",
    "ext": "ext",
    "type": "ext",
    "desc": "desc",
    "description": "desc",
    "note": "note",
    "hash": "hash",
    "sha256": "hash",
    "status": "status",
    "prov": "prov",
    "provenance": "prov",
    "history": "history",
    "source": "source",
}

SEARCH_PLACEHOLDER = 'Search: words, "phrase", OR / |, -exclude, (group), ext:pdf, path:, note:…'

SEARCH_TOOLTIP = (
    "Search syntax (case- & diacritic-insensitive):\n"
    "• Space = AND (any order):  budget 2025\n"
    '• Exact phrase:  "annual report"\n'
    "• Exclude:  -draft  or  -ext:tmp  or  NOT draft\n"
    "• Alternation & grouping:  (invoice OR receipt) 2025  |  pdf | docx\n"
    "• Field prefixes:  path:  name:  ext:  desc:  note:  hash:  status:  prov:  history:  source:\n"
    "• Using status: overrides the Status filter dropdown (e.g. status:missing)"
)


def normalize_text(text: str) -> str:
    """Normalize text for case-insensitive and diacritic-insensitive matching."""
    if not text:
        return ""
    nfd = unicodedata.normalize("NFD", str(text))
    return "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn").lower()


def entry_basename(rel_path: str) -> str:
    s = str(rel_path or "")
    idx = s.rfind("/")
    return s if idx == -1 else s[idx + 1 :]


def entry_dirname(rel_path: str) -> str:
    s = str(rel_path or "")
    idx = s.rfind("/")
    return "" if idx == -1 else s[:idx]


def format_search_provenance(
    description_source: str,
    ai_provider: Optional[str],
    ai_model: Optional[str],
) -> str:
    """Format provenance consistently for search and HTML export."""
    if description_source in ("ai", "reused"):
        prov = provider_display_name(ai_provider) if ai_provider else None
        parts = [p for p in (prov, ai_model) if p]
        tag = " / ".join(parts) if parts else "AI"
        return f"{tag} (reused)" if description_source == "reused" else tag
    return "Metadata only"


def build_history_search_text(revisions: Sequence[object]) -> str:
    """Build compact, parity-aligned revision history search text.

    Includes event_type, observed_rel_path, move_from_path, move_to_path, and
    ai_changes_excerpt. Excludes old superseded notes and descriptions so Desktop
    and offline HTML remain compact and 100% consistent.
    """
    parts: list[str] = []
    seen: set[str] = set()
    for r in revisions:
        for attr in (
            "event_type",
            "observed_rel_path",
            "move_from_path",
            "move_to_path",
            "ai_changes_excerpt",
        ):
            piece = getattr(r, attr, None)
            if piece and piece not in seen:
                seen.add(piece)
                parts.append(str(piece))
    return " ".join(parts)


# --- AST & Parsed Query ---


@dataclass(frozen=True)
class TermNode:
    field: Optional[str]
    raw_value: str
    norm_value: str
    quoted: bool


@dataclass(frozen=True)
class NotNode:
    child: "QueryNode"


@dataclass(frozen=True)
class AndNode:
    children: tuple["QueryNode", ...]


@dataclass(frozen=True)
class OrNode:
    children: tuple["QueryNode", ...]


QueryNode = Union[TermNode, NotNode, AndNode, OrNode]


@dataclass(frozen=True)
class ParsedQuery:
    raw: str
    ast: Optional[QueryNode]
    positive_terms: tuple[TermNode, ...]
    has_status_qualifier: bool

    @property
    def is_empty(self) -> bool:
        return self.ast is None


@dataclass(frozen=True)
class _Token:
    kind: str  # LPAREN, RPAREN, OR, AND, NOT, TERM
    field: Optional[str] = None
    value: str = ""
    quoted: bool = False


def _is_ws(ch: str) -> bool:
    return ch.isspace()


def _tokenize(query: str) -> list[_Token]:
    tokens: list[_Token] = []
    n = len(query)
    i = 0

    def read_quoted(start: int) -> tuple[str, int]:
        # start points at opening '"'
        j = start + 1
        buf: list[str] = []
        while j < n:
            c = query[j]
            if c == "\\" and j + 1 < n and query[j + 1] in ('"', "\\"):
                buf.append(query[j + 1])
                j += 2
                continue
            if c == '"':
                return "".join(buf), j + 1
            buf.append(c)
            j += 1
        # Forgiving: unclosed quote consumes to end of input
        return "".join(buf), j

    while i < n:
        ch = query[i]
        if _is_ws(ch):
            i += 1
            continue
        if ch == "(":
            tokens.append(_Token("LPAREN"))
            i += 1
            continue
        if ch == ")":
            tokens.append(_Token("RPAREN"))
            i += 1
            continue
        if ch == "|":
            tokens.append(_Token("OR"))
            i += 1
            continue
        if ch == "-":
            # Leading negation before term, phrase, field:term, or '('
            if i + 1 < n and not _is_ws(query[i + 1]) and query[i + 1] not in (")", "|"):
                tokens.append(_Token("NOT"))
                i += 1
                continue
            # Standalone dangling '-' while typing -> ignore gracefully
            i += 1
            continue
        if ch == '"':
            content, i = read_quoted(i)
            if content:
                tokens.append(_Token("TERM", field=None, value=content, quoted=True))
            continue

        # Scan unquoted word / field:value chunk
        start = i
        while i < n and not _is_ws(query[i]) and query[i] not in ("(", ")", "|", '"'):
            i += 1
        word = query[start:i]
        if not word:
            continue

        # Check for field:"quoted value"
        if word.endswith(":") and i < n and query[i] == '"':
            prefix = word[:-1].lower()
            canon = FIELD_ALIASES.get(prefix)
            if canon is not None:
                content, i = read_quoted(i)
                if content:
                    tokens.append(_Token("TERM", field=canon, value=content, quoted=True))
                continue

        # Check for field:value
        colon_idx = word.find(":")
        if colon_idx > 0:
            prefix = word[:colon_idx].lower()
            canon = FIELD_ALIASES.get(prefix)
            if canon is not None:
                val = word[colon_idx + 1 :]
                if val:
                    tokens.append(_Token("TERM", field=canon, value=val, quoted=False))
                # Empty value like trailing "ext:" while typing -> ignore gracefully
                continue

        # Exact-case boolean keywords
        if word == "OR":
            tokens.append(_Token("OR"))
        elif word == "AND":
            tokens.append(_Token("AND"))
        elif word == "NOT":
            tokens.append(_Token("NOT"))
        else:
            tokens.append(_Token("TERM", field=None, value=word, quoted=False))

    return tokens


def parse_query(query: str) -> ParsedQuery:
    """Parse a user search query into a forgiving boolean AST."""
    raw = query or ""
    tokens = _tokenize(raw)
    if not tokens:
        return ParsedQuery(raw=raw, ast=None, positive_terms=(), has_status_qualifier=False)

    pos = 0
    total = len(tokens)

    def peek() -> Optional[_Token]:
        return tokens[pos] if pos < total else None

    def advance() -> _Token:
        nonlocal pos
        tok = tokens[pos]
        pos += 1
        return tok

    def parse_or() -> Optional[QueryNode]:
        branches: list[QueryNode] = []
        first = parse_and()
        if first is not None:
            branches.append(first)
        while True:
            tok = peek()
            if tok is None or tok.kind != "OR":
                break
            advance()
            # Skip repeated/dangling OR tokens
            while peek() is not None and peek().kind == "OR":  # type: ignore[union-attr]
                advance()
            nxt = parse_and()
            if nxt is not None:
                branches.append(nxt)
        if not branches:
            return None
        if len(branches) == 1:
            return branches[0]
        return OrNode(tuple(branches))

    def parse_and() -> Optional[QueryNode]:
        items: list[QueryNode] = []
        while True:
            tok = peek()
            if tok is None or tok.kind in ("OR", "RPAREN"):
                break
            if tok.kind == "AND":
                advance()
                continue
            item = parse_not()
            if item is not None:
                items.append(item)
        if not items:
            return None
        if len(items) == 1:
            return items[0]
        return AndNode(tuple(items))

    def parse_not() -> Optional[QueryNode]:
        tok = peek()
        if tok is None:
            return None
        if tok.kind == "NOT":
            advance()
            # Dangling NOT before OR / RPAREN / EOF -> ignore gracefully
            nxt = peek()
            if nxt is None or nxt.kind in ("OR", "RPAREN", "AND"):
                return None
            child = parse_not()
            if child is None:
                return None
            return NotNode(child)
        return parse_primary()

    def parse_primary() -> Optional[QueryNode]:
        tok = peek()
        if tok is None:
            return None
        if tok.kind == "LPAREN":
            advance()
            inner = parse_or()
            if peek() is not None and peek().kind == "RPAREN":  # type: ignore[union-attr]
                advance()
            return inner
        if tok.kind == "TERM":
            advance()
            norm = normalize_text(tok.value)
            if not norm:
                return None
            return TermNode(
                field=tok.field,
                raw_value=tok.value,
                norm_value=norm,
                quoted=tok.quoted,
            )
        return None

    # Top-level forgiving loop: handle stray ')' by skipping and AND-ing remaining expressions
    top_items: list[QueryNode] = []
    while pos < total:
        if peek() is not None and peek().kind == "RPAREN":  # type: ignore[union-attr]
            advance()
            continue
        node = parse_or()
        if node is not None:
            top_items.append(node)
        elif pos < total:
            # Safety guard to guarantee forward progress on any stray token
            advance()

    if not top_items:
        ast: Optional[QueryNode] = None
    elif len(top_items) == 1:
        ast = top_items[0]
    else:
        ast = AndNode(tuple(top_items))

    positive: list[TermNode] = []
    has_status = False

    def walk(node: Optional[QueryNode], negated: bool) -> None:
        nonlocal has_status
        if node is None:
            return
        if isinstance(node, TermNode):
            if node.field == "status":
                has_status = True
            if not negated:
                positive.append(node)
        elif isinstance(node, NotNode):
            walk(node.child, not negated)
        elif isinstance(node, (AndNode, OrNode)):
            for child in node.children:
                walk(child, negated)

    walk(ast, False)
    return ParsedQuery(
        raw=raw,
        ast=ast,
        positive_terms=tuple(positive),
        has_status_qualifier=has_status,
    )


# --- Searchable Document & Matching / Scoring ---


@dataclass(frozen=True)
class SearchDocument:
    """Pre-normalized searchable representation of a catalog entry."""

    entry_id: str
    path: str
    name: str
    dirname: str
    ext: str
    desc: str
    note: str
    prov: str
    status: str
    hash: str
    history: str
    source: str

    @classmethod
    def from_fields(
        cls,
        *,
        entry_id: str,
        rel_path_display: str,
        extension: str,
        description: str,
        note: str,
        provenance: str,
        status: str,
        sha256: Optional[str],
        history_search: str,
        source_label: str,
    ) -> "SearchDocument":
        path_norm = normalize_text(rel_path_display)
        name_norm = normalize_text(entry_basename(rel_path_display))
        dir_norm = normalize_text(entry_dirname(rel_path_display))
        return cls(
            entry_id=entry_id,
            path=path_norm,
            name=name_norm,
            dirname=dir_norm,
            ext=normalize_text(extension),
            desc=normalize_text(description),
            note=normalize_text(note),
            prov=normalize_text(provenance),
            status=normalize_text(status),
            hash=normalize_text(sha256 or ""),
            history=normalize_text(history_search),
            source=normalize_text(source_label),
        )


def _match_ext_exact(doc: SearchDocument, needle_norm: str) -> bool:
    """Exact normalized extension matching for ext: qualifier."""
    q = needle_norm.strip()
    if not q:
        return False
    if q in ("none", "<none>"):
        return doc.ext == "<none>"
    q_clean = q.lstrip(".")
    if not q_clean:
        return False
    if "." in q_clean:
        # Compound suffix like tar.gz requires a non-empty stem before the dot
        suffix = "." + q_clean
        return doc.name.endswith(suffix) and len(doc.name) > len(suffix)
    if doc.ext == "<none>":
        return False
    return doc.ext.lstrip(".") == q_clean


def _is_word_char(ch: str) -> bool:
    return ch.isalnum()


def _has_word_boundary_match(hay: str, needle: str) -> bool:
    """Return True if needle appears in hay bounded by start/end or non-alnum chars."""
    if not hay or not needle:
        return False
    n_len = len(needle)
    h_len = len(hay)
    start = 0
    while start <= h_len - n_len:
        idx = hay.find(needle, start)
        if idx == -1:
            return False
        left_ok = idx == 0 or not _is_word_char(hay[idx - 1])
        right_idx = idx + n_len
        right_ok = right_idx == h_len or not _is_word_char(hay[right_idx])
        if left_ok and right_ok:
            return True
        start = idx + 1
    return False


def _is_exact_name_or_stem(name_norm: str, needle: str) -> bool:
    if not name_norm or not needle:
        return False
    if name_norm == needle:
        return True
    dot = name_norm.rfind(".")
    if dot > 0 and name_norm[:dot] == needle:
        return True
    return False


def _term_matches(doc: SearchDocument, term: TermNode) -> bool:
    needle = term.norm_value
    f = term.field
    if f is None:
        return (
            needle in doc.path
            or needle in doc.ext
            or needle in doc.desc
            or needle in doc.note
            or needle in doc.prov
            or needle in doc.status
            or needle in doc.hash
            or needle in doc.history
            or needle in doc.source
        )
    if f == "path":
        return needle in doc.path
    if f == "name":
        return needle in doc.name
    if f == "ext":
        return _match_ext_exact(doc, needle)
    if f == "desc":
        return needle in doc.desc
    if f == "note":
        return needle in doc.note
    if f == "hash":
        return needle in doc.hash
    if f == "status":
        return needle in doc.status
    if f == "prov":
        return needle in doc.prov
    if f == "history":
        return needle in doc.history
    if f == "source":
        return needle in doc.source
    return False


def _eval_node(doc: SearchDocument, node: QueryNode) -> bool:
    if isinstance(node, TermNode):
        return _term_matches(doc, node)
    if isinstance(node, NotNode):
        return not _eval_node(doc, node.child)
    if isinstance(node, AndNode):
        return all(_eval_node(doc, child) for child in node.children)
    if isinstance(node, OrNode):
        return any(_eval_node(doc, child) for child in node.children)
    return False


def matches_document(doc: SearchDocument, parsed: ParsedQuery) -> bool:
    """Return True if the SearchDocument satisfies the parsed query."""
    if parsed.ast is None:
        return True
    return _eval_node(doc, parsed.ast)


@dataclass(frozen=True)
class RelevanceResult:
    score: int
    tooltip: str


_BREAKDOWN_ORDER = (
    ("name", "Name"),
    ("path", "Path"),
    ("note", "Note"),
    ("desc", "Description"),
    ("ext", "Extension"),
    ("source", "Source"),
    ("status", "Status"),
    ("prov", "Provenance"),
    ("hash", "Hash"),
    ("history", "History"),
    ("phrase", "Phrase bonus"),
)


def score_document(doc: SearchDocument, parsed: ParsedQuery) -> RelevanceResult:
    """Compute exact deterministic raw-point relevance score and tooltip breakdown.

    Must be called on a matching document (or returns 0 if no positive terms match).
    """
    if parsed.ast is None:
        return RelevanceResult(score=0, tooltip="")
    if not parsed.positive_terms:
        return RelevanceResult(score=0, tooltip="0 pts — exclusion filter match")

    seen_terms: set[tuple[Optional[str], str, bool]] = set()
    by_cat: dict[str, int] = {}

    def add_pts(cat: str, pts: int) -> None:
        if pts > 0:
            by_cat[cat] = by_cat.get(cat, 0) + pts

    for term in parsed.positive_terms:
        key = (term.field, term.norm_value, term.quoted)
        if key in seen_terms:
            continue
        seen_terms.add(key)

        needle = term.norm_value
        f = term.field
        matched_any = False

        if f is None:
            if needle in doc.name:
                pts = 12
                if _is_exact_name_or_stem(doc.name, needle):
                    pts += 6
                elif _has_word_boundary_match(doc.name, needle):
                    pts += 3
                add_pts("name", pts)
                matched_any = True
            if (doc.dirname and needle in doc.dirname) or (
                "/" in needle and needle in doc.path
            ):
                add_pts("path", 8)
                matched_any = True
            if needle in doc.note:
                add_pts("note", 7)
                matched_any = True
            if needle in doc.desc:
                add_pts("desc", 5)
                matched_any = True
            if needle in doc.ext:
                add_pts("ext", 4)
                matched_any = True
            if needle in doc.source:
                add_pts("source", 4)
                matched_any = True
            if needle in doc.status:
                add_pts("status", 4)
                matched_any = True
            if needle in doc.prov:
                add_pts("prov", 4)
                matched_any = True
            if needle in doc.hash:
                add_pts("hash", 4)
                matched_any = True
            if needle in doc.history:
                add_pts("history", 2)
                matched_any = True
        elif f == "name":
            if needle in doc.name:
                pts = 12
                if _is_exact_name_or_stem(doc.name, needle):
                    pts += 6
                elif _has_word_boundary_match(doc.name, needle):
                    pts += 3
                add_pts("name", pts)
                matched_any = True
        elif f == "path":
            if needle in doc.path:
                add_pts("path", 8)
                if needle in doc.name:
                    add_pts("name", 4)
                matched_any = True
        elif f == "note":
            if needle in doc.note:
                add_pts("note", 7)
                matched_any = True
        elif f == "desc":
            if needle in doc.desc:
                add_pts("desc", 5)
                matched_any = True
        elif f == "ext":
            if _match_ext_exact(doc, needle):
                add_pts("ext", 4)
                matched_any = True
        elif f == "source":
            if needle in doc.source:
                add_pts("source", 4)
                matched_any = True
        elif f == "status":
            if needle in doc.status:
                add_pts("status", 4)
                matched_any = True
        elif f == "prov":
            if needle in doc.prov:
                add_pts("prov", 4)
                matched_any = True
        elif f == "hash":
            if needle in doc.hash:
                add_pts("hash", 4)
                matched_any = True
        elif f == "history":
            if needle in doc.history:
                add_pts("history", 2)
                matched_any = True

        if matched_any and term.quoted and " " in needle:
            add_pts("phrase", 2)

    total = sum(by_cat.values())
    parts = [
        f"{label} (+{by_cat[k]})"
        for k, label in _BREAKDOWN_ORDER
        if by_cat.get(k, 0) > 0
    ]
    tooltip = f"{total} pts — " + ", ".join(parts) if parts else f"{total} pts"
    return RelevanceResult(score=total, tooltip=tooltip)


def evaluate_documents(
    docs: Iterable[SearchDocument], query: str
) -> tuple[ParsedQuery, dict[str, RelevanceResult]]:
    """Filter and score documents against query, returning (parsed, {entry_id: RelevanceResult})."""
    parsed = parse_query(query)
    results: dict[str, RelevanceResult] = {}
    if parsed.ast is None:
        for d in docs:
            results[d.entry_id] = RelevanceResult(score=0, tooltip="")
        return parsed, results
    for d in docs:
        if matches_document(d, parsed):
            results[d.entry_id] = score_document(d, parsed)
    return parsed, results


# --- Field-Aware Diacritic-Insensitive Highlighting ---


def highlight_terms_for_fields(
    parsed: ParsedQuery, fields: Optional[Sequence[str]] = None
) -> list[str]:
    """Return deduplicated normalized positive terms applicable to the given field(s).

    If fields is None, returns all positive bare terms plus all field-qualified terms.
    Otherwise, returns bare terms (field is None) plus terms whose field is in fields.
    """
    if parsed.ast is None or not parsed.positive_terms:
        return []
    allowed = set(fields) if fields is not None else None
    out: list[str] = []
    seen: set[str] = set()
    for t in parsed.positive_terms:
        if allowed is not None and t.field is not None and t.field not in allowed:
            continue
        val = t.norm_value
        if t.field == "ext":
            if val in ("none", "<none>"):
                val = "<none>"
            else:
                val = val.lstrip(".")
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    return out


def _normalize_with_spans(raw: str) -> tuple[str, list[tuple[int, int]]]:
    """Normalize raw text while recording (start, end) raw slices for each normalized char."""
    norm_chars: list[str] = []
    spans: list[tuple[int, int]] = []
    n = len(raw)
    i = 0
    while i < n:
        start = i
        i += 1
        # Group any trailing combining marks with their base character
        while i < n and unicodedata.category(raw[i]) == "Mn":
            i += 1
        cluster = raw[start:i]
        norm_cluster = normalize_text(cluster)
        for ch in norm_cluster:
            norm_chars.append(ch)
            spans.append((start, i))
    return "".join(norm_chars), spans


def find_highlight_spans(raw: str, norm_needles: Sequence[str]) -> list[tuple[int, int]]:
    """Find merged, non-overlapping (start, end) character spans in raw matching norm_needles."""
    if not raw or not norm_needles:
        return []
    norm_str, char_spans = _normalize_with_spans(raw)
    if not norm_str:
        return []

    raw_hits: list[tuple[int, int]] = []
    for needle in norm_needles:
        if not needle:
            continue
        n_len = len(needle)
        pos = 0
        while True:
            idx = norm_str.find(needle, pos)
            if idx == -1:
                break
            r_start = char_spans[idx][0]
            r_end = char_spans[idx + n_len - 1][1]
            raw_hits.append((r_start, r_end))
            pos = idx + n_len

    if not raw_hits:
        return []

    raw_hits.sort()
    merged: list[tuple[int, int]] = [raw_hits[0]]
    for s, e in raw_hits[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))
    return merged


def highlight_html_text(
    text: str,
    query: Union[str, ParsedQuery],
    *,
    fields: Optional[Sequence[str]] = None,
) -> str:
    """Safely HTML-escape text and highlight matching positive query terms in #fff2ad."""
    raw = text or ""
    parsed = query if isinstance(query, ParsedQuery) else parse_query(query or "")
    needles = highlight_terms_for_fields(parsed, fields=fields)
    if not needles:
        return html.escape(raw).replace("\n", "<br>")

    spans = find_highlight_spans(raw, needles)
    if not spans:
        return html.escape(raw).replace("\n", "<br>")

    parts: list[str] = []
    last = 0
    for s, e in spans:
        if s > last:
            parts.append(html.escape(raw[last:s]))
        parts.append(
            f'<span style="background-color:#fff2ad;color:#111111;">'
            f"{html.escape(raw[s:e])}</span>"
        )
        last = e
    if last < len(raw):
        parts.append(html.escape(raw[last:]))
    return "".join(parts).replace("\n", "<br>")


def highlight_path_html(
    rel_path_display: str,
    query: Union[str, ParsedQuery],
) -> str:
    """Field-aware path highlighter: `name:` matches highlight only the basename."""
    raw = rel_path_display or ""
    parsed = query if isinstance(query, ParsedQuery) else parse_query(query or "")
    idx = raw.rfind("/")
    if idx == -1:
        return highlight_html_text(raw, parsed, fields=("path", "name"))
    # If a path: or bare term spans across the slash, highlight the whole path with ("path",),
    # and separately merge basename hits from ("name",) so name: never leaks into parent folders.
    dir_part = raw[: idx + 1]
    base_part = raw[idx + 1 :]
    path_needles = highlight_terms_for_fields(parsed, fields=("path",))
    name_needles = highlight_terms_for_fields(parsed, fields=("name",))
    spans = find_highlight_spans(raw, path_needles)
    if name_needles:
        base_spans = find_highlight_spans(base_part, name_needles)
        offset = idx + 1
        spans = list(spans) + [(s + offset, e + offset) for s, e in base_spans]
    if not spans:
        return html.escape(raw)
    spans.sort()
    merged: list[tuple[int, int]] = [spans[0]]
    for s, e in spans[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    parts: list[str] = []
    last = 0
    for s, e in merged:
        if s > last:
            parts.append(html.escape(raw[last:s]))
        parts.append(
            f'<span style="background-color:#fff2ad;color:#111111;">'
            f"{html.escape(raw[s:e])}</span>"
        )
        last = e
    if last < len(raw):
        parts.append(html.escape(raw[last:]))
    return "".join(parts)

