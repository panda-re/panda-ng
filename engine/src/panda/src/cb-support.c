#include <stdint.h>
#include "qemu/osdep.h"
#include "cpu.h"
#include "panda/debug.h"
#include "panda/plugin.h"
#include "callbacks-int.h"
#include "panda/callbacks/cb-support.h"
#include "panda/common.h"

#include "exec/cpu-common.h"
#include "accel/tcg/cpu-loop.h"

// For each callback, use MAKE_CALLBACK or MAKE_REPLAY_ONLY_CALLBACK as defined in
#include "panda/callbacks/cb-macros.h"
#include "panda/panda_qemu_plugin_helpers.h"
#include "panda/callbacks/cb-trampolines.h"
#include "panda/hooks.h"
#include "exec/tb-flush.h"
#include "panda/panda_api.h"
#include "system/replay.h"
#include "system/replay-effect.h"
#include "system/hw_accel.h"

#define PCB(name) panda_callbacks_ ## name

extern int panda_main_walk_depth;
void panda_unload_pending(void);

// TODO: macro names should be include return type - bools |= all cb fns, voids don't

// MAKE_REPLAY_ONLY_CALLBACK(REPLAY_HD_TRANSFER, replay_hd_transfer,
//                     CPUState*, cpu, Hd_transfer_type, type,
//                     uint64_t, src_addr, uint64_t, dest_addr,
//                     size_t, num_bytes)

// MAKE_REPLAY_ONLY_CALLBACK(REPLAY_HANDLE_PACKET, replay_handle_packet,
//                   CPUState*, cpu, uint8_t*, buf,
//                   size_t, size, uint8_t, direction,
//                   uint64_t, buf_addr_rec)

// MAKE_REPLAY_ONLY_CALLBACK(REPLAY_NET_TRANSFER, replay_net_transfer,
//                     CPUState*, cpu, Net_transfer_type, type,
//                     uint64_t, src_addr, uint64_t, dst_addr,
//                     size_t, num_bytes);

// // These are used in exec.c
// MAKE_REPLAY_ONLY_CALLBACK(REPLAY_BEFORE_DMA, replay_before_dma,
//                     CPUState*, cpu, const uint8_t*, buf,
//                     hwaddr, addr, size_t, size,
//                     bool, is_write);

// MAKE_REPLAY_ONLY_CALLBACK(REPLAY_AFTER_DMA, replay_after_dma,
//                     CPUState*, cpu, const uint8_t*, buf,
//                     hwaddr, addr, size_t ,size,
//                     bool, is_write)

MAKE_CALLBACK(void, BEFORE_TCG_CODEGEN, before_tcg_codegen, CPUState*, cpu, TranslationBlock*, tb);

/* Legacy dispatcher symbols retained for native ABI compatibility. Execution
 * events are emitted by the TCG bridge, never from the CPU dispatcher. */
void PCB(before_block_exec)(CPUState *cpu, TranslationBlock *tb) {}
void PCB(after_block_exec)(CPUState *cpu, TranslationBlock *tb, uint8_t exitCode) {}

void PCB(before_block_exec_dispatch)(CPUState *cpu, TranslationBlock *tb) {
    panda_cb_list *plist;
    for (plist = panda_cbs[PANDA_CB_BEFORE_BLOCK_EXEC]; plist != NULL; plist = panda_cb_next_enabled(plist)) {
        if (panda_cb_runs(plist, cpu))
            plist->entry.before_block_exec(plist->context, cpu, tb);
    }
}
void panda_cb_trampoline_before_block_exec(void* context, CPUState *cpu, TranslationBlock *tb) {
    (*(panda_cb*)context).before_block_exec(cpu, tb);
}

void PCB(after_block_exec_dispatch)(CPUState *cpu, TranslationBlock *tb, uint8_t exitCode) {
    panda_cb_list *plist;
    for (plist = panda_cbs[PANDA_CB_AFTER_BLOCK_EXEC]; plist != NULL; plist = panda_cb_next_enabled(plist)) {
        if (panda_cb_runs(plist, cpu))
            plist->entry.after_block_exec(plist->context, cpu, tb, exitCode);
    }
}
void panda_cb_trampoline_after_block_exec(void* context, CPUState *cpu, TranslationBlock *tb, uint8_t exitCode) {
    (*(panda_cb*)context).after_block_exec(cpu, tb, exitCode);
}

