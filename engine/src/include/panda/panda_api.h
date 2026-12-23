#ifndef __PANDA_API_H__
#define __PANDA_API_H__

// Functions and variables exclusively used by API consumers.
// Nothing in core-panda should need to include this file

// BEGIN_PYPANDA_NEEDS_THIS -- do not delete this comment bc pypanda
// api autogen needs it.  And don't put any compiler directives
// between this and END_PYPANDA_NEEDS_THIS except includes of other
// files in this directory that contain subsections like this one.

// from panda_api.c

/* Startup capabilities (panda_configure_capabilities): none by default. */
typedef enum panda_capability {
    PANDA_CAP_RECORD = 1,   /* the run may record (a recordable machine from launch) */
    PANDA_CAP_TAINT = 2,    /* taint's shadow state, reserved before guest memory */
} panda_capability;

/**
 * panda_configure_capabilities() - Choose the startup capabilities.
 * @requested: PANDA_CAP_* bits.
 *
 * What a run must choose before the machine exists; everything else needs no capability.
 * Call before panda_init (the command line's -capabilities must then repeat the choice).
 * Repeating the same request succeeds; a different one, or an unknown bit, fails (with the
 * reason on stderr) and changes nothing.
 */
bool panda_configure_capabilities(uint32_t requested);

/**
 * panda_init() - Initialize panda guest.
 * @argc: number of command line args
 * @argv: command line args
 * @envp: environment variables
 * 
 * Initialize panda emulator with command line and environment
 * variables.  These may have come from running cmd-line panda or may
 * have been crafted by something using panda as a library, e.g., 
 * by the PYTHON panda interface.
 * 
 * Return: always 0
 */
int panda_init(int argc, char **argv, char **envp);


/**
 * panda_run() - Give control to panda to emulate guest.
 *
 * Allow panda to emulate guest, executing any registered callbacks as
 * well as loaded plugin code. This will return when panda emulation
 * exits its "main loop" and would normally end as a program.
 *
 * Return: always 0
 */
int panda_run(void);


/**
 * panda_stop() - Pauses the guest being emulated.
 * @code: New state to assign to guest cpu.
 * 
 * This is only used to pause emulation, with code=4.
 * XXX: Perhaps rename and un-expose code arg?
 */
void panda_stop(int code);


/** 
 * panda_cont() - Continue guest after pause.
 * 
 * Resume after panda_stop.
 */
void panda_cont(void);

/**
 * panda_debug_stop() - Stop the VM for a debugger (RUN_STATE_DEBUG, as a gdbstub breakpoint).
 * @cpu: the vCPU whose callback asks
 *
 * From an address hook's callback the vCPU stops before the hooked instruction, once the
 * site's callbacks return, and the site is skipped once when the vCPU resumes (resume with
 * panda_debug_single_step(), then panda_debug_skip_clear()). From any other vCPU callback the
 * vCPU stops when it leaves its current block (from a system call's entry callback: at the
 * kernel's entry point, the system call instruction done), the other vCPUs when the main loop
 * stops the VM. An attached gdb sees an ordinary stop.
 * Returns 1 for a stop at the hooked instruction, 0 for one at the end of the block.
 */
int panda_debug_stop(CPUState *cpu);

/** panda_debug_skip_clear() - Forget the site a debug stop of @cpu was made at. */
void panda_debug_skip_clear(CPUState *cpu);

/**
 * panda_debug_single_step() - One instruction at a time, with interrupts and timers held
 * (on != 0), or normal running (on == 0). Each instruction ends in a debug stop.
 */
void panda_debug_single_step(CPUState *cpu, int on);

/**
 * panda_debug_step_cpu() - From a debug stop, on the main loop thread: run one instruction of
 * @cpu (interrupts and timers held where the accelerator can), every other vCPU stays stopped
 * (gdbstub's single-CPU step). The step ends in a debug stop; clear the flag after it with
 * panda_debug_single_step(cpu, 0). Returns 0, or -1 when not in a debug stop or the
 * accelerator cannot single-step.
 */
int panda_debug_step_cpu(CPUState *cpu);

/** panda_debug_stopped() - Whether the VM is in a debug stop (RUN_STATE_DEBUG). */
int panda_debug_stopped(void);

/**
 * panda_debug_on_stop() - Call @fn(opaque, running, runstate) at each VM run-state change
 * (QEMU's VM change-state handlers); NULL removes it. One handler. At a debug stop the vCPUs'
 * registers are synchronized from the accelerator (KVM) before @fn runs, and written back when
 * they resume.
 */
void panda_debug_on_stop(void (*fn)(void *opaque, bool running, int state), void *opaque);


