struct qemu_plugin_tb;
CPUState *panda_cpu_by_index(int index);
/* Drop @index from panda_cpu_by_index's cache (the vCPU is going away). */
void panda_cpu_cache_forget(int index);
CPUState *panda_cpu_in_translate(void);
TranslationBlock *panda_get_tb(struct qemu_plugin_tb *tb);

/* What translated code is instrumented for follows registration, not enable state. Instruction
 * and memory instrumentation follow the registered callbacks: the first registration of a kind
 * flushes; the last unregistration drops only the blocks that carry it
 * (panda_bridge_drop_instrumented). Block instrumentation, entry and end together, is
 * on from the first registration of any block callback for the rest of the run (one flush); its
 * entry and end test a gate inline (a bit of CPUState.plugin_tb_gates) and call out only while a
 * callback of the kind is enabled. */
#define PANDA_BRIDGE_INSN  1
#define PANDA_BRIDGE_BLOCK 2  /* actual entry */
#define PANDA_BRIDGE_END   4  /* normal completion, before outgoing transfer */
unsigned panda_bridge_wants(void);
/* The bridge's translation callback is registered with QEMU only once something needs
 * translation-time work (panda_bridge_tb_trans_sync): until then QEMU translates as without
 * plugins. The bridge hands it over at install. */
void panda_bridge_set_tb_trans(qemu_plugin_id_t id, qemu_plugin_vcpu_tb_trans_cb_t cb);
void panda_bridge_tb_trans_sync(void);
bool panda_bridge_tb_trans_on(int cpu_index);
/* Instrumentation kinds a translated block can carry that can later be turned off. The bridge
 * notes each block's kinds as it translates it (panda_bridge_note_instrumented, from its
 * translation callback); panda_bridge_drop_instrumented gets rid of the blocks that carry any of
 * @kinds (queued exclusive work): it invalidates their pages, or flushes everything when they are
 * most of the cache. Edge coverage is not a kind: its calls test a gate inline, and leftover
 * blocks skip them. */
#define PANDA_INSTR_INSN   1u
#define PANDA_INSTR_MEM    2u
#define PANDA_INSTR_COVBLK 8u
void panda_bridge_note_instrumented(struct qemu_plugin_tb *tb, unsigned kinds);
void panda_bridge_drop_instrumented(unsigned kinds);
/* The block gates: bits of each vCPU's CPUState.plugin_tb_gates. ENTRY (END) is set while an
 * enabled block-entry (block-end) callback can run on the vCPU: one without a process filter, or a
 * filtered one whose filter matches the vCPU's current process. SPLIT is set on every vCPU while
 * any block callback is enabled. */
#define PANDA_BLOCK_GATE_ENTRY 1
#define PANDA_BLOCK_GATE_END   2
#define PANDA_BLOCK_GATE_SPLIT 4
/* The gate bits a TB's entry (@end false) or end callback tests. Usually its kind's own bit. A
 * replay splits a block at a logged mid-block exception into a TB cut to the icount budget and a
 * one-instruction exception TB, and hides the split (panda_block_replay_split): the cut TB's end and
 * the exception TB's entry, both rare, test SPLIT, which doesn't follow the process. */
unsigned panda_block_gate_for(TranslationBlock *tb, bool end);
/* Recompute the gates from the enabled block callbacks and write them to every vCPU
 * (callbacks.c, under its lock; panda_block_gates_sync takes it, for a new vCPU). */
void panda_block_gates_update(void);
/* Recompute @cpu's gates after its process filter mask changed (on @cpu's thread, after the
 * mask store). */
void panda_block_gates_cpu(CPUState *cpu);
void panda_block_gates_sync(void);
/* The qemu_plugin_mem_rw (direction and phases) to register for reads (is_store false) or
 * writes; 0 for none. mmio_after_read needs every load's after event and mmio_before_write every
 * store's before event: whether the access went (or goes) to a device is known per access. */
int panda_memcb_rw(bool is_store);
/* The physical address of @vaddr by a page walk, or -1: for a before-access event, whose page
 * may not be in the TLB yet (the plugin API then has no hwaddr). */