// true if any callback wants the block translated again before it runs
bool PCB(before_block_exec_invalidate_opt)(CPUState *cpu, TranslationBlock *tb) {
    panda_cb_list *plist;
    bool invalidate = false;
    for (plist = panda_cbs[PANDA_CB_BEFORE_BLOCK_EXEC_INVALIDATE_OPT]; plist != NULL;
         plist = panda_cb_next_enabled(plist)) {
        if (panda_cb_runs(plist, cpu))
            invalidate |= plist->entry.before_block_exec_invalidate_opt(plist->context, cpu, tb);
    }
    return invalidate;
}

MAKE_CALLBACK(void, BEFORE_BLOCK_TRANSLATE, before_block_translate,
                    CPUState*, cpu, uint64_t, pc);

MAKE_CALLBACK(void, BLOCK_TRANSLATE, block_translate,
                    CPUState*, cpu, struct qemu_plugin_tb*, tb);

MAKE_CALLBACK(void, AFTER_BLOCK_TRANSLATE, after_block_translate,
                    CPUState*, cpu, TranslationBlock*, tb);

MAKE_CALLBACK(void, AFTER_CPU_EXEC_ENTER, after_cpu_exec_enter,
                    CPUState*, cpu);

MAKE_CALLBACK(void, BEFORE_CPU_EXEC_EXIT, before_cpu_exec_exit,
                    CPUState*, cpu, bool, ranBlock);

// Not macroized: the process identifier's state (x86 KPTI) is decided again first, and the walk
// is counted so an unload asked for from a callback waits for it. (A fast restore learns that
// loadvm rewrote RAM from panda_before_loadvm.)
void PCB(after_loadvm)(CPUState *env) {
    panda_cb_list *plist;
    panda_asid_after_loadvm(env ? env : first_cpu);
    panda_main_walk_depth++;
    for (plist = panda_cbs[PANDA_CB_AFTER_LOADVM]; plist != NULL; plist = panda_cb_next_enabled(plist)) {
        if (plist->enabled)
            plist->entry.after_loadvm(plist->context, env);
    }
    if (--panda_main_walk_depth == 0) {
        panda_unload_pending();
    }
}
void panda_cb_trampoline_after_loadvm(void* context, CPUState *env) {
    (*(panda_cb*)context).after_loadvm(env);
}

// These are used in target-i386/translate.c
MAKE_CALLBACK(bool, INSN_TRANSLATE, insn_translate,
                    CPUState*, env, uint64_t, pc);

MAKE_CALLBACK(bool, AFTER_INSN_TRANSLATE, after_insn_translate,
                    CPUState*, env, uint64_t, pc)

//MAKE_CALLBACK(void, START_BLOCK_EXEC, start_block_exec,
//                    CPUState*, env, TranslationBlock*, tb)

// Not macroized: a callback can carry a process filter (panda_callback_set_proc_filter).
void PCB(end_block_exec)(CPUState *env, TranslationBlock *tb) {
    panda_cb_list *plist;
    for (plist = panda_cbs[PANDA_CB_END_BLOCK_EXEC]; plist != NULL; plist = panda_cb_next_enabled(plist)) {
        if (panda_cb_runs(plist, env))
            plist->entry.end_block_exec(plist->context, env, tb);
    }
}
void panda_cb_trampoline_end_block_exec(void* context, CPUState *env, TranslationBlock *tb) {
    (*(panda_cb*)context).end_block_exec(env, tb);
}

// Non-macroized version for SBE - if panda_please_retranslate is set, we'll break
void PCB(start_block_exec)(CPUState *cpu, TranslationBlock *tb) {
    panda_cb_list *plist;
    for (plist = panda_cbs[PANDA_CB_START_BLOCK_EXEC]; plist != NULL; plist = panda_cb_next_enabled(plist)) {
        if (panda_cb_runs(plist, cpu))
            plist->entry.start_block_exec(plist->context, cpu, tb);
    }

    if (panda_break_exec()) {
        panda_block_leave_at_start(cpu, tb); // noreturn (cpu_loop_exit_noexc, the icount budget given back) - lonjmps back to translation logic. Allows you to change pc in an SBE and go
                                  // there immediately. It's like before_block_exec_invalidate_opt, but fast
    }
}
void panda_cb_trampoline_start_block_exec(void* context, CPUState *cpu, TranslationBlock *tb) {\
    (*(panda_cb*)context).start_block_exec(cpu, tb);
}

// these aren't used
MAKE_CALLBACK(void, HD_READ, hd_read, CPUState*, env);
MAKE_CALLBACK(void, HD_WRITE, hd_write, CPUState*, env);

MAKE_CALLBACK(int, MONITOR, monitor, Monitor*, mon, const char*, cmd);
MAKE_CALLBACK(bool, QMP, qmp, char*, cmd, char*, args, char **, result);

