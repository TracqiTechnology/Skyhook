"""Words in code, for ranking where a task lands.

A bug report names what a user saw ("force-approved on a timeout with no commits"),
not the function that does it. Those words live in the code's string literals,
atoms, comments and local names more often than in file or function names, so
route ranks *units* of code (each symbol's own lines, plus a file's top-level
lines) by the task's words with BM25.

Tokenizing is shared by the index (:func:`unit_terms`) and the query
(:func:`query_terms`), so both sides normalize the same way.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from functools import lru_cache
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_IDENT_PART = re.compile(r"[A-Z]?[a-z]+[0-9]*|[A-Z]+(?![a-z])[0-9]*|[0-9]+")

# English filler and the keywords of the languages Skyhook parses. IDF would push
# most of these down anyway; dropping them keeps the index small.
STOP = frozenset(
    """
    a an and any are as at be been but by can could did do does done each either for from had has
    have how if in into is it its just may might must no nor not of on once only or other our out
    over own same should so some such than that the their them then there these they this those
    through to too under until up very was we were what when where which while who whom why will
    with would you your yes also about after again against all am because before being below
    between both down during few further here itself let me more most my myself off ourselves she
    he him his her hers i ever every still now new one two three get gets got make makes made use
    used uses using need needs want wants way ways thing things like same instead already
    def defp defmodule defmacro defstruct defimpl defprotocol end do fn else elif cond when
    unless true false nil null none undefined self cls this super return returns yield import
    imports export exports require alias extends implements public private protected internal
    static final const let var val func function async await try catch except finally raise
    throw throws pass break continue lambda void typeof instanceof override abstract suspend fun
    defer goto switch assert
    """.split()
)

# The boilerplate bench and issue templates append to every task.
TASK_FILLER = frozenset(
    """
    find cause fix repository keep change minimal run project tests test reply short summary
    done bug report please issue expected actual steps reproduce happens happened instead
    """.split()
)


def stem(word: str) -> str:
    """A light suffix strip, applied to index and query alike: commits -> commit,
    recovering -> recover, approved / approve / approves -> approv. Not a
    linguistic stemmer."""
    for suffix in ("ing", "ies", "ed", "es", "s"):
        shortest = 4 if suffix == "s" else len(suffix) + 4  # maps -> map, but not bus -> bu
        if len(word) >= shortest and word.endswith(suffix):
            if suffix == "ies":
                word = word[: -len(suffix)] + "y"
            elif suffix == "es" and not word.endswith(("ses", "xes", "zes", "ches", "shes")):
                word = word[:-1]
            elif suffix == "s" and word.endswith(("ss", "us", "is")):
                pass
            else:
                word = word[: -len(suffix)]
            break
    if len(word) > 4 and word.endswith("e"):
        word = word[:-1]
    return word


_FILLER_STEMS = frozenset(stem(word) for word in TASK_FILLER)


def ident_parts(word: str) -> List[str]:
    """``countGhostRecovery`` / ``count_ghost_recovery`` -> count, ghost, recovery."""
    parts: List[str] = []
    for piece in word.split("_"):
        parts.extend(match.group(0).lower() for match in _IDENT_PART.finditer(piece))
    return parts


def _terms_of_word(word: str) -> Iterable[str]:
    lowered = word.lower()
    parts = ident_parts(word)
    if len(parts) > 1 and len(lowered) <= 40:
        yield lowered
    for part in parts:
        yield part


def tokens(text: str) -> List[str]:
    """Normalized terms of ``text``, repeats kept (for term frequency)."""
    out: List[str] = []
    for word in _WORD.findall(text):
        out.extend(_word_tokens(word))
    return out


@lru_cache(maxsize=1 << 17)
def _word_tokens(word: str) -> Tuple[str, ...]:
    """The stemmed terms :func:`tokens` keeps for one word. Cached: a scan splits every word
    of every file, and a repository repeats a few thousand words a million times."""
    return tuple(stem(term) for term in _terms_of_word(word) if len(term) >= 3 and term not in STOP and not term.isdigit())


def query_terms(task: str) -> List[str]:
    """Distinct terms of a task, in first-seen order, without template filler."""
    seen: Dict[str, None] = {}
    for term in tokens(task):
        if term not in _FILLER_STEMS:
            seen.setdefault(term, None)
    return list(seen)


def name_terms(name: str) -> Set[str]:
    """Terms of a symbol or path name, normalized like :func:`tokens`."""
    return {stem(t) for word in _WORD.findall(name) for t in _terms_of_word(word) if len(t) >= 3}


# Structural kinds that contain other symbols. Their own lines are module
# attributes, fields and top-level statements.
CONTAINERS = frozenset({"module", "class", "struct", "interface", "protocol", "enum", "object", "record", "impl", "trait"})
_RUN_CAP = 40  # lines in one run of a container's own lines before it splits at a blank line
_LEAD_CAP = 60  # lines of comment or doc above a def that still belong to it
_HEREDOC = re.compile(r'"""|\'\'\'')
# A comment, a doc line, a decorator or a module attribute (``@doc``, ``@spec``).
_LEAD = re.compile(r"\s*(#|//|/\*|\*|--|@)")


