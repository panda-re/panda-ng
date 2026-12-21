#include <assert.h>
#include <stdio.h>
#include <stdbool.h>

#include "panda/plugin.h"
#include "panda/panda_api.h"
#include "panda/common.h"
#include "system/system.h"

// for map_memory
#include "qapi/error.h"
#include "system/replay.h"
#include "system/capabilities.h"
#include "migration/vmstate.h"
#include "migration/snapshot.h"
#include "qemu/error-report.h"
#include "qemu/main-loop.h"
#include "system/memory.h"
#include "system/address-spaces.h"

// for panda_{set/get}_library_mode
#include "qemu/osdep.h"
#include "system/system.h"
#include "system/runstate.h"
#include "system/cpus.h"
#include "panda/callbacks/cb-support.h"
#include "panda/wrap_ops.h"
#include "accel/tcg/hooks.h"
#include "hw/core/panda-modules.h"
#include "panda/events-internal.h"
#include "panda/address-hook.h"
#include "qemu/rcu.h"
#include "qemu/accel.h"
#include "hw/core/boards.h"
#include "system/tcg.h"
#include "exec/gdbstub.h"
#include "accel/accel-ops.h"
#include "gdbstub/internals.h"

QEMU_BUILD_BUG_ON(PANDA_CAP_RECORD != STARTUP_CAP_RECORD);
QEMU_BUILD_BUG_ON(PANDA_CAP_TAINT != STARTUP_CAP_TAINT);

bool panda_configure_capabilities(uint32_t requested)
{
    Error *err = NULL;

    if (!startup_caps_seal(requested, &err)) {
        error_report_err(err);
        return false;
    }
    return true;
}

void panda_mark_hook_address(target_ulong pc)
{
    tcg_hooks_mark_pc(pc);
}

PandaAddressHook *panda_address_hook_insert(uint64_t pc, panda_address_hook_fn fn, void *opaque)
{
    if (!fn) {
        errno = EINVAL;
        return NULL;
    }
    /* before the machine exists (pandare2 adds hooks before the run) the accelerator is unknown */
    if (current_machine && current_accel() && !tcg_enabled()) {
        /* translated code is where hooks run: under KVM one would never be called */
        warn_report_once("address hooks need TCG: hook at 0x%" PRIx64 " refused", pc);
        errno = ENOTSUP;
        return NULL;
    }
    return (PandaAddressHook *)tcg_hook_insert(pc, (TCGHookFn)fn, opaque);
}

void panda_address_hooks_prepare(void)
{
    tcg_hooks_prepare();
}

void panda_address_hook_remove(PandaAddressHook *hook)
{
    tcg_hook_remove((TCGHook *)hook);
}

struct TranslationBlock *panda_address_hook_tb(struct CPUState *cpu)
{
    return cpu ? tcg_hook_tb(cpu) : NULL;
}

typedef struct PandaFreeRcu {
    struct rcu_head rcu;
    void *ptr;
} PandaFreeRcu;

static void panda_free_rcu_cb(struct rcu_head *head)
{
    PandaFreeRcu *f = container_of(head, PandaFreeRcu, rcu);

    free(f->ptr);
    g_free(f);
}

void panda_free_rcu(void *ptr)
{
    PandaFreeRcu *f;

    if (!ptr) {
        return;
    }
    f = g_new(PandaFreeRcu, 1);
    f->ptr = ptr;
    panda_events_call_rcu(&f->rcu, panda_free_rcu_cb);     /* or once the machine is up */
}

// call main_aux and run everything up to and including panda_callbacks_after_machine_init.
// Returns 0, or 1 if startup failed: a subscription is unbound, and strictness (the default)
// is on (panda_events_startup_report has why). The library does not exit: pandare2 raises.
int panda_init(int argc, char **argv, char **envp) {
    /* The command line's machine-ready check would run inside qemu_init, before the plugins
     * after_machine_init loads: run it here instead, once they are in. */
    panda_events_defer_startup_check();
    qemu_init(argc, argv);
    /* Admission depends on the accelerator: a subscription made before qemu_init chose KVM
     * was decided with KVM off. */
    panda_events_reevaluate();
    wrap_cpu_ops();
    panda_callbacks_after_machine_init(first_cpu);
    if (!panda_events_startup_done()) {
        return 1;
    }
    return 0;
}

// extern void pandalog_cc_init_write(const char * fname);
int panda_in_main_loop;

// vl.c
extern char *panda_snap_name;
// extern bool panda_aborted;

/*
 * qemu_init leaves the BQL held by the thread that called panda_init, and the main loop runs with
 * it. panda_run returns without it: the exit notifiers (an atexit handler) and the call_rcu thread
 * take the BQL, and if panda_run returned holding it on a thread that has since ended (pandare2's
 * run() in a Python thread), they would wait for it forever and the process would not exit.
 */