#ifdef TARGET_LATER
// Helper - get a physical address
static inline hwaddr get_paddr(CPUState *cpu, uint64_t addr, void *ram_ptr) {
    if (!ram_ptr) {
        return panda_virt_to_phys(cpu, addr);
    }

    ram_addr_t offset = 0;
    RAMBlock *block = qemu_ram_block_from_host(ram_ptr, false, &offset);
    if (!block) {
        return panda_virt_to_phys(cpu, addr);
    } else {
        if (block->mr) {
          return block->mr->addr + offset;
        } else {
          return -1;
        }
    }
}
#endif

// From the TCG plugin bridge, before each instruction insn_translate asked for. Its trampoline
// is above, so this isn't a MAKE_CALLBACK; the return value has no meaning to the engine.
int PCB(insn_exec)(CPUState *env, uint64_t pc) {
    panda_cb_list *plist;
    for (plist = panda_cbs[PANDA_CB_INSN_EXEC]; plist != NULL; plist = panda_cb_next_enabled(plist)) {
        if (panda_cb_runs(plist, env)) plist->entry.insn_exec(plist->context, env, pc);
    }
    return 0;
}

// From the TCG plugin bridge (contrib/plugins/panda_plugin_interface.c). paddr is -1 when QEMU
// has no physical address for the access; buf is the value stored or loaded (none before a load).
void PCB(mem_access)(CPUState *env, uint64_t pc, uint64_t addr, uint64_t paddr,
                     size_t size, uint8_t *buf, bool is_store, bool is_before) {
    panda_cb_list *plist;
    if (is_before && is_store) {
        for (plist = panda_cbs[PANDA_CB_VIRT_MEM_BEFORE_WRITE]; plist != NULL; plist = panda_cb_next_enabled(plist)) {
            if (panda_cb_runs(plist, env)) plist->entry.virt_mem_before_write(plist->context, env, pc, addr, size, buf);
        }
        if (paddr == -1) return;
        for (plist = panda_cbs[PANDA_CB_PHYS_MEM_BEFORE_WRITE]; plist != NULL; plist = panda_cb_next_enabled(plist)) {
            if (panda_cb_runs(plist, env)) plist->entry.phys_mem_before_write(plist->context, env, pc, paddr, size, buf);
        }
    } else if (is_before) {
        for (plist = panda_cbs[PANDA_CB_VIRT_MEM_BEFORE_READ]; plist != NULL; plist = panda_cb_next_enabled(plist)) {
            if (panda_cb_runs(plist, env)) plist->entry.virt_mem_before_read(plist->context, env, pc, addr, size);
        }
        if (paddr == -1) return;
        for (plist = panda_cbs[PANDA_CB_PHYS_MEM_BEFORE_READ]; plist != NULL; plist = panda_cb_next_enabled(plist)) {
            if (panda_cb_runs(plist, env)) plist->entry.phys_mem_before_read(plist->context, env, pc, paddr, size);
        }
    } else if (is_store) {
        for (plist = panda_cbs[PANDA_CB_VIRT_MEM_AFTER_WRITE]; plist != NULL; plist = panda_cb_next_enabled(plist)) {
            if (panda_cb_runs(plist, env)) plist->entry.virt_mem_after_write(plist->context, env, pc, addr, size, buf);
        }
        if (paddr == -1) return;
        for (plist = panda_cbs[PANDA_CB_PHYS_MEM_AFTER_WRITE]; plist != NULL; plist = panda_cb_next_enabled(plist)) {
            if (panda_cb_runs(plist, env)) plist->entry.phys_mem_after_write(plist->context, env, pc, paddr, size, buf);
        }
    } else {
        for (plist = panda_cbs[PANDA_CB_VIRT_MEM_AFTER_READ]; plist != NULL; plist = panda_cb_next_enabled(plist)) {
            if (panda_cb_runs(plist, env)) plist->entry.virt_mem_after_read(plist->context, env, pc, addr, size, buf);
        }
        if (paddr == -1) return;
        for (plist = panda_cbs[PANDA_CB_PHYS_MEM_AFTER_READ]; plist != NULL; plist = panda_cb_next_enabled(plist)) {
            if (panda_cb_runs(plist, env)) plist->entry.phys_mem_after_read(plist->context, env, pc, paddr, size, buf);
        }
    }
}

// These are used in cputlb.c
MAKE_CALLBACK(void, MMIO_AFTER_READ, mmio_after_read,
                    CPUState*, env, uint64_t, physaddr,
                    uint64_t, vaddr, size_t, size,
                    uint64_t*, val);