def unit_terms(source: str, defs: Sequence) -> List[Tuple[Optional[int], Counter, int, int, int]]:
    """Split a file into ranking units, ``(def index or None, term counts, token
    count, first line, last line)`` for every non-empty one.

    A def's unit is its *own* lines (nested defs excluded) plus the comment, doc
    or decorator block directly above it: that block says what the def is for.
    The lines a container holds directly (module attributes, class fields) and
    the lines no def covers (``None``) split into runs between the defs, each
    run its own unit, so one commented attribute is not diluted by every other
    paragraph of a long module. ``defs`` carry 1-indexed ``start_line`` and
    ``end_line``, and a ``structural_kind`` when they have one.
    """
    lines = source.splitlines()
    count = len(lines)
    owner: List[Optional[int]] = [None] * (count + 2)
    order = sorted(range(len(defs)), key=lambda i: -(defs[i].end_line - defs[i].start_line))
    for index in order:  # widest first, so the innermost def paints last
        d = defs[index]
        for line in range(max(1, d.start_line), min(count, d.end_line) + 1):
            owner[line] = index

    def encloses(outer: Optional[int], inner: int) -> bool:
        if outer is None:
            return True
        a, b = defs[outer], defs[inner]
        return outer != inner and a.start_line <= b.start_line and a.end_line >= b.end_line

    def header(line: int) -> bool:
        return owner[line] is not None and defs[owner[line]].start_line == line

    starts: Dict[int, int] = {}
    for index in sorted(range(len(defs)), key=lambda i: defs[i].start_line):
        line, in_doc, taken = defs[index].start_line - 1, False, []
        while line >= 1 and len(taken) < _LEAD_CAP and encloses(owner[line], index) and not header(line):
            text = lines[line - 1]
            delimits = len(_HEREDOC.findall(text)) % 2 == 1
            if delimits:
                in_doc = not in_doc
            elif not in_doc and not _LEAD.match(text):
                break
            taken.append(line)
            line -= 1
        if in_doc:  # a doc string whose opening never came: claim nothing
            taken = []
        for line in taken:
            owner[line] = index
        starts[index] = min(taken, default=defs[index].start_line)

    groups: Dict[Optional[int], List[int]] = {}
    for number in range(1, count + 1):
        groups.setdefault(owner[number], []).append(number)
    out: List[Tuple[Optional[int], Counter, int, int, int]] = []
    for index, numbers in groups.items():
        if index is not None and getattr(defs[index], "structural_kind", None) not in CONTAINERS:
            chunks = [numbers]
        else:
            chunks = []
            for run in _runs(numbers):
                chunks.extend(_capped(run, lines))
        for chunk in chunks:
            words = tokens("\n".join(lines[number - 1] for number in chunk))
            if words:
                if index is not None and chunks == [numbers]:
                    first, last = starts.get(index, chunk[0]), max(chunk[-1], defs[index].end_line)
                else:
                    first, last = chunk[0], chunk[-1]
                out.append((index, Counter(words), len(words), first, last))
    return out


def _runs(numbers: Sequence[int]) -> List[List[int]]:
    """Consecutive line numbers grouped: [1, 2, 3, 7, 8] -> [[1, 2, 3], [7, 8]]."""
    runs: List[List[int]] = []
    for number in numbers:
        if runs and number == runs[-1][-1] + 1:
            runs[-1].append(number)
        else:
            runs.append([number])
    return runs


def _capped(run: List[int], lines: Sequence[str]) -> List[List[int]]:
    """A run longer than ``_RUN_CAP`` lines, split at blank lines into pieces of
    at most that many where the paragraphs allow."""
    if len(run) <= _RUN_CAP:
        return [run]
    paragraphs: List[List[int]] = [[]]
    for number in run:
        paragraphs[-1].append(number)
        if not lines[number - 1].strip():
            paragraphs.append([])
    pieces: List[List[int]] = []
    for paragraph in filter(None, paragraphs):
        if pieces and len(pieces[-1]) + len(paragraph) <= _RUN_CAP:
            pieces[-1].extend(paragraph)
        else:
            pieces.append(list(paragraph))
    return pieces


def bm25(
    query: Sequence[str],
    postings: Mapping[str, Sequence[Tuple[int, int]]],
    lengths: Mapping[int, int],
    total_units: int,
    avg_length: float,
    k1: float = 1.2,
    b: float = 0.75,
) -> Tuple[Dict[int, float], Dict[int, List[str]], Dict[str, float]]:
    """BM25 over units. Returns ``(score by unit, matched terms by unit, idf by term)``."""
    scores: Dict[int, float] = {}
    matched: Dict[int, List[str]] = {}
    idf: Dict[str, float] = {}
    avg = avg_length or 1.0
    for term in query:
        posting = postings.get(term) or ()
        if not posting:
            continue
        df = len(posting)
        weight = math.log(1 + (total_units - df + 0.5) / (df + 0.5))
        idf[term] = weight
        for unit, tf in posting:
            length = lengths.get(unit, avg)
            scores[unit] = scores.get(unit, 0.0) + weight * tf * (k1 + 1) / (tf + k1 * (1 - b + b * length / avg))
            matched.setdefault(unit, []).append(term)
    return scores, matched, idf
