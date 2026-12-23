'''
panda.dbg's backtraces: dbg.bt(), and the prompt's bt and list.

Each frame says how it was found (Frame.how), and whether that is certain (Frame.sure):

- "registers": the innermost, where the vCPU is;
- "cfi": the program's call frame information (.eh_frame, .debug_frame);
- "orc": the x86_64 kernel's own unwind tables;
- "code": AArch64, from the function's instructions up to the pc: they show whether its return address
  is in x30 or in the frame record that x29 points to (its kernel has no tables, but keeps records);
- "entry": the pc is at a function's first instruction, before it has changed the stack;
- "trap": the registers that the kernel saved when it was entered: the program under a system call or an
  exception, or the kernel code that an interrupt came in;
- "frame pointer": a guess (sure is False). The frame pointer leads to a return address after a
  call, but nothing says that this function keeps one: callers can be missing. Every frame past a
  guess is one too.

Where none of these gives a caller the backtrace ends, and Backtrace.end says why. No frame is made up from
what else is on the stack.
'''
import os
import re
import struct
from collections import namedtuple

from .dbgelf import Bad, evaluate
from .dbgsyms import KERNEL, Kernel

LIMIT = 64
_CONTEXT = 5            # list's lines before the line

# What an architecture needs: the registers by DWARF number (names as dbg.reg takes them), which one
# is the stack pointer, the return address and the frame pointer, those a call keeps, and how a frame is
# found without CFI, in user mode and in the kernel
Arch = namedtuple("Arch", "regs sp ra fp saved plain kernel svc")


class Frame:
    '''
    One frame: `index` (0 the innermost), `pc`, `sp` (None where not known), `kernel`, `how`, `sure`,
    `name` and `offset` of the function (None where no symbol holds the pc), `module`, and `file` and
    `line` (None without line information; the file as recorded, dbg.symbols.source() has the
    host's). `regs` are the registers known in it, by name: the callee-saved ones, mostly. `exact`: pc is
    the instruction that runs next, not a return address (the call is before it then).
    '''

    def __init__(self, index, pc, regs, kernel, how, sure, exact, sp):
        self.index, self.pc, self.regs, self.kernel = index, pc, regs, kernel
        self.how, self.sure, self.exact, self.sp = how, sure, exact, sp
        self.name = self.offset = self.module = self.file = self.line = None

    @property
    def where(self):
        '''name+0x12, module+0x12 or the address.'''
        if self.module is None:
            return f"{self.pc:#x}"
        return (self.name or self.module) + (f"+{self.offset:#x}" if self.offset else "")

    def __str__(self):
        text = f"#{self.index:<2} {'' if self.sure else '? '}{self.pc:#018x}"
        if self.module is not None:
            text += f" {self.where}"
            if self.name:
                text += f" ({self.module})"
        if self.file:
            text += f" at {self.file}:{self.line}"
        if self.how == "trap":
            text += "  [entered the kernel here]" if not self.kernel else "  [interrupted here]"
        return text if self.sure else text + f"  [guess: {self.how}]"

    def __repr__(self):
        return f"<{self}>"


class Backtrace(list):
    '''Frames, innermost first. `complete`: it goes to the outermost frame; `end`: why it ends.'''
    complete = False
    end = ""

    def __str__(self):
        lines = [str(f) for f in self]
        if not self.complete:
            lines.append(f"(ends here: {self.end})")
        return "\n".join(lines)


class _End(Exception):
    def __init__(self, why, complete=False):
        super().__init__(why)
        self.complete = complete


class _State(namedtuple("_State", "pc regs kernel exact")):
    '''A frame while unwinding: regs {DWARF number: value}, those known.'''

    @property
    def at(self):
        '''An address in the instruction that the frame is in: for a return address, the call.'''
        return self.pc if self.exact else self.pc - 1


