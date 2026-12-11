#include <inttypes.h>
#include <assert.h>
#include <stdlib.h>
#include <inttypes.h>
#include <string.h>
#include <unistd.h>
#include <stdio.h>
#include <qemu-plugin.h>
typedef void* CPUState;
typedef void* Monitor;
typedef void* MachineState;
typedef uint64_t hwaddr;
typedef uint64_t target_ulong;
#include <../panda/callbacks/cb-support.h>
#include <../panda/panda_qemu_plugin_helpers.h>
#include <../qemu/compiler.h>

QEMU_PLUGIN_EXPORT int qemu_plugin_version = QEMU_PLUGIN_VERSION;
QEMU_PLUGIN_EXPORT int (*external_plugin_install)(qemu_plugin_id_t id, const qemu_info_t *info,int argc, char **argv);


static void insn_exec(unsigned int cpu_index, void *udata)
{
    CPUState *cpu = panda_cpu_by_index(cpu_index);
    panda_callbacks_insn_exec(cpu, (uint64_t) udata);
}

// udata is the accessing instruction's pc.
//
// Device (MMIO) accesses get the general memory callbacks too, with the device's physical address,
// as in classic PANDA. They also get the dedicated ones: mmio_after_read after a load from a
// device, mmio_before_write before a store to one. Up to QEMU 11.1.0 qemu_plugin_hwaddr_is_io()
// never reported MMIO; from 11.1.2 (upstream 14375dd) it does. A store has no hwaddr before the
// access: panda_bridge_before_phys says whether it goes to a device, asked while an
// mmio_before_write callback is enabled. The value the mmio callbacks get is a copy: the plugin
// API gives the loaded or stored value but has no way to change it, so a callback that writes
// *val changes nothing the guest or the device sees (classic PANDA used the changed value).
// Ordered as classic PANDA's: mmio_after_read runs before the after-read callbacks (it ran in
// the device read, inside the load), mmio_before_write after the before-write ones (in the device
// write). 16-byte accesses get no mmio callback: the value doesn't fit their uint64_t.
//
// A device access from an instruction that isn't its TB's last doesn't happen as such: QEMU
// rewinds the TB and runs the instruction again alone (panda_bridge_io_rewinds). Its before events
// would come twice, the first time for an access that never happened; those are dropped, which
// takes the bridge's TLB lookup before each such access while a before-access callback is enabled.
static void vcpu_mem(unsigned int cpu_index, qemu_plugin_meminfo_t info,
                     uint64_t vaddr, void *udata){
    bool is_store = qemu_plugin_mem_is_store(info);
    bool is_before = qemu_plugin_mem_is_before(info);
    unsigned needs = panda_memcb_needs(is_store, is_before);
    if (!needs) {
        return;     // no callback for this event enabled
    }
    CPUState *cpu = panda_cpu_by_index(cpu_index);
    uint64_t paddr = (uint64_t) -1;
    bool is_io = false;
    if (!is_before) {
        // After the access its page is in the TLB. Look only for a phys or mmio callback.
        if (needs & (PANDA_MEMCB_PHYS | PANDA_MEMCB_MMIO)) {
            struct qemu_plugin_hwaddr *hwaddr_info = qemu_plugin_get_hwaddr(info, vaddr);
            if (hwaddr_info) {
                paddr = qemu_plugin_hwaddr_phys_addr(hwaddr_info);
                is_io = qemu_plugin_hwaddr_is_io(hwaddr_info);
            }
        }
    } else {
        // Before the access its page may not be in the TLB yet, where the plugin API looks (and
        // complains if it isn't): the TLB entry if there is one, else a page walk; only for an
        // enabled phys or mmio callback, or when a device access would be rewound: from an
        // instruction that isn't its TB's last, a device access doesn't happen; QEMU runs the
        // instruction again alone, and the before events come again then. Report only those.
        bool rewinds = panda_bridge_io_rewinds(cpu);
        bool want_io = rewinds || (needs & PANDA_MEMCB_MMIO);
        if (want_io || (needs & PANDA_MEMCB_PHYS)) {
            paddr = panda_bridge_before_phys(cpu, info, vaddr, is_store, want_io ? &is_io : NULL);
        }
        if (is_io && rewinds) {
            return;
        }
    }
    if (!(needs & PANDA_MEMCB_DISPATCH) && !is_io) {
        return;     // only an mmio callback, and not a device access
    }
    // Before a load there is no value; the size is the access's.
    qemu_plugin_mem_value m = qemu_plugin_mem_get_value(info);
    size_t size;
    void *data;
    uint64_t val;

    switch (m.type){
        case QEMU_PLUGIN_MEM_VALUE_U8:
            size = 1;
            data = &m.data.u8;
            val = m.data.u8;
            break;
        case QEMU_PLUGIN_MEM_VALUE_U16:
            size = 2;
            data = &m.data.u16;
            val = m.data.u16;
            break;
        case QEMU_PLUGIN_MEM_VALUE_U32:
            size = 4;
            data = &m.data.u32;
            val = m.data.u32;
            break;
        case QEMU_PLUGIN_MEM_VALUE_U64:
            size = 8;
            data = &m.data.u64;
            val = m.data.u64;
            break;
        case QEMU_PLUGIN_MEM_VALUE_U128:
            size = 16;
            data = &m.data.u128;
            val = 0;
            is_io = false;
            break;
        default:
            assert(false);
    }
    if (is_io && !is_store && !is_before) {
        panda_callbacks_mmio_after_read(cpu, paddr, vaddr, size, &val);
    }
    if (needs & PANDA_MEMCB_DISPATCH) {
        panda_callbacks_mem_access(cpu, (uint64_t) udata, vaddr, paddr, size, data, is_store, is_before);
    }
    if (is_io && is_store && is_before) {
        panda_callbacks_mmio_before_write(cpu, paddr, vaddr, size, &val);
    }
}