int panda_run(void) {
    int status = 0;
    if (!bql_locked()) {
        bql_lock();             /* a run after an earlier panda_run returned */
    }
    panda_in_main_loop = 1;
    status = qemu_main_loop();
    panda_in_main_loop = 0;
    qemu_cleanup(status);
    if (bql_locked()) {
        bql_unlock();
    }
    return status;
}

void panda_stop(int code) {
    // default of 4 = run_state_paused
    if (qemu_in_vcpu_thread() || bql_locked()) {
        vm_stop(code);
    } else {
        /* any other thread (a pandare2 blocking function): ask the main loop */
        qemu_system_vmstop_request_prepare();
        qemu_system_vmstop_request(code);
    }
}

void panda_cont(void) {
    vm_start();
}

/*
 * QEMU reports a debug stop to the gdbstub (cpu_handle_guest_debug), which must be set up:
 * without -gdb, set it up as -gdb none does (no connection; `gdbserver` in the monitor can
 * still open one).
 */
static void panda_debug_gdb_init(void) {
    Error *err = NULL;

    if (qatomic_read(&gdbserver_state.init) || !first_cpu) {
        return;
    }
    BQL_LOCK_GUARD();
    if (!gdbserver_state.init && !gdbserver_start("none", &err)) {
        warn_report_err(err);
    }
}

int panda_debug_stop(CPUState *cpu) {
    panda_debug_gdb_init();
    if (tcg_enabled() && tcg_hook_debug_stop(cpu)) {
        return 1;
    }
    /*
     * Not in a hook: this vCPU stops when it leaves its current block (cpu->stop is handled
     * by its own thread before it runs again), the others when the main loop stops the VM.
     */
    gdb_set_stop_cpu(cpu);
    qemu_system_debug_request();
    qatomic_set(&cpu->stop, true);
    cpu_exit(cpu);
    return 0;
}

void panda_debug_skip_clear(CPUState *cpu) {
    if (tcg_enabled()) {
        tcg_hook_debug_skip_clear(cpu);
    }
}

static int panda_debug_sstep_flags(void) {
    return (SSTEP_ENABLE | SSTEP_NOIRQ | SSTEP_NOTIMER) & current_accel()->gdbstub.sstep_flags;
}

void panda_debug_single_step(CPUState *cpu, int on) {
    BQL_LOCK_GUARD();           /* KVM sets the vCPU's guest debug state with run_on_cpu */
    cpu_single_step(cpu, on ? panda_debug_sstep_flags() : 0);
}

int panda_debug_step_cpu(CPUState *cpu) {
    panda_debug_gdb_init();     /* the step ends in a debug exception the gdbstub reports */
    if (!runstate_check(RUN_STATE_DEBUG) || !(panda_debug_sstep_flags() & SSTEP_ENABLE)) {
        return -1;
    }
    cpu_single_step(cpu, panda_debug_sstep_flags());
    if (vm_prepare_start(true) < 0) {
        cpu_single_step(cpu, 0);
        return -1;
    }
    cpu_resume(cpu);
    return 0;
}

int panda_debug_stopped(void) {
    return runstate_check(RUN_STATE_DEBUG);
}

static VMChangeStateEntry *panda_debug_vmse;
static void (*panda_debug_stop_fn)(void *opaque, bool running, int state);

static void panda_debug_state_change(void *opaque, bool running, RunState state) {
    if (!running && state == RUN_STATE_DEBUG) {
        /* registers as the vCPUs hold them (KVM); written back when they resume */
        cpu_synchronize_all_states();
    }
    panda_debug_stop_fn(opaque, running, state);
}

void panda_debug_on_stop(void (*fn)(void *opaque, bool running, int state), void *opaque) {
    if (panda_debug_vmse) {
        qemu_del_vm_change_state_handler(panda_debug_vmse);
        panda_debug_vmse = NULL;
    }
    panda_debug_stop_fn = fn;
    if (fn) {
        panda_debug_gdb_init();
        panda_debug_vmse = qemu_add_vm_change_state_handler(panda_debug_state_change, opaque);
    }
}

void panda_main_loop_kick(void) {
    qemu_notify_event();
}

/*
 * Snapshots of the running VM, from the main loop (pandare2 queues these on main_loop_wait).
 * savevm/loadvm stop the VM themselves and leave it stopped; panda_cont() resumes.
 */
int panda_snap(char *snapshot_name) {
    Error *err = NULL;

    panda_modules_check_vmstate("savevm");
    if (!save_snapshot(snapshot_name, true, NULL, false, NULL, &err)) {
        error_report_err(err);
        return -1;
    }
    return 0;
}