def backtrace(dbg, cpu=None, limit=LIMIT):
    cpu = cpu or dbg.cpu
    out = Backtrace()
    walk = _Walk(dbg, cpu)
    state, how, sure = walk.first(), "registers", True
    seen = set()
    while True:
        out.append(walk.frame(len(out), state, how, sure))
        try:
            if len(out) >= limit:
                raise _End(f"the limit of {limit} frames")
            key = state.pc, tuple(sorted(state.regs.items()))
            if key in seen:
                raise _End("this frame came before: the stack is damaged, or was misread")
            seen.add(key)
            state, how, certain = walk.caller(state)
            sure = sure and certain
        except _End as e:
            out.end, out.complete = str(e), e.complete and sure
            return out


class _Walk:
    def __init__(self, dbg, cpu):
        self.dbg, self.cpu, self.syms = dbg, cpu, dbg.symbols
        self.arch = _ARCHES.get(dbg._panda.arch_name)
        self.order = dbg._panda.endianness

    def first(self):
        regs = {}
        if self.arch and self.dbg.word(self.cpu) == 8:
            regs = {n: self.dbg.reg(name, self.cpu) for n, name in self.arch.regs.items()}
        return _State(self.dbg.pc(self.cpu), regs, bool(self.dbg._panda.in_kernel(self.cpu)), True)

    def frame(self, index, state, how, sure):
        a = self.arch
        names = a.regs if a else {}
        f = Frame(index, state.pc, {names[n]: v for n, v in state.regs.items() if n in names},
                  state.kernel, how, sure, state.exact, state.regs.get(a.sp) if a else None)
        at = self.syms.at(state.at, self.cpu)
        if at is not None:
            f.name, f.module, f.offset = at.name, at.module, state.pc - at.base
        line = self.syms.line(state.at, self.cpu)
        if line:
            f.file, f.line = line
        return f

    def caller(self, state):
        '''(state, how, sure) of a state's caller. _End where there is none.'''
        if self.arch is None:
            raise _End(f"no unwinding on {self.dbg._panda.arch_name} yet")
        if not state.regs or self.dbg.word(self.cpu) != 8 and not state.kernel:
            raise _End("no unwinding of 32-bit code yet")
        if state.kernel:
            k = self.syms.kernel(self.cpu)
            if not isinstance(k, Kernel):
                raise _End(k)
            return self.arch.kernel(self, state, k)
        return self.user(state)

    def u(self, addr, size=8):
        data = self.dbg.read_some(addr, size, self.cpu)
        if len(data) < size:
            raise _End(f"the stack at {addr:#x} can't be read")
        return int.from_bytes(data, self.order)

    # ---- user mode
    def user(self, state):
        image = self.syms.image(state.at, self.cpu)
        if image is None:
            why = self.syms._osi()
            if why is None:
                raise _End(f"{state.pc:#x} is in no program file that is mapped here")
            raise _End(f"the process's mappings are not known ({why})")
        row = image.row(state.at)
        if row is not None:
            try:
                return self.cfi(state, row, image)
            except (Bad, KeyError) as e:            # KeyError: a register that is not known here
                broken = f"{image.name}: its unwind information needs " + \
                    (f"{self.arch.regs.get(e.args[0], e)}, not known here" if isinstance(e, KeyError)
                     else f"what is not supported ({e})")
                raise _End(broken) from None
        return self.arch.plain(self, state, image)

    def cfi(self, state, row, image):
        regs, a = state.regs, self.arch
        mask = (1 << 64) - 1

        def load(at, size):
            return self.u(at, size)
        if row.cfa[0] == "reg":
            cfa = regs[row.cfa[1]] + row.cfa[2] & mask
        else:
            # DW_OP_addr and the like are link-time addresses; compilers don't put them here
            cfa = evaluate(row.cfa[1], regs, load)
        new = {n: v for n, v in regs.items() if n in a.saved or row.signal}
        new[a.sp] = cfa
        for n, (kind, v) in row.rules.items():
            new.pop(n, None)
            if kind == "offset":
                new[n] = self.u(cfa + v & mask)
            elif kind == "val_offset":
                new[n] = cfa + v & mask
            elif kind == "register":
                if v in regs:
                    new[n] = regs[v]
            elif kind == "same":
                if n in regs:
                    new[n] = regs[n]
            elif kind == "expr":
                new[n] = self.u(evaluate(v, regs, load, stack=[cfa]))
            elif kind == "val_expr":
                new[n] = evaluate(v, regs, load, stack=[cfa])
        if row.rules.get(row.ra, ("",))[0] == "undefined":
            raise _End("the outermost frame", complete=True)
        if not state.exact and row.rules.get(row.ra, ("same",))[0] == "same" and \
                (regs.get(row.ra, 0) ^ state.pc) & (1 << 48) - 1 == 0:
            # it has made a call (not a system call), which left this frame's own pc there
            raise _End(f"{image.name} says that {a.regs[row.ra]} has the return address, and a call has changed it")
        pc = new.get(row.ra) if row.ra in row.rules else regs[row.ra]
        if pc is None:
            raise KeyError(row.ra)
        if row.signed_ra:
            pc &= (1 << 48) - 1
        if row.ra not in a.regs:
            new.pop(row.ra, None)
        return self.returned(pc, new, "cfi", True, exact=row.signal)

    def returned(self, pc, regs, how, sure, exact=False):
        '''The caller at a return address in user mode, if it is one.'''
        if pc == 0:
            raise _End("the outermost frame", complete=True)
        image = self.syms.image(pc if exact else pc - 1, self.cpu)
        if image is None or not image.executable(pc if exact else pc - 1):
            raise _End(f"the return address, {pc:#x}, is in no program file's code")
        if not exact and (s := image.symbol(pc)) is not None and s.addr == pc:
            # a signal handler returns to the first instruction of the code that ends it: no call is before it
            row = image.row(pc)
            exact = row is not None and row.signal
        return _State(pc, regs, False, exact), how, sure

    def outermost(self, state, image):
        '''Without CFI, a frame pointer of 0 marks the end; the program's entry point is one.'''
        s = image.symbol(state.at)
        for elf in image.elfs:
            if elf.entry and s and s.addr <= elf.entry + image.bias < s.addr + max(s.size, 1):
                raise _End("the outermost frame", complete=True)
        raise _End(f"{image.name} has no unwind information for {state.pc:#x}, and the frame pointer is 0")

    # ---- into user mode, and interrupted kernel code
    def trapped(self, pc, regs, kernel):
        exact = kernel or not self.dbg.read_some(pc - len(self.arch.svc), len(self.arch.svc),
                                                 self.cpu) == self.arch.svc
        return _State(pc, regs, kernel, exact), "trap", True


