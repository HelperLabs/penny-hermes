"""Pure recall gate and query derivation ported from recall-query.ts."""
import re
from typing import Optional

from agent.memory_provider import is_trivial_prompt
from .penny_scrub import scrub, _compile, _JS_WHITESPACE, _to_units, _from_units

MAX_QUERY_CHARS = 200
MIN_WORDS = 3

_SKIP_PATTERNS = (
    _compile(r'^/\w+'),
    _compile(r'^(yes|no|y|n|ok|sure|thanks|continue|go|lgtm|looks good|commit)$', re.I),
)
_FENCE = _compile(r'^\s*(```|~~~)')
_PASTED_BLOCK = _compile(r'<pasted_content\b[^>]*>[\s\S]*?</pasted_content>')
_LOG_OR_TRACE_LINE = (
    _compile(r'^\s+at\s+\S'),
    _compile(r'^at\s+(async\s+)?[\w$.<>\[\]]+\s*\('),
    _compile(r'^\s*File ".*", line \d+'),
    _compile(r'^\s*Traceback \(most recent call last\)'),
    _compile(r'^\s*#\d+\s+0x[0-9a-fA-F]+'),
    _compile(r'^\s*\.\.\. \d+ more'),
    _compile(r'^\s*\[?\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}'),
    _compile(r'^\s*\[?\d{2}:\d{2}:\d{2}(\.\d+)?\]?\s'),
    _compile(r'^\s*\[?(TRACE|DEBUG|INFO|WARN|WARNING|ERROR|ERR|FATAL|CRITICAL)\]?[:\s]'),
    _compile(r'^\s*(npm|pnpm|yarn) (ERR!|WARN|error)'),
    _compile(r'^\s*(([\w$]+\.)+[\w$]*|[A-Z][\w$]*?[a-z][\w$]*)(Error|Exception)\b[:(]'),
    _compile(r'^\s*(FAIL|PASS|✓|✗|×|❯)\s'),
    _compile(r'^\s*(Test Files|Tests|Exit code)\s+\d+'),
)
_NOT_A_SENTENCE_END = _compile(r'(^|\s)(\d+|[A-Za-z]|e\.g|i\.e|etc|vs|cf|approx|incl|no|fig)\.$', re.I)
_SENTENCE_END = _compile(r'[.!?](?=\s|$)')
_SPACES = _compile(r'\s+')


def _trim(text: str) -> str:
    return text.strip(_JS_WHITESPACE)


def _word_count(text: str) -> int:
    trimmed = _trim(text)
    return len(_SPACES.split(trimmed)) if trimmed else 0


def _prose_paragraphs(prompt: str) -> list[str]:
    paragraphs = []
    current = []

    def flush():
        if current:
            paragraphs.append(_trim(_SPACES.sub(' ', ' '.join(current))))
        current.clear()

    in_fence = False
    for line in _PASTED_BLOCK.sub('\n', prompt).split('\n'):
        if _FENCE.search(line):
            in_fence = not in_fence
            flush()
            continue
        if in_fence or not _trim(line) or any(rule.search(line) for rule in _LOG_OR_TRACE_LINE):
            flush()
            continue
        current.append(_trim(line))
    flush()
    return [paragraph for paragraph in paragraphs if paragraph]


def _first_sentence(paragraph: str) -> str:
    for end in _SENTENCE_END.finditer(paragraph):
        up_to = paragraph[:end.end()]
        if end.group() == '.' and _NOT_A_SENTENCE_END.search(up_to):
            continue
        return _trim(up_to)
    return _trim(paragraph)


def _cut_at_word(text: str, maximum: int) -> str:
    if len(text) <= maximum:
        return text
    last_space = text[:maximum + 1].rfind(' ')
    return _trim(text[:last_space] if last_space > 0 else text[:maximum])


def derive_search_query(prompt: str) -> Optional[str]:
    """Gate with Hermes first; scrub the whole prompt before any query cut."""
    if is_trivial_prompt(prompt):
        return None
    # JS string length and slice count UTF-16 units, including astral characters.
    trimmed = _trim(_to_units(prompt))
    if _word_count(trimmed) < MIN_WORDS or any(rule.search(trimmed) for rule in _SKIP_PATTERNS):
        return None
    scrubbed = _to_units(scrub(trimmed))
    if len(trimmed) <= MAX_QUERY_CHARS:
        return _from_units(scrubbed)
    paragraphs = _prose_paragraphs(scrubbed)
    if not paragraphs:
        return None
    sentence = _first_sentence(paragraphs[0])
    query = (sentence if _word_count(sentence) >= MIN_WORDS and len(sentence) <= MAX_QUERY_CHARS
             else _cut_at_word(' '.join(paragraphs), MAX_QUERY_CHARS))
    return _from_units(query) if _word_count(query) >= MIN_WORDS else None