MAKE_CALLBACK(void, MMIO_BEFORE_WRITE, mmio_before_write,
                    CPUState*, env, uint64_t, physaddr,
                    uint64_t, vaddr, size_t, size,
                    uint64_t*, val);

// vl.c
MAKE_CALLBACK(void, AFTER_MACHINE_INIT, after_machine_init,
                    CPUState*, env);

MAKE_CALLBACK(void, DURING_MACHINE_INIT, during_machine_init,
                    MachineState*, machine);

// Returns true if any registered&enabled callback returns non-zero.
// If so, we'll silence the memory write error.
MAKE_CALLBACK(bool, UNASSIGNED_IO_WRITE, unassigned_io_write,
                    CPUState*, env, uint64_t, pc,
                    hwaddr, addr, size_t, size,
                   uint64_t, val);

// Returns true if any registered&enabled callback returns non-zero,
// if so, we'll silence the invalid memory read error and return
// the value provided by the last callback in `val`
// Note if multiple callbacks run they can each mutate val
MAKE_CALLBACK(bool, UNASSIGNED_IO_READ, unassigned_io_read,
                    CPUState*, env, uint64_t, pc,
                    hwaddr, addr, size_t, size,
                   uint64_t*, val);

MAKE_CALLBACK(void, TOP_LOOP, top_loop,
                    CPUState*, cpu);

// Returns true if any registered + enabled callback returns nonzero.
// If so, it doesn't let the asid change
MAKE_CALLBACK(bool, ASID_CHANGED, asid_changed,
                    CPUState*, env, uint64_t, old_asid,
                    uint64_t, new_asid);

static inline uint64_t asid_reg_get(const void *reg, unsigned size)
{
    return size == 8 ? *(const uint64_t *)reg : *(const uint32_t *)reg;
}

static inline void asid_reg_set(void *reg, unsigned size, uint64_t val)
{
    if (size == 8) {
        *(uint64_t *)reg = val;
    } else {
        *(uint32_t *)reg = val;
    }
}

// A write of @val to a register that panda_current_asid reads. asid_changed gets process
// identifiers, so the identifier after the write is found by making it and undoing it; a write
// that leaves the identifier alone (a TTBR1 or ASID-only write, KPTI's CR3 toggle) fires nothing.
bool panda_asid_reg_write(CPUState *cpu, void *reg, unsigned size, uint64_t val) {
    uint64_t old = asid_reg_get(reg, size);
    bool cov = qatomic_read(&panda_cov_watch_asid);
    /* block coverage keeps the identifier of a vCPU's context: it also changes when the note
     * below learns how to read it (x86 KPTI), with no change of process */
    uint64_t noted_id = cov ? panda_current_asid(cpu) : 0;
    panda_asid_note_write(cpu, old, val);
    bool cbs = panda_cbs[PANDA_CB_ASID_CHANGED] != NULL;
    if (likely(!cbs && !cov)) {
        panda_asid_written(cpu, val);
        return false;
    }
    uint64_t old_id = panda_current_asid(cpu), new_id;
    if (!panda_asid_write_id(cpu, val, &new_id)) {
        asid_reg_set(reg, size, val);
        new_id = panda_current_asid(cpu);
        asid_reg_set(reg, size, old);
    }
    if (cov && (old_id != new_id || noted_id != old_id)) {
        panda_cov_asid_changing(cpu);   /* block coverage's buffer: the blocks so far are old_id's */
    }
    bool veto = old_id != new_id && cbs && panda_callbacks_asid_changed(cpu, old_id, new_id);
    if (!veto) {
        panda_asid_written(cpu, val);
    }
    return veto;
}


static bool guest_hypercall_run(CPUState *env, bool observers)
{
    bool any_true = false;
    for (panda_cb_list *plist = panda_cbs[PANDA_CB_GUEST_HYPERCALL];
         plist != NULL; plist = panda_cb_next_enabled(plist)) {
        if (plist->enabled && panda_callback_observe_only(plist) == observers) {
            bool result = plist->entry.guest_hypercall(plist->context, env);
            any_true |= !observers && result;
        }
    }
    return any_true;
}

MAKE_CALLBACK(void, AFTER_GUEST_HYPERCALL, after_guest_hypercall,
                    CPUState*, env, panda_hypercall_info*, hc)

MAKE_CALLBACK(void, PROC_FILTER_CHANGED, proc_filter_changed,
                    CPUState*, env, uint64_t, old_mask, uint64_t, new_mask)

