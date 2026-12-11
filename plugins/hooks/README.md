Plugin: Hooks
===========

Summary
-------
Calls a function right before the guest executes the instruction at a given virtual address. The
address can be anywhere in a block, not just its start. pandare2's `panda.hook` uses it, and so do
`syscalls2` and `osi_linux`.

It is built on the engine's address hooks (`panda/address-hook.h`, over `accel/tcg/hooks.c`): one
engine hook per hooked address, whose callback filters the hooks added there by asid,
kernel/user mode and process, in C, and calls them. Code on pages without hooks is not instrumented and keeps
its shared (CF_PCREL) translations. TCG only: once the machine runs under KVM, the engine refuses
a new hooked address and `add_hook` returns `-ENOTSUP` (below). Hooks added before the
accelerator is known are kept but never run under KVM.

Loading the plugin makes the engine translate for hooks from then on (`panda_address_hooks_prepare`):
a compare per translated instruction, nothing per executed one. In return the first hook added
while the guest runs invalidates only the blocks that contain it, as every later one does, instead
of flushing all translated code. Load it before the guest runs to get that; loaded later, it
flushes the translated code once.

Arguments
---------

None.

Dependencies
------------

None. A hook's `asid` is compared with the engine's `panda_current_asid`.

A hook with a process filter (below) needs the engine's process provider, which `osi_isf`
registers. Hooks does not load it: `osi_isf` needs the kernel's ISF, which hooks has no way to
know, and `osi_isf` itself adds hooks. Such a hook can be added before the provider loads: its
filter waits (pending) and the hook runs once the provider registers. A filter that still has no
provider once startup is over is named in the startup report (and fails startup in strict mode).
Hooks without one work as before and never touch the process filters.

APIs and Callbacks
------------------

```
int add_hook(struct hook*)
```