# ---- x86_64

def _x86_plain(walk, state, image):
    regs, sp = state.regs, state.regs.get(7)
    s = image.symbol(state.pc)
    if state.exact and s is not None and s.addr == state.pc and sp is not None:
        new = {n: regs[n] for n in walk.arch.saved if n in regs}
        return walk.returned(walk.u(sp), {**new, 7: sp + 8}, "entry", True)
    fp = regs.get(6)
    if fp == 0:
        walk.outermost(state, image)
    why = f"{image.name} has no unwind information for {state.pc:#x}"
    if fp is None or fp & 7 or sp is not None and fp < sp:
        raise _End(f"{why}, and rbp is no frame pointer")
    try:
        pc = walk.u(fp + 8)
        new = {6: walk.u(fp), 7: fp + 16}
        if not _after_call(walk.dbg.read_some(pc - 7, 7, walk.cpu)):
            raise _End("no call before it")
        return walk.returned(pc, new, "frame pointer", False)
    except _End as e:
        raise _End(f"{why}, and rbp leads to no return address") from e


def _after_call(code):
    '''Whether the 7 bytes before an address end in an x86 call.'''
    if len(code) < 7:
        return False
    if code[2] == 0xe8:
        return True
    # ff /2, by its length: the ModRM byte's mode, and a SIB byte for rm 4
    for n in (2, 3, 4, 6, 7):
        if code[-n] == 0xff and code[1 - n] >> 3 & 7 == 2:
            mode, rm = code[1 - n] >> 6, code[1 - n] & 7
            size = 2 + (rm == 4 and mode != 3) + {0: 4 * (rm == 5), 1: 1, 2: 4, 3: 0}[mode]
            if mode == 0 and rm == 4 and n > 2 and code[2 - n] & 7 == 5:
                size += 4
            if size == n:
                return True
    return False


