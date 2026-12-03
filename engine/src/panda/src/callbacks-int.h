/* Engine-internal: the callback list's private node, shared by callbacks.c (registration) and
 * cb-support.c (dispatch). Not installed. */
#ifndef PANDA_CALLBACKS_INT_H
#define PANDA_CALLBACKS_INT_H

#include "panda/plugin.h"
#include "panda/panda_api.h"

/* Keep the public callback-list layout unchanged for native/Rust plugins. */
typedef struct PandaCallbackEntry {
    panda_cb_list cb;
    uint32_t modes;
    bool observe_only;
    /* Process filter ids (bit id, panda_proc_filter_add); 0 for every process. Written under
     * the callback lock, read by the dispatchers with a relaxed load. */
    uint64_t proc_mask;
} PandaCallbackEntry;

/* Whether @plist runs on @cpu: enabled, and either unfiltered or one of its process filters
 * matches @cpu's current process. An unfiltered callback costs a load from its own node. */
static inline bool panda_cb_runs(panda_cb_list *plist, CPUState *cpu)
{
    if (!plist->enabled) {
        return false;
    }
    uint64_t mask = qatomic_read(&((PandaCallbackEntry *)plist)->proc_mask);
    return likely(!mask) || (mask & panda_proc_filter_mask(cpu));
}

#endif