/**
 * panda_main_loop_kick() - Wake the main loop.
 *
 * So it runs the main_loop_wait callbacks soon (pandare2 queues its main-loop work there),
 * even with the VM stopped.
 */
void panda_main_loop_kick(void);

/**
 * panda_mark_hook_address() - Instrumentation keyed by a guest virtual address will be at @pc.
 *
 * Code on @pc's virtual page is then translated for its virtual address (no CF_PCREL sharing),
 * and blocks already translated there are invalidated, so a decision made at translation time
 * (the hooks plugin: "is there a hook in this block?") is never reused at another mapping of the
 * same code, nor kept from before the hook. Callable from any thread.
 */
void panda_mark_hook_address(target_ulong pc);


/**
 * panda_fast_snap() - Snapshot RAM and device state in host memory.
 *
 * Main loop; stops the VM if it runs. No disk state. The first snapshot copies all RAM and arms
 * dirty-page tracking; a later one copies only the pages written since the last snapshot or
 * restore. TCG only, and not while recording or replaying: it refuses (error message, -1) under
 * KVM/HVF and record/replay. If it fails, no fast snapshot is left (panda_fast_delete).
 * Return: 0 on success.
 */
int panda_fast_snap(void);


/**
 * panda_fast_restore() - Restore the panda_fast_snap() state; the VM stays stopped.
 *
 * Main loop. Copies back only the pages written since the last snapshot or restore (by vCPUs,
 * DMA, devices, vhost devices that log, or PANDA's physical/virtual memory writes); the whole RAM
 * when the dirty bitmap can't be trusted (a savevm or migration read it, a loadvm wrote RAM). While
 * a vhost device that can't log exists (a vhost-user backend without a shared log, such as
 * vhost-device-vsock), it compares every page with the snapshot instead: exact, but it reads all
 * RAM. Writes through host pointers from panda_map_virt_to_host are not seen. Translated code
 * stays cached except on the pages the restore changes (no full flush, unlike a loadvm), so a
 * restore loop doesn't translate its working set again. The disk is not restored. Refuses like
 * panda_fast_snap (TCG only, not under record/replay).
 * Return: 0 on success; -1 with RAM blocks changed (nothing done), or if device state failed to
 * load (RAM is the snapshot's, devices as a system reset left them).
 */
int panda_fast_restore(void);


/**
 * panda_fast_delete() - Free the fast snapshot and stop dirty-page tracking.
 */
void panda_fast_delete(void);


/**
 * panda_fast_verify() - Compare all RAM with the fast snapshot (a test aid; reads all RAM).
 *
 * Main loop, VM stopped. Right after panda_fast_restore() it must be 0.
 * Return: the number of target pages that differ, -1 without a snapshot or if RAM blocks changed
 * since it (a device was plugged or unplugged).
 */
int64_t panda_fast_verify(void);


/**
 * panda_fast_info() - Counters and RAM blocks of the fast snapshot, as "key=value ..." text.
 *
 * snaps, restores, full_restores, compare_restores, last_pages (pages the last restore copied),
 * last_full, last_mode (dirty|full|compare), last_why (why the last full restore was full:
 * loadvm, precopy, log-stop, flag, sentinel, untracked, ...), last_us (the last restore's
 * RAM,devices parts in microseconds), last_snap_pages, last_snap_mode (incremental|full|compare),
 * dev_bytes (the snapshot's device state), tracking, unlogged (a vhost device that can't log
 * exists), blocks (id:bytes:dirty|compare, or "changed" when RAM blocks changed since the
 * snapshot).
 */
const char *panda_fast_info(void);


/**
 * panda_cov_enable() - Turn on AFL-style edge coverage, into a byte map in host memory.
 * @map_size: bytes, a power of two from 256 to 16 MiB (AFL's is 65536). Fixed once the map exists:
 *            a later call must pass the same size.
 * @lo, @hi: instrument only blocks whose virtual address is in [lo, hi); hi 0: every block.
 *
 * Each translated block gets an id from its physical address; each execution does
 * map[id ^ prev]++ and prev = id >> 1 (prev per vCPU). TCG only. Flushes the translated code
 * (blocks are instrumented as they are translated): call it from the main loop with the VM
 * stopped, or the flush happens before the vCPUs run on. Across panda_fast_restore, prev goes back
 * to its value at panda_fast_snap; the map is left alone (read it, then panda_cov_clear).
 * Return: 0, or -1 for a bad size.
 */
int panda_cov_enable(uint32_t map_size, uint64_t lo, uint64_t hi);

/**
 * panda_cov_disable() - Turn edge coverage off (the map is kept; flushes the translated code).
 */
void panda_cov_disable(void);

/**
 * panda_cov_map() - The coverage map (panda_cov_map_size() bytes), NULL before panda_cov_enable.
 */