// Edge coverage (panda_cov.c): the block's id is the callback's data. No register sync.
//
// The call is conditional: translated code tests the vCPU's entry of cov_gate inline and calls
// only while it is 0. A call that finds coverage off sets it, so blocks translated while coverage
// was on, and still cached after panda_cov_disable (which drops nothing), branch over the call
// and write nothing to the map. A block translated with coverage on opens every vCPU's gate
// again (panda_cov_enable flushes, so the blocks that record after it are new translations). A
// vCPU that comes later starts with its gate open.
static struct qemu_plugin_scoreboard *cov_gate_sb;
static qemu_plugin_u64 cov_gate;
static int cov_gates_shut;      // some vCPU's gate may be shut

static void cov_exec(unsigned int cpu_index, void *udata)
{
    if (!__atomic_load_n(&panda_cov.on, __ATOMIC_RELAXED)) {
        qemu_plugin_u64_set(cov_gate, cpu_index, 1);
        __atomic_store_n(&cov_gates_shut, 1, __ATOMIC_SEQ_CST);
        if (__atomic_load_n(&panda_cov.on, __ATOMIC_SEQ_CST)) {
            qemu_plugin_u64_set(cov_gate, cpu_index, 0);   // turned on meanwhile
        }
        return;
    }
    uint32_t cur = (uint32_t) (uintptr_t) udata;
    uint32_t *prev = &panda_cov.prev[cpu_index % PANDA_COV_MAX_CPUS];

    panda_cov.map[cur ^ *prev]++;
    *prev = cur >> 1;
}

static void cov_gates_open(void)
{
    if (__atomic_exchange_n(&cov_gates_shut, 0, __ATOMIC_SEQ_CST)) {
        for (int i = 0; i < qemu_plugin_num_vcpus(); i++) {
            qemu_plugin_u64_set(cov_gate, i, 0);
        }
    }
}

