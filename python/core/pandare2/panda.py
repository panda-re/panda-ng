"""
This module simply contains the Panda class.
"""

from sys import version_info, exit

if version_info[0] < 3:
    print("Please run with Python 3!")
    exit(0)

import platform

import json
import re
import socket
import select
import threading

import readline
# XXX: readline is unused but necessary. We need to load python
# readline, to preempt PANDA loading another version. PANDA
# seems to work with python's but not vice-versa. This allows for
# stdio interactions later (e.g., pdb, input())  without segfaults

from os.path import realpath, exists, abspath, isfile, dirname, isdir, join as pjoin
from os import getenv, environ, path, access, fspath, PathLike, R_OK, W_OK
from random import randint
from time import time
from math import ceil
from shlex import quote as shlex_quote, split as shlex_split
from time import sleep
from cffi import FFI
import functools
from functools import lru_cache
from sys import _getframe
from struct import unpack as struct_unpack

from .utils import progress, warn, make_iso, debug, blocking, GArrayIterator, plugin_list
from .panda_expect import Expect
from .asyncthread import AsyncThread
from .qcows_internal import Qcows
from .callbacks import unavailable, tcg_only, ABORTS, PASSTHROUGH
from .guest import Guest, GuestWriteRefused
from .inject import Inject
from .taint import TaintMixin
from .arch import ArmArch, Aarch64Arch, Loongarch64, MipsArch, Mips64Arch, X86Arch, X86_64Arch, PowerPCArch, PowerPC64Arch, Riscv32Arch, Riscv64Arch
from dataclasses import dataclass
import logging
import warnings

logger = logging.getLogger("pandare2")


_WRAPPER_MAKERS = {}
# The code objects of the observe-only callback wrappers. A guest-writing helper refuses to run
# while one of them is on its thread's stack (Panda._check_guest_mutation): the stack is the
# thread's own, so this needs no per-call bookkeeping in the wrappers. It holds their ids: code
# objects compare equal by content (not by filename), and an observe-only wrapper's source is the
# same as a hypercall handler's. The code objects stay alive in _WRAPPER_MAKERS.
_OBSERVER_CODES = set()


def _wrapper_maker(nargs, kind, observe_only=False, rr_check=False):
    '''
    make(fun, stopped, raised, rr, refuse) -> a function of exactly nargs arguments that calls
    fun, for Panda._catching. kind: "void", "bool", "int", or "passthrough" (returns its second
    argument when fun can't give a result). rr_check: before fun, `if rr[0]: refuse()` (rr is the
    engine's replay_mode). observe_only: the wrapper's code object goes in _OBSERVER_CODES.
    Generated once per key, so each callback is one Python frame around fun: a fixed argument
    list is cheaper per call than *args.
    '''
    key = (nargs, kind, observe_only, rr_check)
    if key not in _WRAPPER_MAKERS:
        a = ", ".join(f"a{i}" for i in range(nargs))
        neutral = {"void": "None", "bool": "False", "int": "0", "passthrough": "a1"}[kind]
        ret = {"void": "return None", "bool": "return bool(r)"}.get(
            kind, f"return {neutral} if r is None else r")
        check = "            if rr[0]:\n                refuse()\n" if rr_check else ""
        src = (f"def make(fun, stopped, raised, rr, refuse):\n"
               f"    def call({a}):\n"
               f"        if stopped:\n"
               f"            return {neutral}\n"
               f"        try:\n"
               f"{check}"
               f"            r = fun({a})\n"
               f"        except Exception as e:\n"
               f"            raised(e)\n"
               f"            return {neutral}\n"
               f"        {ret}\n"
               f"    return call\n")
        ns = {}
        exec(compile(src, f"<pandare2 callback wrapper {key}>", "exec"), ns)
        if observe_only:
            _OBSERVER_CODES.add(id(ns["make"](None, None, None, None, None).__code__))
        _WRAPPER_MAKERS[key] = ns["make"]
    return _WRAPPER_MAKERS[key]


class ProcFilter(int):
    '''
    An engine process filter, as `Panda.proc_filter_add` returns it. It is its id (0-63), an int,
    so `1 << pf` and every API that takes filter ids accept it. remove() unregisters it, as
    `Panda.proc_filter_remove`, and first clears it from the callbacks and hooks that use it.
    '''
    def __new__(cls, fid, panda):
        self = super().__new__(cls, fid)
        self._panda = panda
        return self

    def remove(self):
        ''' Unregister this filter (`Panda.proc_filter_remove`). '''
        self._panda.proc_filter_remove(self)

    @property
    def status(self):
        ''' This filter's `ProcStatus` (C: panda_proc_filter_status_of). '''
        return self._panda._proc_status_of(f"filter {int(self)}", int(self))

    def __repr__(self):
        return f"ProcFilter({int(self)})"


class ProcStatus:
    '''
    Whether one process-aware thing is active, and if not, why: the engine's status record
    (C: PandaWatchStatus), as `Callback.status`, `ProcFilter.status` and `Panda.proc_status`
    give it. Computed when asked; nothing is added to any dispatch path.

    - `what`: what it is about ("process provider", "filter 3", "callback before_block_exec 'blocks'");
    - `state`: "active", "pending" (it becomes active without more from you: the provider
      loads, or pairs with the kernel), "unavailable" (it never runs as things stand), or
      "disabled";
    - `code`: the reason, a PANDA_WHY_* name in lower case ("none", "no_provider",
      "provider_pairing", "isf_mismatch", "cap_missing", "hook_failed", "other",
      "type_unfilterable", "filter_removed", "disabled", "strict_unbound");
    - `source`: who decided ("engine", or the provider: "osi_isf");
    - `reason`: the reason in words ("" when active and there is nothing to add).

    `bool(status)` is whether it is active; `str(status)` is one line.
    '''
    STATES = ("active", "pending", "unavailable", "disabled")

    def __init__(self, what, state, code, source, reason):
        self.what, self.state, self.code, self.source, self.reason = what, state, code, source, reason

    def __bool__(self):
        return self.state == "active"

    def __str__(self):
        why = f" [{self.code}, {self.source}]: {self.reason}" if self.code != "none" else (
            f": {self.reason}" if self.reason else "")
        return f"{self.what}: {self.state}{why}"

    def __repr__(self):
        return (f"ProcStatus({self.what!r}, {self.state!r}, {self.code!r}, {self.source!r}, "
                f"{self.reason!r})")


class _OwnedProcFilter:
    '''
    An engine process filter made for callbacks' procname=/pid= (Panda._pf, by spec): its id, and
    the callbacks that use it. Removed with the last of them.
    '''
    def __init__(self, key, fid):
        self.key, self.fid, self.refs = key, fid, 0

    def __repr__(self):
        return f"_OwnedProcFilter({self.key!r}, {self.fid})"


class Callback:
    '''
    A registered callback, as `panda.cb_XYZ` (a decorator, with or without arguments, or called on
    a function) and `Panda.register_callback` return it. Calling it calls the function. It is the
    callback's identity: each registration returns its own, so a callback registered in a loop
    keeps one without needing a name for later.

    - `proc_filter`: the process filters it runs under, a tuple of filter ids (`proc_filter_add`,
      and the filters made for its procname= and pid=), or None for every process. Set it to an
      id, a list of ids, or None: that replaces all of them, and a filter made for procname= or
      pid= that is not in the new list is released. Only the block, instruction and memory
      execution callbacks take a filter (ValueError otherwise). The engine checks the filter
      before the call, so a vCPU in another process never enters the callback.
      A callback whose last filter is removed (`ProcFilter.remove`) is disabled.
    - `enable()`, `disable()`, `delete()`: as `enable_callback`, `disable_callback` and
      `delete_callback` on its name, which stays an alias.
    - `enabled`, `deleted`, `name`, `type` (the callback type's name).

    Once the callback is deleted (delete(), delete_callback, its name registered again, or run()
    has returned), enable(), disable() and setting proc_filter raise RuntimeError and delete()
    does nothing. During end_analysis, enable() and disable() do nothing. All of them can be
    called from any thread, including from inside a callback.
    '''
    def __init__(self, panda, name, record, fun):
        self._panda = panda
        self._rec = record
        self._ids = ()
        self._own = []      # the _OwnedProcFilters made for its procname=/pid=, released with it
        self._wrap(fun)
        self._name = name

    def _wrap(self, fun):
        self._fn = fun
        functools.update_wrapper(self, fun)

    def __call__(self, *args, **kwargs):
        return self._fn(*args, **kwargs)

    def __repr__(self):
        return f"<Callback {self.type} {self._name!r}{'' if self._live() else ' deleted'}>"

    def _live(self):
        return self._panda.registered_callbacks.get(self._name) is self._rec

    def _check(self, what):
        if not self._live():
            raise RuntimeError(f"callback {self._name!r}: {what} after it was deleted")

    @property
    def name(self):
        return self._name

    @property
    def type(self):
        return self._rec['callback'].name

    @property
    def enabled(self):
        return self._live() and self._rec['enabled']

    @property
    def deleted(self):
        return not self._live()

    def enable(self):
        if self._panda.ending:
            return
        self._check("enable()")
        self._panda.enable_callback(self._name)

    def disable(self):
        if self._panda.ending:
            return
        self._check("disable()")
        self._panda.disable_callback(self._name)

    def delete(self):
        if self._live():
            self._panda.delete_callback(self._name)

    @property
    def status(self):
        '''
        Whether the callback runs, and if not, why: a `ProcStatus` (C: panda_callback_status).
        With process filters it is active if any of them is; without, active (every process).
        '''
        what = f"callback {self.type} {self._name!r}"
        if not self._live():
            return ProcStatus(what, "unavailable", "other", "pandare2", "the callback was deleted")
        rec = self._rec
        return self._panda._proc_status_call(
            what, "panda_callback_status", rec['handle'], rec['callback'].number, rec['pcb'])

    @property
    def proc_filter(self):
        return self._ids or None

    @proc_filter.setter
    def proc_filter(self, proc_filter):
        self._check("setting proc_filter")
        ids, mask = self._panda._proc_filter_ids(self._rec['callback'], proc_filter)
        self._set_filter(ids, mask)
        keep = [pf for pf in self._own if pf.fid in ids]
        drop = [pf for pf in self._own if pf.fid not in ids]
        self._own = keep
        for pf in drop:
            self._panda._proc_filter_put(pf)

    def _set_filter(self, ids, mask):
        ''' Write mask to the engine; ids are the filters it was made from. '''
        rec = self._rec
        if not self._panda.libpanda.panda_callback_set_proc_filter_helper(
                rec['handle'], rec['callback'].number, rec['pcb'], mask):
            raise ValueError(f"callback {self._name!r}: a process filter is not supported "
                             f"for {rec['callback'].name}")
        self._ids = ids
        rec['proc_filter'] = mask

    def _release(self):
        ''' Release the filters made for its procname=/pid= (it has been deleted). '''
        own, self._own = self._own, []
        for pf in own:
            self._panda._proc_filter_put(pf)


class Hook:
    '''
    An address hook, as the `Panda.hook` decorator returns it. Calling it calls the function. Each
    hook returns its own handle, so a hook added in a loop keeps one.

    - `proc_filter`: the process filters it runs under, a tuple of filter ids (`proc_filter_add`,
      and the filters made for its procname= and pid=), or None for every process. Set it to an
      id, a list of ids, or None: that replaces all of them, and a filter made for procname= or
      pid= that is not in the new list is released. A hook whose last filter is removed
      (`ProcFilter.remove`) is disabled.
    - `enable()`, `disable()`, `delete()`. A disabled hook is removed from the hooks plugin, so it
      costs nothing; enable() adds it again. A hook that sets `hook.enabled = False` on the
      `struct hook` its function receives is disabled the same way.
    - `enabled`, `deleted`, `addr`.
    - `status`: whether it runs, and if not, why: a `ProcStatus` (C: panda_proc_mask_status on its
      proc_mask), or disabled.

    Once the hook is deleted (delete(), unload_plugin("hooks"), or run() has returned), enable(),
    disable() and setting proc_filter raise RuntimeError and delete() does nothing. A deleted
    hook releases the filters it owns, in any order with the callbacks and hooks that share them. During end_analysis, enable() and
    disable() do nothing. All of them can be called from any thread, including from inside a
    callback or a hook.
    '''
    def __init__(self, panda, struct, cdata, fun, observe_only):
        self._panda = panda
        self._h = struct            # the hook as added (the plugin keeps a copy)
        self._cdata = cdata         # the cffi callback in it, kept alive
        self.observe_only = observe_only
        self._id = 0                # the plugin's id while added (add_hook_id)
        self._ids = ()
        self._own = []              # the _OwnedProcFilters made for its procname=/pid=
        self._deleted = False
        self._fn = fun
        functools.update_wrapper(self, fun)

    def __call__(self, *args, **kwargs):
        return self._fn(*args, **kwargs)

    def __repr__(self):
        return f"<Hook {self._h.addr:#x}{' deleted' if self._deleted else ''}>"

    def _plugin(self):
        return self._panda.plugins['hooks']

    def _check(self, what):
        if self._deleted:
            raise RuntimeError(f"hook at {self._h.addr:#x}: {what} after it was deleted")

    @property
    def addr(self):
        return self._h.addr

    @property
    def enabled(self):
        return not self._deleted and self._id > 0 and bool(self._plugin().hook_live(self._id))

    @property
    def deleted(self):
        return self._deleted

    @property
    def status(self):
        '''
        Whether the hook runs, and if not, why: a `ProcStatus`. Enabled, it is its process mask's
        record (C: panda_proc_mask_status): active if any of its filters is; without, active.
        '''
        what = f"hook {self._h.addr:#x}"
        if self._deleted:
            return ProcStatus(what, "unavailable", "other", "pandare2", "the hook was deleted")
        if not self.enabled:
            return ProcStatus(what, "disabled", "disabled", "pandare2", "the hook is disabled")
        return self._panda.proc_mask_status(sum(1 << i for i in self._ids), what)

    def _add(self):
        ''' Add the hook to the plugin, with its current process mask. '''
        self._h.enabled = True
        self._h.proc_mask = sum(1 << i for i in self._ids)
        rc = self._plugin().add_hook_id(self._h)
        if rc < 0:
            import errno
            import os
            reason = ("the engine hooks addresses only under TCG" if -rc == errno.ENOTSUP
                      else os.strerror(-rc))
            raise RuntimeError(f"hook at {self._h.addr:#x} not added: {reason} "
                               f"[{errno.errorcode.get(-rc, -rc)}]")
        self._id = rc

    def _remove(self):
        if self._id > 0:
            self._plugin().remove_hook(self._id)   # -ENOENT: disabled in its function
            self._id = 0

    def enable(self):
        if self._panda.ending:
            return
        self._check("enable()")
        if not self.enabled:
            self._remove()
            self._add()

    def disable(self):
        if self._panda.ending:
            return
        self._check("disable()")
        self._remove()

    def delete(self):
        if self._deleted:
            return
        self._remove()
        self._forget()

    def _forget(self):
        '''
        Deleted: leave the panda's list and drop its filter ids, then release the filters it owns.
        In that order: releasing the last use of a filter removes it (proc_filter_remove), which
        clears it from the hooks still listed, so this one must no longer be among them.
        '''
        self._deleted = True
        self._id = 0
        self._ids = ()
        self._h.proc_mask = 0
        if self in self._panda.hook_list:
            self._panda.hook_list.remove(self)
        own, self._own = self._own, []
        for pf in own:
            self._panda._proc_filter_put(pf)

    @property
    def proc_filter(self):
        return self._ids or None

    @proc_filter.setter
    def proc_filter(self, proc_filter):
        self._check("setting proc_filter")
        ids, mask = self._panda._proc_filter_ids(f"hook at {self._h.addr:#x}", proc_filter)
        self._set_filter(ids, mask)
        keep = [pf for pf in self._own if pf.fid in ids]
        drop = [pf for pf in self._own if pf.fid not in ids]
        self._own = keep
        for pf in drop:
            self._panda._proc_filter_put(pf)

    def _set_filter(self, ids, mask):
        ''' Write mask to the plugin's copy (if added); ids are the filters it was made from. '''
        self._ids = ids
        self._h.proc_mask = mask
        if self._id > 0:
            self._plugin().set_hook_proc_mask(self._id, mask)


@dataclass
class OsiModule:
    '''An OSI module or mapping (the osi plugin's struct OsiModule), its strings as Python's or None.'''
    base: int
    file: str
    modd: int
    name: str
    size: int


class EngineInUseError(RuntimeError):
    '''
    Raised when a `Panda` would need an engine this process can't give it: a second `Panda` of an
    arch that already has one (even one whose run() has ended), a second arch next to an engine
    that is in the global symbol scope, or a run() while another `Panda` in the process is running.
    Run each such instance in a process of its own.
    '''


class EventsUnboundError(RuntimeError):
    '''
    Raised by run() when the engine refuses to start: an event subscription is still unbound
    (PENDING or MISMATCH) after startup. That fails startup by default. PANDA_EVENTS_STRICT=0
    makes it a warning instead, and a subscription marked optional never fails it. `report`
    holds the engine's report: one line per subscription, with the reason.
    '''

    def __init__(self, report):
        self.report = report
        super().__init__("PANDA startup failed: event subscriptions are bound to nothing:\n" +
                         report.rstrip())


# The engines this process has loaded: arch -> {"panda": the Panda that owns it, "global": loaded
# RTLD_GLOBAL}. An engine (libpanda-<arch>-softmmu.so) initializes QEMU once per process and is
# never unloaded, so it backs one Panda for the life of the process. Engines of different arches
# are separate libraries; they can live side by side when each is loaded RTLD_LOCAL with a plugin
# interface linked against it (libpanda_plugin_interface-<arch>-softmmu.so), so nothing of one
# binds to the other.
_engines = {}
_engines_lock = threading.Lock()
_running_panda = None   # the Panda whose run() is in progress
_ONE_PER_PROCESS = ("Run each instance in its own process (subprocess, or multiprocessing with the "
                    "'spawn' start method).")


def _engine_check(arch, isolated):
    '''Raise EngineInUseError unless a new Panda of this arch can have an engine of its own.'''
    with _engines_lock:
        if arch in _engines:
            raise EngineInUseError(
                f"this process already has a Panda for {arch}. Its engine "
                f"(libpanda-{arch}-softmmu.so) initializes QEMU once per process and can't be "
                f"reset, so a second Panda of the same arch, even after the first one's run() has "
                f"ended, would crash or hang. " + _ONE_PER_PROCESS)
        others = sorted(_engines)
        if others and (not isolated or any(e["global"] for e in _engines.values())):
            why = (f"the {arch} engine has no libpanda_plugin_interface-{arch}-softmmu.so to load it "
                   f"RTLD_LOCAL" if not isolated else
                   f"the {', '.join(a for a in others if _engines[a]['global'])} engine is in the "
                   f"global symbol scope")
            raise EngineInUseError(
                f"this process already has a Panda for {', '.join(others)}, and {why}: the plugins "
                f"of one engine would bind to the other's code. " + _ONE_PER_PROCESS)


def _check_snapshot_name(name):
    # QEMU's monitor splits its command line at white space; '/' starts a format, '"' a string
    if not re.fullmatch(r"[\w.+:@-]+", name or "") or name[0] == "-":
        raise ValueError(f"snapshot name {name!r}: use letters, digits and _ . + : @ -")
    # QEMU looks up a disk's snapshot by its number first: "2" would load RAM from the snapshot of
    # that name and the disk from the image's second one
    if name.isdigit():
        raise ValueError(f"snapshot name {name!r}: QEMU takes a number for the snapshot's place in the image; "
                         "add a letter")


def _run_claim(panda):
    '''Engines in one process share GLib's default main context: two main loops at once dispatch
    each other's sources and abort. One Panda runs at a time.'''
    global _running_panda
    with _engines_lock:
        if _running_panda is not None and _running_panda is not panda:
            raise EngineInUseError(
                f"the {_running_panda.arch_name} Panda in this process is running. Engines in one "
                f"process share GLib's main context, so they can run one after the other but not "
                f"at the same time. " + _ONE_PER_PROCESS)
        _running_panda = panda


def _run_release(panda):
    global _running_panda
    with _engines_lock:
        if _running_panda is panda:
            _running_panda = None


def _engine_register(panda, is_global):
    with _engines_lock:
        if panda.arch_name in _engines:
            raise EngineInUseError(f"another Panda for {panda.arch_name} was created at the same time. "
                                   + _ONE_PER_PROCESS)
        _engines[panda.arch_name] = {"panda": panda, "global": is_global}


# Where an installed pandare2 finds its engine: the wheel's data/ next to this file, or the
# flake's engine lib/ and plugin directory, which mkPandare2 (flake.nix) writes in here.
_WHEEL_DATA = pjoin(dirname(__file__), "data")
_ENGINE_LIB_DIR = None
_PLUGIN_DIR = None

ACCELS = ("tcg", "kvm")
MONITORS = ("qmp", "hmp", None)
# The startup capabilities, in the order of their bits (the engine's PANDA_CAP_*): what a run must
# choose before the machine exists. Everything else needs none.
CAPABILITIES = ("record", "taint")


def _startup_capabilities(capabilities, accel):
    '''The capabilities= names, checked: a tuple in CAPABILITIES order.'''
    if capabilities is None:
        return ()
    names = capabilities.split(",") if isinstance(capabilities, str) else list(capabilities)
    unknown = [n for n in names if n not in CAPABILITIES]
    if unknown:
        raise ValueError(f"capabilities={capabilities!r}: unknown {', '.join(map(repr, unknown))}; "
                         f"the startup capabilities are {', '.join(map(repr, CAPABILITIES))}")
    for name in ("record", "taint"):
        if name in names and accel != "tcg":
            raise ValueError(f'capabilities=["{name}"] needs TCG, not accel={accel!r}')
    return tuple(name for name in CAPABILITIES if name in names)
_HOST_ARCH = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}