Adds a hook. The plugin copies the struct, so the caller's copy can go away, and changes to it
after `add_hook` returns do nothing: to disable a hook, set `enabled = false` on the `struct hook`
its callback gets (the plugin's copy), from the callback or from a pointer kept from it. Returns 0, or a
negative errno when the hook is not added:

- its process filter spec is refused (`-EOPNOTSUPP`: the provider cannot follow tasks;
  `-ENOSPC`: 64 filters registered; `-EINVAL`: a bad spec);
- the engine refuses the address (`panda_address_hook_insert` returns NULL): `-ENOTSUP` once the
  machine runs under an accelerator other than TCG (KVM). The engine prints the reason once.

Nothing of a refused hook is left behind: no copy, no filter, and the address stays unhooked.

Adding the same hook at the same address again is ignored while the first is enabled: the same
function, `asid`, `km`, `proc_mask` and `context`. The same function with another `context` or
`km` is another hook. A hook with a `proc` spec is always added, with a filter of its own. A hook
added disabled is ignored: nothing could enable the plugin's copy.

```
void enable_hooking()
void disable_hooking()
```

Turn every hook on and off at once, from the next hit. Hooking is on when the plugin loads. With
several vCPUs, a hook whose callback was already running on another vCPU when
`disable_hooking()` returned may still finish; none starts after.

Unloading the plugin removes its engine hooks while the vCPUs are paused, before the library is
closed: no hook runs once the unload has happened. An unload asked for from a vCPU's callback
(a hook, a hypercall) happens a little later, in the main loop, so hooks can still run until then.

Events
------

`hooks.hit` (`hooks_events.h`), in the PANDA event registry (`panda/events.h`): emitted after a
hook's function ran, once per hook per hit, with `cpu`, `tb`, `pc` and `hook`. Observers only,
in analysis, fuzz and record/replay. It is emitted only while something is subscribed.

```C
#include "hooks/hooks_events.h"

static void on_hit(void *ctx, void *args, void *data)
{
    struct panda_hooks_hit_args *a = args;
    printf("hook at 0x%" PRIx64 "\n", a->pc);
}

panda_subscribe(self, panda_hooks_hit_event(), on_hit, NULL, PANDA_MODE_ANALYSIS,
                PANDA_SUB_OBSERVE);
```

The plugin has no `add_symbol_hook` (classic PANDA's hook on a symbol, through `dynamic_symbols`,
which panda-ng doesn't ship), so pandare2's `hook_symbol` and `hook_symbol_resolution` don't work.

Hook callbacks
--------------

Every hook runs right before the instruction at its address and is called as

```C
void fn(CPUState *cpu, TranslationBlock *tb, struct hook *h);  // hook_func_t
```

`tb` is the translated block that contains the hooked instruction, `h` the plugin's copy of the
hook. There are no callback types: classic PANDA's `type` field and `cb` union are gone (every
type ran before the instruction anyway, so `after_block_exec`, `before_block_translate` and the
others did not do what their names said). A caller that set `h.type` or a `cb.<member>` fails to
build until it sets `h.cb` instead.

The asid, mode and process are compared when the instruction runs. At one address, hooks with an asid run
before those with asid 0, each in the order they were added. General-purpose registers are
current in the CPU state and may be written; the program counter is not (it holds what the block
left there).

Changes made to the hook in the callback are kept: there is one copy, shared by every vCPU. A
hook disabled in its callback, or through a pointer kept from one, is removed at its next hit.

struct hook
-----------

| field | meaning |
|---|---|
| `addr` | the virtual address of the instruction to hook |
| `asid` | run only when `panda_current_asid` equals this; 0 for every address space |
| `cb` | the function (`hook_func_t`, above) |
| `km` | `MODE_ANY`, `MODE_KERNEL_ONLY` or `MODE_USER_ONLY` |
| `enabled` | false disables the hook, which is then removed |
| `context` | free for the caller |
| `proc_mask` | process filter ids (bit `id` for each `panda_proc_filter_add` id): run only while the vCPU's current process satisfies one of them; 0 for every process |
| `proc` | a `PandaProcFilterSpec` (`panda_api.h`), or NULL: `add_hook` adds that filter and sets its bit in the plugin's copy; the filter belongs to the hook and is removed with it |

Callers that fill the struct field by field start from a zeroed one (`= {0}`, `memset`): 0 and
NULL in the two process fields mean no process filter.

Process filters
---------------

A process filter is the engine's (`panda_proc_filter_add` in `panda_api.h`, "Process filters" in
docs/guides/snapshots.md): by pid, by name or name prefix, or by exact process (pid and start
time). Per vCPU, the engine keeps a mask of the filters the current process satisfies, evaluated
at task switches and program starts that the provider reports, so a hook in a program that execs
into a matching name runs from its first instruction.

A hook gets one in either of two ways:

- `proc_mask`: the bits of filters the caller made, and keeps. Removing the filter is the
  caller's business; its bit then matches nothing, until a new filter gets the same id.
- `proc`: a spec. Hooks adds the filter when the hook is added and removes it when the hook is
  removed (disabled) or the plugin unloads. The caller's spec is only read during the call.

If the provider unloads, the filters stay registered but no process satisfies them: hooks with a
process filter stop running, the others go on. A provider loaded again adopts them.

Cost: a site whose hooks have no process filter never reads the mask. A site with one reads the
vCPU's mask once per hit, at its first filtered hook (one load, no lock), and tests each filtered
hook's bits. The address is
still hooked for every process: the engine's address hooks are per address, not per vCPU, so
skipping a site while no vCPU's process matches would mean removing and inserting its engine hook
at task switches.

From C:

```C
PandaProcFilterSpec spec = {0};
spec.kind = PANDA_PROC_FILTER_NAME;
spec.name = "httpd";                 /* comma-separated names */

struct hook h = {0};
h.addr = addr;
h.cb = my_hook;
h.km = MODE_USER_ONLY;
h.enabled = true;
h.proc = &spec;                      /* or: h.proc_mask = 1ull << id, id from panda_proc_filter_add */
if (add_hook(&h) < 0) {
    /* not added: the provider cannot follow tasks, or no filter slot */
}
```

From Python:

