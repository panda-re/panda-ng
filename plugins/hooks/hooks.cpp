/* PANDABEGINCOMMENT
 *
 * Authors:
 *  Luke Craig                  luke.craig@ll.mit.edu
 *  Andrew Fasano               andrew.fasano@ll.mit.edu
 *  Nick Gregory                ngregory@nyu.edu
 *
 * This work is licensed under the terms of the GNU GPL, version 2.
 * See the COPYING file in the top-level directory.
 *
PANDAENDCOMMENT */

/*
 * add_hook() on the engine's address hooks (panda/address-hook.h).
 *
 * Each hooked address is a site: one engine hook whose callback (on_hit) walks the hooks added
 * there and filters them in C, by asid (the engine's panda_current_asid), kernel/user mode and
 * process (the engine's process filters: one load of panda_proc_filter_mask, at the first hook
 * with a filter), before calling
 * each one's function and emitting hooks.hit (hooks_events.h). The hooks at an address are an
 * array that writers replace and vCPUs read without a lock: the vCPUs run hooks inside an RCU
 * read-side critical section, so a replaced array and a removed hook are freed by the engine after
 * a grace period (panda_free_rcu). Nothing is allocated on a hit.
 *
 * A site lives while its address has hooks: when the last one goes, its engine hook is removed
 * and the site is freed after a grace period (on_hit may still be running on it). Hooking the
 * address again makes a new site; the engine reuses its own site there, if it has not reclaimed
 * it yet, with no invalidation.
 */

// This needs to be defined before anything is included in order to get
// the PRIx64 macro
#define __STDC_FORMAT_MACROS

#include "panda.h"
#include <cassert>
#include <cerrno>
#include <cinttypes>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <unordered_map>
#include <vector>

// These need to be extern "C" so that the ABI is compatible with
// QEMU/PANDA, which is written in C
extern "C" {
bool init_plugin(void *);
void uninit_plugin(void *);
#include "hooks_int_fns.h"
#include "panda/address-hook.h"
}
#include "hooks_events.h"

// The hooks at one address, as published to the vCPUs. Never changed once published.
struct hook_list {
    uint32_t n;
    bool any_asid;          // a hook filters by asid: on_hit reads the asid
    bool any_mode;          // a hook filters by kernel/user mode
    bool direct;            // one hook, no asid or mode: on_hit's short path while it has no
                            // process mask (set_hook_proc_mask can set one at any time)
    struct hook *h[];       // the plugin's copies: hooks with an asid first, then asid 0 ones
};

// The plugin's copy of a hook, with the process filter it added for the hook's spec (-1: none)
// and its id (add_hook_id; 0 for add_hook). h first: the copy is handed out, and freed, as a
// struct hook *.
struct hook_copy {
    struct hook h;
    int owned_filter;
    int64_t id;
};

struct hook_site {
    uint64_t addr;
    PandaAddressHook *engine;       // NULL while the site has no hooks (writers only)
    hook_list *list;                // NULL when empty; atomic: read by the vCPUs
};

static std::mutex writers;                              // sites, their lists and engine hooks
static std::unordered_map<uint64_t, hook_site *> sites;
static std::unordered_map<int64_t, hook_copy *> by_id;  // add_hook_id's hooks, until freed
static int64_t next_id = 1;
static bool hooking = true;                             // atomic
static panda_event_id hit_event;

// Handle to self
void* self = NULL;

static void on_hit(CPUState *cpu, uint64_t pc, void *opaque);

// A hook's enabled flag: written by its function (on any vCPU) or by whoever kept a pointer to it.
static inline bool hook_enabled(const struct hook *h)
{
    return __atomic_load_n(&h->enabled, __ATOMIC_RELAXED);
}

// A hook's process mask: set_hook_proc_mask writes it while the vCPUs run.
static inline uint64_t hook_proc_mask(const struct hook *h)
{
    return __atomic_load_n(&h->proc_mask, __ATOMIC_RELAXED);
}

static hook_list *list_new(uint32_t n)
{
    hook_list *l = (hook_list *)calloc(1, sizeof(hook_list) + n * sizeof(struct hook *));
    assert(l != NULL);
    l->n = n;
    return l;
}