uint8_t *panda_cov_map(void);

/**
 * panda_cov_map_size() - The coverage map's size in bytes, 0 before panda_cov_enable.
 */
uint32_t panda_cov_map_size(void);

/**
 * panda_cov_clear() - Zero the coverage map.
 */
void panda_cov_clear(void);

/* Block-list coverage (panda/src/panda_cov.c): which blocks ran, per address space, each once. */
typedef struct PandaCovBlock {
    uint64_t asid;      /* panda_current_asid when it ran */
    uint64_t pc;        /* its start, the virtual address it ran at */
    uint32_t size;      /* bytes of guest code */
    uint32_t reserved;
} PandaCovBlock;

typedef struct PandaCovEdge {
    uint64_t asid;
    uint64_t from, to;  /* consecutive block starts in one address space on one vCPU */
} PandaCovEdge;

/* panda_cov_blocks_enable's flags */
enum { PANDA_COV_BLOCKS_EDGES = 1 };

/**
 * panda_cov_blocks_enable() - Record which blocks run (and, with PANDA_COV_BLOCKS_EDGES, which
 * edges between them), each (address space, address) once, instead of or as well as the AFL map.
 * @lo, @hi: only blocks whose virtual address is in [lo, hi); hi 0: every block (kernel too).
 * @flags: PANDA_COV_BLOCKS_EDGES or 0.
 *
 * Costs nothing until called. Then one call per run of an instrumented block: a set lookup. TCG
 * only; flushes the translated code like panda_cov_enable. The sets are kept until
 * panda_cov_blocks_clear (also across disable, snapshot loads and fast restores).
 * Return: 0.
 */
int panda_cov_blocks_enable(uint64_t lo, uint64_t hi, uint32_t flags);

/** panda_cov_blocks_disable() - Stop recording (the sets are kept; flushes the translated code). */
void panda_cov_blocks_disable(void);

/** panda_cov_blocks_on() - Is block-list coverage on? */
bool panda_cov_blocks_on(void);

/**
 * panda_cov_blocks_filter_asid() - Record only blocks run in address space @asid (@on), or in all
 * (!@on). No flush: a compare at each instrumented block. Any thread, any time.
 */
void panda_cov_blocks_filter_asid(bool on, uint64_t asid);

/**
 * panda_cov_blocks_get() - The recorded blocks (of @asid if @one_asid), sorted by (asid, pc),
 * into @out (at most @max; @out may be NULL with @max 0). Any thread, while the guest runs too.
 * Return: how many there are (may exceed @max).
 */
size_t panda_cov_blocks_get(PandaCovBlock *out, size_t max, bool one_asid, uint64_t asid);

/** panda_cov_edges_get() - The recorded edges, as panda_cov_blocks_get. */
size_t panda_cov_edges_get(PandaCovEdge *out, size_t max, bool one_asid, uint64_t asid);

/**
 * panda_cov_blocks_clear() - Forget the blocks and edges of @asid (@one_asid) or all, e.g. once a
 * process's coverage is written and before its address space id can be reused.
 */
void panda_cov_blocks_clear(bool one_asid, uint64_t asid);

/** panda_cov_blocks_inserts() - Blocks and edges recorded so far (a counter; it never goes back). */
uint64_t panda_cov_blocks_inserts(void);

/*
 * Per-process block coverage written as drcov (panda_cov.c), over the block list: the engine
 * records the blocks, the process provider (panda/proc-provider.h; osi_isf registers itself when
 * loaded) names the processes and their program files. A record is one process's program: the
 * process key (pid, start time) from the provider, until the process starts another program
 * (exec). Records do not depend on address space ids, so they are the same on targets where those
 * are shared, per CPU or recycled. A vCPU's process is resolved at its first covered block after
 * a task switch or program start the provider reports; until the provider knows it, nothing is
 * recorded. While processes are tracked, the block list's context is the process record, not the
 * address space (panda_cov_blocks_get reports record ids then). When a new block lies outside the
 * process's known images, the provider's images are read again (snapshots only on demand). With
 * @names, the filter is per vCPU: a vCPU records only while it runs a wanted process.
 */
/**
 * panda_cov_procs_start() - Record blocks per process: panda_cov_blocks_enable(@lo, @hi, @flags)
 * plus the process tracking. @names: comma-separated process names to record (a name of more than
 * 15 characters also matches its first 15), or NULL for every process. From the main loop or a
 * blocking function (it flushes the translated code). Return: 0, -1 without a provider (or one
 * that cannot report task switches).
 */
int panda_cov_procs_start(uint64_t lo, uint64_t hi, uint32_t flags, const char *names);

/** panda_cov_procs_reset() - After a snapshot load: every process seen so far has ended. */
void panda_cov_procs_reset(void);