/*
 * The hypercall in progress on this vCPU thread, from panda_guest_hypercall_begin() to its
 * answer. observed: the observe-only guest_hypercall callbacks have run for it. active: an
 * after_guest_hypercall callback wants its answer.
 */
static __thread struct {
    bool observed;
    bool active;
    uint64_t nr;
    uint64_t args[6];
} guest_hypercall_now;

void panda_guest_hypercall_begin(CPUState *cpu, uint64_t nr, const uint64_t args[6])
{
    guest_hypercall_now.observed = false;
    guest_hypercall_now.active = false;
    if (panda_cbs[PANDA_CB_GUEST_HYPERCALL] == NULL &&
        panda_cbs[PANDA_CB_AFTER_GUEST_HYPERCALL] == NULL) {
        return;
    }
    /* Callbacks read and write env: under KVM pull it in, and leave the vCPU marked dirty so the
     * next entry pushes it back. Nothing to do under TCG. */
    cpu_synchronize_state(cpu);
    if (panda_cbs[PANDA_CB_GUEST_HYPERCALL] != NULL) {
        /* every hypercall, the embedder's too, as the guest made it */
        guest_hypercall_run(cpu, true);
        guest_hypercall_now.observed = true;
    }
    if (panda_cbs[PANDA_CB_AFTER_GUEST_HYPERCALL] != NULL) {
        guest_hypercall_now.active = true;
        guest_hypercall_now.nr = nr;
        memcpy(guest_hypercall_now.args, args, sizeof(guest_hypercall_now.args));
        if (replay_mode != REPLAY_MODE_NONE) {
            replay_guest_write_keep(true);  /* the answer's logged writes, for the observer */
        }
    }
}

static void guest_hypercall_finish(CPUState *cpu, panda_hypercall_answerer answerer,
                                   uint64_t ret)
{
    if (!guest_hypercall_now.active) {
        return;
    }
    guest_hypercall_now.active = false;

    panda_hypercall_info hc = {
        .nr = guest_hypercall_now.nr,
        .answerer = answerer,
        .handled = answerer != PANDA_HYPERCALL_UNANSWERED,
        .ret = ret,
        .writes_known = replay_mode != REPLAY_MODE_NONE,
    };
    memcpy(hc.args, guest_hypercall_now.args, sizeof(hc.args));
    unsigned n = hc.writes_known ? replay_guest_write_last_count() : 0;
    g_autofree panda_hypercall_write *writes = n ? g_new0(panda_hypercall_write, n) : NULL;
    for (unsigned i = 0; i < n; i++) {
        panda_hypercall_write *w = &writes[i];
        replay_guest_write_last_op(i, &w->kind, &w->result, &w->reg, &w->addr, &w->len,
                                   &w->data);
    }
    hc.nwrites = n;
    hc.writes = writes;
    panda_callbacks_after_guest_hypercall(cpu, &hc);
    if (hc.writes_known) {
        replay_guest_write_keep(false);
    }
}

void panda_guest_hypercall_embedder_done(CPUState *cpu, uint64_t ret)
{
    guest_hypercall_finish(cpu, PANDA_HYPERCALL_EMBEDDER, ret);
}

static bool guest_hypercall_enabled(panda_cb_type type)
{
    panda_cb_list *plist = qatomic_read(&panda_cbs[type]);

    return plist != NULL && (plist->enabled || panda_cb_next_enabled(plist) != NULL);
}

bool panda_guest_hypercall_callbacks_enabled(void)
{
    return guest_hypercall_enabled(PANDA_CB_GUEST_HYPERCALL) ||
           guest_hypercall_enabled(PANDA_CB_AFTER_GUEST_HYPERCALL);
}

/*
 * Reached when the embedding API declined the hypercall. Observers ran first, at
 * panda_guest_hypercall_begin(), and saw it as the guest made it. Record/replay: recording
 * then logs the mutators' answer as one hypercall event, and replay applies that answer
 * without running them (replay-effect.h).
 */
bool panda_callbacks_guest_hypercall(CPUState *env, uint64_t *ret)
{
    uint64_t logged;
    bool handled;

    if (!guest_hypercall_now.observed) {
        guest_hypercall_run(env, true);
    }
    guest_hypercall_now.observed = false;
    if (replay_mode == REPLAY_MODE_NONE) {
        handled = guest_hypercall_run(env, false);
    } else if (replay_mode == REPLAY_MODE_PLAY) {
        handled = replay_guest_write_replay(env, REPLAY_GUEST_SITE_HYPERCALL, &logged);
    } else if (!replay_guest_write_begin(env, REPLAY_GUEST_SITE_HYPERCALL)) {
        handled = guest_hypercall_run(env, false);
    } else {
        handled = guest_hypercall_run(env, false);
        replay_guest_write_end(env, handled, 0);
    }
    if (handled) {
        *ret = panda_get_retval(env);   /* the plugin set it, or replay repeated its writes */
    }
    guest_hypercall_finish(env, handled ? PANDA_HYPERCALL_PLUGIN : PANDA_HYPERCALL_UNANSWERED,
                           handled ? *ret : 0);
    return handled;
}

