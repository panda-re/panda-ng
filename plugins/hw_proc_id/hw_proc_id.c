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

// A process identifier without OSI, kept for its API: get_id is the engine's
// panda_current_task_id (panda/task-locator.h). That is the registered task locator's
// current task when it has one (linux_task on MIPS: the task's thread_info), else the
// ASID. Nothing runs per block.

#include "panda.h"

bool init_plugin(void *);
void uninit_plugin(void *);
#include "hw_proc_id_int_fns.h"

/* Always true: get_id answers at once (the ASID until a locator knows the task). */
bool id_is_initialized(void) {
  return true;
}

target_ulong get_id(CPUState *cpu) {
  return (target_ulong)panda_current_task_id(cpu);
}

bool init_plugin(void *self) {
  return true;
}

void uninit_plugin(void *self) { }