/**
 * panda_cov_procs_write() - End every record and write <name>-<pid>-<n>.drcov (drcov v2; with
 * edges also .edges.csv) per process with blocks into @outdir, and summary.json. Then forgets
 * them. Return: the number of processes written, -1 on an I/O error.
 */
int panda_cov_procs_write(const char *outdir);

/** panda_cov_procs_stop() - Stop the tracking and the block list (the records are kept). */
void panda_cov_procs_stop(void);

/*
 * Process filters (panda_proc.c): which of up to 64 registered filters the process a vCPU runs
 * satisfies, as a per-vCPU mask, from the process provider (panda/proc-provider.h). The mask is
 * evaluated when the provider reports a task switch or a program start (exec renames the
 * process), when a name is read again (coverage's resolve), and after a snapshot load or a
 * reset; the result is cached per process key (pid, start time), so a process's name is compared
 * once, not at every switch. Reading the mask is one load. PANDA_CB_PROC_FILTER_CHANGED runs on
 * the vCPU's thread when its mask changes. With no filter registered, nothing runs per switch.
 * A process's mask is decided at its switch in, so kernel code on the way in (before the
 * provider's switch point) still counts for the process switched out; user code is always
 * attributed to its own process. A process's name is its thread group leader's comm; a thread's
 * own name does not change it. While a name filter is registered, a rename (prctl, a write to the
 * comm file, and the name an exec gives) changes the mask of every vCPU running the process: at
 * the rename where the provider reports renames (osi_isf: a hook on the kernel's rename), else at
 * each vCPU's next task switch. Kernel threads have a key and a name, so they match like
 * processes; there is no user-mode-only filter.
 * The provider must be able to follow tasks (for osi_isf: its ISF paired with the running kernel,
 * the current task, its pid and name, and the task-switch hook): until it has decided (it pairs
 * once the kernel runs), filters are accepted; once it cannot, adding one fails and filters
 * already registered match nothing, with a warning naming what is missing
 * (panda_proc_filter_status).
 */
typedef enum PandaProcFilterKind {
    PANDA_PROC_FILTER_PID = 1,      /* whichever process holds @pid (pids are reused) */
    PANDA_PROC_FILTER_NAME = 2,     /* @name, comma-separated names: the process's name (comm) is
                                       one of them; a name of more than 15 characters also
                                       matches a 15-character comm that is its first 15 */
    PANDA_PROC_FILTER_PREFIX = 3,   /* @name, comma-separated prefixes: the name starts with one
                                       (a prefix of more than 15 characters: as for NAME) */
    PANDA_PROC_FILTER_PROCESS = 4,  /* exactly the process (@pid, @start): survives exec, not
                                       pid reuse */
} PandaProcFilterKind;

typedef struct PandaProcFilterSpec {
    uint32_t kind;                  /* PandaProcFilterKind */
    int32_t pid;
    uint64_t start;                 /* the provider's start time (PROCESS) */
    const char *name;               /* NAME, PREFIX; copied */
} PandaProcFilterSpec;

#define PANDA_PROC_FILTER_MAX 64

/**
 * panda_proc_filter_add() - Register a filter. Any thread. Every vCPU's mask is evaluated again
 * before it runs its next block. Without a process provider yet (or one that cannot report task
 * switches), the filter is kept, pending: it matches no process until a provider registers, which
 * adopts it; still without one once startup is over, it is named in the startup report
 * (panda_events_startup_report) and fails startup in strict mode. Costs nothing until then.
 * Return: the filter's id (0-63); -EOPNOTSUPP when the provider has decided that it cannot
 * follow tasks (panda_proc_filter_status says why; a warning too), -ENOSPC when 64 are
 * registered, -EINVAL for a bad spec.
 */
int panda_proc_filter_add(const PandaProcFilterSpec *spec);

/**
 * panda_proc_filter_status() - Whether the filters follow the guest's processes. Any thread.
 * Return: 1 they do; 0 not decided yet (the provider has not paired with the running kernel;
 * filters are kept and follow once it has); -ENODEV no process provider (filters are kept,
 * pending, and follow once one registers); -EOPNOTSUPP the
 * provider cannot follow tasks, so filters match no process. @why, if not NULL, is set to what is
 * missing (valid while the provider is loaded), or NULL when nothing is.
 */
int panda_proc_filter_status(const char **why);

/*
 * Status records: whether one process-aware thing (a filter, a callback or hook with a filter
 * mask, the provider's task-switch watch) is active, and if not, why. Each is computed when
 * asked, from state the engine already keeps; nothing is added to any dispatch path. Any thread.
 */
