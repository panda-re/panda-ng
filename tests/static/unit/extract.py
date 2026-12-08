"""Copy engine functions and declarations out of the overlay sources, unchanged, for host-only
unit tests (the tests compile them against compat.h and their own stubs).

Run as a script to print the extraction: extract.py FILE (fn:NAME | range:START_RE:END_RE)...
"""
import re
import sys
from pathlib import Path

PANDA_TEST = None

TOKENS = re.compile(r'/\*.*?\*/|//[^\n]*|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[{}]', re.S)


def function(text, name):
    """The definition of @name (a line that starts with its return type), signature and body."""
    m = re.search(r'^(?:static\s+)?(?:inline\s+)?[A-Za-z_][\w \t*]*?\b' + re.escape(name)
                  + r'\s*\([^;{}]*\)\s*\{', text, re.M)
    if m is None:
        raise AssertionError(f'function definition not found: {name}')
    depth = 0
    for t in TOKENS.finditer(text, m.end() - 1):
        if t.group() == '{':
            depth += 1
        elif t.group() == '}':
            depth -= 1
            if depth == 0:
                return f'#line {text.count(chr(10), 0, m.start()) + 1}\n' + \
                    text[m.start():t.end()] + '\n'
    raise AssertionError(f'unclosed function body: {name}')


def lines(text, start, end):
    """From the first line matching @start up to, not including, the next matching @end."""
    s = re.search(start, text, re.M)
    if s is None:
        raise AssertionError(f'start not found: {start}')
    e = re.compile(end, re.M).search(text, s.end())
    if e is None:
        raise AssertionError(f'end not found: {end}')
    return f'#line {text.count(chr(10), 0, s.start()) + 1}\n' + text[s.start():e.start()] + '\n'


def extract(path, items):
    """@items: 'fn:NAME' or ('range', START_RE, END_RE). A #line names the source file."""
    text = Path(path).read_text()
    out = [f'/* extracted from {Path(path).name} */\n']
    for it in items:
        part = function(text, it[3:]) if isinstance(it, str) else lines(text, it[1], it[2])
        out.append(part.replace('#line ', '#line ', 1).replace('\n', f' "{path}"\n', 1))
    return ''.join(out)


if __name__ == '__main__':
    args = [a if a.startswith('fn:') else tuple(['range'] + a.split(':', 2)[1:])
            for a in sys.argv[2:]]
    sys.stdout.write(extract(sys.argv[1], args))
