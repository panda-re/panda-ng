/*
 * The task locator's registry (panda/task-locator.h). The key's use is in syscall-pair.c, which
 * takes it when the consumer declares its first ABI.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "qemu/osdep.h"
#include "qemu/atomic.h"
#include "panda/common.h"
#include "panda/task-locator.h"
#include "task-locator-int.h"

static const PandaTaskLocator *task_locator;

int panda_task_locator_register(const PandaTaskLocator *l)
{
    if (!l || l->size < sizeof(*l) || !l->name || l->key.size < sizeof(l->key) ||
        (l->key.form != PANDA_TASK_KEY_NONE && !sc_task_key_valid(&l->key))) {
        return -1;
    }
    return qatomic_cmpxchg(&task_locator, NULL, l) == NULL ? 0 : -1;
}

void panda_task_locator_unregister(const PandaTaskLocator *l)
{
    if (!l || qatomic_read(&task_locator) != l) {
        return;
    }
    sc_task_locator_dropped(l);
    qatomic_set(&task_locator, NULL);
}

const PandaTaskLocator *panda_task_locator_get(void)
{
    return qatomic_read(&task_locator);
}

const char *panda_task_locator_name(void)
{
    const PandaTaskLocator *l = qatomic_read(&task_locator);

    return l ? l->name : NULL;
}

uint64_t panda_task_current(CPUState *cpu)
{
    const PandaTaskLocator *l = qatomic_read(&task_locator);

    return l && l->current_task && cpu ? l->current_task(l->ctx, cpu) : 0;
}

uint64_t panda_current_task_id(CPUState *cpu)
{
    uint64_t task = panda_task_current(cpu);

    return task ? task : (uint64_t)panda_current_asid(cpu);
}