def _accel_args(args):
    '''The accelerators that a command line selects: [(index, name)] for each -accel NAME[,opts]
    and -enable-kvm.'''
    found = []
    for i, a in enumerate(args):
        if a in ("-accel", "--accel") and i + 1 < len(args):
            found.append((i, args[i + 1].split(",")[0]))
        elif a.startswith(("-accel=", "--accel=")):
            found.append((i, a.split("=", 1)[1].split(",")[0]))
        elif a in ("-enable-kvm", "--enable-kvm"):
            found.append((i, "kvm"))
    return found


def _host_args(args):
    '''Panda's host_args as a list of strings, or TypeError.'''
    if isinstance(args, (str, bytes)):
        raise TypeError("host_args is a list of arguments, not a string (shlex.split() makes one)")
    args = list(args)
    for a in args:
        if not isinstance(a, (str, PathLike)):
            raise TypeError(f"host_args: {a!r} is not a string or a path")
    return [fspath(a) for a in args]


def _host_accel(args, accel, final=False):
    '''
    The accelerator of a host's command line, "tcg" or "kvm": the first that -accel, -enable-kvm or
    -machine accel= selects (QEMU's default is TCG). accel is what the host said it would be, or
    None: ValueError if the arguments select another one, or, with final (the command line run()
    starts), select none and it said "kvm".
    '''
    if accel not in (None, *ACCELS):
        raise ValueError(f"accel={accel!r}: expected one of {', '.join(map(repr, ACCELS))}")
    chosen = next((name for _, name in _accel_args(args)), None)
    for opt, value in zip(args, args[1:]):
        if chosen is None and opt in ("-machine", "--machine", "-M", "--M"):
            chosen = next((v[len("accel="):].split(":")[0] for v in value.split(",") if v.startswith("accel=")), None)
    if chosen is None and final:
        chosen = "tcg"
    if None not in (accel, chosen) and accel != chosen:
        raise ValueError(f"this Panda was made with accel={accel!r}, and the host's arguments select {chosen!r}")
    chosen = chosen or accel or "tcg"
    if chosen not in ACCELS:
        raise ValueError(f"the host's arguments select the accelerator {chosen!r}: expected one of "
                         f"{', '.join(map(repr, ACCELS))}")
    return chosen


def _size(n):
    '''A byte count as QEMU's -m writes it: "1G", "512M", "64K", or bytes.'''
    for unit, shift in (("G", 30), ("M", 20), ("K", 10)):
        if n and n % (1 << shift) == 0:
            return f"{n >> shift}{unit}"
    return str(n)


def _kvm_unavailable(arch):
    '''Why accel="kvm" can't run an `arch` guest on this host, or None if it can.'''
    if arch not in ("x86_64", "aarch64"):
        return f"KVM runs x86_64 and aarch64 guests, not {arch}"
    host = _HOST_ARCH.get(platform.machine().lower())
    if host != arch:
        return f"KVM runs guests of the host's arch: this host is {platform.machine()}, the guest {arch}"
    if not access("/dev/kvm", R_OK | W_OK):
        return ("/dev/kvm is missing, or this user can't read and write it (on most distributions, "
                "add the user to the kvm group)")
    return None


