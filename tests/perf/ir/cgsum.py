#!/usr/bin/env python3
"""cgsum.py: per-op host instruction counts from ir_gate.py runs (one directory per run).

  cgsum.py total OUT...              per window: Ir per guest op of the vCPU thread (and the rest)
  cgsum.py diff BASE OUT WINDOW [K]  per-function self Ir and calls per op, OUT minus BASE, the K
                                     largest differences (default 40)
  cgsum.py json OUT...               the totals as JSON lines (for gate scripts)

A guest op is one syscall: scwork's pipe and zero windows make 2 syscalls per iteration, the rest 1
(UNITS below). The vCPU thread is the thread with the most Ir in the window. Self Ir per function
is exclusive cost; JIT code (no symbol) is '???'.
"""
import glob, json, os, re, sys
from collections import defaultdict

UNITS = {"pipe": 2, "zero": 2, "c32-pipe": 2, "c32-zero": 2}     # syscalls per loop iteration; others 1


def load(path):
    """self Ir and call counts per function, total Ir, and the header."""
    names, selfir, calls, hdr = {}, defaultdict(int), defaultdict(int), {}
    callincl = defaultdict(int)     # inclusive Ir of the calls to each function
    fn = cfn = None
    skip = False
    total = 0
    for line in open(path, errors="replace"):
        c = line[:1]
        if c.isdigit() or c in "+-*":
            if skip:
                skip = False
                parts = line.split()
                if len(parts) >= 2:
                    callincl[cfn] += int(parts[1])
                continue
            parts = line.split()
            if len(parts) >= 2:
                v = int(parts[1])
                selfir[fn] += v
                total += v
            continue
        if line.startswith(("fn=", "cfn=")):
            key, rest = line.rstrip("\n").split("=", 1)
            m = re.match(r"\((\d+)\)(?: (.*))?$", rest)
            if m:
                if m.group(2):
                    names[m.group(1)] = m.group(2)
                name = names.get(m.group(1), m.group(1))
            else:
                name = rest
            if key == "fn":
                fn = name
            else:
                cfn = name
            continue
        if line.startswith("calls="):
            calls[cfn] += int(line.split("=", 1)[1].split()[0])
            skip = True     # the next cost line is the call's inclusive cost
            continue
        m = re.match(r"(part|thread|desc|totals|summary): ?(.*)", line)
        if m:
            hdr.setdefault(m.group(1), []).append(m.group(2).strip())
    return {"self": selfir, "calls": calls, "callincl": callincl, "total": total, "hdr": hdr}


TRANSLATE = "tb_gen_code"   # TCG translation: what a window spends translating, not running


def translate_ir(prof):
    return sum(v for f, v in prof["callincl"].items() if short(f) == TRANSLATE)


def windows(out):
    """[(window dict, vcpu profile, other threads' total)] in dump order."""
    W = json.load(open(os.path.join(out, "windows.json")))
    files = sorted(glob.glob(os.path.join(out, "cg.out*")))
    byp = defaultdict(list)
    for f in files:
        m = re.search(r"cg\.out\.(\d+)-(\d+)$", f)
        if m:
            byp[int(m.group(1))].append(f)
    res = []
    for w in W:
        profs = [load(f) for f in byp.get(w["dump"], [])]
        if not profs:
            continue
        profs.sort(key=lambda d: -d["total"])
        res.append((w, profs[0], sum(d["total"] for d in profs[1:])))
    return res


def per_op(w):
    return w["n"] * UNITS.get(w["name"], 1)


def cmd_total(outs, as_json=False):
    if not as_json:
        print("| run | window | n | vCPU Ir/op | other threads Ir/op |")
        print("|---|---|---|---|---|")
    for o in outs:
        for w, v, rest in windows(o):
            n = per_op(w)
            if as_json:
                print(json.dumps({"run": o, "window": w["name"], "n": n, "ir_per_op": v["total"] / n,
                                  "other_per_op": rest / n}))
            else:
                print("| %s | %s | %d | %.1f | %.1f |" % (os.path.basename(o.rstrip("/")), w["name"],
                                                          n, v["total"] / n, rest / n))


def short(f):
    return f.split(":")[-1] if f else "?"


def cmd_diff(base, out, win, k=40):
    """(window -0, the empty one, has no ops: per op there means per op of the full window)"""
    A = {w["name"]: (w, v) for w, v, _ in windows(base)}
    B = {w["name"]: (w, v) for w, v, _ in windows(out)}
    (wa, a), (wb, b) = A[win], B[win]
    na, nb = per_op(wa) or 1, per_op(wb) or 1
    print("window %s: %s %.1f Ir/op, %s %.1f Ir/op, delta %+.1f (%+.2f%%)" % (
        win, os.path.basename(base.rstrip("/")), a["total"] / na, os.path.basename(out.rstrip("/")),
        b["total"] / nb, b["total"] / nb - a["total"] / na, 100 * (b["total"] / nb / (a["total"] / na) - 1)))
    rows = []
    for f in set(a["self"]) | set(b["self"]) | set(a["calls"]) | set(b["calls"]):
        sa, sb = a["self"].get(f, 0) / na, b["self"].get(f, 0) / nb
        ca, cb = a["calls"].get(f, 0) / na, b["calls"].get(f, 0) / nb
        rows.append((abs(sb - sa), f, sa, sb, ca, cb))
    rows.sort(key=lambda r: -r[0])
    print("| function | base self Ir/op | self Ir/op | delta | base calls/op | calls/op |")
    print("|---|---|---|---|---|---|")
    for d, f, sa, sb, ca, cb in rows[:k]:
        print("| %s | %.1f | %.1f | %+.1f | %.2f | %.2f |" % (short(f)[:60], sa, sb, sb - sa, ca, cb))


if __name__ == "__main__":
    c = sys.argv[1]
    if c == "total":
        cmd_total(sys.argv[2:])
    elif c == "json":
        cmd_total(sys.argv[2:], True)
    elif c == "diff":
        cmd_diff(sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5]) if len(sys.argv) > 5 else 40)