```python
panda.load_plugin("osi", {"disable-autoload": "true"})
panda.load_plugin("osi_isf", {"isf": isf})

@panda.hook(addr, kernel=False, procname="httpd")      # or pid=1234
def h(cpu, tb, hook):
    ...

fid = panda.proc_filter_add(prefix="worker")
@panda.hook(addr, kernel=False, proc_filter=fid)        # an id, or a list of ids (any matches)
def h2(cpu, tb, hook):
    ...
```

Without a provider, `panda.hook(..., procname=...)` loads osi and osi_isf itself when it can (as
for `proc_filter_add`: a Linux guest and an ISF from `generic=`); otherwise the hook waits for one,
with a warning that names what was missing. `tests/hooks_proc.py` is the guest test.
`panda.hook` returns a handle whose `proc_filter` can be changed later ("Hooks by id").

Hooks by id
-----------

`add_hook` hands the caller nothing to refer to the plugin's copy by: a hook can only be removed by
disabling it from its own function. `add_hook_id` adds the hook the same way and returns an id
(> 0), or `-errno` as `add_hook`:

| function | does |
|---|---|
| `int64_t add_hook_id(struct hook *h)` | add a copy of `h` (which must be enabled: `-EINVAL` otherwise); never merged with an equal hook already there |
| `int remove_hook(int64_t id)` | remove it now; its function is not called again once this returns, except by a vCPU already in it |
| `int set_hook_proc_mask(int64_t id, uint64_t proc_mask)` | replace its `proc_mask` (0: every process); a filter made for its `proc` spec is kept, but its bit is not set again |
| `bool hook_live(int64_t id)` | whether it is still there: false once removed, disabled in its function, or the plugin unloaded |

`remove_hook` and `set_hook_proc_mask` return 0, or `-ENOENT` once the plugin has dropped the
hook: after `remove_hook`, or after a hit at its address found it disabled (a hook disabled in its
function is dropped as that function returns). A hook disabled from outside its function is
dropped at its address's next hit; until then `remove_hook` removes it and returns 0, and
`hook_live` already returns false. All of them can be called from any thread, including from a
hook's function. An id is never reused.

pandare2's `panda.hook` uses them: it returns a `Hook` handle, with `enable()`, `disable()`,
`delete()` and a `proc_filter` to read or replace:

```python
h = panda.hook(addr, kernel=False, procname="httpd")(fn)
h.proc_filter = [fid, h.proc_filter[0]]     # filter ids; None: every process
h.disable(); h.enable(); h.delete()
```

Example
-------

From Python (`tests/hookalias.py`):

```python
@panda.hook(pc, kernel=False)
def h(cpu, tb, hook):
    print(f"hit 0x{hook.addr:x}")
    hook.enabled = False    # once
```

`panda.hook(addr, enabled=True, kernel=None, asid=None, *, observe_only=False, proc_filter=None,
procname=None, pid=None)`: `kernel=True` or `False` sets `km`, `asid` filters as above, and the
last three set a process filter ("Process filters"). It returns a `Hook` handle ("Hooks by id"),
which calls the function when called. It no longer takes `cb_type`, and the arguments from
`observe_only` on are keyword-only, so an old call that passed `cb_type` fifth raises TypeError. A
hook the plugin does not add raises RuntimeError with the reason; under KVM `panda.hook` raises
NotImplementedError before it gets there.
`python/examples/proc_start.py` hooks each program's entry point.

From C, as `osi_linux` does:

```C
void *hooks = panda_get_plugin_by_name("hooks");
if (hooks == NULL) {
    panda_require("hooks");
    hooks = panda_get_plugin_by_name("hooks");
}
int (*add_hook)(struct hook *) = (int (*)(struct hook *))dlsym(hooks, "add_hook");

struct hook h = {0};
h.addr = addr;
h.asid = 0;
h.cb = my_hook;                     // void my_hook(CPUState *, TranslationBlock *, struct hook *)
h.km = MODE_ANY;
h.enabled = true;
add_hook(&h);
```
