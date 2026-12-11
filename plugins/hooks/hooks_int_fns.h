#ifndef __HOOKS_INT_FNS_H__
#define __HOOKS_INT_FNS_H__

#ifdef __cplusplus
extern "C" {
#endif

// BEGIN_PYPANDA_NEEDS_THIS -- do not delete this comment bc pypanda
// api autogen needs it.  And don't put any compiler directives
// between this and END_PYPANDA_NEEDS_THIS except includes of other
// files in this directory that contain subsections like this one.

#define MAX_PROCNAME_LENGTH 256
#define MAX_PATH_LEN 256
struct hook;

// A hook's function: called right before the guest executes the instruction at the hook's
// address, with the translated block that holds the instruction and the plugin's copy of the hook.
typedef void (*hook_func_t)(CPUState *cpu, TranslationBlock *tb, struct hook *h);

enum kernel_mode{
    MODE_ANY,
    MODE_KERNEL_ONLY,
    MODE_USER_ONLY,
};

typedef struct hook {
    uint64_t addr;
    uint64_t asid;
    hook_func_t cb;
    enum kernel_mode km;
    bool enabled;
    void* context;
    // Process filter (README.md, "Process filters"); 0 and NULL: every process.
    uint64_t proc_mask;     // run only while the vCPU's process satisfies one of these filters:
                            // bit id of each panda_proc_filter_add id
    const struct PandaProcFilterSpec *proc;  // or a spec: add_hook adds that filter, owned by the
                                             // hook (removed with it), and sets its bit in the
                                             // plugin's copy; needs a process provider
} hook;


// 0, or -errno when the hook is not added: its process filter is refused, or the engine refuses
// the address (-ENOTSUP under KVM). README.md.
int add_hook(struct hook* h);
// A hook to remove or change later (README.md, "Hooks by id"): add_hook_id returns its id (> 0)
// or -errno as add_hook; the others return 0, or -ENOENT once the plugin has dropped the hook
// (removed, or seen disabled at a hit). hook_live: added and not disabled.
int64_t add_hook_id(struct hook* h);
int remove_hook(int64_t id);
int set_hook_proc_mask(int64_t id, uint64_t proc_mask);
bool hook_live(int64_t id);
void enable_hooking();
void disable_hooking();

// END_PYPANDA_NEEDS_THIS -- do not delete this comment!

#ifdef __cplusplus
}
#endif
#endif