bool panda_cb_trampoline_guest_hypercall(void* context, CPUState *env)
{
    return (*(panda_cb*)context).guest_hypercall(env);
}

MAKE_CALLBACK(void, CPU_RESTORE_STATE, cpu_restore_state,
                    CPUState*, env, TranslationBlock*, tb);

// MAKE_REPLAY_ONLY_CALLBACK(REPLAY_SERIAL_RECEIVE, replay_serial_receive,
//                     CPUState*, env, uint64_t, fifo_addr,
//                     uint8_t, value);

// MAKE_REPLAY_ONLY_CALLBACK(REPLAY_SERIAL_READ, replay_serial_read,
//                     CPUState*, env, uint64_t, fifo_addr,
//                     uint32_t, port_addr, uint8_t, value);

// MAKE_REPLAY_ONLY_CALLBACK(REPLAY_SERIAL_SEND, replay_serial_send,
//                     CPUState*, env, uint64_t, fifo_addr,
//                     uint8_t, value);

// MAKE_REPLAY_ONLY_CALLBACK(REPLAY_SERIAL_WRITE, replay_serial_write,
//                     CPUState*, env, uint64_t, fifo_addr,
//                     uint32_t, port_addr, uint8_t, value);

// Main-thread walks (main_loop_wait, after_loadvm, pre_shutdown) count their depth: a plugin unload
// requested inside one (pandare2 runs its queued work, panda_unload_plugins included, from its
// main_loop_wait callback) is deferred to a bottom half, so it neither dlcloses code the walk returns
// into nor drops the BQL (pausing the vCPUs) while the walk stands on an entry (callbacks.c). It
// runs when the outermost walk ends (panda_unload_pending), else from a bottom half.

void PCB(main_loop_wait)(void) {
    panda_cb_list *plist;
    panda_main_walk_depth++;
    for (plist = panda_cbs[PANDA_CB_MAIN_LOOP_WAIT]; plist != NULL; plist = panda_cb_next_enabled(plist)) {
        if (plist->enabled)
            plist->entry.main_loop_wait(plist->context);
    }
    if (--panda_main_walk_depth == 0) {
        panda_unload_pending();
    }
}
void panda_cb_trampoline_main_loop_wait(void* context) {
    (*(panda_cb*)context).main_loop_wait();
}

void PCB(pre_shutdown)(void) {
    panda_cb_list *plist;
    panda_main_walk_depth++;
    for (plist = panda_cbs[PANDA_CB_PRE_SHUTDOWN]; plist != NULL; plist = panda_cb_next_enabled(plist)) {
        if (plist->enabled)
            plist->entry.pre_shutdown(plist->context);
    }
    if (--panda_main_walk_depth == 0) {
        panda_unload_pending();
    }
}
void panda_cb_trampoline_pre_shutdown(void* context) {
    (*(panda_cb*)context).pre_shutdown();
}


// Non-standard callbacks below here

extern bool panda_plugin_to_unload;
extern int nb_panda_plugins;
extern panda_plugin panda_plugins[MAX_PANDA_PLUGINS];

// Plugin unloads requested from a callback no longer happen here, on the vCPU: they need every
// vCPU out of the plugin's code (callbacks.c, panda_unload_later).
void PCB(before_find_fast)(void) {
    if (panda_flush_tb()) {
        queue_tb_flush(current_cpu);
        cpu_loop_exit(current_cpu);
    }
}

bool panda_cb_trampoline_before_block_exec_invalidate_opt(void* context, CPUState *env, TranslationBlock *tb) {
    return (*(panda_cb*)context).before_block_exec_invalidate_opt(env, tb);
}

bool PCB(after_find_fast)(CPUState *cpu, TranslationBlock *tb,
                          bool bb_invalidate_done, bool *invalidate) {
    panda_cb_list *plist;
    if (!bb_invalidate_done) {
        for (plist = panda_cbs[PANDA_CB_BEFORE_BLOCK_EXEC_INVALIDATE_OPT];
             plist != NULL; plist = panda_cb_next_enabled(plist)) {
            if (plist->enabled)
              *invalidate |=
                  plist->entry.before_block_exec_invalidate_opt(plist->context, cpu, tb);
        }
        return true;
    }
    return false;
}

