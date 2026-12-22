"""Ordered credential scrub ported from the coding plugin's scrub.ts.

No input or result is logged. Matching uses JavaScript's non-Unicode regex
semantics, including ASCII word boundaries and UTF-16 quantifier lengths.
"""
import re

# ECMAScript WhiteSpace + LineTerminator, rather than Python's broader \s.
_JS_WHITESPACE = '\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff'


def _to_units(text: str) -> str:
    encoded = text.encode('utf-16-le', errors='surrogatepass')
    return ''.join(chr(encoded[i] | (encoded[i + 1] << 8)) for i in range(0, len(encoded), 2))


def _from_units(text: str) -> str:
    return text.encode('utf-16-le', errors='surrogatepass').decode('utf-16-le', errors='surrogatepass')


def _compile(pattern: str, flags: int = 0) -> re.Pattern:
    # Translate whitespace in and outside character classes separately.
    # [\s\S] becomes [\d\D], still matching every unit with ASCII mode.
    pattern = pattern.replace(r'[\s\S]', r'[\d\D]')
    whitespace = re.escape(_JS_WHITESPACE)
    translated = []
    in_class = False
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "\\" and index + 1 < len(pattern):
            escaped = pattern[index + 1]
            if escaped == 's':
                translated.append(whitespace if in_class else '[' + whitespace + ']')
            elif escaped == 'S':
                translated.append('[^' + whitespace + ']')
            else:
                translated.append(pattern[index:index + 2])
            index += 2
            continue
        if char == '[':
            in_class = True
        elif char == ']':
            in_class = False
        if char == '$' and not in_class:
            translated.append(r'\Z')
        elif char == '.' and not in_class:
            translated.append(r'[^\n\r\u2028\u2029]')
        else:
            translated.append(char)
        index += 1
    return re.compile(''.join(translated), flags | re.ASCII)


# Keep exactly the source order: an earlier match can affect a later pattern.
_PATTERNS = (
    _compile(r'sk-ant-[A-Za-z0-9_-]{20,}'),
    _compile(r'sk-[A-Za-z0-9]{20,}'),
    _compile(r'pplx-[A-Za-z0-9]{20,}'),
    _compile(r'Bearer\s+[A-Za-z0-9._\-]{20,}'),
    _compile(r'convex-self-hosted\|[A-Za-z0-9]+'),
    _compile(r'''(?:api[_-]?key|apikey|secret[_-]?key)\s*[:=]\s*["']?[A-Za-z0-9_\-]{16,}["']?''', re.I),
    _compile(r'eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}'),
    _compile(r'''(?:password|passwd|pwd)\s*[:=]\s*["'][^"']{4,}["']''', re.I),
    _compile(r'-----BEGIN (?:ENCRYPTED |RSA |EC |DSA )?PRIVATE KEY-----[\s\S]*?-----END (?:ENCRYPTED |RSA |EC |DSA )?PRIVATE KEY-----'),
    _compile(r'gh[pousr]_[A-Za-z0-9_]{36,}'),
    _compile(r'github_pat_[A-Za-z0-9_]{22,}'),
    _compile(r'sk-proj-[A-Za-z0-9_-]{20,}'),
    _compile(r'sk-or-[A-Za-z0-9_-]{20,}'),
    _compile(r'\bAKIA[0-9A-Z]{16}\b'),
    _compile(r'''(?:aws_secret_access_key|secret_access_key)\s*[=:]\s*["']?[A-Za-z0-9/+=]{40}["']?''', re.I),
    _compile(r'xox[bpsar]-[0-9]+-[A-Za-z0-9-]+'),
    _compile(r'''\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp)://[^\s"'`]+''', re.I),
    _compile(r'plane_api_[A-Za-z0-9]{20,}'),
    _compile(r'(?:prod|dev|preview):[A-Za-z0-9_-]+\|[A-Za-z0-9+/=_-]{20,}'),
    _compile(r'-----BEGIN OPENSSH PRIVATE KEY-----[\s\S]*?-----END OPENSSH PRIVATE KEY-----'),
    _compile(r'mpt_[A-Za-z0-9_-]{40,}'),
    # Not in scrub.ts: a quoted key ("password": "…") puts a quote before the colon, which the
    # key=value patterns above miss. Tool arguments and results are usually JSON, so match that shape.
    _compile(r'''["'](?:password|passwd|pwd|api[_-]?key|apikey|secret[_-]?key|(?:aws_)?secret_access_key|client[_-]?secret|access[_-]?token|refresh[_-]?token)["']\s*:\s*["'][^"'\n]{4,}["']''', re.I),
)


def scrub(text: str) -> str:
    """Replace every credential match with [REDACTED], in source order."""
    scrubbed = _to_units(text)
    for pattern in _PATTERNS:
        scrubbed = pattern.sub('[REDACTED]', scrubbed)
    return _from_units(scrubbed)