typedef enum panda_watch_state {
    PANDA_WATCH_ACTIVE = 0,         /* it runs where its filters match */
    PANDA_WATCH_PENDING = 1,        /* not yet: it becomes active without the caller doing more
                                       (a provider loads, or pairs with the kernel) */
    PANDA_WATCH_UNAVAILABLE = 2,    /* it never runs as things stand: the reason says what to change */
    PANDA_WATCH_DISABLED = 3,       /* turned off by its owner (panda_disable_callback) */
} panda_watch_state;

typedef struct PandaWatchStatus {
    int32_t state;                  /* panda_watch_state */
    int32_t code;                   /* the reason, a panda_why (PANDA_WHY_*, panda/proc-provider.h);
                                       PANDA_WHY_NONE when active */
    const char *source;             /* who decided: "engine", or the provider's name (static) */
    char reason[320];               /* the reason in words ("" when active and nothing to add) */
} PandaWatchStatus;

/** panda_why_name() - A panda_why's short name ("no_provider", ...), or "unknown". */
const char *panda_why_name(int code);

/**
 * panda_proc_watch_status() - Whether the process provider follows the guest's tasks: what every
 * process filter, and per-process coverage, depends on. Return: the state, as in @out.
 */
int panda_proc_watch_status(PandaWatchStatus *out);

/**
 * panda_proc_filter_status_of() - Filter @id's status. Return: its state, or -EINVAL when no
 * filter @id is registered.
 */
int panda_proc_filter_status_of(int id, PandaWatchStatus *out);

/**
 * panda_proc_mask_status() - The status of something that runs only under the filters in @mask
 * (a callback's or a hook's process mask): active if any of them is (a mask of 0 runs in every
 * process: active); unavailable with PANDA_WHY_FILTER_REMOVED when none of them is registered.
 * Return: the state, as in @out.
 */
int panda_proc_mask_status(uint64_t mask, PandaWatchStatus *out);

/**
 * panda_proc_filter_remove() - Unregister filter @id (its bit clears in every mask). 0, or -EINVAL.
 * A later panda_proc_filter_add() may return the same id: a callback or hook that still has the
 * bit then runs for the new filter, so clear it there first.
 *
 * Unloading the provider leaves the filters registered: every mask becomes 0 (a
 * PANDA_CB_PROC_FILTER_CHANGED where it was not), filtered callbacks and hooks stop running, and
 * new filters are kept, pending, like the old ones; a provider registered again adopts them all.
 */
int panda_proc_filter_remove(int id);

/** panda_proc_filter_mask() - The filters @cpu's current process satisfies (bit id). */
uint64_t panda_proc_filter_mask(CPUState *cpu);

/** panda_proc_filter_match() - Whether @cpu's current process satisfies filter @id. */
bool panda_proc_filter_match(CPUState *cpu, int id);


/* Not an API function: panda_fast_snap/restore save and restore coverage's prev. */
void panda_cov_snap(void);
void panda_cov_restore(void);


/* Not an API function: RAM changed without dirty bits (loadvm); the next restore copies it all. */
void panda_fast_ram_untracked(void);


// Not an API function.
void _panda_set_library_mode(const bool);


/**
 * panda_start_pandalog() - Turn on pandalogging.
 * @name: Filename for logging.
 * 
 * Pandalogging will be enabled from this point on and will be output
 * to the file indicated.
 */
void panda_start_pandalog(const char *name);


/**
 * panda_snap() - Take a guest snapshot.
 * @name: Name that will be assigned to the snapshot.
 * 
 * Take a snapshot of guest state which includes RAM, registers, and
 * some device state including hard drive and assign it the name
 * provided, storing all this in the current qcow.
 * 
 * Return: The value returned by the internal Qemu snapshot taking
 * function, which returns 0 on success.
 */
int panda_snap(char *name);


/**
 * panda_delvm() - Delete a guest snapshot.
 * @name: Name of snapshot to delete.
 * 
 * Delete a guest snapshot by name from the current qcow.
 *
 * Return: not used
 */
int panda_delvm(char *name);


/**
 * panda_revert() - Revert to a guest snapshot.
 * @name: The name of the snapshot to revert to.
 *
 * Pause emulation and restore to a snapshot. 
 * 
 * Return: The value returned by internal Qemu revert function which
 * is 0 on success but otherwise ... there are various errors.
 */
int panda_revert(char *name);


/**
 * panda_reset() - Request reboot of guest.
 * 
 * Think ctrl-alt-delete. This is a request, so it won't happen
 * immediately.
 */
void panda_reset(void);


/**
 * panda_finish() - Stop emulating guest and end analysis.
 *
 * XXX This doesnt appear to be used by pypanda. Perhaps it is vestigal?
 */
int panda_finish(void);