int32_t panda_cb_trampoline_before_handle_exception(void* context, CPUState *cpu, int32_t exception_index) {
    return (*(panda_cb*)context).before_handle_exception(cpu, exception_index);
}
    
int panda_cb_trampoline_insn_exec(void* context, CPUState *env, uint64_t pc) {
    return (*(panda_cb*)context).insn_exec(env, pc);
}
    
int panda_cb_trampoline_after_insn_exec(void* context, CPUState *env, uint64_t pc) {
    return (*(panda_cb*)context).after_insn_exec(env, pc);
}

// this callback allows us to swallow exceptions
//
// first callback that returns an exception index that *differs* from
// the one passed as an arg wins. That is, that is what we return as
// the new exception index, which will replace cpu->exception_index
//
// Note: We still run all of the callbacks, but only one of them can
// change the current cpu exception.  Sorry.

int32_t PCB(before_handle_exception)(CPUState *cpu, int32_t exception_index) {
    panda_cb_list *plist;
    bool got_new_exception = false;
    int32_t new_exception;

    for (plist = panda_cbs[PANDA_CB_BEFORE_HANDLE_EXCEPTION]; plist != NULL;
         plist = panda_cb_next_enabled(plist)) {
        if (plist->enabled) {
            bool observer = panda_callback_observe_only(plist);
            int32_t new_e = plist->entry.before_handle_exception(plist->context, cpu, exception_index);
            if (!observer &&
                !got_new_exception && new_e != exception_index) {
                got_new_exception = true;
                new_exception = new_e;
            }
        }
    }

    if (got_new_exception)
        return new_exception;

    return exception_index;
}

int32_t panda_cb_trampoline_before_handle_interrupt(void* context, CPUState *cpu, int32_t interrupt_request) {
    return (*(panda_cb*)context).before_handle_interrupt(cpu, interrupt_request);
}

int32_t PCB(before_handle_interrupt)(CPUState *cpu, int32_t interrupt_request) {
    panda_cb_list *plist;
    bool got_new_interrupt = false;
    int32_t new_interrupt;

    for (plist = panda_cbs[PANDA_CB_BEFORE_HANDLE_INTERRUPT]; plist != NULL;
         plist = panda_cb_next_enabled(plist)) {
        if (plist->enabled) {
            bool observer = panda_callback_observe_only(plist);
            int32_t new_i = plist->entry.before_handle_interrupt(plist->context, cpu, interrupt_request);
            if (!observer &&
                !got_new_interrupt && new_i != interrupt_request) {
                got_new_interrupt = true;
                new_interrupt = new_i;
            }
        }
    }

    if (got_new_interrupt)
        return new_interrupt;

    return interrupt_request;
}

#define MEM_CB_TRAMPOLINES(mode) \
    void panda_cb_trampoline_ ## mode ## _mem_before_read(void* context, CPUState *env, uint64_t pc, uint64_t addr, size_t size) { \
        (*(panda_cb*)context) . mode ## _mem_before_read(env, pc, addr, size); \
    } \
    void panda_cb_trampoline_ ## mode ## _mem_after_read(void* context, CPUState *env, uint64_t pc, uint64_t addr, size_t size, uint8_t *buf) { \
        (*(panda_cb*)context) . mode ## _mem_after_read(env, pc, addr, size, buf); \
    } \
    void panda_cb_trampoline_ ## mode ## _mem_before_write(void* context, CPUState *env, uint64_t pc, uint64_t addr, size_t size, uint8_t *buf) { \
        (*(panda_cb*)context) . mode ## _mem_before_write(env, pc, addr, size, buf);\
    } \
    void panda_cb_trampoline_ ## mode ## _mem_after_write(void* context, CPUState *env, uint64_t pc, uint64_t addr, size_t size, uint8_t *buf) { \
        (*(panda_cb*)context) . mode ## _mem_after_write(env, pc, addr, size, buf); \
    }

MEM_CB_TRAMPOLINES(virt)
MEM_CB_TRAMPOLINES(phys)

