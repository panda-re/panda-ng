'''
What panda.dbg shows at a stop: Debugger.context() and context_text().

Each section is a list of lines, each line a list of (style, text) pieces, so that a line can be
cut to the terminal's width before any colour code is added.
'''
import os
import sys

from .dbg import StopKind

COLOURS = {"title": "36", "name": "34", "changed": "1;31", "here": "1;32", "dim": "2",
           "text": "33", "bad": "31"}
PLAIN_WIDTH = 80        # the layout where there is no terminal
POINTERS = 3            # how many to follow from a stack slot
STACK_WORDS = 8
BEFORE, AFTER = 3, 6    # instructions around pc


def show(dbg, sections=(), cpu=None, file=None, color=None, width=None):
    print(for_file(dbg, sections, cpu, file, color, width), file=file or sys.stdout, flush=True)


def for_file(dbg, sections=(), cpu=None, file=None, color=None, width=None):
    '''The view as show() prints it to file.'''
    file = file or sys.stdout
    try:
        terminal = file.isatty()
    except (AttributeError, ValueError):
        terminal = False
    if color is None:
        color = terminal and not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb"
    if width is None and terminal:
        width = _terminal_width(file)
    return text(dbg, sections, cpu, color, width)


def _terminal_width(file):
    if os.environ.get("COLUMNS", "").isdigit() and int(os.environ["COLUMNS"]) > 0:
        return int(os.environ["COLUMNS"])
    try:
        return os.get_terminal_size(file.fileno()).columns or PLAIN_WIDTH
    except (OSError, ValueError, AttributeError):
        return PLAIN_WIDTH


def text(dbg, sections=(), cpu=None, color=False, width=None):
    unknown = [s for s in sections if s not in SECTIONS]
    if unknown:
        raise ValueError(f"no context section {unknown[0]!r}: {', '.join(SECTIONS)}")
    if cpu is None:
        cpu = dbg.cpu
    layout = width or PLAIN_WIDTH
    lines = []
    if not cpu:
        lines = [[("bad", "no vCPU yet: the machine has not started")]]
    else:
        for name in ("stop", *(sections or dbg.context_sections)):
            title, fn = SECTIONS[name]
            if title:
                lines.append([("title", f"--- {title} ".ljust(layout, "-"))])
            try:
                lines += fn(dbg, cpu, layout)
            except Exception as e:      # e.g. an architecture without this, or no capstone
                lines.append([("bad", f"unavailable: {type(e).__name__}: {e}")])
    return "\n".join(_render(line, color, width) for line in lines)


def _render(line, color, width):
    while line and not line[-1][1].strip():
        line = line[:-1]
    out, left = [], width
    for style, piece in line:
        # guest data can hold anything: nothing but text goes to the terminal
        piece = "".join(c if c.isprintable() else "?" for c in piece)
        if left is not None:
            piece = piece[:left]
            left -= len(piece)
        if piece:
            out.append(f"\x1b[{COLOURS[style]}m{piece}\x1b[0m" if color and style else piece)
    return "".join(out) if color else "".join(out).rstrip()


# ---- the sections: fn(dbg, cpu, width) -> lines

def _stop(dbg, cpu, width):
    s = dbg.stop_info
    total = len(dbg.cpus())
    if s is None:
        lines = [[("bad", "not at a stop"), ("", f": vCPU {cpu.cpu_index} of {total}, "
                   f"pc {dbg.pc(cpu):#x}, may be running")]]
    else:
        lines = [[("here", f"vCPU {s.cpu.cpu_index}"), ("", f" of {total} stopped at {s.pc:#x}"),
                  ("name", dbg._named(s.pc, s.cpu)), ("", ": "), ("here", _why(s))]]
        for c, reason in s.others:
            lines.append([("", f"also vCPU {c.cpu_index} at {dbg.pc(c):#x}: {_reason(reason)}")])
        if cpu.cpu_index != s.cpu.cpu_index:
            lines.append([("here", f"showing vCPU {cpu.cpu_index}"), ("", f" at {dbg.pc(cpu):#x}")])
    panda = dbg._panda
    if "osi_isf" in panda.plugins:          # plugins[...] loads one that isn't there
        proc = panda.get_current_process(cpu)
        if proc is None or proc.name == panda.ffi.NULL:
            lines.append([("dim", "process unknown")])
        else:
            name = panda.ffi.string(proc.name).decode("utf-8", "replace")
            lines.append([("", "process "), ("text", name), ("", f" (pid {proc.pid})")])
    return lines


def _why(s):
    if s.kind is StopKind.CALLBACK:
        return f"stop() from a callback: {_reason(s.reason)}"
    return _reason(s.reason)


