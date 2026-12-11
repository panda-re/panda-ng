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

/* Set by panda_do_break_exec, consumed by panda_break_exec (callbacks.c). */
extern bool panda_please_break_exec;

/* Set by panda_do_flush_tb while a full flush is requested and has not run yet (callbacks.c). */
extern bool panda_please_flush_tb;

/* The next enabled node after @plist: panda_cb_list_next, inline for the hot dispatchers, which
 * otherwise make an out-of-line call per node per dispatch. */
static inline panda_cb_list *panda_cb_next_enabled(panda_cb_list *plist)
{
    for (panda_cb_list *node = qatomic_read(&plist->next); node != NULL;
         node = qatomic_read(&node->next)) {
        if (node->enabled) {
            return node;
        }
    }
    return NULL;
}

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