def _x86_kernel(walk, state, k):
    regs, sp, bp = state.regs, state.regs.get(7), state.regs.get(6)
    entry = k.address("entry_SYSCALL_64")
    if len(regs) > 8 and entry and entry <= state.pc < entry + 256 and sp is not None and sp < KERNEL:
        # the system call's entry, before it has a stack: the program's registers are the vCPU's
        return walk.trapped(regs[2], {n: v for n, v in regs.items() if n not in (2, 11)}, False)
    orc = _orc(walk, k, state.at)
    if isinstance(orc, str):
        raise _End(orc)
    sp_off, bp_off, sp_reg, bp_reg, kind = orc
    if kind == "end":
        raise _End("the outermost frame", complete=True)
    base = {2: 1, 3: 5, 4: 6, 5: 7, 6: 10, 7: 13, 8: 6, 9: 7}.get(sp_reg)
    if base is None or kind is None:
        raise _End("the kernel's tables have no way out of this code")
    if base not in regs:
        raise _End(f"the kernel's tables need {walk.arch.regs[base]}, not known here")
    top = regs[base]
    if sp_reg == 9:
        top = walk.u(top) + sp_off
    elif sp_reg == 8:
        top = walk.u(top + sp_off)
    elif sp_reg in (4, 5):
        top += sp_off
    if kind == "call":
        new, pc = {7: top}, walk.u(top - 8)
        if bp_reg == 1:
            new[6] = walk.u(top + bp_off)
        elif bp_reg == 4 and bp is not None:
            new[6] = walk.u(bp + bp_off)
        elif bp is not None:
            new[6] = bp
        if not k.executable(pc - 1):
            raise _End(f"the return address, {pc:#x}, is not in the kernel's code")
        return _State(pc, new, True, False), "orc", True
    layout = k.struct("pt_regs")
    if not layout or "ip" not in layout:
        raise _End("the ISF has no pt_regs")
    at = top if kind == "regs" else top - layout["ip"]["offset"]
    saved = {n: walk.u(at + layout[f]["offset"]) for n, f in _PT_REGS.items()
             if kind == "regs" or f in ("ip", "sp")}
    pc = saved.pop("ip")
    cs = walk.u(at + layout["ip"]["offset"] + 8) & 0xffff       # as the CPU pushes them
    if kind != "regs":              # only what the CPU pushed; the others are as they were
        for n, v in regs.items():
            saved.setdefault(n, v)
    if cs & 3 == 0 and not k.executable(pc):
        raise _End(f"the interrupted address, {pc:#x}, is not in the kernel's code")
    if cs & 3 and cs != 0x33:
        raise _End("the program is 32-bit code")
    return walk.trapped(pc, saved, cs & 3 == 0)


