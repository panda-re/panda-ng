Plugin: `HW_PROC_ID`
===========

Summary
-------
This plugin aims to provide an architecture-agnostic way to uniquely identify processes through a single API.

For non-MIPS architectures, this plugin is equivalent to using the `panda_current_asid()` function. However, on MIPS guests, the ASID changes frequently for the same process so a different implementation is needed. For these guests, we return the address of the `current` `task_struct` object which will be different for different processes. But, (like with ASIDs) after a process is terminated, another process could end up with it's `task_struct` object in the same location.


Costs and alternatives
----------------------
On mips, once `get_id` or `id_is_initialized` is first called, the plugin adds a callback on every block to cache r28. That is expensive: it runs for the rest of the session, in user mode and kernel mode.

No plugin in this tree uses `hw_proc_id` any more. Use instead:

* for an address-space identifier, `panda_current_asid` (on mips that is the hardware ASID, which the kernel recycles);
* for a process, the osi process key: `osi_isf_current_process_key` (the pid and the start time);
* on Linux mips, for the running task's `thread_info` (what this plugin returns there), `panda_task_current` from the task locator `linux_task`, read on demand from `kernelsp[cpu]`; `syscalls2` and `osi_linux` use it.

Arguments
---------
None

Dependencies
------------
None

APIs and Callbacks
------------------

`target_ulong get_id(CPUState *cpu)`: Returns an integer that represents the current process running on the CPU.

`bool id_is_initialized(void)`: Whether `get_id` can answer yet (always true except on MIPS, where the kernel's r28, which points at the current task, has to be seen in kernel mode first).

On MIPS the r28 cache is a callback at every block, so it starts at the first `get_id` or `id_is_initialized` call, not when the plugin loads: loading the plugin costs nothing until it is asked.

Example
-------