#ifdef CONFIG_LATER
// These are used in softmmu_template.h. They are distinct from MAKE_CALLBACK's standard form.
// ram_ptr is a possible pointer into host memory from the TLB code. Can be NULL.
void PCB(mem_before_read)(CPUState *env, uint64_t pc, uint64_t addr,
                          size_t data_size, void *ram_ptr) {
    panda_cb_list *plist;
    for(plist = panda_cbs[PANDA_CB_VIRT_MEM_BEFORE_READ]; plist != NULL;
        plist = panda_cb_next_enabled(plist)) {
        if (plist->enabled) plist->entry.virt_mem_before_read(plist->context, env, panda_current_pc(env), addr,
                                                              data_size);
    }
    if (panda_cbs[PANDA_CB_PHYS_MEM_BEFORE_READ]) {
        hwaddr paddr = get_paddr(env, addr, ram_ptr);
        if (paddr == -1) return;
        for(plist = panda_cbs[PANDA_CB_PHYS_MEM_BEFORE_READ]; plist != NULL;
            plist = panda_cb_next_enabled(plist)) {
            if (plist->enabled) plist->entry.phys_mem_before_read(plist->context, env, panda_current_pc(env),
                                                                  paddr, data_size);
        }
    }
}


void PCB(mem_after_read)(CPUState *env, uint64_t pc, uint64_t addr,
                         size_t data_size, uint64_t result, void *ram_ptr) {
    panda_cb_list *plist;
    for(plist = panda_cbs[PANDA_CB_VIRT_MEM_AFTER_READ]; plist != NULL;
        plist = panda_cb_next_enabled(plist)) {
        /* mstamat: Passing &result as the last cb arg doesn't make much sense. */
        if (plist->enabled) plist->entry.virt_mem_after_read(plist->context, env, panda_current_pc(env), addr,
                                         data_size, (uint8_t *)&result);
    }
    if (panda_cbs[PANDA_CB_PHYS_MEM_AFTER_READ]) {
        hwaddr paddr = get_paddr(env, addr, ram_ptr);
        if (paddr == -1) return;
        for(plist = panda_cbs[PANDA_CB_PHYS_MEM_AFTER_READ]; plist != NULL;
            plist = panda_cb_next_enabled(plist)) {
            /* mstamat: Passing &result as the last cb arg doesn't make much sense. */
            if (plist->enabled) plist->entry.phys_mem_after_read(plist->context, env, panda_current_pc(env), paddr,
                                             data_size, (uint8_t *)&result);
        }
    }
}


void PCB(mem_before_write)(CPUState *env, uint64_t pc, uint64_t addr,
                           size_t data_size, uint64_t val, void *ram_ptr) {
    panda_cb_list *plist;
    for(plist = panda_cbs[PANDA_CB_VIRT_MEM_BEFORE_WRITE]; plist != NULL;
        plist = panda_cb_next_enabled(plist)) {
        /* mstamat: Passing &val as the last arg doesn't make much sense. */
        if (plist->enabled) plist->entry.virt_mem_before_write(plist->context, env, panda_current_pc(env), addr,
                                           data_size, (uint8_t *)&val);
    }
    if (panda_cbs[PANDA_CB_PHYS_MEM_BEFORE_WRITE]) {
        hwaddr paddr = get_paddr(env, addr, ram_ptr);
        if (paddr == -1) return;
        for(plist = panda_cbs[PANDA_CB_PHYS_MEM_BEFORE_WRITE]; plist != NULL;
            plist = panda_cb_next_enabled(plist)) {
            /* mstamat: Passing &val as the last cb arg doesn't make much sense. */
            if (plist->enabled) plist->entry.phys_mem_before_write(plist->context, env, panda_current_pc(env), paddr,
                                               data_size, (uint8_t *)&val);
        }
    }
}


void PCB(mem_after_write)(CPUState *env, uint64_t pc, uint64_t addr,
                          size_t data_size, uint64_t val, void *ram_ptr) {
    panda_cb_list *plist;
    for (plist = panda_cbs[PANDA_CB_VIRT_MEM_AFTER_WRITE]; plist != NULL;
         plist = panda_cb_next_enabled(plist)) {
        /* mstamat: Passing &val as the last cb arg doesn't make much sense. */
        if (plist->enabled) plist->entry.virt_mem_after_write(plist->context, env, panda_current_pc(env), addr,
                                          data_size, (uint8_t *)&val);
    }
    if (panda_cbs[PANDA_CB_PHYS_MEM_AFTER_WRITE]) {
        hwaddr paddr = get_paddr(env, addr, ram_ptr);
        if (paddr == -1) return;
        for (plist = panda_cbs[PANDA_CB_PHYS_MEM_AFTER_WRITE]; plist != NULL;
             plist = panda_cb_next_enabled(plist)) {
            /* mstamat: Passing &val as the last cb arg doesn't make much sense. */
            if (plist->enabled) plist->entry.phys_mem_after_write(plist->context, env, panda_current_pc(env), paddr,
                                              data_size, (uint8_t *)&val);
        }
    }
}
#endif