// Instrument only the requested event set. Block entry and end are instrumented together, from the
// first registration of any block callback for the rest of the run (panda_bridge_wants); in a run
// that never registers one there is no block helper or gate. Each call is behind its gate (a bit
// of the vCPU's CPUState.plugin_tb_gates, tested inline), so enabling and disabling callbacks needs
// no retranslation. Neither binds a CF_PCREL block to its virtual address: the block stores the
// address it runs at, at its start, for panda_tb_pc in its end callbacks. Register access uses
// RW_REGS because PANDA callbacks expose CPUState.
static void vcpu_tb_trans(struct qemu_plugin_tb *tb, void *userdata)
{
    CPUState *cpu = panda_cpu_in_translate();
    unsigned wants = panda_bridge_wants();

    panda_block_translate_begin(cpu);
    int mem_rw[2] = { panda_memcb_rw(false), panda_memcb_rw(true) };
    size_t n_insns = qemu_plugin_tb_n_insns(tb);
    unsigned kinds = 0;     // what this block carries that can be turned off later

    if ((wants & PANDA_BRIDGE_INSN) || mem_rw[0] || mem_rw[1]) {
        for (size_t i = 0; i < n_insns; i++) {
            struct qemu_plugin_insn *insn = qemu_plugin_tb_get_insn(tb, i);
            uint64_t insn_pc = qemu_plugin_insn_vaddr(insn);
            if ((wants & PANDA_BRIDGE_INSN) && panda_callbacks_insn_translate(cpu, insn_pc)) {
                qemu_plugin_register_vcpu_insn_exec_cb(insn, insn_exec, QEMU_PLUGIN_CB_RW_REGS,
                                                       (void *) insn_pc);
                kinds |= PANDA_INSTR_INSN;
            }
            for (int s = 0; s < 2; s++) {
                if (mem_rw[s]) {
                    qemu_plugin_register_vcpu_mem_cb(insn, vcpu_mem, QEMU_PLUGIN_CB_RW_REGS,
                                                     (enum qemu_plugin_mem_rw) mem_rw[s], (void *) insn_pc);
                    kinds |= PANDA_INSTR_MEM;
                }
            }
        }
    }

    uint32_t cov_cur;
    if (panda_cov.on && panda_cov_block(&cov_cur)) {
        cov_gates_open();
        qemu_plugin_register_vcpu_tb_exec_cond_cb(tb, cov_exec, QEMU_PLUGIN_CB_NO_REGS,
                                                  QEMU_PLUGIN_COND_EQ, cov_gate, 0,
                                                  (void *) (uintptr_t) cov_cur);
    }

    // Block entry and end are not registered here: QEMU's translator emits them
    // (panda_block_gen), ahead of the entry callbacks below. So a start_block_exec callback
    // (e.g. proc_start_linux's program start, where a Python filter learns a new process's
    // name) still runs before them and can change the filter for this block.
    uint32_t cov_size;
    if (panda_cov_blocks_block(&cov_size)) {
        if (panda_cov_blocks_inline()) {
            qemu_plugin_register_vcpu_tb_exec_gen(tb, panda_cov_blocks_gen, (void *) (uintptr_t) cov_size);
        } else {
            qemu_plugin_register_vcpu_tb_exec_cb(tb, panda_cov_blocks_exec, QEMU_PLUGIN_CB_NO_REGS,
                                                 (void *) (uintptr_t) cov_size);
        }
        kinds |= PANDA_INSTR_COVBLK;
    }
    if (kinds) {
        panda_bridge_note_instrumented(tb, kinds);
    }

    panda_callbacks_block_translate(cpu, tb);
}

static void vcpu_exit(unsigned int vcpu_index, void *userdata)
{
    panda_cpu_cache_forget(vcpu_index);
}

static void vcpu_init(unsigned int vcpu_index, void *userdata)
{
    panda_block_gates_sync();
}

QEMU_PLUGIN_EXPORT int qemu_plugin_install(qemu_plugin_id_t id, const qemu_info_t *info,
                        int argc, char **argv)
{
    cov_gate_sb = qemu_plugin_scoreboard_new(sizeof(uint64_t));
    cov_gate = (qemu_plugin_u64) { cov_gate_sb, 0 };
    qemu_plugin_register_vcpu_init_cb(id, vcpu_init, NULL);
    qemu_plugin_register_vcpu_exit_cb(id, vcpu_exit, NULL);
    panda_bridge_set_tb_trans(id, vcpu_tb_trans);
    return 0;
}
