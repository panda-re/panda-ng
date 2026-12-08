#!/usr/bin/env python3
"""The process status records' decision, host-only: the engine's code against a table.

Run: python3 tests/static/proc_status.py   (a C compiler; no engine build or guest)

pf_status_decide and panda_why_name are cut out of engine/src/panda/src/panda_proc.c, with the
status types from include/panda/panda_api.h and the reason codes from include/panda/proc-provider.h,
and compiled into a program that prints the record for each case below:
- no provider, or one that cannot report task switches: pending (no_provider), and after startup
  in strict mode unavailable (strict_unbound);
- the provider's can_follow: NO is unavailable with its code (other when it gives none) and its
  text, PENDING is pending (provider_pairing), YES is active, with a note when names are re-read;
- every panda_why has a name, and an unknown code is "unknown".
And the records cost nothing where nothing asks: no dispatch path (the callback dispatchers, the
task-switch reports, the hooks plugin) calls a status function.
"""
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

PANDA_TEST = dict(area="process-filters", tier="static", needs=["cc"], nix_check="proc-status")

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "engine/src"


def function(text, name):
    m = re.search(r'^\w[^\n]*\b' + re.escape(name) + r'\([^;]*?\)\s*\{', text, re.M)
    assert m, name
    return text[m.start():text.index('\n}', m.end()) + 2]


def block(text, start, end):
    i = text.index(start)
    return text[i:text.index(end, i) + len(end)]


proc = (SRC / "panda/src/panda_proc.c").read_text()
api = (SRC / "include/panda/panda_api.h").read_text()
provider = (SRC / "include/panda/proc-provider.h").read_text()

why = block(provider, "typedef enum panda_why {", "} panda_why;")
codes = re.findall(r'^\s+(PANDA_WHY_\w+)', why, re.M)
follow = block(provider, "enum {\n    PANDA_PROC_FOLLOW_NO", "};")
types = block(api, "typedef enum panda_watch_state {", "} panda_watch_state;") + "\n" + \
    block(api, "typedef struct PandaWatchStatus {", "} PandaWatchStatus;")
decide_in = block(proc, "typedef struct PfStatusIn {", "} PfStatusIn;")

CASES = [
    # name, prov, usable, follow, code, why, after_startup, strict, reread
    ("none", None, 0, 0, 0, None, 0, 1, 0),
    ("none-after-lax", None, 0, 0, 0, None, 1, 0, 0),
    ("none-after-strict", None, 0, 0, 0, None, 1, 1, 0),
    ("unusable", "p", 0, 1, 0, None, 0, 1, 0),
    ("pairing", "p", 1, 0, "PANDA_WHY_PROVIDER_PAIRING", None, 0, 1, 0),
    ("pairing-nocode", "p", 1, 0, 0, None, 0, 1, 0),
    ("mismatch", "p", 1, -1, "PANDA_WHY_ISF_MISMATCH", "the ISF is not this kernel's: x", 1, 1, 0),
    ("cap", "p", 1, -1, "PANDA_WHY_CAP_MISSING", "the current task is not available", 0, 1, 0),
    ("no-nocode", "p", 1, -1, 0, None, 0, 1, 0),
    ("yes", "p", 1, 1, 0, None, 1, 1, 0),
    ("yes-reread", "p", 1, 1, 0, None, 0, 1, 1),
]
WANT = {
    "none": (1, "no_provider", "engine", "no process provider is registered"),
    "none-after-lax": (1, "no_provider", "engine", "still none after startup"),
    "none-after-strict": (2, "strict_unbound", "engine", "strict mode failed it"),
    "unusable": (1, "no_provider", "engine", "p cannot report task switches"),
    "pairing": (1, "provider_pairing", "p", "has not paired"),
    "pairing-nocode": (1, "provider_pairing", "p", "has not paired"),
    "mismatch": (2, "isf_mismatch", "p", "p cannot follow tasks: the ISF is not this kernel's: x"),
    "cap": (2, "cap_missing", "p", "the current task is not available"),
    "no-nocode": (2, "other", "p", "no reason given"),
    "yes": (0, "none", "p", ""),
    "yes-reread": (0, "none", "p", "names are read again at every task switch"),
}


