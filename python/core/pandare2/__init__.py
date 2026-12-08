"""
pandare2 is the Python interface to panda-ng (PANDA on QEMU 11.1). A `Panda` object is a virtual
machine: a script registers callbacks on its execution, loads C plugins, drives the guest through
its serial console, and records and replays executions.

Most of the API is on `pandare2.panda.Panda`. `pandare2.machine.MachineBuilder` describes a
machine to build (the engine's configurable machine, or an external board), and
`pandare2.pyplugin.PyPlugin` is the base class for Python plugins. `python -m pandare2.mkimage`
builds guest images (see the repository's tests/README.md).

The scripts in the repository's tests/ directory are working examples: each docstring says what
the script checks and how to run it.
"""

from .panda import Panda, EngineInUseError, EventsUnboundError, blocking, Callback, Hook, ProcFilter, ProcStatus
from .guest import (GuestWriteError, GuestWriteRefused, GuestWriteInvalid, GuestWriteFault,
                    GuestWriteDenied, GuestWriteTooBig)
from .machine import MachineBuilder
from .pyplugin import PyPlugin

__all__ = ['Panda', 'EngineInUseError', 'EventsUnboundError', 'Callback', 'Hook', 'ProcFilter', 'ProcStatus', 'Callbacks', 'PyPlugin', 'MachineBuilder',
           'GuestWriteError', 'GuestWriteRefused', 'GuestWriteInvalid', 'GuestWriteFault',
           'GuestWriteDenied', 'GuestWriteTooBig']

class Callbacks:
    '''
    PANDA's core callbacks. This class only exists for documentation: the callbacks are
    decorators on a `Panda` object, `@panda.cb_<name>`, one for each PANDA_CB_<NAME> in the
    repository's engine/src/include/panda/callbacks/cb-defs.h, which gives each one's arguments
    and return value. The decorated function receives those arguments and returns what the
    callback must return.

        panda = Panda(arch="x86_64")

        @panda.cb_start_block_exec
        def before_block(cpu, tb):
            print(hex(panda.arch.get_pc(cpu)))

    `@panda.cb_<name>(name=..., procname=..., pid=..., enabled=...)` takes options; see
    `Panda.register_cb_decorators` and `Panda.register_callback` (procname= and pid= run a block,
    instruction or memory callback only on a vCPU in a matching process, on the engine's process
    filter). The decorator registers the function and returns its `Callback` handle.

    Not every callback in cb-defs.h runs in panda-ng: `pandare2.callbacks` lists the ones that
    have no call site (NO_CALL_SITE) or abort at registration (ABORTS), and their decorators raise
    NotImplementedError. The repository's docs/reference/callbacks.md has the table.
    '''

    def __init__(self):
        raise RuntimeError("The callbacks class is only used for documentation. Callback " \
                           "decorators should be accessed through @panda.cb_[calback_name] " \
                           "where panda is the name of your pandare2.Panda() object")
