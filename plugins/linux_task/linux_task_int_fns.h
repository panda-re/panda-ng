#pragma once

#include <stdint.h>

// BEGIN_PYPANDA_NEEDS_THIS -- do not delete this comment bc pypanda
// api autogen needs it.  And don't put any compiler directives
// between this and END_PYPANDA_NEEDS_THIS except includes of other
// files in this directory that contain subsections like this one.

/* The kernel text scans linux_task has run (ppc64 and MIPS look for their key in the kernel's
 * text, once per run) */
uint64_t linux_task_scans(void);

// END_PYPANDA_NEEDS_THIS -- do not delete this comment!