def _orc(walk, k, addr):
    '''(sp offset, bp offset, sp register, bp register, kind) of the kernel's ORC entry for an address,
    or a str: why there is none.'''
    form = k.struct("orc_entry")
    first, last, table = (k.address("__start_orc_unwind_ip"), k.address("__stop_orc_unwind_ip"),
                          k.address("__start_orc_unwind"))
    if not form or not first or not table:
        return "this kernel has no ORC unwind tables (CONFIG_UNWINDER_ORC)"
    size = form[""]
    if k.start <= addr < k.end:
        # the table of addresses ends where the entries begin, at the latest
        count = ((last or table) - first) // 4
    else:
        m = k.module(addr)
        if m is None or not m[3] or not all(m[3]):
            return f"no unwind tables for {addr:#x}"
        first, table, count = m[3]
    lo, hi = 0, count
    while lo < hi:
        mid = (lo + hi) // 2
        at = first + 4 * mid
        off = walk.u(at, 4)
        if at + (off - (1 << 32) if off >> 31 else off) <= addr:
            lo = mid + 1
        else:
            hi = mid
    if not lo:
        return f"no unwind tables for {addr:#x}"
    raw = walk.dbg.read_some(table + size * (lo - 1), size, walk.cpu)
    if len(raw) < size:
        return "the kernel's unwind tables can't be read"

    def bits(name):
        f = form[name]
        v = int.from_bytes(raw[f["offset"]:f["offset"] + 2], "little")
        return v >> f["type"]["bit_position"] & (1 << f["type"]["bit_length"]) - 1
    kind = bits("type")
    if form["type"]["type"]["bit_length"] == 3:                 # 6.4+
        kind = {1: "end", 2: "call", 3: "regs", 4: "partial"}.get(kind)
    else:
        kind = {0: "call", 1: "regs", 2: "partial"}.get(kind)
        if bits("sp_reg") == 0 and "end" in form and bits("end"):
            kind = "end"
    sp_off = struct.unpack_from("<h", raw, form["sp_offset"]["offset"])[0]
    bp_off = struct.unpack_from("<h", raw, form["bp_offset"]["offset"])[0]
    return sp_off, bp_off, bits("sp_reg"), bits("bp_reg"), kind


# ---- AArch64

