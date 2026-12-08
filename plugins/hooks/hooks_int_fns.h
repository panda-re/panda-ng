#ifndef __HOOKS_INT_FNS_H__
#define __HOOKS_INT_FNS_H__

// #include "dynamic_symbols/dynamic_symbols_int_fns.h"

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
struct symbol;

// Hook functions must be of this type
typedef bool (*hook_func_t)(CPUState *, TranslationBlock *, struct hook* h);

typedef bool (*dynamic_symbol_hook_func_t)(CPUState *, TranslationBlock *, struct hook* h);

typedef union hooks_panda_cb {
    void (*before_tcg_codegen)(CPUState *env, TranslationBlock *tb, struct hook*);
    void (*before_block_translate)(CPUState *env, target_ptr_t pc, struct hook*);
    void (*block_translate)(CPUState *env, struct qemu_plugin_tb *tb, struct hook*);
    void (*after_block_translate)(CPUState *env, TranslationBlock *tb, struct hook*);
    bool (*before_block_exec_invalidate_opt)(CPUState *env, TranslationBlock *tb, struct hook*);
    void (*before_block_exec)(CPUState *env, TranslationBlock *tb, struct hook*);
    void (*after_block_exec)(CPUState *env, TranslationBlock *tb, uint8_t exitCode, struct hook*);
    void (*start_block_exec)(CPUState *env, TranslationBlock *tb, struct hook*);
    void (*end_block_exec)(CPUState *env, TranslationBlock *tb, struct hook*);
} hooks_panda_cb;

enum kernel_mode{
    MODE_ANY,
    MODE_KERNEL_ONLY,
    MODE_USER_ONLY,
};

typedef struct hook {
    uint64_t addr;
    uint64_t asid;
    panda_cb_type type;
    hooks_panda_cb cb;
    enum kernel_mode km;
    bool enabled;
    // struct symbol sym; //if an associated symbol exists
    void* context;
    // Process filter (README.md, "Process filters"); 0 and NULL: every process.
    uint64_t proc_mask;     // run only while the vCPU's process satisfies one of these filters:
                            // bit id of each panda_proc_filter_add id
    const struct PandaProcFilterSpec *proc;  // or a spec: add_hook adds that filter, owned by the
                                             // hook (removed with it), and sets its bit in the
                                             // plugin's copy; needs a process provider
} hook;


struct symbol_hook {
    char name[MAX_PATH_LEN];
    uint64_t offset;
    bool hook_offset;
    char section[MAX_PATH_LEN];
    panda_cb_type type;
    hooks_panda_cb cb;
};

int add_hook(struct hook* h);    // 0 or -errno (README.md)
// A hook to remove or change later (README.md, "Hooks by id"): add_hook_id returns its id (> 0)
// or -errno; the others return 0, or -ENOENT once the hook is gone (removed, or disabled in its
// function). hook_live: added and not disabled.
int64_t add_hook_id(struct hook* h);
int remove_hook(int64_t id);
int set_hook_proc_mask(int64_t id, uint64_t proc_mask);
bool hook_live(int64_t id);
void enable_hooking();
void disable_hooking();
void add_symbol_hook(struct symbol_hook* h);

struct dynamic_symbol_hook {
    char library_name[MAX_PATH_LEN];
    char symbol[MAX_PATH_LEN];
    dynamic_symbol_hook_func_t cb;
};

// END_PYPANDA_NEEDS_THIS -- do not delete this comment!

#ifdef __cplusplus
}
#endif
#endif