def cstr(v):
    return "NULL" if v is None else '"' + v.replace('"', '\\"') + '"'


def main():
    cases = "\n".join(
        f'    {{ PfStatusIn in = {{ {cstr(p)}, {u}, {f}, {c}, {cstr(w)}, {a}, {s}, {r} }};\n'
        f'      PandaWatchStatus o; int st = pf_status_decide(&in, &o);\n'
        f'      printf("%s\\t%d\\t%d\\t%s\\t%s\\t%s\\n", "{n}", st, o.state, panda_why_name(o.code), o.source, o.reason); }}'
        for n, p, u, f, c, w, a, s, r in CASES)
    names = "\n".join(f'    printf("code\\t%d\\t%s\\n", {c}, panda_why_name({c}));' for c in codes)
    prog = f"""#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
{follow}
{why}
{types}
{decide_in}
{function(proc, 'panda_why_name')}
{function(proc, 'pf_status_decide')}
int main(void)
{{
{cases}
{names}
    printf("code\\t%d\\t%s\\n", 999, panda_why_name(999));
    printf("code\\t%d\\t%s\\n", -1, panda_why_name(-1));
    return 0;
}}
"""
    with tempfile.TemporaryDirectory() as d:
        c, exe = os.path.join(d, "t.c"), os.path.join(d, "t")
        open(c, "w").write(prog)
        subprocess.run([os.environ.get("CC", "cc"), "-std=gnu11", "-Wall", "-Werror", "-Wno-unused-function",
                        "-fsanitize=address,undefined", "-o", exe, c], check=True)
        out = subprocess.run([exe], check=True, capture_output=True, text=True).stdout
    errors = []
    got = {}
    for line in out.splitlines():
        f = line.split("\t")
        if f[0] == "code":
            if int(f[1]) in (999, -1):
                if f[2] != "unknown":
                    errors.append(f"panda_why_name({f[1]}) is {f[2]!r}, not 'unknown'")
            elif f[2] == "unknown":
                errors.append(f"panda_why code {f[1]} has no name")
            continue
        got[f[0]] = (int(f[1]), int(f[2]), f[3], f[4], f[5])
    for n, (state, code, source, text) in WANT.items():
        g = got.get(n)
        if not g or g[0] != state or g[1] != state or g[2] != code or g[3] != source or text not in g[4] \
                or (text == "" and g[4]):
            errors.append(f"{n}: got {g}, want state {state}, {code}, {source}, reason with {text!r}")
    # Pay for use: nothing on a dispatch path asks for a status.
    status_fns = ["panda_proc_watch_status", "panda_proc_filter_status_of", "panda_proc_mask_status",
                  "panda_callback_type_status", "panda_callback_status", "pf_status_in", "pf_status_decide"]
    hot = {
        "panda/src/cb-support.c": None, "panda/src/callbacks-int.h": None,
        "panda/src/panda_proc.c": ["pf_resolve", "pf_lookup", "pf_set", "panda_proc_task_switched",
                                   "panda_proc_program_started", "panda_proc_renamed",
                                   "panda_proc_filter_note", "panda_proc_filter_mask",
                                   "panda_proc_filter_match"],
    }
    for path, fns in hot.items():
        p = SRC / path
        if not p.exists():
            continue
        text = p.read_text()
        bodies = [function(text, f) for f in fns] if fns else [text]
        for b in bodies:
            for fn in status_fns:
                if re.search(r'\b' + fn + r'\s*\(', b):
                    errors.append(f"{path}: a dispatch path calls {fn}")
    hooks = ROOT / "plugins/hooks/hooks.cpp"
    for fn in status_fns:
        if hooks.exists() and re.search(r'\b' + fn + r'\s*\(', hooks.read_text()):
            errors.append(f"plugins/hooks/hooks.cpp calls {fn}")
    for e in errors:
        print("FAIL:", e)
    print(f"proc_status: {len(CASES)} cases, {len(codes)} codes, {'FAIL' if errors else 'PASS'}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