def _arm64_state(code, start, pc):
    '''
    Where a function keeps its return address at pc: "lr" (still, or again, in x30), "record" (in the
    frame record at x29), "gone" (it has made a call without a record: x29 is a caller's), or None where
    its code does not say; and, with a record, what the caller's sp is above x29, or None.
    code is the function's, from start.
    '''
    words = struct.unpack(f"<{len(code) // 4}I", code[:len(code) // 4 * 4])
    want = (pc - start) // 4
    if not 0 <= want < len(words):
        return None, None
    # the state before each instruction: where, whether x30 is saved, how far sp is below the caller's
    # (None: not known), and x29 when it is a record's address
    states, todo = {}, [(0, ("lr", False, 0, None))]
    jumps = set()                                   # and at jumps to an address in a register
    first, steps = 0, 1024 + 16 * len(words)
    while todo or jumps and want not in states:
        if not todo:        # a switch's cases: code that nothing else leads to, in the order it is in
            first = next(i for i in range(first, want + 1) if i not in states)
            todo = [(first, state) for state in jumps]
        i, state = todo.pop()
        while 0 <= i < len(words) and state not in states.setdefault(i, set()):
            states[i].add(state)
            steps -= 1
            if steps < 0:                           # e.g. a loop that moves sp: a new state each time
                return None, None
            where, saved, depth, up = state
            w = words[i]
            if depth is not None:
                depth = _arm64_sp(w, depth)
            if w & 0xfe407fff == 0xa8007bfd:                        # stp x29, x30, [sp, ...]
                saved = True
            elif w & 0xfe4003e0 == 0xa84003e0 and 30 in (w & 31, w >> 10 & 31) or \
                    w & 0xffe00fff == 0xf84007fe or w & 0xffc003ff == 0xf94003fe:
                # ldp with x30, ldr x30, from [sp, ...]
                where, saved = "lr", False
            elif w & 0xff8003ff == 0x910003fd and saved:            # add x29, sp, #n (mov x29, sp)
                where = "record"
                up = None if depth is None else depth - (w >> 10 & 0xfff)
            elif w >> 26 == 0x25 or w & 0xfffffc1f == 0xd63f0000:   # bl, blr
                if where == "lr":
                    where = "gone"          # it is on the stack somewhere, or this never returns
            state = where, saved, depth, up
            if w >> 26 == 5:                                        # b
                i += _signed(w & 0x3ffffff, 26)
                continue
            if w & 0xff000010 == 0x54000000 or w & 0x7e000000 == 0x34000000:    # b.cond, cbz, cbnz
                todo.append((i + _signed(w >> 5 & 0x7ffff, 19), state))
            elif w & 0x7e000000 == 0x36000000:                      # tbz, tbnz
                todo.append((i + _signed(w >> 5 & 0x3fff, 14), state))
            elif w & 0xfffffc1f in (0xd61f0000, 0xd65f0000) or w == 0xd69f03e0 or \
                    w & 0xffe0001f == 0xd4200000:                   # br, ret, eret, brk
                if w & 0xfffffc1f == 0xd61f0000:
                    jumps.add(state)
                break
            i += 1
    found = {s[0] for s in states.get(want, ())}
    if len(found) > 1:                              # past a call that does not return
        found.discard("gone")
    if len(found) != 1:
        return None, None
    where = found.pop()
    ups = {s[3] for s in states[want] if s[0] == where} if where == "record" else ()
    return where, ups.pop() if len(ups) == 1 else None


def _arm64_sp(w, depth):
    '''How far sp is below the caller's after an instruction, or None where it does not say.'''
    if w & 0xff8003ff in (0xd10003ff, 0x910003ff):              # sub/add sp, sp, #n
        n = (w >> 10 & 0xfff) << (12 if w >> 22 & 1 else 0)
        depth += n if w >> 30 & 1 else -n
    elif w & 0x3e0003e0 == 0x280003e0 and w >> 23 & 1:          # stp/ldp [sp, #n]! or [sp], #n
        size = 4 << (w >> 30) if w >> 26 & 1 else 8 if w >> 31 else 4
        depth -= _signed(w >> 15 & 0x7f, 7) * size
    elif w & 0x3b2007e0 == 0x380007e0:                          # str/ldr [sp, #n]! or [sp], #n
        depth -= _signed(w >> 12 & 0x1ff, 9)
    elif w & 0x7f80001f in (0x5100001f, 0x1100001f, 0x1200001f) or w & 0x7fe0001f in (0x4b20001f, 0x0b20001f):
        return None                                             # another way to set sp
    return depth if 0 <= depth < 1 << 16 else None


def _signed(v, bits):
    return v - (1 << bits) if v >> bits - 1 else v


def _arm64_step(walk, state, symbol, executable, what):
    '''The caller by the function's code. executable(address): whether a return can go there.'''
    regs = state.regs
    fp, lr = regs.get(29), regs.get(30)
    where = up = None
    if symbol is not None:
        size = min(state.pc + 4 - symbol.addr, 1 << 16)
        size = max(size, min(symbol.size, 1 << 16))
        code = walk.dbg.read_some(symbol.addr, size, walk.cpu)
        where, up = _arm64_state(code, symbol.addr, state.pc if state.exact else state.pc - 4)
        if not state.exact and where == "lr":       # it has made a call: x30 is not its own now
            where = None
    if where == "lr" and state.exact and lr is not None:
        if not executable(lr - 4):
            raise _End(f"the return address in x30, {lr:#x}, is not in code")
        # past its first instruction it may have changed the others
        keep = (*walk.arch.saved, 31) if symbol.addr == state.pc else (29,)
        return lr, {n: regs[n] for n in keep if n in regs}, "code", True
    if where == "gone":
        raise _End(f"{what}, and it keeps no frame record")
    if fp == 0:
        return None
    if fp is None or fp & 7:
        raise _End(f"{what}, and x29 is no frame pointer")
    new, pc = {29: walk.u(fp)}, walk.u(fp + 8)
    if pc and not executable(pc - 4):
        pc = pc | 0xffff << 48 if state.kernel else pc & (1 << 48) - 1      # a signed address
        if not executable(pc - 4):
            raise _End(f"{what}, and x29 leads to no return address")
    if where == "record" and up is not None:
        new[31] = fp + up
    return pc, new, "code" if where == "record" else "frame pointer", where == "record"


def _arm64_plain(walk, state, image):
    def executable(a):
        i = walk.syms.image(a, walk.cpu)
        return i is not None and i.executable(a)
    found = _arm64_step(walk, state, image.symbol(state.at), executable,
                        f"{image.name} has no unwind information for {state.pc:#x}")
    if found is None or not found[0]:
        walk.outermost(state, image)
    pc, regs, how, sure = found
    return walk.returned(pc, regs, how, sure)


def _arm64_kernel(walk, state, k):
    regs, fp = state.regs, state.regs.get(29)
    entry = k.address("__entry_text_start") or 0, k.address("__entry_text_end") or 0
    vectors = k.address("vectors")
    env = walk.dbg._panda.cpu_env(walk.cpu)
    layout, user = k.struct("pt_regs"), k.struct("user_pt_regs")
    if len(regs) > 20 and state.exact:              # the vCPU's own
        if vectors and vectors <= state.pc < vectors + 0x800 and state.pc % 0x80 == 0:
            # an exception's first instruction: nothing is saved yet
            pc, mode = env.elr_el[1], _spsr(env)
            if mode & 0x1f == 0:
                return walk.trapped(pc, {**regs, 31: env.sp_el[0]}, False)
            if mode & 0x10:
                raise _End("the program is 32-bit code")
            return walk.trapped(pc, regs, True)
        if entry[0] <= state.pc < entry[1]:
            raise _End("the kernel's entry code, where the registers are being saved")
    if fp is not None and fp and layout and "stackframe" in layout and user:
        zero = walk.u(fp) == 0 and walk.u(fp + 8) == 0
        if zero and not state.exact:
            return _arm64_regs(walk, k, fp - layout["stackframe"]["offset"], fp)
    s = k.symbol(state.at)
    if s is None:
        raise _End(f"{state.pc:#x} is not in the kernel's code")
    found = _arm64_step(walk, state, s[0], k.executable, "the code does not say where it returns to")
    if found is None:
        raise _End("the frame pointer is 0")
    pc, new, how, sure = found
    if not pc:                                      # the innermost function has the last record
        return _arm64_regs(walk, k, fp - layout["stackframe"]["offset"], fp) if layout and user and \
            "stackframe" in layout else _raise(_End("the ISF has no pt_regs"))
    return _State(pc, new, True, False), how, sure


def _raise(e):
    raise e


def _spsr(env):
    try:
        return env.banked_spsr[1]                   # SPSR_EL1's place
    except AttributeError:
        return 0


def _arm64_regs(walk, k, at, record):
    '''The registers that the kernel saved at an exception from a program (or, 6.13+, from itself).'''
    user = k.struct("user_pt_regs")
    kind = walk.u(record + 16) if k.struct("frame_record_meta") else None
    pc, mode = walk.u(at + user["pc"]["offset"]), walk.u(at + user["pstate"]["offset"])
    saved = {n: walk.u(at + user["regs"]["offset"] + 8 * n) for n in range(31)}
    saved[31] = walk.u(at + user["sp"]["offset"])
    if kind is not None and kind not in (1, 2):
        raise _End(f"a frame record of an unknown kind ({kind})")
    if kind == 2:                                   # FRAME_META_TYPE_PT_REGS
        if not k.executable(pc):
            raise _End(f"the interrupted address, {pc:#x}, is not in the kernel's code")
        return walk.trapped(pc, saved, True)
    if mode & 0x1f == 0x10:
        raise _End("the program is 32-bit code")
    if mode & 0xf or not pc:                        # a kernel thread: it was never in user mode
        raise _End("the outermost frame", complete=True)
    return walk.trapped(pc, saved, False)


_PT_REGS = {0: "ax", 1: "dx", 2: "cx", 3: "bx", 4: "si", 5: "di", 6: "bp", 7: "sp", 8: "r8", 9: "r9",
            10: "r10", 11: "r11", 12: "r12", 13: "r13", 14: "r14", 15: "r15", "ip": "ip"}
_ARCHES = {
    "x86_64": Arch({i: n for i, n in enumerate("RAX RDX RCX RBX RSI RDI RBP RSP R8 R9 R10 R11 R12 R13 "
                                               "R14 R15".split())},
                   7, 16, 6, (3, 6, 12, 13, 14, 15), _x86_plain, _x86_kernel, b"\x0f\x05"),
    "aarch64": Arch({**{i: f"X{i}" for i in range(29)}, 8: "XR", 16: "IP0", 17: "IP1", 18: "PR", 29: "FP",
                     30: "LR", 31: "SP"},
                    31, 30, 29, tuple(range(19, 30)), _arm64_plain, _arm64_kernel, b"\x01\0\0\xd4"),
}


# ---- names in commands and breakpoints

def place(dbg, name, cpu=None):
    '''The one Found that a breakpoint by name is for. ValueError when a module has several, or in
    kernel mode when the kernel and the program that called it both have one.'''
    found = dbg.symbols.find(name, cpu)
    if found[0].kernel and not found[-1].kernel:
        raise ValueError(f"{name}: say which one: " +
                         " or ".join(dict.fromkeys(f"{f.module}!{name}" for f in found)))
    same = [f for f in found if f.module == found[0].module]
    if len(same) > 1:
        raise ValueError(f"{name}: {len(same)} places in {found[0].module}: " +
                         ", ".join(f"{f.addr:#x}" for f in same[:16]))
    return found[0]


def named(text, scope=None):
    '''The name in a command's argument, which dbg.symbols.find() takes; None for an expression: a
    number that the prompt's scope has under that name, or an attribute (stop.pc). It looks nothing up.'''
    text = text.strip()
    if re.search(r"!|\.\w+:\d+$", text):
        return text
    m = re.fullmatch(r"([A-Za-z_]\w*)[\w.@]*(\+(0x[0-9a-fA-F]+|\d+))?", text)
    if m is None:
        return None
    scope = {"cpu": None, **(scope or {})}
    attribute = text[len(m[1]):len(m[1]) + 1] == "." and m[1] in scope
    value = scope.get(m[1])
    return None if attribute or hasattr(value, "__int__") and not isinstance(value, type) else text


def resolve(dbg, text, scope=None, code=False):
    '''The address that a command's argument stands for: a name's, or an expression's value. With code,
    a Thumb function's is odd, as dbg.disas() takes it.'''
    name = named(text, scope)
    if not name:
        return int(dbg.eval(text, scope))
    found = place(dbg, name)
    return found.addr | (code and found.thumb)


def source_text(dbg, file, line, count=2 * _CONTEXT + 1, here=None):
    '''Lines of a source file around one, numbered; "=>" at line `here`. str, or why there is none.'''
    path = dbg.symbols.source(file)
    if os.path.exists(path) and not os.path.isfile(path):       # e.g. a device, which has no end
        return f"{file}:{line}: {path}: not a file"
    try:
        with open(path, errors="replace") as f:
            lines = f.read().split("\n")
    except OSError as e:
        return f"{file}:{line}: {path}: {e.strerror} (dbg.symbols.map_source() says where it is)"
    first = max(1, line - _CONTEXT)
    return "\n".join([f"{file}:{line}"] + [
        f"{'=>' if n == here else '  '} {n:<5} {text}".rstrip()
        for n, text in enumerate(lines[first - 1:first - 1 + count], first)])


def cmd_bt(dbg, arg):
    return str(backtrace(dbg, limit=int(arg, 0) if arg else LIMIT))


def cmd_list(dbg, arg, scope):
    '''list [NAME | FILE:LINE | ADDRESS | #FRAME]'''
    pc = dbg.pc()
    if arg.startswith("#"):
        frames = backtrace(dbg, limit=int(arg[1:]) + 1)
        if len(frames) <= int(arg[1:]):
            return f"no frame {arg}"
        at = frames[-1].pc - (not frames[-1].exact)
    else:
        at = resolve(dbg, arg, scope) if arg else pc
    line = dbg.symbols.line(at)
    if line is None:
        return f"no line information for {dbg.symbols.name(at) or hex(at)}"
    return source_text(dbg, line.file, line.line, here=line.line if at == pc or arg[:1] == "#" else None)