uint64_t panda_bridge_virt_to_phys(CPUState *cpu, uint64_t vaddr);
/* The physical address of @vaddr for a before-access event (@info: its qemu_plugin_meminfo_t), or
 * -1: the softmmu TLB entry the access is about to use (its mmu index and direction), and only on
 * a TLB miss a page walk (as panda_bridge_virt_to_phys). For RAM and I/O alike. With @is_io, also
 * whether the access will go to a device rather than RAM (the TLB entry's TLB_MMIO for that
 * direction; on a miss, the memory region at the address); false when there is no address. */
uint64_t panda_bridge_before_phys(CPUState *cpu, uint32_t info, uint64_t vaddr, bool is_store,
                                  bool *is_io);
/* What the bridge does for one memory event (a load's when is_store is false; before or after
 * the access): PANDA_MEMCB_DISPATCH, a virt_ or phys_mem_* callback for it is enabled (call
 * panda_callbacks_mem_access); PANDA_MEMCB_PHYS, a phys_mem_* one is (find the physical address);
 * PANDA_MEMCB_MMIO, mmio_after_read (after a load) or mmio_before_write (before a store) is (find
 * whether the access goes to a device). 0: nothing to do. */
#define PANDA_MEMCB_DISPATCH 1u
#define PANDA_MEMCB_PHYS 2u
#define PANDA_MEMCB_MMIO 4u
unsigned panda_memcb_needs(bool is_store, bool is_before);
/* Recompute panda_memcb_needs after a memory callback is registered, removed, enabled or disabled. */
void panda_memcb_needs_update(void);
/* Would a device access by the instruction running now be rewound? An instruction that is not the
 * last of its TB may not access a device: io_prepare rewinds the TB (cpu_io_recompile) and runs the
 * instruction again alone. Its before-access events then came twice, the first time for an access
 * that never happened; the bridge drops that first one. */
bool panda_bridge_io_rewinds(CPUState *cpu);
/* TCG entry and normal-completion callbacks. End runs before any outgoing
 * link or dispatcher return, after the block's operations and PC update.
 * Faults, exceptions, prologue exits and start-callback aborts have no end
 * event. No deferred delivery, pending-block state, or pairing guarantee.
 * Legacy before/after names dispatch at these same points. */
void panda_block_start(CPUState *cpu, TranslationBlock *tb);
void panda_block_end(CPUState *cpu, TranslationBlock *tb);
void panda_block_leave_at_start(CPUState *cpu, TranslationBlock *tb); /* noreturn */
/* The bridge is about to instrument a new block on @cpu (panda_tb_pc's state). */
void panda_block_translate_begin(CPUState *cpu);
/* Edge coverage (panda/src/panda_cov.c). While on, the bridge registers a callback per translated
 * block that panda_cov_block accepts (id in *cur, it says which), which does AFL's
 * map[cur ^ prev]++, prev = cur >> 1 for its vCPU. The callback is behind an inline per-vCPU gate
 * that shuts once it finds coverage off: blocks left from before panda_cov_disable record
 * nothing and make no call. */
#define PANDA_COV_MAX_CPUS 256
#define PANDA_COV_MAP_DEFAULT (1u << 16)
typedef struct PandaCov {
    uint8_t *map;
    uint32_t mask;
    bool on;
    uint64_t lo, hi;                        /* the filter: [lo, hi) on the block's address, hi 0: all */
    uint32_t prev[PANDA_COV_MAX_CPUS];      /* per vCPU (index modulo PANDA_COV_MAX_CPUS) */
} PandaCov;
extern PandaCov panda_cov;
bool panda_cov_block(uint32_t *cur);
/* Block-list coverage: instrument this block (its size in *size)? And its exec callback. */
bool panda_cov_blocks_block(uint32_t *size);
void panda_cov_blocks_exec(unsigned int cpu_index, void *udata);
/* Or, without edges, inline ops at the block's start (qemu_plugin_register_vcpu_tb_exec_gen). */
bool panda_cov_blocks_inline(void);
void panda_cov_blocks_gen(void *opaque);
/* Set while the inline path needs to see address space changes (cb-support.c). */
extern bool panda_cov_watch_asid;
void panda_cov_asid_changing(CPUState *cpu);
bool panda_cov_blocks_active(void);   /* = panda_cov_blocks_on, for the bridge */