class Panda(TaintMixin):
    '''
    This is the object used to interact with PANDA. Initializing it creates a virtual machine to interact with.
    '''

    def __init__(self, arch=None, mem=None,
            expect_prompt=None, # Regular expression describing the prompt exposed by the guest on a serial console. Used so we know when a running command has finished with its output
            serial_kwargs=None,
            os_version=None,
            qcow=None, # Qcow file to load
            *,
            generic=None, # an image from pandare2.mkimage (.json, .yaml or a dict): the base the other keywords override
            raw_monitor=None, # deprecated: raw_monitor=True is monitor=None
            extra_args=None,
            catch_exceptions=True, # Should we catch and end_analysis() when python code raises an exception?
            libpanda_path=None,
            biospath=None,
            plugin_path=None,
            machine=None, # a pandare2.MachineBuilder: the machine to build (the configurable machine or an external board)
            modules=None, # panda modules (external board/device .so files) to load: -module PATH each
            accel=None, # "tcg" (the default) or "kvm"
            monitor="qmp", # "qmp", "hmp" or None: the monitor run_monitor_cmd talks to
            capabilities=None, # startup capabilities: "record", "taint" (none by default)
            host_args=None, # for a host that builds QEMU's command line itself: these arguments, used as given
            ):
        '''
        Construct a new `Panda` object. A process has at most one `Panda` per arch, for its whole
        life: a second one of the same arch, even after the first one's run() has ended, raises
        `EngineInUseError` (run each instance in its own process). `Panda`s of different arches
        can share a process and run one after the other, not at the same time.

        The constructor loads the engine library and builds QEMU's command line (`panda_args`);
        it starts no thread and prints nothing (the "pandare2" logger has the command line). The
        engine starts in `run()`. The arguments after qcow are keyword-only.

        Args:
            arch: architecture string (e.g. "i386", "x86_64", "arm", "mips", "mipsel"). Default:
                    the image's with generic=, else "i386". With generic=, a different arch raises
                    ValueError (the disk can't boot as another arch).
            generic: an image written by `pandare2.mkimage`: the path of its .json, or of a .yaml
                    or .yml with the same keys, or a dict of them. It is the base: its arch, OS,
                    memory, disk, prompt and extra arguments apply unless a keyword gives its own
                    (mem=, os_version=, qcow=, expect_prompt=); extra_args= go after the image's.
                    Its kernel symbols are kept (`isf`, `kconf_file`): `load_plugin` passes them to
                    osi_isf and osi_linux unless given other arguments for them.
            mem: size of memory for machine (e.g. "128M", "1G"). Default: the image's with
                    generic=, else "128M". It must match the RAM of a snapshot you load.
            capabilities: the startup capabilities, what a run must choose before the machine
                    exists (a list, or a comma-separated string; none by default). "record": the
                    run may record (`record`, `record_cmd`); it launches a recordable machine
                    (-capabilities record: one TCG thread, one vCPU, virtio ioeventfd off, the
                    disk behind blkreplay). "taint": reserve taint's shadow state (`taint_enable`,
                    in a replay). Both need TCG (ValueError with accel="kvm"). Everything else
                    (plugins, callbacks, hypercalls, fast snapshots) needs none. A replay
                    (`run_replay`) needs no capability: it builds the recording's machine itself.
            accel: the accelerator, "tcg" (the default) or "kvm". "kvm" runs the guest on the host
                    CPU; it needs an x86_64 or aarch64 guest on a host of the same arch, with
                    /dev/kvm readable and writable, or the constructor raises ValueError. Under KVM,
                    the callbacks that instrument guest code and `record` raise
                    NotImplementedError. Don't also pass -accel in extra_args (ValueError);
                    `extra_args=["-accel", "kvm"]` without accel= still works, as accel="kvm",
                    with a DeprecationWarning.
            expect_prompt: Regular expression describing the prompt exposed by the guest
                    on a serial console. Used so we know when a running command has finished
                    with its output.
            serial_kwargs: dict of additional arguments to pass to pandare.Expect (see signature of its constructor).
                    Note that `expect_prompt` is already passed to Expect as "expectation".
                    If not explicitly given, "unansi" is set to True (simulates a subset of ANSI codes and attempts to
                    remove command strings repeated by the shell from the shell output).
            os_version: analagous to PANDA's -os argument (e.g, linux-32-debian:3.2.0-4-686-pae")
            qcow: path to a qcow file to load
            catch_exceptions: Should we catch exceptions raised by python code and end_analysis() and then print a backtrace (Default: True)
            monitor: the monitor pandare2 gives QEMU, on a socket connected to this process:
                    "qmp" (the default), "hmp" or None (none: e.g. to use -nographic's own
                    monitor, ctrl-A c). `run_monitor_cmd` takes HMP commands either way; under
                    QMP they go through human-monitor-command.
            raw_monitor: deprecated. raw_monitor=True is monitor=None.
            extra_args: extra arguments to pass to PANDA as either a string or an
                    array. (e.g. "-nographic" or ["-nographic", "-net", "none"])
            libpanda_path: the engine, libpanda-<arch>-softmmu.so. Default: $PANDA_LIB (the
                    library or its directory), else the wheel's (pandare2/data/lib), else the
                    flake's.
            biospath: the firmware directory (QEMU's -L). Default: the wheel's
                    (pandare2/data/share/qemu), else share/qemu next to the engine's lib/.
            plugin_path: the C plugins' directory. Default: $PANDA_PLUGIN_DIR, else the wheel's
                    (pandare2/data/plugins), else the flake's.
            machine: a `pandare2.MachineBuilder` (CPU, memory map, devices, entry point, or an external
                    board). Its arguments go before extra_args, and its RAM size (if it set one) replaces mem.
            modules: paths of panda modules (external board or device shared objects built with the
                    engine's SDK) to load before the machine is created.
            host_args: for a host program that builds QEMU's command line itself: a list of the
                    arguments after argv[0], used as given (each a str or a path). pandare2 adds
                    only its plugin interface, and -capabilities for capabilities=: no -L, -m,
                    -display, serial console or monitor, so `run_serial_cmd` and
                    `run_monitor_cmd` don't work. `panda.biospath` is the firmware directory, for
                    -L. The host may still change `panda_args` until run(). The accelerator is
                    the one the arguments select; accel= only says which one, for arguments that
                    come later, and ValueError is raised if they disagree. The arguments that
                    describe a machine or a console (generic, mem, qcow, machine, modules,
                    extra_args, biospath, expect_prompt, serial_kwargs, monitor) can't be
                    combined with it (ValueError). `panda.hypercall` answers guest hypercalls, and
                    `panda.libpanda` has the rest of the embedding API (system/panda-embed.h).
        Returns:
            Panda: the created panda object
        '''
        platform_dll_extensions = {
            'Darwin': 'dylib',
            'Linux': 'so',
            #'Windows': 'dll',
        }
        self.dll_extension = platform_dll_extensions.get(platform.system(), None)
        if self.dll_extension is None:
            raise Exception(f"Unsupported System {platform.system()}: expected one of {platform_dll_extensions.keys()}")
        self.host_args = None   # a host's own command line (host_args=), as given
        if host_args is not None:
            clash = [name for name, given in (
                ("generic", generic), ("mem", mem), ("qcow", qcow), ("machine", machine), ("modules", modules),
                ("extra_args", extra_args), ("biospath", biospath), ("expect_prompt", expect_prompt),
                ("serial_kwargs", serial_kwargs), ("raw_monitor", raw_monitor),
                ("monitor", monitor not in ("qmp", None))) if given]
            if clash:
                raise ValueError(f"host_args= is the whole command line: {', '.join(c + '=' for c in clash)} "
                                 f"can't be given with it")
            self.host_args = extra_args = _host_args(host_args)
            monitor = None
        if isinstance(extra_args, str): # Extra args can be a string or array. Use shlex to preserve quoted substrings
            extra_args = shlex_split(extra_args)
        else:
            extra_args = list(extra_args or [])

        # An image json from pandare2.mkimage is the base; the keywords given override it.
        self.cdrom = None
        self.isf = None         # the image's kernel symbols (generic=), for osi_isf and osi_linux
        self._generic_given = bool(generic)
        self._pf_wanted = None  # what added the first process filter before run(), for the provider
        self._pf_missing = None # why pandare2 loaded no process provider for the filters, if it didn't
        self.kconf_file = None
        disk_device = None      # the image's rr disk device, if it names one
        if generic:
            q = Qcows.get_qcow_info(generic)
            if arch is not None and arch != q.arch:
                raise ValueError(f"Panda(arch={arch!r}) with an {q.arch} image ({generic}): a disk "
                                 f"can't boot as another arch")
            arch = q.arch
            mem = q.default_mem if mem is None else mem
            os_version = q.os if os_version is None else os_version
            qcow = q.qcow if qcow is None else qcow
            expect_prompt = q.prompt if expect_prompt is None else expect_prompt
            self.cdrom = q.cdrom
            self.isf, self.kconf_file = q.isf, q.kconf_file
            disk_device = q.disk_device
            if q.extra_args:
                image_args = q.extra_args
                extra_args = (shlex_split(image_args) if isinstance(image_args, str)
                              else [str(a) for a in image_args]) + extra_args
        if arch is None:
            arch = "i386"
        if mem is None:
            mem = "128M"

        if raw_monitor is not None:
            warnings.warn("Panda(raw_monitor=...): use monitor=None for no monitor", DeprecationWarning, stacklevel=2)
            if raw_monitor:
                monitor = None
        if monitor not in MONITORS:
            raise ValueError(f"monitor={monitor!r}: expected one of {', '.join(map(repr, MONITORS))}")

        # The accelerator: accel=, else an -accel in extra_args (the way to ask for KVM before
        # accel=), else TCG. A recordable machine (capabilities=["record"], or a replay) adds its
        # own -accel.
        given = _accel_args(extra_args)
        if self.host_args is not None:
            accel = _host_accel(extra_args, accel)
        elif accel is not None:
            if accel not in ACCELS:
                raise ValueError(f"accel={accel!r}: expected one of {', '.join(map(repr, ACCELS))}")
            if given:
                raise ValueError(f"accel={accel!r} and {extra_args[given[0][0]]} in extra_args: "
                                 f"choose the accelerator with accel= only")
        elif given and given[0][1] == "kvm":
            accel = "kvm"
            warnings.warn('Panda(extra_args=["-accel", "kvm"]): use accel="kvm"', DeprecationWarning, stacklevel=2)
        else:
            accel = "tcg"
        if any(a.lstrip('-').split('=')[0] == 'capabilities' for a in extra_args):
            raise ValueError("choose startup capabilities with capabilities= only")
        self.capabilities = _startup_capabilities(capabilities, accel)
        rr = "record" in self.capabilities
        if rr and given and self.host_args is None:
            raise ValueError(f'capabilities=["record"] and {extra_args[given[0][0]]} in extra_args: a '
                             f'recordable machine selects the accelerator itself '
                             f'(-accel tcg,thread=single,rr-ready=on)')
        if accel == "kvm":
            why = _kvm_unavailable(arch)
            if why:
                raise ValueError(f'accel="kvm": {why}')
        self.accel = accel
        self._accel_given = bool(given)

        self.arch_name = arch
        self.machine = machine
        if machine is not None:
            if machine.arch is not None and machine.arch != arch:
                raise ValueError(f"MachineBuilder({machine.arch!r}) given to Panda(arch={arch!r})")
            # The builder's RAM, or none: an unmapped -m RAM would still be allocated and saved
            # by every snapshot. An external board keeps the default (it maps -m itself).
            if machine.mem is not None:
                mem = machine.mem
            elif not machine.is_board:
                mem = "0"
        self.mem = mem
        self.os = os_version
        self.qcow = qcow
        self.plugins = plugin_list(self)
        self.expect_prompt = expect_prompt
        self.lambda_cnt = 0
        self.__sighandler = None
        self.ending = False # True during end_analysis
        self.catch_exceptions=catch_exceptions
        self._exit = [] # exit_exception's storage: the callback wrappers check it (see _catching)
        self.plugin_path = plugin_path
        self.target = "softmmu"

        self.serial_unconsumed_data = b''

        if self.qcow and not exists(self.qcow):
            logger.warning(f"the disk {self.qcow} doesn't exist: QEMU will fail to start")

        # panda.arch is a subclass with architecture-specific functions

        self.guest = Guest(self)  # guest writes: panda.guest.write_virt, .set_reg, .env(cpu), ...
        self._cpu_envs = {}     # CPUState * -> CPUArchState * (cpu_env); the arch's accessors use it
        self.inject = Inject(self)  # injected system calls: panda.inject(generator, asid=...)
        self.arch = None # Keep this with the following docstring such that pydoc generats good docs for it; this is a useful variable!
        """
        A reference to an auto-instantiated `pandare.arch.PandaArch` subclass (e.g., `pandare.arch.X86Arch`)
        """

        if self.arch_name == "i386":
            self.arch = X86Arch(self)
        elif self.arch_name == "x86_64":
            self.arch = X86_64Arch(self)
        elif self.arch_name in ["arm"]:
            self.arch = ArmArch(self)
        elif self.arch_name in ["aarch64"]:
            self.arch = Aarch64Arch(self)
        elif self.arch_name in ["mips", "mipsel"]:
            self.arch = MipsArch(self)
        elif self.arch_name in ["mips64", "mips64el"]:
            self.arch = Mips64Arch(self)
        elif self.arch_name in ["ppc"]: 
            self.arch = PowerPCArch(self)
        elif self.arch_name in ["ppc64"]:
            self.arch = PowerPC64Arch(self)
        elif self.arch_name in ["loongarch64"]:
            self.arch = Loongarch64(self)
        elif self.arch_name in ["riscv32"]:
            self.arch = Riscv32Arch(self)
        elif self.arch_name in ["riscv64"]:
            self.arch = Riscv64Arch(self)
        else:
            raise ValueError(f"Unsupported architecture {self.arch_name}")
        self.bits, self.endianness, self.register_size = self.arch._determine_bits()
        self.target = "softmmu"

        self.libpanda_path = self._find_engine(libpanda_path)

        self.panda = self.libpanda_path # Necessary for realpath to work inside core-panda, may cause issues?

        # plugin_path=, then $PANDA_PLUGIN_DIR, then the wheel's plugins, then the flake's.
        if plugin_path is not None:
            if not isdir(plugin_path):
                raise ValueError(f"plugin_path={plugin_path!r} is not a directory")
        else:
            env_dir = environ.get("PANDA_PLUGIN_DIR")
            if env_dir and not isdir(env_dir):
                logger.warning(f"PANDA_PLUGIN_DIR={env_dir} is not a directory; ignoring it")
                env_dir = None
            plugin_path = next((d for d in (env_dir, pjoin(_WHEEL_DATA, "plugins"), _PLUGIN_DIR)
                                if d and isdir(d)), None)
        self.plugin_path = plugin_path

        # The wheel's engine with plugins from elsewhere (a stale $PANDA_PLUGIN_DIR from a .deb or
        # an old panda): they were built against other headers and may not fail cleanly.
        if (environ.get("PANDA_PLUGIN_DIR") and self.plugin_path == environ["PANDA_PLUGIN_DIR"]
                and realpath(self.libpanda_path).startswith(realpath(_WHEEL_DATA) + "/")
                and realpath(self.plugin_path) != realpath(pjoin(_WHEEL_DATA, "plugins"))):
            logger.warning(f"PANDA_PLUGIN_DIR={self.plugin_path} overrides the plugins bundled with this "
                 f"engine ({pjoin(_WHEEL_DATA, 'plugins')}); they must be built for the same engine")

        # The firmware (QEMU's -L): biospath=, else the wheel's, else <prefix>/share/qemu next to
        # the engine's <prefix>/lib (the flake's engine).
        if biospath is not None:
            if not isdir(biospath):
                raise ValueError(f"biospath={biospath!r} is not a directory")
        else:
            candidates = [pjoin(_WHEEL_DATA, "share", "qemu"),
                          realpath(pjoin(dirname(self.panda), "..", "share", "qemu"))]
            biospath = next((d for d in candidates if isdir(d)), None)
            if biospath is None and self.host_args is None:     # (a host passes its own -L)
                raise FileNotFoundError(f"no firmware directory (QEMU's -L) for {self.panda}: looked in "
                                        f"{', '.join(candidates)}; pass biospath=")
        self.biospath = biospath

        # The engine is loaded RTLD_LOCAL when its own plugin interface (linked against it) exists:
        # then its plugins (linked against it too) bind to it, and another arch's engine can share
        # the process. Otherwise (an engine built without it) RTLD_GLOBAL, alone in the process,
        # with the unlinked interface, as before.
        own_interface = pjoin(dirname(self.panda),
                              f"libpanda_plugin_interface-{self.arch_name}-{self.target}.{self.dll_extension}")
        self._engine_global = not isfile(own_interface)
        _engine_check(self.arch_name, not self._engine_global)

        self.ffi = self._do_types_import()

        self.libpanda = self.ffi.dlopen(self.libpanda_path, self.ffi.RTLD_NOW |
                                        (self.ffi.RTLD_GLOBAL if self._engine_global else self.ffi.RTLD_LOCAL))
        self.C = self.ffi.dlopen(None)
        self._vmr_c = self.libpanda.panda_virtual_memory_read_external
        self._addr_mask = (1 << self.bits) - 1
        try:        # an engine before panda_virtual_memory_read_str: read_str reads page by page
            self._read_str_c = self.libpanda.panda_virtual_memory_read_str
        except (AttributeError, self.ffi.error):    # cffi raises its own error for a missing symbol
            self._read_str_c = None
        requested = sum(1 << CAPABILITIES.index(name) for name in self.capabilities)
        if not self.libpanda.panda_configure_capabilities(requested):
            raise ValueError("the engine refused the startup capabilities (the reason is on stderr): "
                             "this process chose different ones already")

        # Setup argv for panda
        self.panda_args = [self.panda]
        if self.capabilities:
            self.panda_args += ['-capabilities', ','.join(self.capabilities)]
        if not self._engine_global:
            self.plugin_interface = self.ffi.dlopen(own_interface, self.ffi.RTLD_NOW | self.ffi.RTLD_LOCAL)
            self.panda_args.extend(["-plugin", own_interface])
        else:
            # Next to libpanda (lib/ in the wheel and the flake).
            plugin_interface = pjoin(dirname(self.panda), f"libpanda_plugin_interface.{self.dll_extension}")
            self.plugin_interface = self.ffi.dlopen(plugin_interface, self.ffi.RTLD_GLOBAL)
            self.panda_args.extend(["-plugin", plugin_interface])

        # The disk device each arch gets for a bare qcow, when rr needs to name it. An image's
        # disk_device replaces it, and names the disk's device on any machine.
        rr_disk = {'x86_64': 'ide-hd,bus=ide.0,unit=0', 'i386': 'ide-hd,bus=ide.0,unit=0',
                   'aarch64': 'virtio-blk-pci', 'riscv32': 'virtio-blk-pci', 'riscv64': 'virtio-blk-pci', 'arm': 'virtio-blk-device',
                   'ppc64': 'scsi-hd,bus=rr-vscsi.0,scsi-id=0,lun=0',
                   'mips64': 'virtio-blk-pci', 'mips64el': 'virtio-blk-pci',
                   'mips': 'virtio-blk-pci', 'mipsel': 'virtio-blk-pci', 'loongarch64': 'virtio-blk-pci'}
        if disk_device:
            rr_disk[self.arch_name] = disk_device

        def machine_args(rr):
            '''The machine's arguments: a recordable one (rr) or not.'''
            args = ["-L", biospath]
            if self.qcow and rr and self.arch_name in rr_disk:
                # Under record/replay, disk I/O completes asynchronously: blkreplay journals the
                # completions. -blockdev, so only the blkreplay node has a BlockBackend and savevm
                # snapshots the qcow2 (through the filter) once.
                args += ["-blockdev", f"driver=file,filename={self.qcow},node-name=panda-disk-file",
                         "-blockdev", "driver=qcow2,file=panda-disk-file,node-name=panda-disk-qcow2",
                         "-blockdev", "driver=blkreplay,image=panda-disk-qcow2,node-name=panda-disk"]
            elif self.qcow and disk_device:
                # The image's own disk device, attached below like the recordable machine's: its
                # snapshots (taken on either machine) name that device in that slot.
                args += ["-drive", f"file={self.qcow},if=none,id=panda-disk"]
            elif self.qcow:
                if self.arch_name in ['mips64', 'mips64el', 'riscv32', 'riscv64']:
                    # XXX: mips64 (and riscv's virt, which has no IDE) need virtio for the qcow
                    args += ["-drive", f"file={self.qcow},if=virtio"]
                else:
                    args.append(self.qcow)

            for m in modules or []:
                args += ["-module", abspath(m)]
            if machine is not None:
                args += machine.args()

            # "{biospath}" in an argument is the firmware directory (-L), for firmware QEMU doesn't look
            # up there itself (pflash: riscv64's EDK2).
            args += [a.replace("{biospath}", biospath) for a in extra_args]
            # Built with VNC, QEMU opens a VNC server on localhost:5900+ when no display is
            # given; a run gets none unless it asks for one.
            if not any(a.lstrip("-").split("=")[0] in ("display", "vnc", "nographic", "spice")
                       for a in args if a.startswith("-")):
                args += ["-display", "none"]
            if self.qcow and ((rr and self.arch_name in rr_disk) or disk_device):
                # After extra_args' -devices, where a -drive's own device goes: the same PCI slot, so
                # the image's snapshots still load.
                if self.arch_name == 'ppc64':
                    # pseries puts a bare qcow at scsi 0:0:0 and its default CD-ROM at 0:2:0, both on
                    # a spapr-vscsi; the image's snapshots hold all three.
                    args += ["-device", "spapr-vscsi,id=rr-vscsi",
                             "-device", "scsi-cd,bus=rr-vscsi.0,scsi-id=2,lun=0"]
                args += ["-device", f"{rr_disk[self.arch_name]},drive=panda-disk"]

            # Record/replay needs what can't change on a running VM (rr-ready): one TCG vCPU thread,
            # virtio kicks as MMIO exits rather than eventfds, an x86 TSC that keeps its rate under
            # icount. Only for capabilities=["record"] (the engine's record capability turns it on
            # too) and a replay: other runs would pay for it.
            if rr:
                args += ["-accel", "tcg,thread=single,rr-ready=on"]
            elif accel == "kvm" and not given:
                args += ["-accel", "kvm"]

            # Configure memory options
            args += ['-m', self.mem]
            return args

        if self.qcow and rr and self.arch_name not in rr_disk:
            logger.warning(f"record: no blkreplay disk for {self.arch_name}; starting a recording will be "
                           "refused while the disk is writable")
        # A replay builds the recording's machine (run_replay): the recordable one.
        start = len(self.panda_args)
        host = self.host_args is not None       # then the host's arguments are, in both
        self.panda_args += self.host_args if host else machine_args(rr)
        self._machine_span = (start, len(self.panda_args))
        self._replay_machine_args = None if rr or host or accel != "tcg" else machine_args(True)

        # Configure serial - if we have an expect_prompt set. Otherwise how can we know what guest cmds are outputting?
        # The first serial port, on a socket pair like the monitor's below. Its id starts with
        # "serial": x-rr-begin-record journals the chardevs named serial* (engine patch 0038), so
        # the guest's console input is in a recording and its replay.
        if self.expect_prompt or (serial_kwargs is not None and serial_kwargs.get('expectation')):
            self.serial_socket, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            self._serial_fd = theirs.detach()       # QEMU's from panda_init on
            expect_kwargs = {'expectation': self.expect_prompt, 'consume_first': False, 'unansi': True}
            if serial_kwargs:
                expect_kwargs.update(serial_kwargs)
            self.serial_console = Expect('serial', **expect_kwargs)
            self.panda_args += ["-chardev", f"socket,id=serial-pandare2,fd={self._serial_fd}",
                                "-serial", "chardev:serial-pandare2"]
        else:
            self.serial_socket = None
            self.serial_console = None

        # The monitor: one end of a socket pair here, the other QEMU's (-chardev socket,fd=N, a
        # client chardev on a connected socket). No path, so no limit on $TMPDIR's length. QEMU
        # 11.1 makes monitors with -object monitor-qmp/monitor-hmp (-mon is deprecated).
        self.monitor = monitor
        self.monitor_console = None
        self._monitor_socket = None
        if monitor is not None:
            self._monitor_socket, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            self._monitor_fd = theirs.detach()      # QEMU's from panda_init on
            self.panda_args += ["-chardev", f"socket,id=pandare2-monitor,fd={self._monitor_fd}",
                                "-object", f"monitor-{monitor},id=pandare2-{monitor},chardev=pandare2-monitor"]
            if monitor == "hmp":
                # XXX don't forget to escape expectation regex parens!
                self.monitor_console = Expect('monitor', expectation=rb"\(qemu\) ", consume_first=True)
        self._monitor_lock = threading.Lock()
        self._qmp_buf = b""
        self._qmp_ready = False
        self._qmp_id = 0

        self.running = threading.Event()
        self.started = threading.Event()
        self.initializing = threading.Event()
        self.athread = AsyncThread(self.started) # athread manages actions that need to occur outside qemu's CPU loop (its threads start in run())

        # Callbacks
        self.register_cb_decorators()
        self.plugin_register_count = 0
        self.registered_callbacks = {} # name -> {enabled: bool, callback: ..., cb_handle: Callback, ...}

        # The engine filters made for callbacks' procname=/pid= (_OwnedProcFilter by spec key)
        self._pf = {}

        self._initialized_panda = False
        self.disabled_tb_chaining = False
        self.hook_list = []     # the Hook handles of panda.hook, until deleted
        self._old_hooks = []    # deleted with the hooks plugin: their cffi callbacks kept alive
        self.hypercalls = {}
        self._disabled_hypercalls = []
        self._ppp_observers = {}

        # Shutdown stuff
        self.exception = None # When set to an exn, we'll raise and exit
        self._in_replay = False

        # main_loop_wait functions and callbacks
        self.main_loop_wait_fnargs = [] # [(fn, args), ...]
        self._osi_linux_loaded = False
        _engine_register(self, self._engine_global)
        self._engine_prepared = False   # _prepare_engine
        self._engine_started = False    # panda_init has been called (in run())
        self._run_ended = False         # run() has returned: the VM has shut down
        logger.info("Panda args: %s", " ".join(map(shlex_quote, self.panda_args)))
    # /__init__

    def _needs_engine(self, what, after_ok=True):
        '''
        Raise RuntimeError unless the engine has started (it starts in run()), or, with
        after_ok=False, if run() has returned. For the methods that crash the process when called
        at the wrong time (a QEMU assertion or a segfault).
        '''
        if not self._engine_started:
            raise RuntimeError(f"{what} needs the running engine, which starts in run(): call it "
                               f"from a callback or from a function queued with queue_blocking or "
                               f"queue_main_loop_wait_fn")
        if not after_ok and self._run_ended:
            raise RuntimeError(f"{what}: run() has returned and the VM has shut down")

    def _needs_tcg(self, what):
        '''Raise NotImplementedError if this Panda runs under KVM: `what` needs TCG.'''
        if self.accel != "tcg":
            raise NotImplementedError(f"{what} needs TCG, and this Panda runs under "
                                      f"{self.accel.upper()} (accel={self.accel!r})")

    def _prepare_engine(self):
        '''
        Tell the engine the guest's OS (os_version) and the plugin directory, once, before the
        first plugin loads or the engine starts: not in the constructor, which has no side effects
        (the engine prints both).
        '''
        if self._engine_prepared:
            return
        self._engine_prepared = True
        if self.os:
            self.set_os_name(self.os)
        if self.plugin_path is not None:
            self._set_extra_plugin_path(self.plugin_path)

    def _find_engine(self, libpanda_path):
        '''
        The engine library, libpanda-<arch>-softmmu.so: libpanda_path=, else $PANDA_LIB (the
        library, or a directory that has it), else the wheel's (pandare2/data/lib), else the
        flake's.
        '''
        name = f"libpanda-{self.arch_name}-{self.target}.{self.dll_extension}"
        if libpanda_path:
            if not isfile(libpanda_path):
                raise FileNotFoundError(f"libpanda_path={libpanda_path!r} doesn't exist")
            return libpanda_path
        env = environ.get("PANDA_LIB")
        if env:
            path = pjoin(env, name) if isdir(env) else env
            if not isfile(path):
                raise FileNotFoundError(f"PANDA_LIB={env}: no {path}")
            return path
        candidates = [pjoin(d, name) for d in (pjoin(_WHEEL_DATA, "lib"), _ENGINE_LIB_DIR) if d]
        for path in candidates:
            if isfile(path):
                return path
        raise FileNotFoundError(f"no {name} in {', '.join(map(dirname, candidates)) or 'this install'}: "
                                f"pass libpanda_path= or set $PANDA_LIB")

    def get_plugin_path(self):
        '''The directory C plugins are loaded from (plugin_path=, $PANDA_PLUGIN_DIR, the wheel's
        or the flake's).'''
        if self.plugin_path is None:
            raise ValueError("no plugin directory: pass plugin_path= or set $PANDA_PLUGIN_DIR")
        return self.plugin_path

    def _do_types_import(self):
        '''
        Load the cffi bindings for this arch (pandare2.autogen._pandare_ffi_<arch>_softmmu, generated
        at build time from the engine's headers) and build the callback types from its panda_cb.

        Store these objects in self.callback and self.callback_dictionary

        Returns a handle to the FFI object for the libpanda object
        '''

        from importlib import import_module
        panda_arch_support = import_module(f".autogen._pandare_ffi_{self.arch_name}_{self.target}",package='pandare2')
        from collections import namedtuple

        ffi = panda_arch_support.ffi
        pcwc = ffi.new("panda_cb*")

        cb_list = dir(pcwc)
        cb_list.remove("cbaddr")
        PandaCB = namedtuple("PandaCB", cb_list)
        self._cb_ftypes = {i: ffi.typeof(getattr(pcwc, i)) for i in cb_list}
        self.callback  = PandaCB(**({i: ffi.callback(self._cb_ftypes[i]) for i in cb_list}))
        pandacbtype = namedtuple("pandacbtype", "name number")

        C = ffi.dlopen(None)

        self.callback_dictionary = {
            getattr(self.callback, m): pandacbtype(m,getattr(C, f"PANDA_CB_{m.upper()}")) for m in cb_list 
        }
        return ffi

    def _initialize_panda(self):
        '''
        After initializing the class, the user has a chance to do something
        (TODO: what? register callbacks? It's something important...) before we finish initializing
        '''
        if self.host_args is not None:
            _host_accel(self.panda_args, self.accel, final=True)
        self._prepare_engine()

        self._proc_filter_provider_at_start()
        cenvp = self.ffi.new("char**", self.ffi.new("char[]", b""))
        len_cargs = self.ffi.cast("int", len(self.panda_args))
        panda_args_ffi = [self.ffi.new("char[]", bytes(str(i),"utf-8")) for i in self.panda_args]
        self._engine_started = True     # its callbacks (after_machine_init) may call in already
        if self.libpanda.panda_init(len_cargs, panda_args_ffi, cenvp):
            report = self._events_startup_report()
            if self._pf_missing and "process filter" in report:
                report += self._pf_missing + "\n"
            raise EventsUnboundError(report)
        # Now we've run qemu init so we can connect to the sockets for the monitor and serial
        if self.serial_console and not self.serial_console.is_connected():
            self.serial_console.connect(self.serial_socket)
        if self.monitor_console is not None and not self.monitor_console.is_connected():
            self.monitor_console.connect(self._monitor_socket)
        
        # [NEW] Check if osi_linux was loaded via command line args and cache result
        self._osi_linux_loaded = self._plugin_loaded("osi_linux")

        self.register_callback(self.callback.main_loop_wait,
                self.callback.main_loop_wait(self.__main_loop_wait_cb), '__main_loop_wait', observe_only=True)

        self._initialized_panda = True

    def _events_startup_report(self):
        '''The engine's after-startup report of unbound event subscriptions
        (panda_events_startup_report, declared here: events.h is not in the compiled bindings).'''
        ffi = FFI()
        ffi.cdef("const char *panda_events_startup_report(void);")
        lib = ffi.dlopen(self.libpanda_path, ffi.RTLD_NOW | ffi.RTLD_NOLOAD)
        return ffi.string(lib.panda_events_startup_report()).decode("utf-8", "replace")

    def __main_loop_wait_cb(self):
        '''
        __main_loop_wait_cb is called at the start of the main cpu loop in qemu.
        This is a fairly safe place to call into qemu internals but watch out for deadlocks caused
        by your request blocking on the guest's execution. Here any functions in main_loop_wait_fnargs will be called
        '''
        try:
            # Then run any and all requested commands
            # Only what was queued before this pass: a vCPU callback that queues more has asked
            # for a stop first, and the engine runs the next pass after acting on it. pop(0) is
            # atomic against those appends.
            for _ in range(len(self.main_loop_wait_fnargs)):
                (fn, args) = self.main_loop_wait_fnargs.pop(0)
                fn(*args)
        except KeyboardInterrupt:
            self.end_analysis()

    def queue_main_loop_wait_fn(self, fn, args=[]):
        '''
        Queue a function to run at the next main loop
        fn is a function we want to run, args are arguments to apss to it
        '''
        self.main_loop_wait_fnargs.append((fn, args))
        self.libpanda.panda_main_loop_kick()  # the main loop may be asleep with the VM stopped

    def exit_cpu_loop(self):
        '''
        Stop cpu execution at nearest juncture.
        '''
        self.libpanda.panda_exit_loop = True

    def revert_async(self, snapshot_name): # In the next main loop, revert
        '''
        Request a snapshot revert, eventually. This is fairly dangerous
        because you don't know when it finishes. You should be using revert_sync
        from a blocking function instead. During run() only.
        '''
        self._needs_engine("revert_async")
        if not hasattr(self, 'warned_async'):
            self.warned_async = True
            print("WARNING: panda.revert_async may be deprecated in the near future")
        if debug:
            progress ("Loading snapshot " + snapshot_name)

        # Stop guest, queue up revert, then continue
        timer_start = time()
        self.vm_stop()
        charptr = self.ffi.new("char[]", bytes(snapshot_name, "utf-8"))
        self.queue_main_loop_wait_fn(self.libpanda.panda_revert, [charptr])
        self.queue_main_loop_wait_fn(self.libpanda.panda_cont)
        if debug:
            self.queue_main_loop_wait_fn(self._finish_timer, [timer_start, "Loaded snapshot"])

    def reset(self):
        """In the next main loop, reset to boot. During run() only."""
        self._needs_engine("reset")
        self._check_unlogged_mutation("reset")
        if debug:
            progress ("Resetting machine to start state")

        # Stop guest, queue up revert, then continue
        self.vm_stop()
        self.queue_main_loop_wait_fn(self.libpanda.panda_reset)
        self.queue_main_loop_wait_fn(self.libpanda.panda_cont)

    def cont(self):
        ''' Continue execution (run after vm_stop). During run() only. '''
        self._needs_engine("cont", after_ok=False)   # after: QEMU aborts (shutdown -> running)
        self.libpanda.panda_cont()
        self.running.set()

    def vm_stop(self, code=4):
        ''' Stop execution, default code means RUN_STATE_PAUSED. During run() only. '''
        self._needs_engine("vm_stop")
        self.libpanda.panda_stop(code)

    def snap(self, snapshot_name):
        '''
        Create snapshot with specified name

        From a queue_blocking function this returns once the snapshot is taken and the guest
        continues, so guest input sent afterwards (e.g. run_serial_cmd) isn't in the snapshot.
        From a callback it only queues the snapshot for the next main loop iteration. During
        run() only.

        Args:
            snapshot_name (str): name of the snapshot

        Returns:
            None
        '''
        self._needs_engine("snap")
        if debug:
            progress ("Creating snapshot " + snapshot_name)

        # Stop guest execution, queue up a snapshot, then continue
        timer_start = time()
        self.vm_stop()
        charptr = self.ffi.new("char[]", bytes(snapshot_name, "utf-8"))
        self.queue_main_loop_wait_fn(self.libpanda.panda_snap, [charptr])
        self.queue_main_loop_wait_fn(self.libpanda.panda_cont)
        if debug:
            self.queue_main_loop_wait_fn(self._finish_timer, [timer_start, "Saved snapshot"])
        if threading.current_thread() in (self.athread.athread, self.athread._athread):
            done = threading.Event()
            self.queue_main_loop_wait_fn(done.set)
            done.wait()

    def delvm(self, snapshot_name):
        '''
        Delete snapshot with specified name

        From a queue_blocking function this returns once the snapshot is deleted. From a callback
        it only queues the deletion for the next main loop iteration. The guest keeps running.

        Args:
            snapshot_name (str): name of the snapshot

        Returns:
            None
        '''

        if debug:
            progress ("Deleting snapshot " + snapshot_name)

        # Deleting a snapshot doesn't need the VM stopped (savevm and loadvm stop it themselves).
        charptr = self.ffi.new("char[]", bytes(snapshot_name, "utf-8"))
        self.queue_main_loop_wait_fn(self.libpanda.panda_delvm, [charptr])
        if threading.current_thread() in (self.athread.athread, self.athread._athread):
            done = threading.Event()
            self.queue_main_loop_wait_fn(done.set)
            done.wait()

    def enable_fast_coverage(self, map_size=1 << 16, filter_lo=0, filter_hi=0):
        '''
        Turn on AFL-style edge coverage (C: panda_cov_enable): each executed translated block
        does map[id ^ prev]++ and prev = id >> 1, with id a hash of the block's physical address.

        Args:
            map_size (int): bytes, a power of two from 256 to 16 MiB; fixed once the map exists
            filter_lo (int): instrument only blocks whose virtual address is at least this
            filter_hi (int): ... and below this; 0 instruments every block

        Returns:
            memoryview: the map (fast_coverage_map()), read and written in place

        TCG only. It flushes the translated code; call it with the VM stopped (from a main-loop
        function) or the flush happens before the vCPUs run on. A panda_fast_restore puts prev
        back to its value at panda_fast_snap and leaves the map alone: read a lap's map before
        restoring, then fast_coverage_clear().
        '''
        if self.libpanda.panda_cov_enable(map_size, filter_lo, filter_hi) != 0:
            raise ValueError(f"enable_fast_coverage: bad map_size {map_size} (a power of two, "
                             "256 to 16 MiB, and the same as the first call's)")
        return self.fast_coverage_map()

    def disable_fast_coverage(self):
        '''
        Turn edge coverage off (C: panda_cov_disable). The map is kept.
        '''
        self.libpanda.panda_cov_disable()

    def fast_coverage_map(self):
        '''
        The edge coverage map as a writable memoryview over the engine's own bytes (no copy),
        or None before enable_fast_coverage. C: panda_cov_map, panda_cov_map_size.
        '''
        size = self.libpanda.panda_cov_map_size()
        if size == 0:
            return None
        return memoryview(self.ffi.buffer(self.libpanda.panda_cov_map(), size))

    def fast_coverage_clear(self):
        '''
        Zero the edge coverage map (C: panda_cov_clear).
        '''
        self.libpanda.panda_cov_clear()

    def enable_block_coverage(self, filter_lo=0, filter_hi=0, edges=False):
        '''
        Record which translated blocks run, each (address space, start address) once, and with
        edges=True which (address space, from, to) block pairs (C: panda_cov_blocks_enable).
        Independent of enable_fast_coverage's AFL map. Read with block_coverage() and
        block_coverage_edges(); pandare2.drcov writes them as drcov files.

        Args:
            filter_lo (int): instrument only blocks whose virtual address is at least this
            filter_hi (int): ... and below this; 0 instruments every block (kernel too)
            edges (bool): also record edges

        TCG only; it flushes the translated code, like enable_fast_coverage.
        '''
        self.libpanda.panda_cov_blocks_enable(filter_lo, filter_hi, 1 if edges else 0)

    def disable_block_coverage(self):
        ''' Stop recording blocks (C: panda_cov_blocks_disable); what was recorded is kept. '''
        self.libpanda.panda_cov_blocks_disable()

    def block_coverage_filter(self, asid=None):
        '''
        Record only blocks run in address space asid (panda.current_asid), or all (None). No flush.
        '''
        self.libpanda.panda_cov_blocks_filter_asid(asid is not None, asid or 0)

    def block_coverage(self, asid=None):
        '''
        The recorded blocks, of asid or of every address space (None), sorted, as a list of
        (asid, pc, size). C: panda_cov_blocks_get.
        '''
        lib, one, a = self.libpanda, asid is not None, asid or 0
        n = lib.panda_cov_blocks_get(self.ffi.NULL, 0, one, a)
        while True:
            buf = self.ffi.new("PandaCovBlock[]", max(n, 1))
            m = lib.panda_cov_blocks_get(buf, n, one, a)
            if m <= n:
                return [(buf[i].asid, buf[i].pc, buf[i].size) for i in range(m)]
            n = m

    def block_coverage_edges(self, asid=None):
        '''
        The recorded edges, of asid or of all (None), as a list of (asid, from, to).
        C: panda_cov_edges_get.
        '''
        lib, one, a = self.libpanda, asid is not None, asid or 0
        n = lib.panda_cov_edges_get(self.ffi.NULL, 0, one, a)
        while True:
            buf = self.ffi.new("PandaCovEdge[]", max(n, 1))
            m = lib.panda_cov_edges_get(buf, n, one, a)
            if m <= n:
                return [(buf[i].asid, getattr(buf[i], "from"), buf[i].to) for i in range(m)]
            n = m

    def block_coverage_clear(self, asid=None):
        ''' Forget the recorded blocks and edges of asid, or all (None). C: panda_cov_blocks_clear. '''
        self.libpanda.panda_cov_blocks_clear(asid is not None, asid or 0)

    def block_coverage_inserts(self):
        ''' How many blocks and edges have been recorded so far (only grows). '''
        return self.libpanda.panda_cov_blocks_inserts()

    def proc_filter_add(self, pid=None, name=None, prefix=None, start=None):
        '''
        Register an engine process filter (C: panda_proc_filter_add) and return it: a ProcFilter,
        which is its id (0-63) as an int, with remove().
        Give one of: pid (whichever process holds it), name (a comm, or a list of them; a name of
        more than 15 characters also matches its first 15), prefix (a name prefix, or a list),
        or pid and start (exactly that process, by the provider's start time; pids are reused).
        Per vCPU, proc_filter_match(cpu, id) then says whether the current process satisfies it,
        and the proc_filter_changed callback runs when that changes.

        Filters follow processes through a process provider (osi_isf). Without one, the filter
        waits for one (pending) and pandare2 loads osi (disable-autoload) and osi_isf itself when
        the guest is Linux (os_version, -os linux-...) and the ISF is known (the generic= image's
        isf): before run(), at startup unless loaded by then; during the run, at once. Otherwise
        the filter keeps waiting: a filter still without a provider after startup fails it
        (EventsUnboundError, unless PANDA_EVENTS_STRICT=0), and the error (or, during the run, a
        warning) names what pandare2 was missing. Raises RuntimeError once the provider has found it
        cannot follow tasks (proc_filter_status says why). Before it has paired with the running
        kernel, the filter is accepted; check proc_filter_status once the guest runs.
        '''
        spec, keep = self._proc_filter_spec("proc_filter_add", pid, name, prefix, start)
        rc = self.libpanda.panda_proc_filter_add(spec)
        if rc < 0:
            import errno
            import os
            raise RuntimeError(f"panda_proc_filter_add: {os.strerror(-rc)}"
                               + (f" ({self.proc_filter_status()[1]})" if -rc == errno.EOPNOTSUPP else ""))
        self._proc_filter_provider("proc_filter_add")
        return ProcFilter(rc, self)

    def _proc_filter_autoload_missing(self):
        '''None if pandare2 can load osi_isf as the process provider, else what is missing.'''
        if not (self.os or "").lower().startswith("linux"):
            return (f"the guest is not known to be Linux (os_version={self.os!r}), and osi_isf is for "
                    f"Linux guests: give os_version='linux-...' (-os), or load a process provider")
        if not self.isf:
            return ("no ISF for osi_isf: pandare2 looks for the generic= image's isf, and "
                    + ("no generic= image was given" if not self._generic_given else "the image has none")
                    + ": give generic= an image with one (pandare2.mkimage), or load osi (disable-autoload) "
                      "and osi_isf with isf= yourself")
        if not isfile(self.isf):
            return f"the generic= image's ISF ({self.isf}) is not a file"
        return None

    def _proc_filter_autoload(self):
        '''Load osi (without its own OS plugin) and osi_isf with the image's ISF.'''
        if "osi" not in self.plugins:
            self.load_plugin("osi", {"disable-autoload": "true"})
        self.load_plugin("osi_isf")

    def _proc_filter_provider(self, what):
        '''
        A process filter was just added (by `what`). With no process provider registered: before
        run(), note it for startup (_proc_filter_provider_at_start); during the run, load osi_isf
        when that can be done, else warn with what is missing (the filter waits for a provider).
        Nothing when a provider is registered.
        '''
        import errno
        if self.libpanda.panda_proc_filter_status(self.ffi.NULL) != -errno.ENODEV:
            return
        if not getattr(self, "_initialized_panda", False):
            self._pf_wanted = self._pf_wanted or what
            return
        if "osi_isf" in self.plugins:
            self._pf_missing = f"{what}: osi_isf was unloaded; the filter waits for a process provider"
        else:
            self._pf_missing = self._proc_filter_autoload_missing()
            if self._pf_missing is None:
                self._proc_filter_autoload()
                return
            self._pf_missing = f"{what}: no process provider, and pandare2 did not load osi_isf: {self._pf_missing}"
        warn(self._pf_missing + " (the filter matches no process until one loads)")

    def _proc_filter_provider_at_start(self):
        '''Before panda_init: filters were added and no process provider was loaded: load osi_isf
        if that can be done, else note why for the startup report.'''
        if not self._pf_wanted or "osi_isf" in self.plugins:
            return
        missing = self._proc_filter_autoload_missing()
        if missing is None:
            self._proc_filter_autoload()
        else:
            self._pf_missing = (f"{self._pf_wanted}: no process provider, and pandare2 did not load "
                                f"osi_isf: {missing}")

    def _proc_filter_spec(self, what, pid, name, prefix, start):
        ''' A PandaProcFilterSpec for proc_filter_add's arguments, and the cdata it points to. '''
        spec = self.ffi.new("PandaProcFilterSpec *")
        keep = None
        given = [k for k, v in (("pid", pid), ("name", name), ("prefix", prefix)) if v is not None]
        if start is not None:
            if pid is None or name is not None or prefix is not None:
                raise ValueError(f"{what}: start needs pid, and nothing else")
            spec.kind, spec.pid, spec.start = self.libpanda.PANDA_PROC_FILTER_PROCESS, pid, start
        elif len(given) != 1:
            raise ValueError(f"{what}: give one of pid, name, prefix (or pid and start)")
        elif pid is not None:
            spec.kind, spec.pid = self.libpanda.PANDA_PROC_FILTER_PID, pid
        else:
            v = name if name is not None else prefix
            v = v if isinstance(v, str) else ",".join(v)
            keep = self.ffi.new("char[]", v.encode())
            spec.name = keep
            spec.kind = (self.libpanda.PANDA_PROC_FILTER_NAME if name is not None
                         else self.libpanda.PANDA_PROC_FILTER_PREFIX)
        return spec, keep

    def proc_filter_status(self):
        '''
        Whether the process filters follow the guest's processes (C: panda_proc_filter_status), as
        (status, why): 1 they do; 0 not decided yet (the provider pairs with the kernel once it
        runs); -ENODEV no process provider (filters wait for one); -EOPNOTSUPP the provider
        cannot follow tasks, and
        filters match no process. why names what is missing, or is None.
        '''
        why = self.ffi.new("const char **")
        rc = self.libpanda.panda_proc_filter_status(why)
        return rc, (self.ffi.string(why[0]).decode() if why[0] != self.ffi.NULL else None)

    def _proc_status_call(self, what, fn, *args):
        ''' A ProcStatus from the engine's fn(*args, PandaWatchStatus *), or None when it has none. '''
        out = self.ffi.new("PandaWatchStatus *")
        rc = getattr(self.libpanda, fn)(*args, out)
        if rc < 0:
            return None
        return ProcStatus(what, ProcStatus.STATES[out.state] if 0 <= out.state < 4 else str(out.state),
                          self.ffi.string(self.libpanda.panda_why_name(out.code)).decode(),
                          self.ffi.string(out.source).decode() if out.source != self.ffi.NULL else "engine",
                          self.ffi.string(out.reason).decode("utf-8", "replace"))

    def _proc_status_of(self, what, fid):
        st = self._proc_status_call(what, "panda_proc_filter_status_of", int(fid))
        return st if st is not None else ProcStatus(what, "unavailable", "filter_removed", "engine",
                                                  f"no filter {int(fid)} is registered")

    def proc_mask_status(self, mask, what="mask"):
        '''
        The `ProcStatus` of something that runs only under the process filters in mask (a bit
        mask of filter ids; 0: every process), such as a hook's proc_mask
        (C: panda_proc_mask_status): active if any of them is.
        '''
        return self._proc_status_call(what, "panda_proc_mask_status", mask)

    def proc_status(self):
        '''
        Every process-aware thing's `ProcStatus`, as a list: the process provider's task-switch
        watch (what process filters and per-process coverage follow), each registered process
        filter, and each callback and hook with a process filter. Computed now, from the engine's
        state.
        '''
        out = [self._proc_status_call("process provider", "panda_proc_watch_status")]
        for fid in range(64):
            st = self._proc_status_call(f"filter {fid}", "panda_proc_filter_status_of", fid)
            if st is not None:
                out.append(st)
        for rec in list(self.registered_callbacks.values()):
            h = rec.get('cb_handle')
            if h is not None and h._ids:
                out.append(h.status)
        out += [h.status for h in list(self.hook_list) if h._ids]
        return out

    def proc_filter_remove(self, fid):
        '''
        Unregister process filter fid (C: panda_proc_filter_remove). It is cleared first from the
        callbacks and hooks (`Hook`) that use it, since a later filter may get the same id; a
        callback or hook left with no filter is disabled.
        '''
        for rec in list(self.registered_callbacks.values()):
            h = rec.get('cb_handle')
            if h is None or fid not in h._ids or not h._live():
                continue
            ids = tuple(i for i in h._ids if i != fid)
            if not ids and rec['enabled'] and not self.ending:
                h.disable()
            h._set_filter(ids, sum(1 << i for i in ids))
            h._own = [pf for pf in h._own if pf.fid != fid]
        for h in list(self.hook_list):
            if h._deleted or fid not in h._ids:
                continue
            ids = tuple(i for i in h._ids if i != fid)
            if not ids and not self.ending:
                h.disable()
            h._set_filter(ids, sum(1 << i for i in ids))
            h._own = [pf for pf in h._own if pf.fid != fid]
        for key, pf in list(self._pf.items()):
            if pf.fid == fid:
                del self._pf[key]
        if self.libpanda.panda_proc_filter_remove(fid) != 0:
            raise ValueError(f"proc_filter_remove: no filter {fid}")

    def proc_filter_match(self, cpu, fid):
        ''' Whether cpu's current process satisfies filter fid (C: panda_proc_filter_match). '''
        return bool(self.libpanda.panda_proc_filter_match(cpu, fid))

    def proc_filter_mask(self, cpu):
        ''' The filters cpu's current process satisfies, as a bit mask (C: panda_proc_filter_mask). '''
        return self.libpanda.panda_proc_filter_mask(cpu)

    def _proc_filter_ids(self, cb, proc_filter):
        '''
        The ids in proc_filter (an id, a list of ids, or None) and their mask, for callback type
        cb, or for what a str cb names (a hook: any filter).
        '''
        what = cb if isinstance(cb, str) else f"callback {cb.name}"
        ids = () if proc_filter is None else (
            (proc_filter,) if isinstance(proc_filter, int) else tuple(proc_filter))
        mask = 0
        for fid in ids:
            if isinstance(fid, bool) or not isinstance(fid, int) or not 0 <= fid < 64:
                raise ValueError(f"{what}: bad process filter id {fid!r}")
            mask |= 1 << fid
        if mask and not isinstance(cb, str) and not self.libpanda.panda_callback_proc_filter_supported(cb.number):
            st = self._proc_status_call(f"callback {cb.name}", "panda_callback_type_status", cb.number, mask)
            raise ValueError(f"{what}: a process filter is not supported for this type "
                             f"({st.reason} [{st.code}])")
        return tuple(dict.fromkeys(ids)), mask

    def _finish_timer(self, start, msg):
        ''' Print how long some (main_loop_wait) task took '''
        t = time() - start
        print("{} in {:.08f} seconds".format(msg, t))


    def enable_tb_chaining(self):
        '''
        This function enables translation block chaining in QEMU
        '''
        if debug:
            progress("Enabling TB chaining")
        self.disabled_tb_chaining = False
        self.libpanda.panda_enable_tb_chaining()

    def disable_tb_chaining(self):
        '''
        This function disables translation block chaining in QEMU
        '''
        if not self.disabled_tb_chaining:
            if debug:
                progress("Disabling TB chaining")
            self.disabled_tb_chaining = True
            self.libpanda.panda_disable_tb_chaining()

    def _setup_internal_signal_handler(self, signal_handler=None):
        def SigHandler(SIG,a,b):
            from signal import SIGINT, SIGHUP, SIGTERM
            if SIG == SIGINT:
                self.exit_exception = KeyboardInterrupt
                self.end_analysis()
            elif SIG == SIGHUP:
                self.exit_exception = KeyboardInterrupt
                self.end_analysis()
            elif SIG == SIGTERM:
                self.exit_exception = KeyboardInterrupt
                self.end_analysis()
            else:
                print(f"PyPanda Signal handler received unhandled signal {SIG}")


        if signal_handler is not None:
            # store custom signal handler if requested1
            self.__sighandler = signal_handler

        if self._initialized_panda:
            # initialize and register signal handler only if panda is initialized
            self.__sighandler = (self.ffi.callback("void(int,void*,void*)", SigHandler)
                       if signal_handler is None and self.__sighandler is None
                       else self.ffi.callback("void(int,void*,void*)", self.__sighandler))

            self.libpanda.panda_setup_signal_handling(self.__sighandler)


    def run(self):
        '''
        This function starts our running PANDA instance from Python. At termination this function returns and the script continues to run after it.

        This function starts execution of the guest. It blocks until guest finishes.
        It also initializes panda object, clears main_loop_wait fns, and sets up internal callbacks.

        Returns:
            None: When emulation has finished due to guest termination, replay conclusion or a call to `Panda.end_analysis`

        Raises:
            EngineInUseError: another `Panda` in this process is running. Engines in one process
                share GLib's main context, so only one runs at a time (one after the other works,
                from any thread).
        '''
        _run_claim(self)
        try:
            self._run()
        finally:
            _run_release(self)

    def _run(self):
        if len(self.main_loop_wait_fnargs):
            if debug:
                print("Clearing prior main_loop_wait fns:", self.main_loop_wait_fnargs)
            self.main_loop_wait_fnargs = [] # [(fn, args), ...]

        self.ending = False

        if debug:
            progress ("Running")

        self.initializing.set()
        if not self._initialized_panda:
            self._initialize_panda()
        self.initializing.clear()



        self.athread.start()
        if not self.started.is_set():
            self.started.set()

        self.athread.ending = False

        # Ensure our internal CBs are always enabled
        self.enable_internal_callbacks()
        self._setup_internal_signal_handler()
        self.running.set()
        self._run_ended = False
        if "_dbg" in self.__dict__:
            self._dbg._machine(True)
        self.libpanda.panda_run() # Give control to panda
        self._run_ended = True
        if "_dbg" in self.__dict__:
            self._dbg._machine(False)
        self.running.clear() # Back from panda's execution (due to shutdown or monitor quit)
        self.unload_plugins() # Unload pyplugins and C plugins
        self.delete_callbacks() # Unload any registered callbacks
        self.plugins = plugin_list(self)
        # Write PANDALOG, if any
        #self.libpanda.panda_cleanup_record()
        # A replay ends with the VM shut down (the log's end); there is nothing to reset.
        if hasattr(self, "exit_exception"):
            saved_exception = self.exit_exception
            del self.exit_exception
            raise saved_exception


    @property
    def exit_exception(self):
        '''
        The exception that stopped the analysis: one a Python callback or queued function raised
        (with catch_exceptions), or KeyboardInterrupt from a signal. run() raises it when the
        guest stops. Unset (AttributeError) otherwise.
        '''
        if not self._exit:
            raise AttributeError("exit_exception")
        return self._exit[0]

    @exit_exception.setter
    def exit_exception(self, e):
        self._exit[:] = [e]

    @exit_exception.deleter
    def exit_exception(self):
        self._exit.clear()

    def end_analysis(self):
        '''
        Stop running machine.

        Call from any thread to unload all plugins and stop all queued functions.
        If called from async thread or a callback, it will also unblock panda.run()

        Note here we use the async class's internal thread to process these
        without needing to wait for tasks in the main async thread
        '''
        self.athread.ending = True
        self.ending = True
        # No vm_stop first: the engine pauses running vCPUs itself while it unloads C plugins, and
        # frees callback-list entries only once no vCPU can be walking them.
        self.unload_plugins()
        if self.running.is_set() or self.initializing.is_set():

            # If we were running, stop the execution and check if we crashed
            self.queue_async(self.stop_run, internal=True)

    def record(self, recording_name, snapshot_name=None):
        """Begins active recording with name provided.

        The recording is the log `<recording_name>-rr-nondet.log` plus the internal snapshot
        `rr-<basename>` in the disk image, which `run_replay` loads. The request runs from the
        main loop: from a non-callback thread, `wait_rr("record")` waits for it.

        Args:
            recording_name (string): name of recording to save.
            snapshot_name (string, optional): Before recording starts restore to this snapshot name. Defaults to None.

        Raises:
            Exception: raises exception if there was an error starting recording.
            NotImplementedError: under accel="kvm" (record and replay need TCG).
            RuntimeError: before run() (only a running VM can be recorded), or without
                capabilities=["record"].
        """
        self._needs_tcg("record")
        self._needs_engine("record")
        if "record" not in self.capabilities:
            raise RuntimeError('record needs the record capability, chosen at startup: '
                               'Panda(..., capabilities=["record"])')
        self._check_rr_observers()
        if snapshot_name == None:
            snapshot_name_ffi = self.ffi.NULL
        else:
            snapshot_name_ffi = self.ffi.new("char[]",snapshot_name.encode())
        recording_name_ffi = self.ffi.new("char[]", recording_name.encode())
        result = self.libpanda.panda_record_begin(recording_name_ffi,snapshot_name_ffi)
        res_string_enum = self.ffi.string(self.ffi.cast("RRCTRL_ret",result))
        if res_string_enum != "RRCTRL_OK":
           raise Exception(f"record method failed with RTCTL_ret {res_string_enum} ({result})")

    def end_record(self):
        """Stop active recording.

        Raises:
            Exception: raises exception if there was an error stopping recording.
        """
        result = self.libpanda.panda_record_end()
        res_string_enum = self.ffi.string(self.ffi.cast("RRCTRL_ret",result))
        if res_string_enum != "RRCTRL_OK":
           raise Exception(f"record method failed with RTCTL_ret {res_string_enum} ({result})")

    def recording_exists(self, name):
        '''
        Checks if a recording file exists on disk.

        Args:
            name (str): name of the recording to check for (e.g., `foo` which uses `foo-rr-snp` and `foo-rr-nondet.log`)
        
        Returns:
            boolean: true if file exists, false otherwise
        '''
        return exists(name + "-rr-nondet.log")

    def wait_rr(self, mode, timeout=60):
        '''
        Waits (from a thread that isn't running guest code, e.g. a @blocking function) until a
        record/replay request has been carried out.

        Args:
            mode (str): "record", "replay" or "off"
            timeout (float): seconds

        Raises:
            TimeoutError: the state wasn't reached in time (the request failed, see the log)
        '''
        want = {"record": lambda: self.libpanda.rr_in_record(),
                "replay": lambda: self.libpanda.rr_in_replay(),
                "off": lambda: not self.libpanda.rr_on()}[mode]
        deadline = time() + timeout
        while not want():
            if time() > deadline:
                raise TimeoutError(f"record/replay state {mode} not reached")
            sleep(0.05)

    def run_replay(self, replaypfx):
        '''
        Load a replay and run it. Starts PANDA execution and returns after end of VM execution.

        A replay needs no capability: called before the engine has started (a Panda that has
        not run), it launches the recording's machine (the recordable one that
        capabilities=["record"] builds) instead of the one panda_args had.

        Args:
            replaypfx (str): Replay name/path (e.g., "foo" or "./dir/foo")

        Returns:
            None
        '''
        self._needs_tcg("run_replay")
        self._check_rr_observers()
        if not isfile(replaypfx+"-rr-nondet.log"):
            raise ValueError("Replay files not present to run replay of {}".format(replaypfx))

        if not self._initialized_panda and self._replay_machine_args is not None:
            if self._accel_given:
                raise ValueError("run_replay: an -accel in extra_args; a replay selects the "
                                 "accelerator itself (-accel tcg,thread=single,rr-ready=on)")
            start, end = self._machine_span
            self.panda_args[start:end] = self._replay_machine_args
            self._machine_span = (start, start + len(self._replay_machine_args))
            self._replay_machine_args = None
            logger.info("Panda args (replay): %s", " ".join(map(shlex_quote, self.panda_args)))
        self.ending = False

        if debug:
            progress ("Replaying %s" % replaypfx)

        _run_claim(self)    # run() releases it
        try:
            if not self._initialized_panda:  # the request needs the main loop's context
                self.initializing.set()
                self._initialize_panda()
                self.initializing.clear()
            charptr = self.ffi.new("char[]",bytes(replaypfx,"utf-8"))
            result = self.libpanda.panda_replay_begin(charptr)
            if result != 0:
                raise Exception(f"replay of {replaypfx} failed with RRCTRL_ret {result}")
        except BaseException:
            _run_release(self)
            raise
        self._in_replay = True
        # The replay writes the guest's serial output to the socket again; nothing reads it, and a
        # full socket would block the replaying vCPU. Keep it drained (bytes in replay_serial).
        self.replay_serial = b""
        drain = None
        if self.serial_socket is not None:
            drain = threading.Thread(target=self._drain_serial, daemon=True)
            drain.start()
        self.run()
        self._in_replay = False
        if drain is not None:
            drain.join(timeout=1)

    def _drain_serial(self):
        while self._in_replay:
            try:
                readable, _, _ = select.select([self.serial_socket], [], [], 0.2)
                if readable:
                    data = self.serial_socket.recv(65535)
                    if not data:
                        return
                    self.replay_serial += data
            except (OSError, ValueError):
                return


    def end_replay(self):
        '''
        Terminates a currently running replay

            Returns:
                None

            Raises:
                Exception: raises exception if no replay is active or termination failed.
        '''

        if self._in_replay is False:
            raise Exception("Tried to terminate replay while not in replay mode!")

        result = self.libpanda.panda_replay_end()

        res_string_enum = self.ffi.string(self.ffi.cast("RRCTRL_ret",result))
        if res_string_enum != "RRCTRL_OK":
           raise Exception(f"ending record method failed with RTCTL_ret {res_string_enum} ({result})")


    def require(self, name):
        '''
        Load a C plugin with no arguments. Deprecated. Use load_plugin
        '''
        self.load_plugin(name, args={})
    
    def _plugin_loaded(self, name):
        name_c = self.ffi.new("char[]", bytes(name, "utf-8"))
        return self.libpanda.panda_get_plugin_by_name(name_c) != self.ffi.NULL

    def load_plugin(self, name, args={}):
        '''
        Load a C plugin, optionally with arguments. Before or during run().

        With an image (generic=) that has kernel symbols, osi_linux gets the image's
        `kconf_file` and osi_isf its `isf` unless args give their own. (A plugin that osi loads
        by itself, without disable-autoload, gets no arguments.)

        Args:
            name (str): Name of plugin
            args (dict): Arguments matching key to value. e.g. {"key": "value"} sets option `key` to `value`.

        Returns:
            None.

        Raises:
            ValueError: args is not a list or dict, or the guest OS is Windows or FreeBSD and the
                plugin is syscalls2 or one that loads it (Linux guests only).
        '''
        image_arg = {"osi_linux": ("kconf_file", self.kconf_file), "osi_isf": ("isf", self.isf)}.get(name)
        if image_arg and image_arg[1]:
            key, value = image_arg
            if isinstance(args, dict) and key not in args:
                args = {**args, key: value}
            elif isinstance(args, list) and not any(a.startswith(key + "=") for a in args):
                args = args + [f"{key}={value}"]
        # [NEW] Update cache
        if name == "osi_linux":
            self._osi_linux_loaded = True
        if debug:
            progress ("Loading plugin %s" % name),

        argstrs_ffi = []
        if isinstance(args, dict):
            for k,v in args.items():
                this_arg_s = "{}={}".format(k,v)
                this_arg = self.ffi.new("char[]", bytes(this_arg_s, "utf-8"))
                argstrs_ffi.append(this_arg)

            n = len(args.keys())
        elif isinstance(args, list):
            for arg in args:
                this_arg = self.ffi.new("char[]", bytes(arg, "utf-8"))
                argstrs_ffi.append(this_arg)
            n = len(args)

        else:
            raise ValueError("Arguments to load plugin must be a list or dict of key/value pairs")

        # First set qemu_path so plugins can load (may be unnecessary after the first time)
        assert(self.panda), "Unknown location of PANDA"
        panda_name_ffi = self.ffi.new("char[]", bytes(self.panda,"utf-8"))
        self.libpanda.panda_set_qemu_path(panda_name_ffi)

        if len(argstrs_ffi):
            plugin_args = argstrs_ffi
        else:
            plugin_args = self.ffi.NULL

        self._prepare_engine()
        # these load syscalls2, whose refusal would abort the process
        if name in ("syscalls2", "syscalls_logger", "proc_start_linux", "osi_linux") and \
                self.get_os_family() in ("OS_WINDOWS", "OS_FREEBSD"):
            os_name = self.ffi.string(self.libpanda.panda_os_name).decode(errors="replace")
            raise ValueError(f"plugin {name} supports Linux guests only (syscalls2 has no system-call "
                             f"profile for {os_name!r})")
        self._bind_plugin(name)
        charptr = self.ffi.new("char[]", bytes(name,"utf-8"))
        self.libpanda.panda_require_from_library(charptr, plugin_args, len(argstrs_ffi))
        self._load_plugin_library(name)

    def _bind_plugin(self, name):
        '''
        Open the plugin before the engine does, to check that it binds to this engine. panda-ng's
        plugins (and buildPandaPlugin's) are linked against their engine; one built without that
        DT_NEEDED finds panda_* only in the global scope. For such a plugin the engine is put in
        the global scope, as pandare2 used to load it, if it is the only engine in this process.
        '''
        if self._engine_global or name in self.plugins:
            return
        path = pjoin(self.get_plugin_path(), f"libpanda-{name}_{self.arch_name}-{self.target}.{self.dll_extension}")
        if not isfile(path):
            return                          # the engine searches its own paths and reports it
        flags = self.ffi.RTLD_NOW | self.ffi.RTLD_LOCAL
        try:
            self.plugins[name] = self.ffi.dlopen(path, flags)
            return
        except OSError as e:
            if "undefined symbol" not in str(e):
                return                      # left to the engine, which reports why
            err = e
        with _engines_lock:
            others = sorted(a for a in _engines if a != self.arch_name)
            if others:
                raise EngineInUseError(
                    f"plugin {name} ({path}) is not linked against its engine "
                    f"(libpanda-{self.arch_name}-{self.target}.{self.dll_extension}), so it can only "
                    f"use an engine in the global symbol scope, and this process also has a Panda "
                    f"for {', '.join(others)}: {err}. Relink the plugin with "
                    f"-l:libpanda-{self.arch_name}-{self.target}.{self.dll_extension} (the flake's "
                    f"buildPandaPlugin does), or " + _ONE_PER_PROCESS[0].lower() + _ONE_PER_PROCESS[1:])
            warn(f"plugin {name} is not linked against its engine; loading the {self.arch_name} "
                 f"engine RTLD_GLOBAL for it. This process can then have no Panda of another arch.")
            self.ffi.dlopen(self.libpanda_path, self.ffi.RTLD_NOW | self.ffi.RTLD_NOLOAD | self.ffi.RTLD_GLOBAL)
            self._engine_global = True
            if self.arch_name in _engines:
                _engines[self.arch_name]["global"] = True
        self.plugins[name] = self.ffi.dlopen(path, flags)

    def unload_plugin(self, name):
        '''
        Unload plugin with given name.

        Args:
            name (str): Name of plug

        Returns:
            None
        '''
        if debug:
            progress ("Unloading plugin %s" % name),
        # [NEW] Update cache
        if name == "osi_linux":
            self._osi_linux_loaded = False
        if name == "hooks":
            self._drop_hooks()
        name_ffi = self.ffi.new("char[]", bytes(name,"utf-8"))
        self.libpanda.panda_unload_plugin_by_name(name_ffi)

    def _unload_pyplugins(self):
        '''
        Unload Python plugins first.
        
        We have to be careful to not remove __main_loop_wait because we're executing inside of __main_loop_wait and it more work to do
        
        We achieve this by first popping main loop wait and then re-adding it after unloading all other callbacks
        '''
        mlw = self.registered_callbacks.pop("__main_loop_wait")

        # First unload python plugins, should be safe to do anytime
        while self.registered_callbacks:
            try:
                self.delete_callback(list(self.registered_callbacks.keys())[0])
            except IndexError:
                continue
    
        self.registered_callbacks["__main_loop_wait"] = mlw

        # Next, unload any pyplugins
        if hasattr(self, "_pyplugin_manager"):
            self.pyplugins.unload_all()

    def unload_plugins(self):
        '''
        Disable all python plugins and request to unload all c plugins
        at the next main_loop_wait.

        XXX: If called during shutdown/exit, c plugins won't be unloaded here
        because the next main_loop_wait will never happen.
        '''
        if debug:
            progress ("Disabling all python plugins, unloading all C plugins")

        # In next main loop wait, unload all python plugin
        self.queue_main_loop_wait_fn(self._unload_pyplugins)

        # Then unload C plugins. May be unsafe to do except from the top of the main loop
        self.queue_main_loop_wait_fn(self.libpanda.panda_unload_plugins)
        # The hooks plugin's copies of the hooks go with it
        self.queue_main_loop_wait_fn(self._drop_hooks)

    def physical_memory_read(self, addr, length, fmt='bytearray'):
        '''
        Read guest physical memory. In the specified format. Note that the `ptrlist` format
        returns a list of integers, each of the specified architecture's pointer size.

        Args:
            addr (int): Address
            length (int): length of array you would like returned
            fmt (str): format for returned array. Options: 'bytearray', 'int', 'str', 'ptrlist'

        Returns:
            Union[bytearray, int, str, list[int]]: memory data

        Raises:
            ValueError: if memory access fails or fmt is unsupported
        '''
        return self._memory_read(None, addr, length, physical=True, fmt=fmt)

    def virtual_memory_read(self, cpu, addr, length, fmt='bytearray'):
        '''
        Read guest virtual memory.

        Args:
            cpu (CPUState): CPUState structure
            addr (int): Address
            length (int): length of data you would like returned
            fmt: format for returned array. See `physical_memory_read`.

        Returns:
            Union[bytearray, int, str, list[int]]: memory data

        Raises:
            ValueError: if memory access fails or fmt is unsupported
        '''

        if fmt == 'bytearray' and self._engine_started and type(addr) is int and not self._osi_linux_loaded:
            # the common case in one frame (_memory_read below does the same, and the rest)
            buf = self.ffi.new("char[]", length)
            err = self._vmr_c(cpu, addr & self._addr_mask, buf, length)
            if err != 0:
                raise ValueError(f"Failed to read guest memory at {addr:x} got err={err}")
            return self.ffi.unpack(buf, length)
        return self._memory_read(cpu, addr, length, physical=False, fmt=fmt)

    def _vmr_fn(self):
        '''The virtual-memory read the helpers use: osi_linux's when it is loaded, else the engine's.'''
        if self._osi_linux_loaded:
            return self.plugins["osi_linux"].osi_linux_virtual_memory_read
        return self.libpanda.panda_virtual_memory_read_external

    def _memory_read(self, env, addr, length, physical=False, fmt='bytearray'):
        '''
        Read but with an autogen'd buffer
        Supports physical or virtual addresses. During run() (or after it, from the stopped VM).
        Raises ValueError if read fails
        '''
        self._needs_engine("reading guest memory")
        if not isinstance(addr, int):
            raise ValueError(f"Unsupported read from address {repr(addr)}")

        buf = self.ffi.new("char[]", length)
        # cffi takes Python ints for the address and length; masking keeps a negative address
        # from overflowing the unsigned argument (as the cast to uint<bits>_t did)
        addr_u = addr & ((1 << self.bits) - 1)
        if physical:
            err = self.libpanda.panda_physical_memory_read_external(addr_u, buf, length)
        else:
            err = self._vmr_fn()(env, addr_u, buf, length)

        if err != 0:
            # TODO: We should support a custom error class instead of a generic ValueError
            raise ValueError(f"Failed to read guest memory at {addr:x} got err={err}")

        r = self.ffi.unpack(buf, length)
        if fmt == 'bytearray':
            return r
        elif fmt=='int':
            return int.from_bytes(r, byteorder=self.endianness)  # XXX size better be small enough to pack into an int!
        elif fmt=='str':
            return self.ffi.string(buf, length)
        elif fmt=='ptrlist':
            # This one is weird. Chunk the memory into byte-sequences of (self.bits/8) bytes and flip endianness as approperiate
            # return a list
            bytelen = int(self.bits/8)
            if (length % bytelen != 0):
                raise ValueError(f"Memory of size {length} does not evenly divide into {bytelen} byte chunks")
            order = "<" if self.endianness == "little" else ">"
            return list(struct_unpack(f"{order}{length // bytelen}{'I' if bytelen == 4 else 'Q'}", r))

        else:
            raise ValueError("fmt={} unsupported".format(fmt))

    def physical_memory_write(self, addr, buf):
        '''
        Write guest physical memory.

        Args:
            addr (int): Address
            buf (bytestring):  byte string to write into memory

        Returns:
            None

        Raises:
            ValueError: if the call to panda.physical_memory_write fails (e.g., if you pass a pointer to an invalid memory region)
        '''
        self._memory_write(None, addr, buf, physical=True)

    def virtual_memory_write(self, cpu, addr, buf):
        '''
        Write guest virtual memory.

        Args:
            cpu (CPUState): CPUState structure
            addr (int): Address
            buf (bytestr): byte string to write into memory

        Returns:
            None

        Raises:
            ValueError: if the call to panda.virtual_memory_write fails (e.g., if you pass a pointer to an unmapped page)
        '''
        self._memory_write(cpu, addr, buf, physical=False)

    def _memory_write(self, cpu, addr, buf, physical=False):
        '''
        Write a bytearray into memory at the specified physical/virtual address, through the
        guest-write API (panda.guest): logged while recording, refused (GuestWriteRefused) where
        record/replay can't log it, GuestWriteFault (a ValueError) where it doesn't translate.
        '''
        if not hasattr(self, "_memcb"): # XXX: Why do we enable memcbs for memory writes?
            self._needs_engine("writing guest memory")
            self.enable_memcb()

        if physical:
            self.guest.write_phys(addr, buf)
        else:
            self.guest.write_virt(cpu, addr, buf)

    def _set_extra_plugin_path(self, path):
        pp = self.ffi.new("char[]", bytes(path, "utf-8"))
        self.libpanda.panda_set_extra_plugin_path(pp)


    def _load_plugin_library(self, name):
        if not name in self.plugins.keys():
            plugin = pjoin(*[self.get_plugin_path(), f"libpanda-{name}_{self.arch_name}-{self.target}.{self.dll_extension}"])
            if not isfile(plugin):
                raise FileNotFoundError(f"plugin {name}: no {plugin}")
            self.plugins[name] = self.ffi.dlopen(plugin)

    def queue_async(self, f, internal=False):
        '''
        Explicitly queue work in the asynchronous work queue.

        Args:
            f: A python function with no arguments to be called at a later time. The function should
                be decorated with `@pandare.blocking`. You generally want to use `panda.queue_blocking` over this function.

        Returns:
            None
        '''

        # this takes the blocking function and handles errors
        @blocking
        def wrapper():
            try:
                f()
            except Exception as e:
                if self.catch_exceptions:
                    self.exit_exception = e
                    self.end_analysis()
                else:
                    raise e

        # Keep the original function name instead of replacing it with 'wrapper'
        wrapper.__name__ = f.__name__
        self.athread.queue(wrapper, internal=internal)

    def map_memory(self, name, size, address):

        '''
        Make a new memory region.

        Args:
            name (str): This is an internal reference name for this region. Must be unique.
            size (int): number of bytes the region should be.
            address (int): start address of region

        Raises:
            RuntimeError: if the region could not be made (QEMU reports why)
        '''

        self._check_unlogged_mutation("mapping guest memory")
        name_c = self.ffi.new("char[]", bytes(name, "utf-8"))
        size = ceil(size/4096)*4096 # Must be page-aligned
        if self.libpanda.map_memory(name_c, size, address) != 0:
            raise RuntimeError(f"map_memory {name} at {address:#x}: failed")

    def read_str(self, cpu, ptr, max_length=None):
        '''
        Helper to read a null-terminated string from guest memory given a pointer and CPU state
        May return an exception if the call to panda.virtual_memory_read fails (e.g., if you pass a
        pointer to an unmapped page)

        Args:
            cpu (CPUState): CPUState structure
            ptr (int): Pointer to start of string
            max_length (int): Optional length to stop reading at

        Returns:
            string: Data read from memory

        A string that runs into memory that can't be read raises ValueError, as the byte-at-a-
        time read did; with max_length, only the first max_length bytes need to be readable.
        '''
        rs = self._read_str_c
        if rs is not None and max_length is None and type(ptr) is int and self._engine_started \
                and not self._osi_linux_loaded:
            # the common case, a string shorter than 4 KiB, in one frame and one engine call
            buf = self.ffi.new("char[4096]")
            got = rs(cpu, ptr & self._addr_mask, buf, 4096)
            if 0 <= got < 4096:
                return self.ffi.buffer(buf, got)[:].decode("utf8", "ignore")
        self._needs_engine("reading guest memory")
        if not isinstance(ptr, int):
            raise ValueError(f"Unsupported read from address {repr(ptr)}")
        return self._read_cstr(cpu, ptr, max_length).decode("utf8", "ignore")

    def _read_cstr(self, cpu, ptr, max_length=None):
        '''
        The bytes of the NUL-terminated string at guest virtual address ptr, without the NUL, at
        most max_length of them. Raises ValueError where a byte-by-byte read would fail (at an
        unreadable byte before the NUL and within max_length).

        With the engine's read (no osi_linux) it is one panda_virtual_memory_read_str call per
        4 KiB; otherwise (osi_linux's read) one read per page: the rest of
        ptr's page, then whole pages, the NUL found with bytes.find. Either reads past the NUL
        within the page holding it. The place for other readers (e.g. one that pages memory in).
        '''
        if max_length is not None and max_length <= 0:
            return b""
        ffi = self.ffi
        mask = (1 << self.bits) - 1
        ptr &= mask
        out = []
        left = -1 if max_length is None else max_length
        if not self._osi_linux_loaded and self._read_str_c is not None:
            rs, size = self._read_str_c, 4096
            while left:
                n = size if left < 0 else min(size, left)
                buf = ffi.new("char[]", n)
                got = rs(cpu, ptr, buf, n)
                if got < 0:
                    raise ValueError(f"Failed to read guest memory at {(ptr - 1 - got) & mask:x} got err=-1")
                out.append(ffi.buffer(buf, got)[:])
                if got < n:
                    break
                left -= n
                ptr = (ptr + n) & mask
            return b"".join(out)
        read = self._vmr_fn()
        while left:
            n = 4096 - (ptr & 4095)
            if 0 < left < n:
                n = left
            buf = ffi.new("char[]", n)
            if read(cpu, ptr, buf, n) != 0:
                # 4 KiB need not be the guest's page size: go on a byte at a time to the NUL or
                # the first unreadable byte
                for k in range(n):
                    if read(cpu, (ptr + k) & mask, buf, 1) != 0:
                        raise ValueError(f"Failed to read guest memory at {(ptr + k) & mask:x} got err=-1")
                    if buf[0] == b"\0":
                        return b"".join(out)
                    out.append(buf[0])
                left -= n
                ptr = (ptr + n) & mask
                continue
            chunk = ffi.buffer(buf, n)[:]
            nul = chunk.find(b"\0")
            if nul >= 0:
                out.append(chunk[:nul])
                break
            out.append(chunk)
            left -= n
            ptr = (ptr + n) & mask
        return b"".join(out)

    def to_unsigned_guest(self, x):
        '''
        Convert a singed python int to an unsigned int32/unsigned int64
        depending on guest bit-size

        Args:
            x (int): Python integer

        Returns:
            int: Python integer representing x as an unsigned value in the guest's pointer-size.
        '''
        import ctypes
        if self.bits == 32:
            return ctypes.c_uint32(x).value
        elif self.bits == 64:
            return ctypes.c_uint64(x).value
        else:
            raise ValueError("Unsupported number of bits")

    def from_unsigned_guest(self, x, bits=None):
        '''
        Convert an unsigned int32/unsigned int64 from the guest
        (depending on guest bit-size) to a (signed) python int

        Args:
            x (int): Python integer representing an unsigned value in the guest's pointer-size

        Returns:
            int: Python integer representing x as a signed value
        '''
        if bits == None:
            bits = self.bits
        if x >= 2**(bits-1): # If highest bit is set, it's negative
            return (x - 2**bits)
        else: # Else it's positive
            return x

    def queue_blocking(self, func, queue=True):
        """
        Decorator to mark a function as `blocking`, and (by default) queue it to run asynchronously.
        This should be used to mark functions that will drive guest execution. Functions will be run
        in the order they are defined. For more precise control, use `panda.queue_async`.


        ```
        @panda.queue_blocking
        def do_something():
            panda.revert_sync('root')
            print(panda.run_serial_cmd('whoami'))
            panda.end_analysis()
        ```

        is equivalent to

        ```
        @blocking
        def run_whoami():
            panda.revert_sync('root')
            print(panda.run_serial_cmd('whoami'))
            panda.end_analysis()

        panda.queue_async(run_whoami)
        ```

        Args:
            func (function): Function to queue
            queue (bool): Should function automatically be queued

        Returns:
            None

        """
        f = blocking(func)
        if queue:
            self.queue_async(f)
        return f

    # PyPlugin helpers
    @property
    def pyplugins(self):
        """
        A reference to an auto-instantiated `pandare.pyplugin.PyPluginManager` class.
        """
        if not hasattr(self, "_pyplugin_manager"):
            from .pypluginmanager import PyPluginManager
            self._pyplugin_manager = PyPluginManager(self)
        return self._pyplugin_manager


    ########################## LIBPANDA FUNCTIONS ########################
    # Methods that directly pass data to/from PANDA with no extra logic beyond argument reformatting.

    def enable_memcb(self):
        '''
        Enable memory callbacks. Must be called for memory callbacks to work.
        pypanda enables this automatically with some callbacks.
        '''
        self._memcb = True
        self.libpanda.panda_enable_memcb()

    def disable_memcb(self):
        '''
        Disable memory callbacks. Must be enabled for memory callbacks to work.
        pypanda enables this automatically with some callbacks.
        '''
        self._memcb = False
        self.libpanda.panda_disable_memcb()

    def virt_to_phys(self, cpu, addr):
        '''
        Convert virtual address to physical address.

        Args:
            cpu (CPUState): CPUState struct
            addr (int): virtual address to convert

        Return:
            int: physical address
        '''
        if self._osi_linux_loaded:
            return self.plugins["osi_linux"].osi_linux_virt_to_phys(cpu, addr)
        else:
            return self.libpanda.panda_virt_to_phys_external(cpu, addr)

    def enable_plugin(self, handle):
        '''
        Enable plugin.

        Args:
            handle (int): pointer to handle returned by plugin

        Return:
            None
        '''
        self.libpanda.panda_enable_plugin(handle)

    def disable_plugin(self, handle):
        '''
        Disable plugin.

        Args:
            handle (int): pointer to handle returned by plugin

        Return:
            None
        '''
        self.libpanda.panda_disable_plugin(handle)

    def flush_tb(self):
        '''
        This function requests that the translation block cache be flushed as soon as possible. If running with translation block chaining turned off, this will happen when the current translation block is done executing.
        Flushing the translation block cache is additionally necessary if the plugin makes changes to the way code is translated. For example, by using panda_enable_precise_pc.
        '''
        return self.libpanda.panda_do_flush_tb()

    def break_exec(self):
        '''
        If called from a start block exec callback, will cause the emulation to bail *before* executing
        the rest of the current block.
        '''
        return self.libpanda.panda_do_break_exec()

    def enable_precise_pc(self):
        '''
        By default, QEMU does not update the program counter after every instruction.
        This function enables precise tracking of the program counter. After enabling precise PC tracking, the program counter will be available in env->panda_guest_pc and can be assumed to accurately reflect the guest state.
        '''
        self.libpanda.panda_enable_precise_pc()

    def disable_precise_pc(self):
        '''
        By default, QEMU does not update the program counter after every instruction.
        This function disables precise tracking of the program counter.
        '''
        self.libpanda.panda_disable_precise_pc()

    def in_kernel(self, cpustate):
        '''
        Returns true if the processor is in the privilege level corresponding to kernel mode for any of the PANDA supported architectures.
        Legacy alias for in_kernel_mode().
        '''
        return self.libpanda.panda_in_kernel_external(cpustate)

    def in_kernel_mode(self, cpustate):
        '''
        Check if the processor is running in priviliged mode.

        Args:
            cpustate (CPUState): CPUState structure

        Returns:
            Bool: If the processor is in the privilege level corresponding to kernel mode
                  for the given architecture
        '''
        return self.libpanda.panda_in_kernel_mode_external(cpustate)

    def in_kernel_code_linux(self, cpustate):
        '''
        Check if the processor is running in linux kernelspace.

        Args:
            cpustate (CPUState): CPUState structure

        Returns:
            Bool: If the processor is running in Linux kernel space code.
        '''
        return self.libpanda.panda_in_kernel_code_linux_external(cpustate)

    def g_malloc0(self, size):
        '''
        Helper function to call glib malloc

        Args:
            size (int): size to call with malloc

        Returns:
            buffer of the requested size from g_malloc
        '''
        return self.libpanda.g_malloc0(size)

    def current_sp(self, cpu):
        '''
        Get current stack pointer

        Args:
            cpu (CPUState): CPUState structure

        Return:
            int: Value of stack pointer
        '''
        return self.libpanda.panda_current_sp_external(cpu)

    def current_pc(self, cpu):
        '''
        Get current program counter

        Args:
            cpu (CPUState): CPUState structure

        Return:
            integer value of current program counter

        .. Deprecated:: Use panda.arch.get_pc(cpu) instead
        '''
        return self.libpanda.panda_current_pc(cpu)

    def current_asid(self, cpu):
        '''
        Get the current process's identifier: the physical address of its top-level page table
        (x86 CR3, arm TTBR0, riscv satp) where the architecture has one, else the hardware ASID
        (mips, ppc). asid_changed callbacks get the old and new values of this.

        Args:
            cpu (CPUState): CPUState structure

        Returns:
            integer: the current process's identifier
        '''
        return self.libpanda.panda_current_asid(cpu)

    def current_asid_field(self, cpu):
        '''
        Get the hardware address-space id field (x86 PCID, arm ASID, riscv satp.ASID, mips
        EntryHi.ASID, ppc PID). Guests recycle these, so unlike current_asid they don't identify a
        process.

        Args:
            cpu (CPUState): CPUState structure

        Returns:
            integer: the ASID field
        '''
        return self.libpanda.panda_current_asid_field(cpu)

    def tb_pc(self, cpu, tb):
        '''
        Get the guest virtual address of the block a block callback (before/after_block_exec,
        start/end_block_exec, after_block_translate) was called for. Use it instead of tb.pc,
        which is 0 for a block QEMU shares between the virtual addresses that map its code
        (CF_PCREL) unless address-keyed instrumentation bound it to one.

        Args:
            cpu (CPUState): CPUState structure
            tb (TranslationBlock): the callback's TranslationBlock

        Returns:
            integer: the block's virtual address
        '''
        return self.libpanda.panda_tb_pc(cpu, tb)

    def get_id(self, cpu):
        '''
        Get an identifier for the running task: the engine's `panda_current_task_id`. That is
        the registered task locator's current task when the locator has one, else the current
        address-space identifier (`current_asid`). It does not load the hw_proc_id plugin.

        On mips and loongarch64 Linux, with the `linux_task` locator loaded (syscalls2 and
        osi_linux load it, or load it yourself), this is the running task's thread_info (on
        mips, as hw_proc_id returned).
        Without a locator, and on the other architectures for now, it is the ASID; on mips that
        is the hardware ASID (EntryHi), which the kernel recycles, so it does not identify a
        process there. Which kind it is depends on what is loaded: compare values within one
        run. To identify a process, use the osi process key (osi_isf's
        `osi_isf_current_process_key`: the pid and the process's start time).

        Args:
            cpu (CPUState): CPUState structure

        Returns:
            integer: the running task's identifier (`panda_current_task_id`)
        '''
        return self.libpanda.panda_current_task_id(cpu)

    def task_key(self, cpu):
        '''
        The current task's key, as the engine's system-call pairing reads it
        (`panda_task_key`): the same for every system call one thread makes, different between
        live threads. Valid at the user/kernel boundary, e.g. in a syscalls2 callback. With the
        `linux_task` locator (syscalls2 loads it), the key is a register or a kernel word, per
        architecture (docs/design/syscall-pairing.md); without one, the call key (address-space
        root and user stack pointer, combined).  Outside user mode it is ("none", 0).

        Args:
            cpu (CPUState): CPUState structure

        Returns:
            tuple: (kind, key): kind is "none", "call", "reg" or "word", key an integer (0 for
            "none")
        '''
        key = self.ffi.new("uint64_t *")
        kind = self.libpanda.panda_task_key(cpu, key)
        return ({0: "none", 1: "call", 2: "reg", 3: "word"}.get(kind, str(kind)), int(key[0]))

    def disas2(self, code, size):
        '''
        Call panda_disas to diasassemble an amount of code at a pointer.
        FIXME: seem to not match up to PANDA definition
        '''
        self.libpanda.panda_disas(code, size)

    def cleanup(self):
        '''
        Unload all plugins.

        Returns:
            None
        '''
        self.libpanda.panda_cleanup()

    def get_cpu(self):
        '''
        This function returns first_cpu CPUState object from QEMU.
        XXX: You rarely want this

        Returns:
            CPUState: cpu
        '''
        return self.libpanda.get_cpu()

    def garray_len(self, garray):
        '''
        Convenience function to get array length of glibc array.

        Args:
            garray (garray): Pointer to a glibc array
                
        Returns:
            int: length of the array
        '''
        return self.libpanda.garray_len(garray)

    def rr_get_guest_instr_count(self):
        '''
        The number of guest instructions completed in this recording or replay. In a callback that
        an instruction makes (block, instruction, memory, hypercall, address hook) that
        instruction doesn't count yet, so a recording and its replay give the same value.

        Returns:
            int: Current instruction count; 0 outside record/replay

        Raises:
            RuntimeError: called from guest code in a way that hides which instruction it was
        '''
        count = self.libpanda.rr_get_guest_instr_count_external()
        if count == 0xffffffffffffffff:
            raise RuntimeError("rr_get_guest_instr_count: the instruction count can't be known here; "
                               "read it in a block callback or with the VM stopped")
        return count
    
    @lru_cache(maxsize=32)
    def cpu_env(self, cpu):
        '''
        cpu_env with caching to reduce overhead of repeated calls.
        '''
        # A CPU's CPUArchState is part of its CPU object (a fixed offset from the CPUState), so the
        # pointer is the same for the CPU's lifetime: look it up once per CPU. cffi pointers hash
        # and compare by address.
        env = self._cpu_envs.get(cpu)
        if env is None:
            env = self._cpu_envs[cpu] = self.libpanda.panda_cpu_env(cpu)
        return env

    ##################### OSI FUNCTIONS ###########
    #Convenience functions to interact with the Operating System Instrospection (OSI) class of plugins.

    def set_os_name(self, os_name):
        """
        Set OS target. Equivalent to "-os" flag on the command line. Matches the form of:

            "windows[-_]32[-_]xpsp[23]",
            "windows[-_]32[-_]2000",
            "windows[-_]32[-_]7sp[01]",
            "windows[-_]64[-_]7sp[01]",
            "linux[-_]32[-_].+",
            "linux[-_]64[-_].+",
            "freebsd[-_]32[-_].+",
            "freebsd[-_]64[-_].+",

            Args:
                os_name (str): Name that matches the format for the os flag.

            Returns:
                None
        """
        logger.debug("os_name=[%s]", os_name)
        os_name_new = self.ffi.new("char[]", bytes(os_name, "utf-8"))
        self.libpanda.panda_set_os_name(os_name_new)

    def get_os_family(self):
        '''
        Get the current OS family name. Valid values are the entries in `OSFamilyEnum`

        Returns:
            string: one of OS_UNKNOWN, OS_WINDOWS, OS_LINUX, OS_FREEBSD
        '''

        family_num = self.libpanda.panda_os_familyno
        family_name = self.ffi.string(self.ffi.cast("PandaOsFamily", family_num))
        return family_name
    
    def get_file_name(self, cpu, fd):
        '''
        Get the name of a file from a file descriptor.

        Returns:
            string: file name
            None: on failure
        '''
        proc = self.plugins['osi'].get_current_process(cpu)
        if proc == self.ffi.NULL:
            return None
        try:
            fname_ptr = self.plugins['osi_linux'].osi_linux_fd_to_filename(cpu, proc, fd)
        except OverflowError:
            return None
        if fname_ptr == self.ffi.NULL:
            return None
        return self.ffi.string(fname_ptr)

    def get_current_process(self, cpu):
        '''
        Get the current process as an OsiProc struct.

        Returns:
            string: process name
            None: on failure
        '''
        proc = self.plugins['osi'].get_current_process(cpu)
        if proc == self.ffi.NULL:
            return None
        return proc

    def get_mappings(self, cpu):
        '''
        Get all active memory mappings in the system.

        Requires: OSI

        Args:
            cpu: CPUState struct

        Returns:
            pandare.utils.GArrayIterator: iterator of OsiModule structures
        '''
        current = self.plugins['osi'].get_current_process(cpu)
        maps = self.plugins['osi'].get_mappings(cpu, current)
        self._free_osiproc(current)
        map_len = self.garray_len(maps)
        return GArrayIterator(self.plugins['osi'].get_one_module, maps, map_len, self.plugins['osi'].cleanup_garray)

    def get_mapping_by_addr(self, cpu, addr):
        '''
        Return the OSI mapping that matches the address specified.

        Requires: OSI

        Args:
            cpu: CPUState struct
            addr: int

        Returns:
            OsiModule: dataclass representation of OsiModule structure with strings converted to python strings
                Note that the strings will be None if their pointer was null
            None: on failure
        '''
        osi, ffi = self.plugins['osi'], self.ffi
        if not 0 <= addr <= self._addr_mask:
            return None
        proc = osi.get_current_process(cpu)
        if proc == ffi.NULL:
            return None
        m = osi.get_mapping_by_addr(cpu, proc, addr)
        self._free_osiproc(proc)
        if m == ffi.NULL:
            return None
        name = None if m.name == ffi.NULL else ffi.string(m.name).decode("utf-8")
        file = None if m.file == ffi.NULL else ffi.string(m.file).decode("utf-8")
        found = OsiModule(m.base, file, m.modd, name, m.size)
        g_free = self.libpanda.g_free       # free_osimodule (osi_types.h, an inline function)
        g_free(m.name)
        g_free(m.file)
        g_free(m)
        return found

    def get_processes(self, cpu):
        '''
        Get all running processes in the system. Includes kernel modules on Linux.

        Requires: OSI

        Args:
            cpu: CPUState struct

        Returns:
            pandare.utils.GArrayIterator: iterator of OsiProc structures
        '''
        processes = self.plugins['osi'].get_processes(cpu)
        processes_len = self.garray_len(processes)
        return GArrayIterator(self.plugins['osi'].get_one_proc, processes, processes_len, self.plugins['osi'].cleanup_garray)

    def get_processes_dict(self, cpu):
        '''
        Get all running processes for the system at this moment in time as a dictionary.

        The dictionary maps proceses by their PID. Each mapping returns a dictionary containing the process name, its pid,
        and its parent pid (ppid).

        Requires: OSI

        Args:
            cpu: CPUState struct

        Returns:
            Dict: processes as described above
        '''

        procs = {} #pid: {name: X, pid: Y, parent_pid: Z})

        for proc in self.get_processes(cpu):
            assert(proc != self.ffi.NULL)
            assert(proc.pid not in procs)
            procs[proc.pid] = {'name': self.ffi.string(proc.name).decode('utf8', 'ignore'),
                               'pid': proc.pid,
                               'parent_pid': proc.ppid,
                               'create_time': proc.create_time}
            assert(not (proc.pid != 0 and proc.pid == proc.ppid)) # No cycles allowed other than at 0
        return procs

    def get_process_name(self, cpu):
        '''
        Get the name of the current process. May return None if OSI cannot identify the current process
        '''
        proc = self.plugins['osi'].get_current_process(cpu)
        if proc == self.ffi.NULL:
            return None
        name = None if proc.name == self.ffi.NULL else self.ffi.string(proc.name).decode('utf8', 'ignore')
        self._free_osiproc(proc)
        return name

    def _free_osiproc(self, proc):
        '''free_osiproc (osi_types.h, an inline function): the osi plugin's OsiProc is its caller's.'''
        if proc != self.ffi.NULL:
            g_free = self.libpanda.g_free
            g_free(proc.name)
            g_free(proc.pages)
            g_free(proc)


    ########## BLOCKING MIXINS ############
    '''
    Utilities to provide blocking interactions with PANDA. This includes serial and monitor interactions as well as file copy to the guest.
    XXX: Do not call any of the following from the main thread- they depend on the CPU loop running
    '''
    @blocking
    def stop_run(self):
        '''
        From a blocking thread, request vl.c loop to break. Returns control flow in main thread.
        In other words, once this is called, panda.run() will finish and your main thread will continue.
        If you also want to unload plugins, use end_analysis instead

        XXX: This doesn't work in replay mode
        '''
        reason = self.libpanda.SHUTDOWN_CAUSE_GUEST_SHUTDOWN
        self.libpanda.panda_shutdown_request(reason)  # safe while recording, from any thread

    @blocking
    def run_serial_cmd(self, cmd, no_timeout=False, timeout=None):
        '''
        Run a command inside the guest through a terminal exposed over a serial port. Can only be used if your guest is configured in this way

        Guest output will be analyzed until we see the expect_prompt regex printed (i.e., the PS1 prompt)

        Args:
            cmd: command to run.
            timeout: maximum time to wait for the command to finish
            no_timeout: if set, don't ever timeout

        Returns:
            String: all the output (stdout + stderr) printed after typing your command and pressing enter until the next prompt was printed.
        '''

        if timeout is None:
            timeout = 30

        if self.serial_console is None:
            raise RuntimeError("Cannot run serial commands without providing PANDA an expect_prompt")
        self.running.wait() # Can only run serial when guest is running
        self.serial_console.sendline(cmd.encode("utf8"))
        if no_timeout:
            result = self.serial_console.expect(timeout=9999) # "Don't ever timeout" above is a bit of an exaggeration
        else:
            result = self.serial_console.expect(timeout=timeout)
        return result

    @blocking
    def serial_read_until(self, byte_sequence):
        if len(self.serial_unconsumed_data) > 0:
            found_idx = self.serial_unconsumed_data.find(byte_sequence)
            if found_idx >= 0:
                match = self.serial_unconsumed_data[ : found_idx]
                self.serial_unconsumed_data = self.serial_unconsumed_data[found_idx + 1 : ]
                return match
        while self.serial_socket != None:
            try:
                readable, _, _ = select.select([self.serial_socket], [], [], 0.5)
                if len(readable) == 0:
                    continue
                data = self.serial_socket.recv(65535)
            except Exception as e:
                if '[Errno 11]' in str(e) or '[Errno 35]' in str(e):
                    # EAGAIN
                    continue
                raise Exception(f"Data Read Error: {e}")
            if not data:
                raise Exception('Connection Closed by Server')

            self.serial_unconsumed_data += data
            found_idx = self.serial_unconsumed_data.find(byte_sequence)
            if found_idx >= 0:
                match = self.serial_unconsumed_data[ : found_idx]
                self.serial_unconsumed_data = self.serial_unconsumed_data[found_idx + 1 : ]
                return match
        return None
            
    
    @blocking
    def run_serial_cmd_async(self, cmd, delay=1):
        '''
        Type a command and press enter in the guest. Return immediately. No results available
        Only use this if you know what you're doing!
        '''
        self.running.wait() # Can only run serial when guest is running
        self.serial_console.sendline(cmd.encode("utf8"))
        if delay:
            sleep(delay) # Ensure it has a chance to run

    @blocking
    def type_serial_cmd(self, cmd):
        #Can send message into socket without guest running (no self.running.wait())
        if isinstance(cmd, str):
            cmd = cmd.encode('utf8')
        self.serial_console.send(cmd) # send, not sendline

    def finish_serial_cmd(self):
        result = self.serial_console.send_eol()
        result = self.serial_console.expect()
        return result

    @blocking
    def run_monitor_cmd(self, cmd, timeout=30):
        '''
        Run an HMP command (e.g. "info status", "savevm name") and return its output. Under
        monitor="qmp" (the default) it goes through QMP's human-monitor-command; under "hmp" it
        is typed at the monitor's prompt. During run(), from a blocking function.

        Args:
            cmd (str): the command
            timeout (float): seconds to wait for its output

        Returns:
            str: what the command printed (lines joined by "\\n"), "" for none.
        '''
        if self.monitor is None:
            raise RuntimeError("run_monitor_cmd: this Panda has no monitor (monitor=None)")
        self._needs_engine("run_monitor_cmd", after_ok=False)
        with self._monitor_lock:
            if self.monitor == "hmp":
                self.monitor_console.sendline(cmd.encode("utf8"))
                return self.monitor_console.expect(timeout=timeout)
            out = self._qmp("human-monitor-command", {"command-line": cmd}, timeout)
            return out.replace("\r\n", "\n").rstrip("\n")

    def _qmp(self, execute, arguments, timeout):
        '''Send one QMP command and return its "return" value (the monitor lock held). The
        capabilities handshake happens on the first command. Events in between are dropped.'''
        if not self._qmp_ready:
            self._qmp_read(lambda m: "QMP" in m, timeout)
            self._qmp_send({"execute": "qmp_capabilities"})
            self._qmp_read(lambda m: "return" in m or "error" in m, timeout)
            self._qmp_ready = True
        self._qmp_id += 1
        msg = {"execute": execute, "id": self._qmp_id}
        if arguments:
            msg["arguments"] = arguments
        self._qmp_send(msg)
        reply = self._qmp_read(lambda m: m.get("id") == msg["id"], timeout)
        if "error" in reply:
            raise RuntimeError(f"QMP {execute}: {reply['error'].get('desc', reply['error'])}")
        return reply["return"]

    def _qmp_send(self, msg):
        self._monitor_socket.sendall(json.dumps(msg).encode() + b"\n")

    def _qmp_read(self, want, timeout):
        '''The next QMP message (one JSON object per line) that want(message) accepts.'''
        deadline = time() + timeout
        while True:
            while b"\n" in self._qmp_buf:
                line, self._qmp_buf = self._qmp_buf.split(b"\n", 1)
                if line.strip():
                    m = json.loads(line)
                    if want(m):
                        return m
            left = deadline - time()
            if left <= 0 or not select.select([self._monitor_socket], [], [], left)[0]:
                raise TimeoutError(f"no reply from the QMP monitor in {timeout} s")
            data = self._monitor_socket.recv(65536)
            if not data:
                raise ConnectionError("the QMP monitor closed (QEMU has shut down)")
            self._qmp_buf += data

    def _check_loadvm(self, snapshot_name, result):
        '''Raise for the load errors that have a known cause.'''
        # QEMU resizes a RAM block to the snapshot's, and can't for main RAM
        # (system/physmem.c: "Size mismatch: <block>: 0x<snapshot's> != 0x<machine's>").
        m = re.search(r"Size mismatch: (\S+): 0x([0-9a-f]+) != 0x([0-9a-f]+)", result)
        if m:
            raise RuntimeError(f"snapshot {snapshot_name!r} has {_size(int(m[2], 16))} of RAM ({m[1]}) and "
                               f"this machine {_size(int(m[3], 16))} (mem={self.mem!r}): construct the "
                               f"Panda with mem={_size(int(m[2], 16))!r} to load it")

        if "does not exist in one or more devices" in result:
            raise ValueError(f"Snapshot '{snapshot_name}' not present in {self.qcow}")

    def _load_snapshot(self, name, timeout, who):
        '''loadvm, or raise.'''
        result = self.run_monitor_cmd(f"loadvm {name}", timeout=timeout).strip()
        self._check_loadvm(name, result)
        if result:
            raise RuntimeError(f"{who}({name!r}): {result}")

    @blocking
    def revert_sync(self, snapshot_name):
        '''
        Load a snapshot (the monitor's loadvm) and return once it is loaded. During run(), from
        a blocking function.

        Args:
            snapshot_name: name of snapshot in the current qcow to load

        Returns:
            String: error message. Empty on success.

        Raises:
            ValueError: the image has no such snapshot
            RuntimeError: the snapshot's RAM size isn't this machine's (mem=); the message gives both
        '''
        result = self.run_monitor_cmd("loadvm {}".format(snapshot_name))
        self._check_loadvm(snapshot_name, result)

        result = result.strip()
        if len(result):
            warn(f"snapshot load returned error {result}")

        return result

    @blocking
    def save_point(self, name, timeout=120):
        '''
        Save the guest as it is now as the snapshot @name in its disk image, for go_live() or
        revert_sync(). A replay may be anywhere, running or stopped at a breakpoint, and goes on as
        if nothing had been saved. During run(), from a blocking function.

        Args:
            name (str): the snapshot, not only digits. One that has this name is replaced.
            timeout (float): seconds

        Raises:
            ValueError: a name that the monitor or QEMU would misread, "root" (the booted guest) or
                "rr-..." (where a recording starts)
            RuntimeError: not saved; the message has QEMU's reason. In a recording or a replay
                "right now" means that a disk request is on its way: go on a little (another
                breakpoint, a few steps) and save there.
        '''
        _check_snapshot_name(name)
        if name == "root" or name.startswith("rr-"):
            raise ValueError(f"save_point({name!r}): that name is for the image's booted guest or a recording's "
                             "start, which saving would replace; choose another name")
        result = self.run_monitor_cmd(f"savevm {name}", timeout=timeout).strip()
        if result:
            raise RuntimeError(f"save_point({name!r}): {result}")

    @blocking
    def go_live(self, name, cont=True, timeout=120):
        '''
        Go on from the snapshot @name as an ordinary live guest, one that save_point() took in a
        replay for example: with timers, disk, network and consoles, and where the guest can be
        changed. The replay that saved it runs in another process, which has ended or at least is
        done with the image. Same Panda arguments as the recording's; capabilities=["record"] to
        record from here. During run(), from a blocking function.

        A connection that the guest had open to the outside has no other end any more.

        Args:
            name (str): the snapshot
            cont (bool): run on. False: return with the VM stopped at the point; the monitor's
                "cont" (run_monitor_cmd) runs it.
            timeout (float): seconds for the load

        Raises:
            ValueError: the image has no such snapshot (the guest goes on as it was), or QEMU would
                misread the name
            RuntimeError: this process is recording or replaying, the snapshot doesn't load in this
                machine, or on x86 it needs the TSC rate of another host (the message has the reason).
                After a failed load the VM stays stopped.
        '''
        _check_snapshot_name(name)
        if self.libpanda.rr_on():
            what = "recording" if self.libpanda.rr_in_record() else "replaying"
            raise RuntimeError(f"go_live({name!r}): this process is {what}. save_point() here, then "
                               "go_live() in a new process")
        running = "running" in self.run_monitor_cmd("info status")
        self.run_monitor_cmd("stop")
        try:
            self._load_snapshot(name, timeout, "go_live")
        except ValueError:      # no such snapshot: nothing was loaded
            if running:
                self.run_monitor_cmd("cont")
            raise
        if self.arch_name in ("i386", "x86_64"):
            host = self.ffi.new("int64_t *")
            lost = self.libpanda.panda_loaded_tsc_khz_lost(host)
            if lost:
                raise RuntimeError(f"go_live({name!r}): the recording's TSC ran at {lost} kHz and this host's runs at "
                                   f"{host[0]} kHz, so the guest's clock would run at the wrong speed; use "
                                   'Panda(..., capabilities=["record"]), which keeps the rate')
        if cont:
            self.run_monitor_cmd("cont")

    @blocking
    def delvm_sync(self, snapshot_name):
        self.run_monitor_cmd("delvm {}".format(snapshot_name))

    @blocking
    def copy_to_guest(self, copy_directory, iso_name=None, absolute_paths=False, setup_script="setup.sh", timeout=None, cdrom=None):
        '''

        Copy a directory from the host into the guest by
        1) Creating an .iso image of the directory on the host
        2) Run a bash command to mount it at the exact same path + .ro and then copy the files to the provided path
        3) If the directory contains setup.sh, run it

        Args:
            copy_directory: Local directory to copy into guest
            iso_name: Name of iso file that will be generated. Defaults to [copy_directory].iso
            absolute_paths: is copy_directory an absolute or relative path
            setup_script: name of a script which, if present inside copy_directory, will be automatically run after the copy
            timeout: maximum time each copy command will be allowed to run for, will use the `run_serial_cmd` default value unless another is provided

        Returns:
            None
        '''

        if not iso_name:
            iso_name = copy_directory + '.iso'
        make_iso(copy_directory, iso_name)

        if not absolute_paths:
            copy_directory = path.split(copy_directory)[-1] # Copy directory relative, not absolutely


        # Drive the guest to mount the drive
        # setup_sh:
        #   Make sure cdrom didn't automount
        #   Make sure guest path mirrors host path
        #   if there is a setup.sh script in the directory,
        #   then run that setup.sh script first (good for scripts that need to
        #   prep guest environment before script runs)
        mount_dir = shlex_quote(copy_directory)

        mkdir_result = self.run_serial_cmd(f"mkdir -p {mount_dir} {mount_dir}.ro && echo \"mkdir_ok\"; echo \"exit code $?\"", timeout=timeout)

        if 'mkdir_ok' not in mkdir_result:
            raise RuntimeError(f"Failed to create mount directories inside guest: {mkdir_result}")

        # Tell panda to we insert the CD drive
        # TODO: the cd-drive name should be a config option, see the values in qcow.py

        cd_drive_name = cdrom
        if cdrom is None:
            if self.cdrom is not None:
                cd_drive_name = self.cdrom
            else:
                cd_drive_name = "ide1-cd0"

        errs = self.run_monitor_cmd("change {} \"{}\"".format(cd_drive_name, iso_name))
        if len(errs):
            warn(f"Warning encountered when connecting media to guest: {errs}")

        try:
            mount_status = "bad"
            for _ in range(10):
                if 'mount_ok' in mount_status:
                    break
                mount_status = self.run_serial_cmd(f"mount /dev/cdrom {mount_dir}.ro && echo 'mount_ok' || (umount /dev/cdrom; echo 'bad')", timeout=timeout)
                sleep(1)
            else:
                # Didn't ever break
                raise RuntimeError(f"Failed to mount media inside guest: {mount_status}")

            # Note the . after our src/. directory - that's special syntax for cp -a
            copy_result = self.run_serial_cmd(f"cp -a {mount_dir}.ro/. {mount_dir} && echo 'copyok'", timeout=timeout)
            
            # NB: exact match here causing issues so making things more flexible
            if not ('copyok' in copy_result):
                raise RuntimeError(f"Copy to rw directory failed: {copy_result}")

        finally:
            # Ensure we disconnect the CD drive after the mount + copy, even if it fails
            self.run_serial_cmd("umount /dev/cdrom") # This can fail and that's okay, we'll forece eject
            sleep(1)
            errs = self.run_monitor_cmd(f"eject -f {cd_drive_name}")
            if len(errs):
                warn(f"Warning encountered when disconnecting media from guest: {errs}")

        if isfile(pjoin(copy_directory, setup_script)):
            setup_result = self.run_serial_cmd(f"{mount_dir}/{setup_script}", timeout=timeout)
            progress(f"[Setup command]: {setup_result}")

    @blocking
    def record_cmd(self, guest_command, copy_directory=None, iso_name=None, setup_command=None, recording_name="recording", snap_name="root", ignore_errors=False, timeout=None):
        '''
        Take a recording as follows:
            0) Revert to the specified snapshot name if one is set. By default 'root'. Set to `None` if you have already set up the guest and are ready to record with no revert
            1) Create an ISO of files that need to be copied into the guest if copy_directory is specified. Copy them in
            2) Run the setup_command in the guest, if provided
            3) Begin the recording (name controlled by recording_name)
            4) Run the command in the guest (typing included) and wait until it finishes.
            6) End the recording
        '''
        # 0) Revert to the specified snapshot
        if snap_name is not None:
            self.revert_sync(snap_name) # Can't use self.revert because that would would run async and we'd keep going before the revert happens

        # 1) Make copy_directory into an iso and copy it into the guest - It will end up at the exact same path
        if copy_directory: # If there's a directory, build an ISO and put it in the cddrive
            # Make iso
            self.copy_to_guest(copy_directory, iso_name)

        # 2) Run setup_command, if provided before we start the recording (good place to CD or install, etc)
        if setup_command:
            print(f"Running setup command {setup_command}")
            r = self.run_serial_cmd(setup_command)
            print(f"Setup command results: {r}")

        # 3) start recording. The command's typing is in the recording too: input still in
        # flight while the serial port switches to the record/replay log was lost (the old order
        # typed first, then began recording, then pressed enter).
        self.record(recording_name)
        self.wait_rr("record")

        # 4) run the command and wait until it finishes
        result = self.run_serial_cmd(guest_command, timeout=timeout)

        if debug:
            progress("Result of `{}`:".format(guest_command))
            print("\t"+"\n\t".join(result.split("\n"))+"\n")

        if "No such file or directory" in result and not ignore_errors:
            print("Bad output running command: {}".format(result))
            raise RuntimeError("Command not found while taking recording")

        if "cannot execute binary file" in result and not ignore_errors:
            print("Bad output running command: {}".format(result))
            raise RuntimeError("Could not execute binary while taking recording")

        # 5) End recording
        self.end_record()
        self.wait_rr("off")

        print("Finished recording")

    @blocking
    def interact(self, confirm_quit=True):
        '''
        Expose console interactively until user types pandaquit
        Must be run in blocking thread.

        TODO: This should probably repace self.serial_console with something
        that directly renders output to the user. Then we don't have to handle
        buffering and other problems. But we will need to re-enable the serial_console
        interface after this returns
        '''
        print("PANDA: entering interactive mode. Type pandaquit to exit")
        prompt = self.expect_prompt.decode("utf8") if self.expect_prompt and isinstance(self.expect_prompt, bytes) else "$ "
        if not prompt.endswith(" "): prompt += " "
        while True:
            cmd = input(prompt) # TODO: Strip all control characters - Ctrl-L breaks things
            if cmd.strip() == 'pandaquit':
                if confirm_quit:
                    q = input("PANDA: Quitting interactive mode. Are you sure? (y/n) ")
                    if len(q) and q.lower()[0] == 'y':
                        break
                    else:
                        continue
                else: # No confirm - just break
                    break
            r = self.run_serial_cmd(cmd) # XXX: may timeout
            print(r)

    ################## CALLBACK FUNCTIONS ################
    # Mixin for handling callbacks and generation of decorators that allow users to register their own callbacks
    # such as panda.cb_before_block_exec()
    def register_cb_decorators(self):
        '''
        Setup callbacks and generate self.cb_XYZ functions for cb decorators
        XXX Don't add any other methods with names starting with 'cb_'
        Callbacks can be called as @panda.cb_XYZ in which case they'll take default arguments and be named the same as the decorated function
        Or they can be called as @panda.cb_XYZ(name='A', procname='B', pid=1, enabled=True, proc_filter=fid), or as
        panda.cb_XYZ(fun, name='A', ...). Defaults: name is function name, enabled=True, no process
        filter. procname=, pid= and proc_filter= run the callback only while a matching process
        runs; see register_callback.
        Each form registers the function and returns a Callback: a handle that calls the function
        when called, and has enable(), disable(), delete() and proc_filter.

        A callback panda-ng doesn't call (`pandare2.callbacks`: no call site, or aborts at
        registration) has a cb_XYZ that raises NotImplementedError, saying why. So does one that
        only TCG calls (all but those in `pandare2.callbacks.KVM`: the main loop's, the snapshots'
        and the hypercalls') on a Panda with accel="kvm".
        '''
        def missing(closed_cb_name, why):
            def f(*args, **kwargs):
                raise NotImplementedError(f"@panda.cb_{closed_cb_name}: {why}")
            return f

        for cb_name, pandatype in zip(self.callback._fields, self.callback):
            why = unavailable(cb_name)
            if why:
                setattr(self, 'cb_'+cb_name, missing(cb_name, why))
                continue
            def closure(closed_cb_name, closed_pandatype): # Closure on cb_name and pandatype
                def f(*args, **kwargs):
                    if len(args): # @panda.cb_XYZ, or panda.cb_XYZ(fun, name=..., ...): register fun now
                        return self._generated_callback(closed_pandatype, *args[1:], **kwargs)(args[0])
                    else:
                        # Called as @panda.cb_XYZ(...): return the decorator
                        return self._generated_callback(closed_pandatype, **kwargs)
                return f

            setattr(self, 'cb_'+cb_name, closure(cb_name, pandatype))

    def _generated_callback(self, pandatype, name=None, procname=None, enabled=True,
                            modes=None, observe_only=False, proc_filter=None, pid=None):
        '''
        Actual implementation of self.cb_XYZ. pandatype is pcb.XYZ
        name must uniquely describe a callback
        procname= (a process name, or a list of them), pid= and proc_filter= (process filter ids,
        as Callback.proc_filter): the callback runs only while a matching process runs; see
        register_callback.
        modes names compatible contexts (analysis, fuzz, rr, kvm); defaults to
        the type's supported contexts. Record/replay requires observe_only=True.
        '''

        cb_name = self.callback_dictionary[pandatype].name
        if tcg_only(cb_name):
            self._needs_tcg(f"callback {cb_name}")

        def decorator(fun):
            if isinstance(fun, (Callback, Hook)):   # stacked decorators: register the function again
                fun = fun._fn
            local_name = fun.__name__ if name is None else name
            cb_name = self.callback_dictionary[pandatype].name
            result = self._cb_ftypes[cb_name].result
            wrapped = self._catching(fun, len(self._cb_ftypes[cb_name].args), result,
                                     passthrough=cb_name in PASSTHROUGH, observe_only=observe_only)
            h = self.register_callback(pandatype, pandatype(wrapped), local_name, enabled=enabled,
                                       procname=procname, pid=pid, modes=modes, observe_only=observe_only,
                                       proc_filter=proc_filter)
            h._wrap(fun)
            return h
        return decorator

    def _check_rr_observers(self):
        for name, cb in self.registered_callbacks.items():
            if cb['enabled'] and (not cb['observe_only'] or not cb['modes'] & self.libpanda.PANDA_MODE_RR):
                raise ValueError(f"callback {name!r}: record/replay requires observe_only=True and RR compatibility")
        for name, observer in self._ppp_observers.items():
            if not observer:
                raise ValueError(f"PPP callback {name!r}: record/replay requires observe_only=True")
        for hook in self.hook_list:
            if hook.enabled and not hook.observe_only:
                raise ValueError("address hook: record/replay requires observe_only=True")
        # @hypercall handlers may mutate: their writes are recorded and replayed. Each says which.
        for fun, info in self.hypercalls.items():
            if len(info) < 3:
                raise ValueError(f"hypersyscall {fun.__name__!r}: not supported during record/replay")
            if not info[2] and not (len(info) > 3 and info[3]):
                raise ValueError(f"hypercall {fun.__name__!r}: record/replay requires observe_only=True "
                                 "or mutates=True")

    def _check_guest_mutation(self, operation, cpu=None, memory=False):
        '''
        Refuse a guest write from an observe-only Python callback, even live. Whether record/
        replay can log a write is the engine's answer (panda.guest raises GuestWriteRefused).
        '''
        if not _OBSERVER_CODES:     # no observe-only callback was ever made
            return
        f = _getframe(1)
        while f is not None:
            if id(f.f_code) in _OBSERVER_CODES:
                raise GuestWriteRefused(operation, 1, "guest mutation is forbidden in an observe-only callback")
            f = f.f_back

    def _check_unlogged_mutation(self, operation):
        '''Refuse a change to the guest that record/replay cannot log (reset, map_memory, set_pc).'''
        self._check_guest_mutation(operation)
        if not self.libpanda.panda_guest_mutation_allowed():
            raise GuestWriteRefused(operation, 1, "not supported during record/replay")

    def _catching(self, fun, nargs, result=None, passthrough=False, observe_only=False,
                  hypercall=False):
        '''
        The wrapper between C and every Python callback pandare2 registers (the cb_ decorators,
        ppp, hook, hypercall, hypersyscall): returns the function to give ffi.callback.

        nargs is the C callback's argument count, result its result type (a cffi ctype; None or
        void for none). An exception can't cross into C: with catch_exceptions (the default) it
        becomes exit_exception, which run() raises, and the analysis ends; from then on the
        wrapper returns without calling fun. After an exception, or when fun returns None, a
        callback with a result returns 0 (False), except a passthrough one
        (before_handle_exception/interrupt), which returns the index it was given: 0 is a
        different exception, which QEMU may abort on.

        The policy wrapper rejects unlogged mutators during record/replay (a hypercall
        handler's answer is logged, so hypercall=True admits one) and tracks
        observe-only Python callbacks so guest-writing helpers reject their
        writes during live execution too. Native callers remain trusted: raw
        CPUState pointers are not a sandbox.
        '''
        if result is None or result.cname == "void":
            kind = "void"
        elif result.cname == "_Bool":
            kind = "bool"
        else:
            kind = "passthrough" if passthrough else "int"
        mutator = not observe_only and not hypercall
        if mutator and not self.libpanda.panda_guest_mutation_allowed():
            raise ValueError(f"callback {fun.__name__!r}: record/replay requires observe_only=True")
        name = fun.__name__

        def refuse():
            raise PermissionError(f"callback {name!r}: record/replay requires observe_only=True")
        make = _wrapper_maker(nargs, kind, observe_only=bool(observe_only), rr_check=mutator)
        return make(fun, self._exit, self._callback_raised, self._replay_mode_cell() if mutator else None, refuse)

    def _replay_mode_cell(self):
        '''
        The engine's replay_mode as an int* (nonzero while recording or replaying: what
        panda_guest_mutation_allowed() answers), read by the mutating callbacks' wrappers on each
        call without a call into the engine. Falls back to an object that asks the engine.
        '''
        cell = getattr(self, "_rr_cell", None)
        if cell is None:
            try:
                rf = FFI()
                rf.cdef("extern int replay_mode;")
                self._rr_lib = rf.dlopen(self.libpanda_path, rf.RTLD_NOW | rf.RTLD_NOLOAD)
                cell = rf.addressof(self._rr_lib, "replay_mode")
            except (OSError, AttributeError, KeyError, TypeError):
                allowed = self.libpanda.panda_guest_mutation_allowed

                class _Ask:
                    def __getitem__(self, i):
                        return not allowed()
                cell = _Ask()
            self._rr_cell = cell
        return cell

    def _callback_raised(self, e):
        '''A Python callback raised e (called in its except block).'''
        if not self.catch_exceptions:
            raise e     # cffi prints it, and the callback returns 0
        self.exit_exception = e
        self.end_analysis()

    ### procname=/pid= and proc_filter=: engine process filters ###

    def _proc_filter_get(self, cb, procname, pid):
        '''
        The engine filters for a callback's procname= and pid=, acquired for it (released with
        _proc_filter_put): one filter per distinct spec, shared by the callbacks that give it.
        Raises ValueError for a bad spec or a callback type the engine can't filter, and
        RuntimeError when the process provider (osi_isf) is loaded and cannot name the current
        process. Without a provider, the filter waits for one (proc_filter_add).
        cb is the callback type, or a str naming what the filter is for (a hook: no type check).
        '''
        what = cb if isinstance(cb, str) else f"callback {cb.name}"
        if not isinstance(cb, str) and not self.libpanda.panda_callback_proc_filter_supported(cb.number):
            raise ValueError(f"callback {cb.name}: procname=/pid= are for the block, instruction and "
                             f"memory execution callbacks (the engine filters them before the call)")
        specs = []
        if pid is not None:
            if isinstance(pid, bool) or not isinstance(pid, int) or pid < 0:
                raise ValueError(f"{what}: pid= must be a pid (int >= 0), not {pid!r}")
            specs.append((("pid", pid), {"pid": pid}))
        if procname is not None:
            names = [procname] if isinstance(procname, str) else list(procname)
            if not names or any(not isinstance(n, str) or not n or "," in n for n in names):
                raise ValueError(f"{what}: procname= must be a process name or a list of them, "
                                 f"not {procname!r}")
            names = sorted(set(names))
            specs.append((("name", tuple(names)), {"name": names}))
        got = []
        try:
            for key, kw in specs:
                pf = self._pf.get(key)
                if pf is None:
                    try:
                        # without a provider the filter waits for one, and proc_filter_add loads
                        # osi_isf when it can (or says, at startup, what it lacked)
                        fid = self.proc_filter_add(**kw)
                    except RuntimeError as e:
                        raise RuntimeError(f"{what}: procname=/pid=: {e}") from None
                    try:
                        self._proc_filter_check_provider(int(fid))
                    except RuntimeError:
                        self.libpanda.panda_proc_filter_remove(fid)
                        raise
                    pf = self._pf[key] = _OwnedProcFilter(key, int(fid))
                pf.refs += 1
                got.append(pf)
        except BaseException:
            for pf in got:
                self._proc_filter_put(pf)
            raise
        return got

    def _proc_filter_check_provider(self, fid):
        '''Raise RuntimeError, with the engine's reason, when filter fid can never match.'''
        st = self._proc_status_of(f"filter {fid}", fid)
        if st.state == "unavailable":
            raise RuntimeError(f"procname=/pid=: {st.reason} [{st.code}]")

    def _proc_filter_put(self, pf):
        '''Release one use of pf; the engine filter is removed with the last one.'''
        pf.refs -= 1
        if pf.refs > 0 or self._pf.get(pf.key) is not pf:
            return
        try:
            self.proc_filter_remove(pf.fid)
        except ValueError:
            pass    # already gone (proc_filter_remove by its id)

    def register_callback(self, callback, function, name, enabled=True, procname=None,
                           modes=None, observe_only=False, proc_filter=None, pid=None):
        '''
        Register function (a cffi callback of type callback) under name, and return its Callback
        handle. A callback already registered under name is deleted.

        Process filters: the callback runs only on a vCPU whose current process matches. The
        engine checks the filter before the call, so a vCPU in another process never enters the
        callback. For the block, instruction and memory execution callbacks only (ValueError
        otherwise). The filter is in place before the callback is first enabled.
        - proc_filter=: process filter ids (proc_filter_add), as Callback.proc_filter.
        - procname= (a process name, or a list of them) or pid= (a pid): an engine filter made for
          the callback, shared by the callbacks that give the same procname or pid and removed
          with the last of them (delete(), its name registered again, or proc_filter set to a
          list without it). A name is the comm, as `name=` in proc_filter_add: a name of more
          than 15 characters also matches its first 15. Needs a process provider: without one the
          filter waits for one, and pandare2 loads osi and osi_isf itself when the guest is Linux
          and the generic= image has an ISF (proc_filter_add says how, and how a filter still
          without one at startup fails it). With osi_isf loaded, an ISF that cannot name the
          current process (no current-task or pid strategy) raises RuntimeError, so a callback
          never silently matches nothing.
        procname=, pid= and proc_filter= combine: the callback runs where any one of them matches.
        The filter is evaluated at the process provider's task switch and program start, so an
        exec into a matching name runs the callback from the program's first block; kernel code
        on the way into a process still counts for the one switched out. enable_callback and
        disable_callback still apply: a filtered callback runs while it is enabled and its filter
        matches.
        '''

        cb = self.callback_dictionary[callback]
        if cb.name in ABORTS:
            raise NotImplementedError(f"callback {cb.name}: {unavailable(cb.name)}")
        if tcg_only(cb.name):
            self._needs_tcg(f"callback {cb.name}")
        supported = self.libpanda.panda_callback_supported_modes(cb.number)
        if not supported:
            raise NotImplementedError(f"callback {cb.name}: no supported call site")
        ids, mask = self._proc_filter_ids(cb, proc_filter)
        if (procname is not None or pid is not None) and not self.libpanda.panda_callback_proc_filter_supported(cb.number):
            raise ValueError(f"callback {cb.name}: procname=/pid= are for the block, instruction and "
                             f"memory execution callbacks (the engine filters them before the call)")
        if modes is None:
            modes = supported
        else:
            if isinstance(modes, str):
                modes = (modes,)
            values = {'analysis': 1, 'fuzz': 2, 'rr': 4, 'kvm': 8}
            try:
                modes = sum({values[m] for m in modes})
            except (KeyError, TypeError) as e:
                raise ValueError("callback modes must name analysis, fuzz, rr or kvm") from e
        if not modes or modes & ~supported:
            raise ValueError(f"callback {cb.name}: unsupported modes")
        if self.accel == 'kvm' and not modes & self.libpanda.PANDA_MODE_KVM:
            raise ValueError(f"callback {cb.name}: KVM compatibility is required")
        own = [] if procname is None and pid is None else self._proc_filter_get(cb, procname, pid)
        try:
            return self._register_callback(cb, function, name, enabled, procname, pid, modes,
                                           observe_only, ids, mask, own)
        except BaseException:
            for pf in own:
                self._proc_filter_put(pf)
            raise

    def _register_callback(self, cb, function, name, enabled, procname, pid, modes, observe_only,
                           ids, mask, own):
        if own:
            ids = tuple(dict.fromkeys(ids + tuple(pf.fid for pf in own)))
            mask = sum(1 << i for i in ids)

        # Generate a unique handle for each callback type using the number of previously registered CBs of that type added to a constant
        self.plugin_register_count += 1
        handle = self.ffi.cast('void *', self.plugin_register_count)

        # XXX: We should have another layer of indirection here so we can catch
        #      exceptions raised during execution of the CB and abort analysis
        pcb = self.ffi.new("panda_cb *", {cb.name:function})

        if debug:
            progress("Registered function '{}' to run on callback {}".format(name, cb.name))

        # A callback registered disabled is in the engine's list disabled from the start: not
        # registered enabled and then disabled, which lets a running vCPU call it in between.
        # A filtered one is registered disabled too, and enabled once its filter is set.
        register = (self.libpanda.panda_register_callback_modes_helper if enabled and not mask
                    else self.libpanda.panda_register_callback_disabled_helper)
        if not register(handle, cb.number, pcb, modes, observe_only):
            raise ValueError(f"callback {cb.name}: incompatible mode or mutating registration during record/replay")
        if name in self.registered_callbacks:
            self.delete_callback(name)
        rec = {"procname": procname, "pid": pid, "enabled": bool(enabled) and not mask, "callback": cb,
               "handle": handle, "pcb": pcb, "function": function,
               "modes": modes, "observe_only": observe_only, "proc_filter": 0}
        self.registered_callbacks[name] = rec
        h = rec["cb_handle"] = Callback(self, name, rec, function)
        if mask:
            h._set_filter(ids, mask)
            h._own = list(own)  # from here on the handle releases them (register_callback no longer)
            own.clear()
            if enabled:
                self.enable_callback(name)
        # Block-exec callbacks run from each block's own code and fire once per block with TB
        # chaining on: no need to turn it off (PANDA 1/2 did, at 1.5-4x the run time).
        return h

    def is_callback_enabled(self, name):
        if name not in self.registered_callbacks.keys():
            raise RuntimeError("No callback has been registered with name '{}'".format(name))
        return self.registered_callbacks[name]['enabled']

    def enable_internal_callbacks(self):
        '''
        Enable all our internal callbacks that start with __ such as __main_loop_wait
        and __asid_changed. Important in case user has done a panda.end_analysis()
        and then (re)called run
        '''
        for name in self.registered_callbacks.keys():
            if name.startswith("__") and not self.registered_callbacks[name]['enabled']:
                self.enable_callback(name)

    def enable_all_callbacks(self):
        '''
        Enable all python callbacks that have been disabled
        '''
        for name in self.registered_callbacks.keys():
            self.enable_callback(name)

    def enable_callback(self, name):
        '''
        Enable a panda plugin using its handle and cb.number as a unique ID
        '''

        # During shutdown callback may be deleted before a request to enable comes through
        if self.ending:
            return

        if name not in self.registered_callbacks.keys():
            raise RuntimeError("No callback has been registered with name '{}'".format(name))

        rec = self.registered_callbacks[name]
        cb = rec['callback']
        if not self.libpanda.panda_enable_callback_modes_helper(rec['handle'], cb.number, rec['pcb']):
            raise ValueError(f"callback {name!r}: enabling refused in the active mode")
        rec['enabled'] = True

    def disable_callback(self, name, forever=False):
        '''
        Disable a panda plugin using its handle and cb.number as a unique ID
        If forever is specified, the callback is also forgotten (it can't be enabled again by name).
        A filtered callback stays disabled until enable_callback, whatever its filter says.
        '''
        # During shutdown callback may be deleted before a request to enable comes through
        if self.ending:
            return

        if name not in self.registered_callbacks.keys():
            raise RuntimeError("No callback has been registered with name '{}'".format(name))
        rec = self.registered_callbacks[name]
        rec['enabled'] = False
        self.libpanda.panda_disable_callback_helper(rec['handle'], rec['callback'].number, rec['pcb'])

        if forever:
            del self.registered_callbacks[name]
            rec['cb_handle']._release()

    def delete_callback(self, name):
        '''
        Completely delete a registered panda callback by name
        '''
        if name not in self.registered_callbacks.keys():
            raise ValueError("No callback has been registered with name '{}'".format(name))

        if not self._engine_started:
            # panda_unregister_callbacks aborts before the engine has started (a QEMU assertion):
            # disable the entry instead, and forget it. The engine keeps it, disabled.
            self.disable_callback(name)
            rec = self.registered_callbacks.pop(name)
            self.old_cb_list = getattr(self, "old_cb_list", []) + [rec]
            rec['cb_handle']._release()
            return
        handle = self.registered_callbacks[name]['handle']
        self.libpanda.panda_unregister_callbacks(handle)
        if not hasattr(self,"old_cb_list"):
            self.old_cb_list = []
        rec = self.registered_callbacks.pop(name)
        self.old_cb_list.append(rec)
        del rec['handle']
        rec['cb_handle']._release()

    def _drop_hooks(self):
        '''
        The hooks plugin has unloaded (or is unloading), and its copies of the hooks with it: every
        Hook handle is deleted, and releases the filters it owns. Their cffi callbacks are kept
        alive in _old_hooks, since the plugin may still call them until it has unloaded. Their
        plugin ids are dropped first, so nothing here calls into the plugin.
        '''
        hooks, self.hook_list = list(self.hook_list), []
        for h in hooks:
            h._id = 0
        for h in hooks:
            self._old_hooks.append(h)
            h._forget()

    def delete_callbacks(self):
        # Hooks first: the hooks plugin has unloaded with their copies. A callback's filter
        # released below must not reach a hook, whose disable() would call into the plugin.
        self._drop_hooks()

        #for name in self.registered_callbacks.keys():
        while len(self.registered_callbacks.keys()) > 0:
            self.delete_callback(list(self.registered_callbacks.keys())[0])

        # Disable PPP callbacks
        for name in list(self.ppp_registered_cbs) if hasattr(self, 'ppp_registered_cbs') else []:
            self.disable_ppp(name)

    ###########################
    ### PPP-style callbacks ###
    ###########################

    def ppp(self, plugin_name, attr, name=None, autoload=True, observe_only=False):
        '''
        Decorator for plugin-to-plugin interface. Note this isn't in decorators.py
        becuase it uses the panda object.

        Example usage to register my_run with syscalls2 as a 'on_sys_open_return'
        @ppp("syscalls2", "on_sys_open_return")
        def my_fun(cpu, pc, filename, flags, mode):
            ...
        '''

        if plugin_name not in self.plugins and autoload: # Could automatically load it?
            print(f"PPP automatically loaded plugin {plugin_name}")

        if not hasattr(self, "ppp_registered_cbs"):
            self.ppp_registered_cbs = {}
            # We use this to traak fn_names->fn_pointers so we can later disable by name

            # XXX: if  we don't save the cffi generated callbacks somewhere in Python,
            # they may get garbage collected even though the c-code could still has a
            # reference to them  which will lead to a crash. If we stop using this to track
            # function names, we need to keep it or something similar to ensure the reference
            # count remains >0 in python

        def decorator(fun):
            local_name = name  # We need a new varaible otherwise we have scoping issues, maybe
            if local_name is None:
                local_name = fun.__name__

            ctype = self.ffi.typeof(attr + "_t")
            cast_rc = self.ffi.callback(ctype, self._catching(fun, len(ctype.args), ctype.result, observe_only=observe_only))

            if local_name == "<lambda>":
                local_name = f"<lambda_{self.lambda_cnt}>"
                self.lambda_cnt += 1

            if local_name in self.ppp_registered_cbs:
                print(f"Warning: replacing existing PPP callback '{local_name}' since it was re-registered")
                self.disable_ppp(local_name)

            assert (local_name not in self.ppp_registered_cbs), f"Two callbacks with conflicting name: {local_name}"

            # Ensure function isn't garbage collected, and keep the name->(fn, plugin_name, attr) map for disabling
            self.ppp_registered_cbs[local_name] = (cast_rc, plugin_name, attr)
            self._ppp_observers[local_name] = observe_only

            getattr(self.plugins[plugin_name], f'ppp_add_cb_{attr}')(cast_rc) # All PPP  cbs start with this string.
            return cast_rc
        return decorator


    def disable_ppp(self, name):
        '''
        Disable a ppp-style callback by name.
        Unlike regular panda callbacks which can be enabled/disabled/deleted, PPP callbacks are only enabled/deleted (which we call disabled)

        Example usage to register my_run with syscalls2 as a 'on_sys_open_return' and then disable:
        ```
        @ppp("syscalls2", "on_sys_open_return")
        def my_fun(cpu, pc, filename, flags, mode):
            ...

        panda.disable_ppp("my_fun")
        ```

        -- OR --

        ```
        @ppp("syscalls2", "on_sys_open_return", name="custom")
        def my_fun(cpu, pc, filename, flags, mode):
            ...
        ```

        panda.disable_ppp("custom")
        '''

        (f, plugin_name, attr) = self.ppp_registered_cbs[name]
        getattr(self.plugins[plugin_name], f'ppp_remove_cb_{attr}')(f) # All PPP cbs start with this string.
        del self.ppp_registered_cbs[name] # It's now safe to be garbage collected
        self._ppp_observers.pop(name, None)

    ########## DEBUGGER ##############
    @property
    def dbg(self):
        '''
        The in-process debugger (pandare2.dbg.Debugger): stop the VM from a callback or at a
        breakpoint, inspect registers, memory and the current process, step and continue. Made
        at first use; nothing is registered before.
        '''
        d = self.__dict__.get("_dbg")
        if d is None:
            from .dbg import Debugger
            d = self.__dict__["_dbg"] = Debugger(self)
        return d

    ########## GDB MIXINS ##############
    """
    Provides the ability to interact with a QEMU attached gdb session by setting and clearing breakpoints. Experimental.
    """

    def set_breakpoint(self, cpu, pc):
        '''
        Set a GDB breakpoint such that when the guest hits PC, execution is paused and an attached
        GDB instance can introspect on guest memory. Requires starting panda with -s, at least for now
        '''
        BP_GDB = 0x10
        self.libpanda.cpu_breakpoint_insert(cpu, pc, BP_GDB, self.ffi.NULL)

    def clear_breakpoint(self, cpu, pc):
        '''
        Remove a breakpoint
        '''
        BP_GDB = 0x10
        self.libpanda.cpu_breakpoint_remove(cpu, pc, BP_GDB)

    ############# HOOKING MIXINS ###############

    def hook(self, addr, enabled=True, kernel=None, asid=None, *, observe_only=False,
             proc_filter=None, procname=None, pid=None):
        '''
        Decorate a function to run right before the guest executes the instruction at addr
        (anywhere in a block): fun(cpu, tb, hook), tb the translated block that holds the
        instruction, hook the hooks plugin's struct hook (set hook.enabled = False to remove it).
        kernel=True or False runs it only in kernel or user mode; asid only where
        current_asid(cpu) equals it.

        Process filters (the hooks plugin's README, "Process filters"): proc_filter is a filter id from
        proc_filter_add (or a list of them: any one matches); procname (a name or a list of names) or pid
        makes a filter that the hook owns. The hook then runs only while the vCPU's current process
        satisfies it. procname, pid and proc_filter combine: the hook runs where any one of them
        matches. A filter made for procname or pid is shared by the hooks and callbacks that give
        the same one, and removed with the last of them. They need a process provider: without one,
        the hook waits for one, and pandare2 loads osi_isf when it can, as for proc_filter_add.

        observe_only and the arguments after it are keyword-only.

        Returns a `Hook` handle, which calls the function when called: `enable()`, `disable()`,
        `delete()`, and `proc_filter` to read or replace its filters later. With enabled=False the
        hook is added at its first enable(). A hook the hooks plugin does not add (its process
        filter is refused, or the engine refuses the address) raises RuntimeError with the reason.
        '''

        self._needs_tcg("hook")

        def decorator(fun):
            if isinstance(fun, (Callback, Hook)):   # stacked decorators: hook the function too
                fun = fun._fn
            if debug:
                print("Registering breakpoint at 0x{:x} -> {} == {}".format(addr, fun, 'cdata_cb'))

            # Inform the plugin that it has a new breakpoint at addr
            hook_cb_passed = self.ffi.callback("void(CPUState*, TranslationBlock*, struct hook*)")(
                self._catching(fun, 3, None, observe_only=observe_only))
            new_hook = self.ffi.new("struct hook*")
            new_hook.addr = addr
            if kernel or asid is None:
                new_hook.asid = 0
            else:
                new_hook.asid = asid

            new_hook.cb = hook_cb_passed
            if kernel:
                new_hook.km = self.libpanda.MODE_KERNEL_ONLY
            elif kernel == False:
                new_hook.km = self.libpanda.MODE_USER_ONLY
            else:
                new_hook.km = self.libpanda.MODE_ANY
            label = f"hook at {addr:#x}"
            ids, _ = self._proc_filter_ids(label, proc_filter)
            handle = Hook(self, new_hook, hook_cb_passed, fun, observe_only)
            own = self._proc_filter_get(label, procname, pid) if procname is not None or pid is not None else []
            try:
                handle._own = own
                handle._ids = tuple(dict.fromkeys(ids + tuple(pf.fid for pf in own)))
                if enabled:
                    handle._add()
            except BaseException:
                handle._forget()
                raise
            self.hook_list.append(handle)
            return handle
        return decorator

    # HYPERCALLS
    def hypercall(self, magic, observe_only=False, mutates=None):
        '''
        Decorate a function to run when the guest makes the PANDA hypercall `magic` (an int or a
        list of them): fun(cpu). Through the hypercaller plugin's guest_hypercall callback, under
        TCG and KVM (on an arm64 KVM host the guest's kernel has to forward the instruction: see
        docs/guides/kvm.md). It runs on the vCPU's thread; with several vCPUs, on several at once.

        During record/replay a handler must say what it does: observe_only=True, or mutates=True
        for one that writes the guest (through panda.guest, or the memory and register helpers,
        which use it). A recording logs a mutator's writes and replay repeats them without
        calling it.
        '''
        if observe_only and mutates:
            raise ValueError("hypercall: observe_only=True and mutates=True contradict each other")
        if not observe_only and not mutates and not self.libpanda.panda_guest_mutation_allowed():
            raise ValueError("hypercall: record/replay requires observe_only=True or mutates=True")

        def decorator(fun):
            hook_cb_passed = self.ffi.callback("hypercall_t", self._catching(fun, 1, observe_only=observe_only,
                                                                               hypercall=True))
            if type(magic) not in (int, list):
                raise TypeError("Magics must be either an int or list of ints")
            magics = [magic] if type(magic) is int else magic
            if not magics or any(type(m) is not int for m in magics):
                raise TypeError("Magics must be integers")
            registered = []
            try:
                for m in magics:
                    if not self.plugins['hypercaller'].register_hypercall_observer(m, hook_cb_passed, observe_only):
                        raise ValueError("hypercall registration refused: duplicate magic")
                    registered.append(m)
            except Exception:
                for m in registered:
                    self.plugins['hypercaller'].unregister_hypercall(m)
                raise

            self.hypercalls[fun] = [hook_cb_passed,magic,observe_only,bool(mutates)]
            return fun
        return decorator
    
    def disable_hypercall(self, fn):
        if fn in self.hypercalls:
            magic = self.hypercalls[fn][1]
            if type(magic) is int:
                self.plugins['hypercaller'].unregister_hypercall(magic)
            elif type(magic) is list:
                for m in magic:
                    self.plugins['hypercaller'].unregister_hypercall(m)
            self._disabled_hypercalls.append(self.hypercalls.pop(fn))
        else:
            raise ValueError(f"{fn!r} is not a function @panda.hypercall returned")
    
    def hypersyscall(self, name, on_enter=False, on_return=False, on_all=False, on_unknown=False, arg_filter=None, proc_filter=None):
        self._needs_tcg("hypersyscall")

        def decorator(fun):
            if on_all:
                target = fun
            else:
                # one syscall: its arguments follow (cpu, prototype, sysret, hook)
                def target(*args):
                    prototype, sysret = args[1], args[2]
                    return fun(*args, *[sysret.args[i] for i in range(prototype.nargs)])
            hook_cb_passed = self.ffi.callback("syscall_cb_t", self._catching(target, 4))
            shook = self.ffi.new("struct syscall_hook *")
            shook.on_enter = on_enter
            shook.on_return = on_return
            shook.on_all = on_all
            shook.on_unknown = on_unknown
            shook.enabled = True
            shook.cb = hook_cb_passed
            nname = name or "\x00"
            self.ffi.memmove(shook.name,self.ffi.new("char[]",bytes(nname,"utf-8")),len(nname))

            shook.filter_args_enabled = arg_filter is not None
            filter_args = arg_filter or [None] * 6
            for i in range(6):
                if i < len(filter_args) and filter_args[i] is not None:
                    shook.filter_arg[i] = True
                    shook.arg_filter[i] = filter_args[i]
                else:
                    shook.filter_arg[i] = False

            if proc_filter is not None:    
                comm_filter = proc_filter or "\x00"
                if len(comm_filter) > 15:
                    print("Warning: comm_filter is too long, truncating to 15 characters")
                    comm_filter = comm_filter[:15]
                self.ffi.memmove(shook.comm_filter,self.ffi.new("char[]",bytes(comm_filter,"utf-8")),len(comm_filter))
                shook.comm_filter_enabled = True
            else:
                shook.comm_filter_enabled = False
            self.plugins["hypersyscalls"].register_syscall_cb(shook)

            self.hypercalls[fun] = [hook_cb_passed,shook]
            return fun
        return decorator

    def hsyscall(self, name, arg_filter=None, comm_filter=None):
        if name == "on_all_sys_enter":
            return self.hypersyscall(name, True, False, True, False, arg_filter, comm_filter)
        elif name == "on_all_sys_return":
            return self.hypersyscall(name, False, True, True, False, arg_filter, comm_filter)
        elif name == "on_all_sys":
            return self.hypersyscall(name, True, True, True,  False, arg_filter, comm_filter)
        elif name == "on_unknown_sys_enter":
            return self.hypersyscall(name, True, False, False, True, arg_filter, comm_filter)
        elif name == "on_unknown_sys_return":
            return self.hypersyscall(name, False, True, False, True, arg_filter, comm_filter)
        if name == "on_unknown_sys":
            return self.hypersyscall(name, True, True, False, True, arg_filter, comm_filter)
        from re import search
        regex = r"on_(?P<syscall>sys_\S*)_(?P<side>enter|return)"

        if m := search(regex, name):
            d = m.groupdict()
            if d["side"] == "enter":
                return self.hypersyscall(d["syscall"], True, False, False, False, arg_filter, comm_filter)
            elif d["side"] == "return":
                return self.hypersyscall(d["syscall"], False, True, False, False, arg_filter, comm_filter)
        else:
            raise ValueError(f"Invalid hypersyscall name {name}")

# vim: expandtab:tabstop=4:
