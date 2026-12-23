'''
The Debug Adapter Protocol's stack frames, sources and source breakpoints on panda.dbg's symbols: what
dap.Session answers for stackTrace, for the scopes and variables of a frame that is not the innermost,
and for setBreakpoints.

A frame's id is its index << 16 plus its thread's number, so that the innermost frame's is the thread's.
'''
import os
import re

FRAME = 1 << 16


def _base(session, what="linesStartAt1"):
    '''What the client counts lines, or columns, from: 1, unless it said 0.'''
    return 0 if session._client.get(what) is False else 1


def stack_trace(session, cpu, args):
    dbg = session.dbg
    trace = _trace(session, cpu)
    first, levels = args.get("startFrame") or 0, args.get("levels") or None
    rows = []
    for f in trace[first:first + levels if levels else None]:
        mode = "kernel" if f.kernel else "user"
        row = {"id": f.index * FRAME + cpu.cpu_index + 1, "line": 0, "column": 0,
               "name": f"{f.where} ({f.module or mode})" + ("" if f.sure else " [guess]"),
               "instructionPointerReference": session._ref(f.pc, cpu)}
        if f.file:
            path = os.path.abspath(dbg.symbols.source(f.file))
            row.update(line=f.line - 1 + _base(session), column=_base(session, "columnsStartAt1"), source={"name": os.path.basename(path), "path": path})
            if not os.path.isfile(path):
                row["source"]["presentationHint"] = "deemphasize"
        if not f.sure:
            row["presentationHint"] = "subtle"
        rows.append(row)
    if not trace.complete and trace and rows and rows[-1]["id"] // FRAME == len(trace) - 1:
        told = session.__dict__.setdefault("_told", set())
        why = re.sub("0x[0-9a-f]+", "", trace.end)
        if why not in told:                 # once each: it would come at every stop
            told.add(why)
            session._say(f"the call stack ends early: {trace.end}\n")
    return {"stackFrames": rows, "totalFrames": len(trace)}


def _trace(session, cpu):
    '''The vCPU's Backtrace, kept while the stop lasts: an editor asks for it in pieces.'''
    stop = session.dbg.stop_info
    kept = session.__dict__.get("_traces")
    if kept is None or kept[0] is not stop:
        kept = session._traces = stop, {}
    key = cpu.cpu_index, session.dbg.pc(cpu), session.dbg.sp(cpu)
    if key not in kept[1]:
        kept[1][key] = session.dbg.bt(cpu)
    return kept[1][key]


def frame(session, number):
    '''(vCPU, Frame) of a frame id past the innermost, or None.'''
    from .dap import Refused, _int
    index, thread = divmod(_int(number, "frame"), FRAME)
    if index == 0:
        return None
    cpu = session._cpu(thread)
    trace = _trace(session, cpu)
    if index >= len(trace):
        raise Refused(f"no frame {number}")
    return cpu, trace[index]


def scopes(f, number):
    return {"scopes": [{"name": "Registers known in this frame", "presentationHint": "registers",
                        "variablesReference": number * 16, "expensive": False,
                        "namedVariables": len(f.regs) + 1}]}


def variables(session, args):
    '''The registers of an outer frame, or None when the reference is not to one.'''
    ref = args.get("variablesReference")
    if type(ref) is not int or ref < 16 * FRAME or ref % 16:
        return None
    cpu, f = frame(session, ref // 16)
    size = session.dbg.word(cpu)
    regs = [("pc", f.pc), *f.regs.items()]
    return {"variables": [{"name": n, "value": f"{v:#0{2 * size + 2}x}", "variablesReference": 0,
                           "memoryReference": session._ref(v, cpu),
                           "presentationHint": {"attributes": ["readOnly"]}} for n, v in regs]
            if args.get("filter") != "indexed" else []}


def set_breakpoints(session, args):
    '''Source breakpoints: in the process that the VM is stopped in, or the kernel.'''
    source = (args.get("source") or {}).get("path") or ""
    mine = session.__dict__.setdefault("_source_breakpoints", {})
    before, kept, answer = mine.get(source, {}), {}, []
    for b in args.get("breakpoints") or ():
        key = b.get("line"), b.get("condition") or None, b.get("hitCondition") or None
        try:
            bp = kept.get(key) or before.get(key)
            if bp is None:
                line = key[0] + 1 - _base(session) if type(key[0]) is int else key[0]
                bp = _source_breakpoint(session, source, line, *key[1:])
            kept[key] = bp
            answer.append({"id": bp.id, "verified": True, "line": bp.line - 1 + _base(session),
                           "instructionReference": f"{bp.addr:#x}"})
        except Exception as e:
            answer.append({"verified": False, "message": str(e)})
    for key, bp in before.items():
        if key not in kept:
            bp.delete()
    mine[source] = kept
    return {"breakpoints": answer}


def _source_breakpoint(session, path, line, condition, hits):
    from .dap import Refused, _int
    dbg = session.dbg
    _int(line, "line")
    if not dbg.can_break:
        raise Refused("no breakpoints on this machine")
    if dbg.stop_info is None:
        raise Refused("stop the VM in the program first: its files are found in the running process")
    symbols, recorded = dbg.symbols, None
    for prefix, to in reversed(symbols.sources):        # back from the host's path
        to = os.path.abspath(to)
        if os.path.abspath(path).startswith(to.rstrip("/") + "/"):
            recorded = os.path.join(prefix, os.path.relpath(os.path.abspath(path), to))
            break
    where = f"{recorded or path}:{line}"
    bp = dbg.breakpoint(where, cond=session._cond(condition, hits))
    bp.line = int(symbols.find(where)[0].name.rpartition(":")[2])      # the next one with code
    return bp


def all_breakpoints(session):
    '''The client's source breakpoints.'''
    return [bp for kept in session.__dict__.get("_source_breakpoints", {}).values() for bp in kept.values()]