static void list_finish(hook_list *l)
{
    for (uint32_t i = 0; i < l->n; i++) {
        l->any_asid |= l->h[i]->asid != 0;
        l->any_mode |= l->h[i]->km != MODE_ANY;
    }
    l->direct = l->n == 1 && !l->any_asid && !l->any_mode;
}

// Free the plugin's copy @h after a grace period (a vCPU may still be in its function), and
// remove the process filter it owns. With writers held.
static void hook_free(struct hook *h)
{
    struct hook_copy *c = (struct hook_copy *)h;

    if (c->id > 0) {
        by_id.erase(c->id);
    }
    if (c->owned_filter >= 0) {
        panda_proc_filter_remove(c->owned_filter);
    }
    panda_free_rcu(c);
}

// Publish @l (NULL if empty) as @s's hooks, with writers held. The old array is freed after the
// vCPUs that may be reading it are done. A site has hooks only while it has an engine hook
// (hook_add inserts it first); the engine hook is removed when the last hook goes, and then
// the site itself is dropped from sites and freed after a grace period (@s is not used again
// by the caller, but may still be read by an on_hit that is under way).
static void site_publish(hook_site *s, hook_list *l)
{
    hook_list *old = s->list;

    assert(!l || s->engine);
    __atomic_store_n(&s->list, l, __ATOMIC_RELEASE);
    panda_free_rcu(old);
    if (!l && s->engine) {
        panda_address_hook_remove(s->engine);
        s->engine = NULL;
        sites.erase(s->addr);
        panda_free_rcu(s);
    }
}

// Drop @s's disabled hooks. From on_hit, which saw one: another vCPU may have dropped it already
// (and freed @s after a grace period: its list is then NULL), so this works on the current array,
// not on the one the caller read.
static void site_drop_disabled(hook_site *s)
{
    std::lock_guard<std::mutex> g(writers);
    hook_list *cur = s->list;

    if (!cur) {
        return;
    }
    // A hook function on another vCPU may disable a hook while this runs, without the lock:
    // read each flag once, and keep what that read said.
    std::vector<struct hook *> kept;
    kept.reserve(cur->n);
    for (uint32_t i = 0; i < cur->n; i++) {
        if (hook_enabled(cur->h[i])) {
            kept.push_back(cur->h[i]);
        }
    }
    if (kept.size() == cur->n) {
        return;
    }
    hook_list *l = kept.empty() ? NULL : list_new(kept.size());
    for (uint32_t i = 0, j = 0; i < cur->n; i++) {
        if (j < kept.size() && kept[j] == cur->h[i]) {
            l->h[j++] = cur->h[i];
        } else {
            hook_free(cur->h[i]);
        }
    }
    if (l) {
        list_finish(l);
    }
    site_publish(s, l);
}

// Call @h's function: every hook runs right before the instruction at @pc.
static inline void call_hook(CPUState *cpu, TranslationBlock *tb, uint64_t pc, struct hook *h)
{
    if (h->cb) {
        h->cb(cpu, tb, h);
    }
}