def _reason(r):
    if hasattr(r, "hits"):
        return f"breakpoint {r.id} (hit {r.hits} time{'s' * (r.hits != 1)})"
    return str(r)


def _regs(dbg, cpu, width):
    if dbg._last_regs is None:
        dbg._last_regs = {}                 # from here on, step() and cont() save the registers
    last = dbg._last_regs.get(cpu.cpu_index, {})
    groups = dbg.reg_groups(cpu)
    cells = groups["general"]
    pad = max(len(r.name) for r in cells)
    per = max(1, (width + 1) // (pad + 2 * cells[0].size + 5))
    lines = []

    def cell(r):
        changed = r.name in last and last[r.name] != r.value
        return [("changed" if changed else "name", ("*" if changed else " ") + r.name.ljust(pad)),
                ("changed" if changed else "", f" {r.value:#0{2 * r.size + 2}x}")]
    for i in range(0, len(cells), per):
        lines.append([p for r in cells[i:i + per] for p in (*cell(r), ("", " "))])
    pc, *rest = groups["special"]
    line = [*cell(pc), ("", " ")]
    for r in rest:
        new = [*cell(r), ("", " ")]
        if r.name in FLAGS:
            new.append(("text", "[" + " ".join(n for n, b in FLAGS[r.name] if r.value >> b & 1) + "] "))
        if sum(len(t) for _, t in line + new) > width + 1:
            lines.append(line)
            line = []
        line += new
    return lines + [line]


def _code(dbg, cpu, width):
    pc = dbg.pc(cpu)
    try:
        insns = dbg.insns(pc, AFTER, before=BEFORE, cpu=cpu)
    except ValueError:
        return [[("here", "=> "), ("", f"{pc:#x}: "), ("bad", "unreadable")]]
    digits = max((len(i.raw) for i in insns), default=0) * 2
    lines = []
    for i in insns:
        here, style = i.addr == pc, ""
        if here:
            style = "here"
        elif i.addr < pc:
            style = "dim"
        lines.append([(style, "=> " if here else "   "), (style, f"{i.addr:#x}: "),
                      ("dim", i.raw.hex().ljust(digits) + "  "), (style, i.text)])
    return lines


def _stack(dbg, cpu, width):
    sp, word = dbg.sp(cpu), dbg.word(cpu)
    lines = []
    slots = [(sp + i * word) & (1 << 8 * word) - 1 for i in range(STACK_WORDS)]
    digits = max(len(f"{at:#x}") for at in slots)
    for i, at in enumerate(slots):
        line = [("", f"{at:#x} ".ljust(digits + 1)), ("dim", f"+{i * word:#04x}: ")]
        value = _pointer(dbg, cpu, at, word)
        if value is None:
            lines.append(line + [("bad", "unreadable")])
        else:
            lines.append(line + [("", f"{value:#0{2 * word + 2}x}"), ("name", dbg._named(value, cpu))] +
                         _follow(dbg, cpu, value, word))
    return lines


def _pointer(dbg, cpu, addr, word):
    data = dbg.read_some(addr, word, cpu)
    return int.from_bytes(data, dbg._panda.endianness) if len(data) == word else None


def _follow(dbg, cpu, value, word):
    '''What a value points to, and that in turn: pieces of a line.'''
    out, seen = [], set()
    while len(seen) < POINTERS and value not in seen and value >= 0x1000:
        seen.add(value)
        data = dbg.read_some(value, 40, cpu)
        if len(data) < word:
            break
        string = data.split(b"\0", 1)[0]
        if len(string) >= 4 and all(32 <= b < 127 for b in string):
            more = "..." if len(string) == len(data) else ""
            return out + [("dim", " -> "), ("text", f'"{string.decode()}"{more}')]
        value = int.from_bytes(data[:word], dbg._panda.endianness)
        out += [("dim", " -> "), ("", f"{value:#x}"), ("name", dbg._named(value, cpu))]
    return out


SECTIONS = {"stop": (None, _stop), "regs": ("registers", _regs), "code": ("code", _code),
            "stack": ("stack", _stack)}
_X86 = [("CF", 0), ("PF", 2), ("AF", 4), ("ZF", 6), ("SF", 7), ("TF", 8), ("IF", 9), ("DF", 10),
        ("OF", 11)]
_ARM = [("N", 31), ("Z", 30), ("C", 29), ("V", 28)]
FLAGS = {"RFLAGS": _X86, "EFLAGS": _X86, "PSTATE": _ARM + [("D", 9), ("A", 8), ("I", 7), ("F", 6)],
         "CPSR": _ARM + [("Q", 27), ("A", 8), ("I", 7), ("F", 6), ("T", 5)]}
