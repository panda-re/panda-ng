/* PANDABEGINCOMMENT
 * 
 * Authors:
 *  Andrew Fasano          fasano@mit.edu
 *  Luke Craig             luke.craig@ll.mit.edu
 * 
 * This work is licensed under the terms of the GNU GPL, version 2. 
 * See the COPYING file in the top-level directory. 
 * 
PANDAENDCOMMENT */

// Simple plugin to provide an architecture-agnostic, generic capability
// for uniquely identifying a process withotu OSI.
//
// For non-mips architectures, we simply return the ASID. For MIPS
// we cache the address of the current processes' task_struct and return
// that.

#include "panda.h"

// These need to be extern "C" so that the ABI is compatible with
// QEMU/PANDA, which is written in C
bool init_plugin(void *);
void uninit_plugin(void *);
#include "hw_proc_id_int_fns.h"

#ifdef TARGET_MIPS64
#define KERNEL_STACK_SIZE 8192  // 8KB
uint64_t STACK_MASK = ~(KERNEL_STACK_SIZE - 1);
#else
uint64_t STACK_MASK = (target_ptr_t)-1;
#endif

#if defined(TARGET_MIPS)
target_ulong last_r28 = 0;
bool initialized = false;

/**
 * @brief Cache the last R28 observed while in kernel for MIPS/MIPS64
 *
 * On MIPS/MIPS64 in kernel mode, r28 points to the location of the current
 * task_struct. We need to cache this value for use in usermode.
 */
static inline void check_cache_r28(CPUState *cpu) {
  CPUMIPSState *mips_env = (CPUMIPSState *)panda_cpu_env(cpu);
  target_ulong r28_value = mips_env->active_tc.gpr[28] & STACK_MASK;
  if (panda_in_kernel(cpu) && (r28_value != last_r28)) {
    // XXX: af: While in kernel mode, r28 may be used to contain non-pointer
    // values
    // Make sure we don't cache one of those, so we check if r28 contains
    // a pointer to kernel memory
    if (address_in_kernel_code_linux(r28_value)){
      last_r28 = r28_value;
      initialized = true;
    }
  }
}

void r28_cache(CPUState*, TranslationBlock*);

void r28_cache(CPUState *cpu, TranslationBlock *tb) {
    check_cache_r28(cpu);
}

/*
 * The cache costs a callback at every block (and the per-block dispatch it brings), so it is
 * registered at the first get_id() rather than at load: a plugin that loads this one and never
 * asks (hooks without asid filters, as osi_isf uses it) costs nothing. Until the first kernel
 * block after that, get_id() returns 0, as it did before any kernel block ran.
 */
static void *self_ptr;
static int r28_watching;

static void r28_watch(void) {
  if (__atomic_load_n(&r28_watching, __ATOMIC_ACQUIRE) || !self_ptr) {
    return;
  }
  if (__atomic_exchange_n(&r28_watching, 1, __ATOMIC_ACQ_REL)) {
    return;
  }
  panda_cb pcb = { .start_block_exec = r28_cache };
  /* Observe-only: it reads r28; record/replay refuses mutating callbacks. */
  if (!panda_register_callback_modes(self_ptr, PANDA_CB_START_BLOCK_EXEC, pcb,
          panda_callback_supported_modes(PANDA_CB_START_BLOCK_EXEC), true)) {
    fprintf(stderr, "hw_proc_id: the r28 cache could not be registered\n");
  }
}
#endif


/**
 * @brief Returns true if all prerequisite values to determine hwid cached.
 * 
 * Realistically this is only relevant for MIPS.
 */
bool id_is_initialized(void){
#ifdef TARGET_MIPS
  r28_watch();
  return initialized;
#else
  return true;
#endif
}

/**
 * @brief Returns a hardware-based process ID for the current process.
 * 
 * This is a wrapper around ASID that takes into the oddity that is MIPS.
 * 
 * @param cpu 
 * @return target_ulong
 */
target_ulong get_id(CPUState * cpu) {
#ifdef TARGET_MIPS
  r28_watch();
  if (!id_is_initialized()) {
    // try to initialize before returning
    check_cache_r28(cpu);
  }
  return last_r28;
#else
  return panda_current_asid(cpu);
#endif
}

bool init_plugin(void *self) {
#if defined(TARGET_MIPS)
    self_ptr = self;
#endif
    return true;
}

void uninit_plugin(void *self) { }