/**
 * panda_was_aborted() - Returns true if abort requested.
 *
 * This will be true, e.g., if someone hit ctrl-c or called
 * `panda_reset` to kill analysis but that is still pending.
 *
 * Return: true/false
 */
bool panda_was_aborted(void);


/**
 * panda_set_qemu_path() - Sets path to "qemu" binary, needed internally.
 * @filepath: Full path to qemu (actually panda).
 * 
 * XXX this looks like its not actually used anywhere?
 */  
void panda_set_qemu_path(char* filepath);

/**
 * panda_set_extra_plugin_path() - Sets path to extra plugins.
 */

void panda_set_extra_plugin_path(char *filepath);

/**
 * panda_init_plugin() - Initialize a plugin by name.
 * @plugin_name: The name of the plugin.
 * @plugin_args: The array of string arguments.
 * @num_args: The number of arguments.
 * 
 * Initialize this plugin with these arguments, which sets the
 * arguments as if they had come in on the panda commandline and then
 * loads the plugin. 
 * 
 * XXX: Rename to load_plugin ? 
 */
int panda_init_plugin(char *plugin_name, char **plugin_args, uint32_t num_args);


/**
 * panda_register_callback_helper() - Register a callback function.
 * @plugin: Pointer to plugin.
 * @type: Type of callback, indicating when cb function will run.
 * @cb: The callback function itself and other info.
 *
 * This function can be used to register a callback to run in
 * panda. To call it, you will need a pointer to a plugin as well as a
 * pointer to a fully-formed panda_cb object. The plugin
 * pointer can be fake but should be a handle that uniquely distinguishes plugins.
 * 
 * type is a number. See typedef panda_cb_type.
 * cb is a pointer to a struct. See typedef panda_cb.
 */
void panda_register_callback_helper(void* plugin, panda_cb_type type, panda_cb* cb);
bool panda_register_callback_modes_helper(void *plugin, panda_cb_type type,
    panda_cb *cb, uint32_t modes, bool observe_only);
bool panda_register_callback_disabled_helper(void *plugin, panda_cb_type type,
    panda_cb *cb, uint32_t modes, bool observe_only);
bool panda_enable_callback_modes_helper(void *plugin, panda_cb_type type, panda_cb *cb);


/**
 * panda_enable_callback_helper() - Enable a callback.
 * @plugin: Pointer to plugin to which the callback belongs.
 * @type: Type of callback, indicating when cb function will run.
 * @cb: The callback function itself and other info.
 * 
 * This function can be used to enable a previously registered
 * callback to run in panda. To call it, you will need a pointer to
 * the plugin that owns the callback as well as a pointer to the
 * panda_cb object which contains the callback. 
 *  
 * type is a number. See typedef panda_cb_type.
 * cb is a pointer to a struct. See typedef panda_cb.
 */
void panda_enable_callback_helper(void *plugin, panda_cb_type type, panda_cb* cb);


/**
 * panda_disable_callback_helper() - Disable a callback.
 * @plugin: Pointer to plugin to which the callback belongs.
 * @type: Type of callback, indicating when cb function will run.
 * @cb: The callback function itself and other info.
 * 
 * This function can be used to disable a previously registered
 * callback to run in panda. To call it, you will need a pointer to
 * the plugin that owns the callback as well as a pointer to the
 * panda_cb object which contains the callback. 
 *  
 * type is a number. See typedef panda_cb_type.
 * cb is a pointer to a struct. See typedef panda_cb.
 */
void panda_disable_callback_helper(void *plugin, panda_cb_type type, panda_cb* cb);

/**
 * panda_callback_set_proc_filter_helper() - panda_callback_set_proc_filter with the callback
 * passed by pointer (for bindings).
 */
bool panda_callback_set_proc_filter_helper(void *plugin, panda_cb_type type, panda_cb *cb,
                                           uint64_t mask);

/**
 * panda_callback_type_status() - The status a callback of @type with process mask @mask has
 * while enabled: unavailable with PANDA_WHY_TYPE_UNFILTERABLE when @mask is set and @type's
 * dispatcher checks no filter, else panda_proc_mask_status(@mask). Return: the state.
 */
int panda_callback_type_status(panda_cb_type type, uint64_t mask, PandaWatchStatus *out);

/**
 * panda_callback_status() - A registered callback's status (@cb by pointer, as for
 * panda_callback_set_proc_filter_helper): disabled, or panda_callback_type_status of its type
 * and process mask. Return: the state, or -ENOENT when @plugin has no such callback.
 */
int panda_callback_status(void *plugin, panda_cb_type type, panda_cb *cb, PandaWatchStatus *out);