int panda_revert(char *snapshot_name) {
    Error *err = NULL;
    /* refused (while recording or replaying) before the VM stops: it keeps running */
    if (!replay_can_load_snapshot(&err)) {
        error_report_err(err);
        return -1;
    }
    if (runstate_is_running()) {
        vm_stop(RUN_STATE_RESTORE_VM);
    }
    if (!load_snapshot(snapshot_name, NULL, false, NULL, &err)) {
        error_report_err(err);
        return -1;
    }
    return 0;
}

int panda_delvm(char *snapshot_name) {
    Error *err = NULL;
    if (!delete_snapshot(snapshot_name, false, NULL, &err)) {
        error_report_err(err);
        return -1;
    }
    return 0;
}

void panda_reset(void) {
    if (!panda_guest_mutation_allowed()) {
        error_report("panda_reset: guest mutation is forbidden during replay");
        return;
    }
    qemu_system_reset_request(SHUTDOWN_CAUSE_HOST_QMP_SYSTEM_RESET);
}

// void panda_cleanup_record(void){
//     if(rr_in_record()){
//         rr_do_end_record();
//     }
// }

// int panda_finish(void) {
//     return main_aux(0, 0, 0, PANDA_FINISH);
// }

// bool panda_was_aborted(void) {
//   return panda_aborted;
// }

extern const char *qemu_file;

void panda_set_qemu_path(char* filepath) {
    // *copy* filepath into a new buffer, also free & update qemu_file
    if (qemu_file != NULL)
      free((void*)qemu_file);

    qemu_file=strdup(filepath);
}

extern const char *extra_plugin_path;

void panda_set_extra_plugin_path(char* filepath) {
    printf("set plugin path %s\n", filepath);
    extra_plugin_path = strdup(filepath);
}

int panda_init_plugin(char *plugin_name, char **plugin_args, uint32_t num_args) {
    for (uint32_t i=0; i<num_args; i++)
        panda_add_arg(plugin_name, plugin_args[i]);
    char *plugin_path = panda_plugin_path((const char *) plugin_name);
    return panda_load_plugin(plugin_path, plugin_name);
}


// panda_cb is defined in callbacks/cb-defs.h
void panda_register_callback_helper(void *plugin, panda_cb_type type, panda_cb* cb) {
	panda_cb cb_copy;
	memcpy(&cb_copy,cb, sizeof(panda_cb));
	panda_register_callback(plugin, type, cb_copy);
}

bool panda_register_callback_modes_helper(void *plugin, panda_cb_type type,
    panda_cb *cb, uint32_t modes, bool observe_only)
{
    return panda_register_callback_modes(plugin, type, *cb, modes, observe_only);
}

bool panda_register_callback_disabled_helper(void *plugin, panda_cb_type type,
    panda_cb *cb, uint32_t modes, bool observe_only)
{
    return panda_register_callback_disabled(plugin, type, *cb, modes, observe_only);
}

bool panda_enable_callback_modes_helper(void *plugin, panda_cb_type type, panda_cb *cb)
{
    panda_enable_callback(plugin, type, *cb);
    return panda_is_callback_enabled(plugin, type, *cb);
}

void panda_enable_callback_helper(void *plugin, panda_cb_type type, panda_cb* cb) {
	panda_cb cb_copy;
	memcpy(&cb_copy,cb, sizeof(panda_cb));
	panda_enable_callback(plugin, type, cb_copy);
}

void panda_disable_callback_helper(void *plugin, panda_cb_type type, panda_cb* cb) {
	panda_cb cb_copy;
	memcpy(&cb_copy,cb, sizeof(panda_cb));
	panda_disable_callback(plugin, type, cb_copy);
}

bool panda_callback_set_proc_filter_helper(void *plugin, panda_cb_type type, panda_cb *cb,
                                           uint64_t mask)
{
    return panda_callback_set_proc_filter(plugin, type, *cb, mask);
}

//int panda_replay(char *replay_name) -> Now use panda_replay_being(char * replay_name)

// uint64_t rr_get_guest_instr_count_external(void){
// 	return rr_get_guest_instr_count();
// }

// XXX: why do we have these as _external wrappers instead of just using the real fns?
// XXX: b/c funcs called via wrapper are inlined, don't otherwise get exported. Unclear if inlining has any significat perf benefit.
int panda_virtual_memory_read_external(CPUState *env, target_ulong addr, char *buf, int len){
	return panda_virtual_memory_read(env, addr, (uint8_t*) buf, len);
}