// The engine hook of a site, before the instruction at its address. @pc is the site's address.
static void on_hit(CPUState *cpu, uint64_t pc, void *opaque)
{
    hook_site *s = (hook_site *)opaque;
    hook_list *l = __atomic_load_n(&s->list, __ATOMIC_ACQUIRE);
    TranslationBlock *tb = NULL;
    bool drop = false;

    if (!l || !__atomic_load_n(&hooking, __ATOMIC_RELAXED)) {
        return;
    }
    if (l->direct && hook_proc_mask(l->h[0]) == 0) {
        // One hook without a filter, the common case: no loop, no filter, no flags.
        struct hook *h = l->h[0];
        if (hook_enabled(h)) {
            tb = (TranslationBlock *)panda_address_hook_tb(cpu);
            call_hook(cpu, tb, pc, h);
            if (panda_event_wanted(hit_event)) {
                struct panda_hooks_hit_args a = {sizeof(a), cpu, tb, pc, h};
                panda_event_emit(hit_event, &a);
            }
            if (hook_enabled(h)) {
                return;
            }
        }
        site_drop_disabled(s);
        return;
    }
    target_ulong asid = l->any_asid ? panda_current_asid(cpu) : 0;
    bool in_kernel = l->any_mode ? panda_in_kernel_external(cpu) : false;
    uint64_t procs = 0;
    bool have_procs = false;    // the vCPU's filter mask, read for the first hook with a filter
    for (uint32_t i = 0; i < l->n; i++) {
        struct hook *h = l->h[i];
        if (!hook_enabled(h)) {
            drop = true;                    // disabled since it was added: removed below
            continue;
        }
        if (h->asid != 0 && h->asid != asid) {
            continue;
        }
        if (!(h->km == MODE_ANY || (in_kernel && h->km == MODE_KERNEL_ONLY) ||
              (!in_kernel && h->km == MODE_USER_ONLY))) {
            continue;
        }
        uint64_t mask = hook_proc_mask(h);
        if (mask) {
            if (!have_procs) {
                procs = panda_proc_filter_mask(cpu);
                have_procs = true;
            }
            if (!(mask & procs)) {
                continue;
            }
        }
        if (!tb) {
            tb = (TranslationBlock *)panda_address_hook_tb(cpu);
        }
        call_hook(cpu, tb, pc, h);
        if (panda_event_wanted(hit_event)) {
            struct panda_hooks_hit_args a = {sizeof(a), cpu, tb, pc, h};
            panda_event_emit(hit_event, &a);
        }
        drop |= !hook_enabled(h);               // a hook disabled in its function is removed
    }
    if (drop) {
        site_drop_disabled(s);
    }
}

// Enable and disable callbacks
void enable_hooking() {
    __atomic_store_n(&hooking, true, __ATOMIC_RELAXED);
}

void disable_hooking() {
    __atomic_store_n(&hooking, false, __ATOMIC_RELAXED);
}

// The same hook: every field the caller sets but addr and enabled. km and context count: the same
// function with another mode or context is another hook.
static bool same_hook(const struct hook *a, const struct hook *b)
{
    return a->asid == b->asid && a->km == b->km && a->proc_mask == b->proc_mask &&
           a->context == b->context && a->cb == b->cb;
}

// Add a copy of @h; with @with_id, give it an id and skip the de-duplication. 0 (added, or the
// same hook was there already), the id, or -errno.
static int64_t hook_add(struct hook *h, bool with_id)
{
    int owned = -1;
    if (h->proc != NULL) {
        // A process filter needs a process provider (osi_isf); without one yet the engine keeps
        // the filter pending, and the hook runs once a provider registers. Hooks does not load one.
        owned = panda_proc_filter_add(h->proc);
        if (owned < 0) {
            fprintf(stderr, "hooks: hook at 0x%" PRIx64 " not added: its process filter was "
                    "refused (%s)\n", h->addr, strerror(-owned));
            return owned;
        }
    }
    std::lock_guard<std::mutex> g(writers);
    hook_site *&s = sites[h->addr];
    bool fresh = s == NULL;
    if (fresh) {
        s = (hook_site *)calloc(1, sizeof(*s));
        assert(s != NULL);
        s->addr = h->addr;
    }
    hook_list *cur = s->list;
    uint32_t n = cur ? cur->n : 0, at = n;

    // The same hook at the same address is added once (syscalls2 adds its return hook on every
    // system call). A hook with a spec gets a filter of its own: it is always added.
    for (uint32_t i = 0; !with_id && h->proc == NULL && i < n; i++) {
        if (hook_enabled(cur->h[i]) && same_hook(cur->h[i], h)) {
            return 0;
        }
    }
    if (!s->engine) {
        // The site's first hook: the engine must take the address before the hook is added.
        // The engine names the reason (once); the caller gets it as an errno.
        errno = 0;
        s->engine = panda_address_hook_insert(s->addr, on_hit, s);
        if (!s->engine) {
            int err = errno > 0 ? errno : EINVAL;
            if (fresh) {
                // never had an engine hook: no vCPU can hold it
                free(s);
                sites.erase(h->addr);
            }
            if (owned >= 0) {
                panda_proc_filter_remove(owned);
            }
            return -err;
        }
    }
    struct hook_copy *c = (struct hook_copy *)malloc(sizeof(*c));
    assert(c != NULL);
    c->h = *h;
    c->owned_filter = owned;
    c->id = with_id ? next_id++ : 0;
    if (c->id > 0) {
        by_id[c->id] = c;
    }
    struct hook *copy = &c->h;
    copy->proc = NULL;                  // the caller's spec need not outlive the call
    if (owned >= 0) {
        copy->proc_mask |= 1ull << owned;
    }
    if (copy->asid != 0) {
        // after the other hooks with an asid, before the asid 0 ones
        for (at = 0; at < n && cur->h[at]->asid != 0; at++) {
        }
    }
    hook_list *l = list_new(n + 1);
    for (uint32_t i = 0, j = 0; i <= n; i++) {
        l->h[i] = i == at ? copy : cur->h[j++];
    }
    list_finish(l);
    site_publish(s, l);
    return c->id;
}

