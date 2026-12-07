/*
 * Engine-internal: the task locator (panda/task-locator.h) and its use by system-call pairing.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#ifndef PANDA_TASK_LOCATOR_INT_H
#define PANDA_TASK_LOCATOR_INT_H

#include "panda/task-locator.h"

/* The registered locator, or NULL */
const PandaTaskLocator *panda_task_locator_get(void);
/* syscall-pair.c: whether @d's form and register are this target's (a WORD key needs its
 * resolver) */
bool sc_task_key_valid(const PandaTaskKeyDecl *d);
/* syscall-pair.c: @l goes (vCPUs stopped); pairing that took its key uses the call key */
void sc_task_locator_dropped(const PandaTaskLocator *l);

#endif