int panda_virtual_memory_read_str(CPUState *cpu, target_ulong addr, char *buf, int max){
	/* A page at a time (each read stays in one target page), stopping at the page holding the
	 * NUL: one call where a caller reading a byte at a time made one per byte. */
	int n = 0;
	while (n < max) {
		int l = TARGET_PAGE_SIZE - (addr & ~TARGET_PAGE_MASK);
		if (l > max - n) {
			l = max - n;
		}
		if (panda_virtual_memory_read(cpu, addr, (uint8_t *) buf + n, l) != 0) {
			return -1 - n;
		}
		char *nul = memchr(buf + n, 0, l);
		if (nul) {
			return nul - buf;
		}
		n += l;
		addr += l;
	}
	return max;
}

int panda_virtual_memory_write_external(CPUState *env, target_ulong addr, char *buf, int len){
	return panda_virtual_memory_write(env, addr, (uint8_t*) buf, len);
}

#ifdef CONFIG_SOFTMMU
int panda_physical_memory_read_external(hwaddr addr, uint8_t *buf, int len){
	return panda_physical_memory_read(addr, buf, len);
}

int panda_physical_memory_write_external(hwaddr addr, uint8_t *buf, int len){
	return panda_physical_memory_write(addr,buf,len);
}
#endif

bool panda_in_kernel_external(const CPUState *cpu){
	return panda_in_kernel(cpu);
}

bool panda_in_kernel_mode_external(const CPUState *cpu){
	return panda_in_kernel_mode(cpu);
}

bool panda_in_kernel_code_linux_external(CPUState *cpu){
	return panda_in_kernel_code_linux(cpu);
}

target_ulong panda_current_sp_external(const CPUState *cpu){
	return panda_current_sp(cpu);
}

target_ulong panda_current_ksp_external(CPUState *cpu){
	return panda_current_ksp(cpu);
}

target_ulong panda_current_sp_masked_pagesize_external(const CPUState *cpu, target_ulong mask){
	return (panda_current_sp(cpu) & (~(mask+mask-1)));
}

#ifdef CONFIG_SOFTMMU
target_ulong panda_virt_to_phys_external(CPUState *cpu, target_ulong virt_addr) {
  return panda_virt_to_phys(cpu, virt_addr);
}
#endif

target_ulong panda_get_retval_external(const CPUState *cpu){
	return panda_get_retval(cpu);
}

// MemTxResult PandaPhysicalAddressToRamOffset_external(ram_addr_t* out, hwaddr addr, bool is_write){
//     return PandaPhysicalAddressToRamOffset(out, addr, is_write);
// }
// don't expose to API  because we don't want to add siginfo_t understanding
// set to true if panda_setup_signal_handling is called
void (*panda_external_signal_handler)(int, siginfo_t*,void*);

void panda_setup_signal_handling(void (*f) (int, void*, void *))
{
    struct sigaction act;

    memset(&act, 0, sizeof(act));
    act.sa_sigaction = (void(*)(int,siginfo_t*,void*))f;
    act.sa_flags = SA_SIGINFO;
    sigaction(SIGINT,  &act, NULL);
    sigaction(SIGHUP,  &act, NULL);
    sigaction(SIGTERM, &act, NULL);
    panda_external_signal_handler = (void(*)(int,siginfo_t*,void*)) f;
}

// Taken from Avatar2's Configurable Machine (hw/avatar/configurable_machine.c), as wrapup-rebase
// (6b2103e, 2b5b2db) restored it. memory_region_init_ram registers the RAM for snapshots itself.
// Takes the BQL if the caller (a vCPU callback) doesn't hold it.
int map_memory(char *name, uint64_t size, uint64_t address) {
    if (!panda_guest_mutation_allowed()) {
        return -1;
    }
    Error *err = NULL;
    bool locked = bql_locked();
    MemoryRegion *ram = g_new(MemoryRegion, 1);

    if (!locked) {
        bql_lock();
    }
    memory_region_init_ram(ram, NULL, name, size, &err);
    if (err) {
        error_reportf_err(err, "map_memory %s: ", name);
        g_free(ram);
    } else {
        memory_region_add_subregion(get_system_memory(), address, ram);
    }
    if (!locked) {
        bql_unlock();
    }
    return err ? -1 : 0;
}

/* The running vCPU; first_cpu outside a vCPU thread (current_cpu is NULL in the main loop). */
CPUState* get_cpu(void) {
  return current_cpu ? current_cpu : first_cpu;
}

int panda_cpu_get_index(CPUState *q){
    CPUState *cpu;
    int i = 0;
    CPU_FOREACH(cpu) {
        if (cpu == q){
            return i;
        }
        i++;
    }
    return 0;
}

// Get the length of a GArray list
unsigned long garray_len(GArray *list) {
    if (list == NULL)
        return 0;
    return list->len;
}

// For enabling library mode
// void _panda_set_library_mode(const bool b) {
//   panda_set_library_mode(b);
// }

CPUArchState * panda_cpu_env(CPUState *cpu){
    return cpu_env(cpu);
}