int add_hook(struct hook* h) {
    // A disabled hook never runs, and nothing can enable the plugin's copy: there is nothing to
    // add.
    if (h == NULL || !h->enabled) {
        return 0;
    }
    return (int)hook_add(h, false);
}

int64_t add_hook_id(struct hook *h)
{
    if (h == NULL || !h->enabled) {
        return -EINVAL;
    }
    return hook_add(h, true);
}

int remove_hook(int64_t id)
{
    std::lock_guard<std::mutex> g(writers);
    auto it = by_id.find(id);
    if (it == by_id.end()) {
        return -ENOENT;
    }
    struct hook *h = &it->second->h;
    hook_site *s = sites[h->addr];
    hook_list *cur = s->list;
    assert(cur != NULL);
    hook_list *l = cur->n == 1 ? NULL : list_new(cur->n - 1);
    for (uint32_t i = 0, j = 0; i < cur->n; i++) {
        if (cur->h[i] != h) {
            l->h[j++] = cur->h[i];
        }
    }
    if (l) {
        list_finish(l);
    }
    site_publish(s, l);
    hook_free(h);
    return 0;
}

int set_hook_proc_mask(int64_t id, uint64_t proc_mask)
{
    std::lock_guard<std::mutex> g(writers);
    auto it = by_id.find(id);
    if (it == by_id.end()) {
        return -ENOENT;
    }
    __atomic_store_n(&it->second->h.proc_mask, proc_mask, __ATOMIC_RELAXED);
    return 0;
}

bool hook_live(int64_t id)
{
    std::lock_guard<std::mutex> g(writers);
    auto it = by_id.find(id);
    return it != by_id.end() && hook_enabled(&it->second->h);
}

bool init_plugin(void *_self) {
    self = _self;
    panda_enable_precise_pc();
    // Hooks come later, mostly while the guest runs: translate for them from the start, so the
    // first one is not a TB flush.
    panda_address_hooks_prepare();

    panda_event_desc desc;
    memset(&desc, 0, sizeof(desc));
    desc.size = sizeof(desc);
    desc.ns = &PANDA_EVENT_NS;
    desc.name = PANDA_HOOKS_HIT_NAME;
    desc.signature = PANDA_HOOKS_HIT_SIGNATURE;
    desc.args_size = sizeof(struct panda_hooks_hit_args);
    desc.modes = PANDA_MODE_ANALYSIS | PANDA_MODE_FUZZ | PANDA_MODE_RR;     // TCG: not KVM
    desc.capability = 0;
    desc.flags = 0;                                                         // observers only
    hit_event = panda_event_declare(self, &desc);
    if (hit_event == NULL) {
        fprintf(stderr, "hooks: hooks.hit not declared; hooks still run\n");
    }
    return true;
}

void uninit_plugin(void *self) {
    // The vCPUs are paused while a plugin unloads: no hook is running. Remove the engine hooks so
    // translated code no longer calls into this plugin, and leave the frees to the engine.
    disable_hooking();
    std::lock_guard<std::mutex> g(writers);
    std::vector<hook_site *> all;
    for (auto &it : sites) {
        all.push_back(it.second);
    }
    for (hook_site *s : all) {
        if (s->list) {
            for (uint32_t i = 0; i < s->list->n; i++) {
                hook_free(s->list->h[i]);
            }
        }
        site_publish(s, NULL);          // frees every site: each has hooks
    }
    sites.clear();
    hit_event = NULL;
}