/**
 * rr_get_guest_instr_count_external() - Instruction count of a recording or replay.
 *
 * The guest instructions completed so far, the replay's clock. From a callback that an
 * instruction makes (block, instruction, memory, hypercall, address hook) that instruction does
 * not count yet, wherever it is in its block, so a recording and its replay give the same value.
 *
 * Return: the count; 0 outside record/replay; RR_INSTR_COUNT_UNKNOWN from code that a guest
 * instruction called in a way that hides which one it was.
*/
uint64_t rr_get_guest_instr_count_external(void);

/**
 * panda_loaded_tsc_khz_lost() - The TSC rate a loaded snapshot had and this machine doesn't.
 * @host_khz: set to this host's rate, at which the guest's TSC runs instead
 *
 * A snapshot of a recordable machine names the rate of the host it was recorded on. A machine
 * without the record capability can't keep that rate. Takes 20 ms when there is one.
 *
 * Return: the snapshot's rate in kHz if this host's differs from it by more than 1%, else 0.
 */
int64_t panda_loaded_tsc_khz_lost(int64_t *host_khz);


/**
 * panda_virtual_memory_read_external() - Copy data from guest (virtual) memory into host buffer.
 * @cpu: Cpu state.
 * @addr: Guest virtual address of start of desired read.
 * @buf: Host pointer to a buffer into which data will be copied from guest.
 * @len: Number of bytes to copy.
 * 
 * Return:
 * * 0      - Read succeeded
 * * -1     - An error 
 */ 
int panda_virtual_memory_read_external(CPUState *cpu, target_ulong addr, char *buf, int len);

/**
 * panda_virtual_memory_read_str() - Copy a NUL-terminated string from guest (virtual) memory.
 * @cpu: Cpu state.
 * @addr: Guest virtual address of the string.
 * @buf: Host buffer of @max bytes.
 * @max: The most bytes to copy.
 *
 * Copies whole target pages (the first from @addr to its page's end) until one holds a NUL or
 * @max bytes are copied, so @buf may hold bytes after the NUL.
 *
 * Return:
 * * n >= 0 and < @max - the string's length: @buf[n] is its NUL
 * * @max             - no NUL in the first @max bytes
 * * -1 - k (< 0)     - the page at @addr + k, before any NUL, could not be read (where a
 *                      byte-by-byte read would fail)
 */
int panda_virtual_memory_read_str(CPUState *cpu, target_ulong addr, char *buf, int max);

/**
 * panda_virtual_memory_write_external() - Copy data from host buffer into guest (virtual) memory.
 * @cpu: Cpu state.
 * @addr: Guest virtual address of start of desired write.
 * @buf: Host pointer to a buffer from which data will be copied into guest.
 * @len: Number of bytes to copy.
 * 
 * Return:
 * * 0      - Write succeeded
 * * -1     - An error 
 */ 
int panda_virtual_memory_write_external(CPUState *cpu, target_ulong addr, char *buf, int len);


/**
 * panda_physical_memory_read_external() - Copy data from guest (physical) memory into host buffer.
 * @addr: Guest physical address of start of read.
 * @buf: Host pointer to a buffer into which data will be copied from guest.
 * @len: Number of bytes to copy.
 * 
 * Return: 
 * * MEMTX_OK      - Read succeeded
 * * MEMTX_ERROR   - An error
 */
int panda_physical_memory_read_external(hwaddr addr, uint8_t *buf, int len);


/**
 * panda_physical_memory_write_external() - Copy data from host buffer into guest (physical)memory.
 * @addr: Guest physical address of start of desired write.
 * @buf: Host pointer to a buffer from which data will be copied into guest.
 * @len: Number of bytes to copy.
 * 
 * Return: 
 * * MEMTX_OK      - Write succeeded
 * * MEMTX_ERROR   - An error
 */
int panda_physical_memory_write_external(hwaddr addr, uint8_t *buf, int len);


/**
 * panda_get_retval_external() - Get return value for function.
 * @cpu: Cpu state.
 *
 * Platform-independent abstraction for retrieving a call return
 * value. This function still has to be called in the proper context
 * to retrieve a meaningful value, such as just after a RET
 * instruction under x86.
 *
 * Return: Guest return value.
 */
target_ulong panda_get_retval_external(const CPUState *cpu);

#ifdef CONFIG_SOFTMMU
/**
 * PandaPhysicalAddressToRamOffset_external() - Translate guest physical to ram offset.
 * 
*/
MemTxResult PandaPhysicalAddressToRamOffset_external(ram_addr_t* out, hwaddr addr, bool is_write);
#endif


/**
 * panda_in_kernel_external() - Determine if guest is in kernel.
 * @cpu: Cpu state.
 *
 * Determines if guest is currently executing in kernel mode, e.g. execution privilege level.
 * 
 * Return: True if in kernel, false otherwise.
 */
bool panda_in_kernel_external(const CPUState *cpu);


/**
 * panda_in_kernel_mode_external() - Determine if guest is in kernel.
 * @cpu: Cpu state.
 *
 * Determines if guest is currently executing in kernel mode, e.g. execution privilege level.
 *
 * XXX Duplicate of panda_in_kernel_external? 
 *
 * Return: True if in kernel, false otherwise.
 */
bool panda_in_kernel_mode_external(const CPUState *cpu);


/**
 * panda_in_kernel_code_linux_external() - Determine if current pc is kernel code.
 * @cpu: Cpu state.
 *
 * Determines if guest is currently executing kernelspace code,
 * regardless of privilege level.  Necessary because there's a small
 * bit of kernelspace code that runs AFTER a switch to usermode
 * privileges. Therefore, certain analysis logic can't rely on
 * panda_in_kernel_mode() alone. 
 *
 * Return: true if pc is in kernel, false otherwise.
 */
bool panda_in_kernel_code_linux_external(CPUState *cpu);


/**
 * panda_current_ksp_external() - Get guest kernel stack pointer.
 * @cpu: Cpu state.
 * 
 * Return: Guest kernel stack pointer value.
 */
target_ulong panda_current_ksp_external(CPUState *cpu);


/**
 * panda_current_sp_external() - Get current guest stack pointer.
 * @cpu: Cpu state.
 * 
 * Return: Returns guest stack pointer.
 */
target_ulong panda_current_sp_external(const CPUState *cpu);


/* not kernel-doc.  This doesnt seem like an API fn.
 * 
 * panda_current_sp_masked_pagesize_external() - Get current sp masked somehow.
 * @cpu: Cpu state.
 * @pagesize: Page size.
 *
 * A little mysterious.  We ask panda to get current sp and do some dodgy math with it. 
 *
 * Return: Some weird number.
 */
target_ulong panda_current_sp_masked_pagesize_external(const CPUState *cpu, target_ulong pagesize);


/**
 * panda_virt_to_phys_external() - Translate guest virtual to physical address.
 * @cpu: Cpu state.
 * @addr: Guest virtual address.
 *
 * This conversion will fail if asked about a virtual address that is
 * not currently mapped to a physical one in the guest.
 *
 * Return: A guest physical address.
 */
target_ulong panda_virt_to_phys_external(CPUState *cpu, target_ulong addr);


/**
 * panda_setup_signal_handling() - Provide panda with a function to be called on certain signals.
 * @sigfun: The function to call on signal.
 * 
 * This function will be called on any of {SIGINT, SIGHUP, SIGTERM}.
 */
void panda_setup_signal_handling(void (*sigfun) (int, void*, void *));


/**
 * map_memory() - Add a region to the memory map.
 * @name: The name of the region.
 * @size: Size of the region, in bytes.
 * @address: Start of the region.
 *
 * If setting up an environment to run code or rehost some embedded
 * system, this function can be used to set up regions in the
 * machine's memory map.  RAM only, at present.  @name must be unique (it names the RAM in
 * snapshots).  Safe from a vCPU callback (takes the BQL if needed).
 *
 * Return: 0, or -1 if the region could not be made (the reason is reported).
 */
int map_memory(char* name, uint64_t size, uint64_t address);

// REDEFINITIONS below here from monitor.h

/**
 * panda_init_monitor() - Create a monitor for panda.
 *
 * Creates a monitor panda can easily interact with.
 */
void panda_init_monitor(void); // Redefinition from monitor.h

/**
 * panda_monitor_run() - Run a command in the panda monitor and collect response.
 * @buf: The command.
 * 
 * Run this command as if it were typed into the qemu monitor, and
 * return what output would have been printed to the monitor.
 *
 * NB: Some commands may cause spinloops.
 *
 * Return: A string, the output of the command.
 */
char* panda_monitor_run(char* buf);// Redefinition from monitor.h


// Map a region of memory in the guest. WIP
//int panda_map_physical_mem(target_ulong addr, int len);


/**
 * get_cpu() - Get cpu state object.
 *
 * Use this to obtain a pointer to a cpu object needed for other API functions.
 * 
 * Return: host pointer to cpu.
 */
CPUState* get_cpu(void);

int panda_cpu_get_index(CPUState *q);

TranslationBlock *panda_lookup_tb(CPUState *cpu, uint64_t pc);
unsigned long garray_len(GArray *list);
CPUArchState *panda_cpu_env(CPUState *cpu);

/**
 * panda_cleanup_record() - End recording.
 * 
 * This function ends recording, if that is currently in progress.
 *
 * XXX: Rename to something more like panda_end_record?  Also, where is begin_record then?
 */
void panda_cleanup_record(void);


// END_PYPANDA_NEEDS_THIS -- do not delete this comment!



#endif
