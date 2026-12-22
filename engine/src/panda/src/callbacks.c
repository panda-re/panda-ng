/* PANDABEGINCOMMENT
 *
 * Authors:
 *  Tim Leek               tleek@ll.mit.edu
 *  Ryan Whelan            rwhelan@ll.mit.edu
 *  Joshua Hodosh          josh.hodosh@ll.mit.edu
 *  Michael Zhivich        mzhivich@ll.mit.edu
 *  Brendan Dolan-Gavitt   brendandg@gatech.edu
 *  Luke Craig             luke.craig@ll.mit.edu
 *
 * This work is licensed under the terms of the GNU GPL, version 2.
 * See the COPYING file in the top-level directory.
 *
PANDAENDCOMMENT */
#include <stdint.h>
#include <string.h>
#include <dlfcn.h>

#include "config-host.h"
#include "panda/plugin.h"
#include "callbacks-int.h"
#include "qobject/qdict.h"
#include "qapi/error.h"
#include "monitor/monitor.h"

#ifdef CONFIG_LLVM
#include "tcg.h"
#include "panda/tcg-llvm.h"
#include "panda/helper_runtime.h"
#endif

#include "panda/common.h"
#include "panda/callbacks/cb-trampolines.h"
#include "panda/callbacks/cb-support.h"
#include "panda/events-internal.h"
#include "panda/proc-provider.h"
#include "panda/panda_qemu_plugin_helpers.h"

#include "qemu/rcu.h"
#include "qemu/thread.h"
#include "qemu/lockable.h"
#include "qemu/main-loop.h"
#include "qemu/aio.h"
#include "hw/core/cpu.h"
#include "system/cpus.h"
#include "system/runstate.h"
#include "system/syscall-trap.h"
#include "panda/syscall-pair-tcg.h"
#include "exec/translation-block.h"
#include "panda/hooks.h"
#include "system/replay.h"
#include "system/replay-effect.h"
#include "system/kvm.h"
#include "system/tcg.h"
#include "exec/tb-flush.h"
#include "system/capabilities.h"
#include "qemu/error-report.h"
#include "panda/admission.h"

#define SOFTMMU_DIR "/" TARGET_NAME "-softmmu"
#define LIBRARY_NAME "/libpanda-" TARGET_NAME ".so"
#define PLUGIN_DIR "/" TARGET_NAME "-softmmu/panda/plugins/"

#define INSTALL_PLUGIN_DIR "/usr/local/lib/panda/"
#define INSTALL_BIN_DIR "/usr/local/bin/" // libpanda-arch.so and panda-system-arch in here

const gchar *panda_bool_true_strings[] =  {"y", "yes", "true", "1", NULL};
const gchar *panda_bool_false_strings[] = {"n", "no", "false", "0", NULL};

#if 0
###########################################################
WARNING: This is all gloriously thread-unsafe!!!
###########################################################
#endif

// Array of pointers to PANDA callback lists, one per callback type
panda_cb_list *panda_cbs[PANDA_CB_LAST];
static QemuMutex panda_cbs_lock;


uint32_t panda_callback_supported_modes(panda_cb_type type)
{
    const uint32_t tcg = PANDA_MODE_ANALYSIS | PANDA_MODE_FUZZ | PANDA_MODE_RR;

    switch (type) {
    case PANDA_CB_BEFORE_BLOCK_TRANSLATE:
    case PANDA_CB_AFTER_BLOCK_TRANSLATE:
    case PANDA_CB_BLOCK_TRANSLATE:
    case PANDA_CB_BEFORE_BLOCK_EXEC_INVALIDATE_OPT:
    case PANDA_CB_BEFORE_BLOCK_EXEC:
    case PANDA_CB_AFTER_BLOCK_EXEC:
    case PANDA_CB_INSN_TRANSLATE:
    case PANDA_CB_INSN_EXEC:
    case PANDA_CB_VIRT_MEM_BEFORE_READ:
    case PANDA_CB_VIRT_MEM_BEFORE_WRITE:
    case PANDA_CB_PHYS_MEM_BEFORE_READ:
    case PANDA_CB_PHYS_MEM_BEFORE_WRITE:
    case PANDA_CB_VIRT_MEM_AFTER_READ:
    case PANDA_CB_VIRT_MEM_AFTER_WRITE:
    case PANDA_CB_PHYS_MEM_AFTER_READ:
    case PANDA_CB_PHYS_MEM_AFTER_WRITE:
    case PANDA_CB_MMIO_AFTER_READ:
    case PANDA_CB_MMIO_BEFORE_WRITE:
    case PANDA_CB_ASID_CHANGED:
    case PANDA_CB_BEFORE_HANDLE_EXCEPTION:
    case PANDA_CB_START_BLOCK_EXEC:
    case PANDA_CB_END_BLOCK_EXEC:
    /* Retained ABI, currently no call site (see pandare2.callbacks). */
    case PANDA_CB_BEFORE_TCG_CODEGEN:
    case PANDA_CB_AFTER_INSN_TRANSLATE:
    case PANDA_CB_AFTER_INSN_EXEC:
    case PANDA_CB_HD_READ:
    case PANDA_CB_HD_WRITE:
    case PANDA_CB_MONITOR:
    case PANDA_CB_QMP:
    case PANDA_CB_CPU_RESTORE_STATE:
    case PANDA_CB_AFTER_CPU_EXEC_ENTER:
    case PANDA_CB_BEFORE_CPU_EXEC_EXIT:
    case PANDA_CB_TOP_LOOP:
    case PANDA_CB_DURING_MACHINE_INIT:
    case PANDA_CB_PRE_SHUTDOWN:
    case PANDA_CB_UNASSIGNED_IO_READ:
    case PANDA_CB_UNASSIGNED_IO_WRITE:
    case PANDA_CB_BEFORE_HANDLE_INTERRUPT:
    case PANDA_CB_PROC_FILTER_CHANGED:
        return tcg;
    case PANDA_CB_AFTER_MACHINE_INIT:
    case PANDA_CB_AFTER_LOADVM:
    case PANDA_CB_MAIN_LOOP_WAIT:
    case PANDA_CB_GUEST_HYPERCALL:
    case PANDA_CB_AFTER_GUEST_HYPERCALL:
        return tcg | PANDA_MODE_KVM;
    default:
        return 0;
    }
}

bool panda_callback_observe_only(const panda_cb_list *cb)
{
    return qatomic_read(&((const PandaCallbackEntry *)cb)->observe_only);
}

bool panda_guest_mutation_allowed(void)
{
    /* Synchronous writes are unlogged; deferred ND effects use a separate API. */
    return replay_mode == REPLAY_MODE_NONE;
}

/* The registry's admission (panda/admission.h). A guest_hypercall callback may mutate during
 * record/replay: its answer is logged while recording and replayed in its place
 * (replay-effect.h). */
static PandaAdmit callback_admit(panda_cb_type type, uint32_t modes, bool observe_only)
{
    return panda_admit(panda_callback_supported_modes(type), 0,
                       type == PANDA_CB_GUEST_HYPERCALL, modes, observe_only);
}

static bool callback_mode_valid(panda_cb_type type, uint32_t modes,
                                bool observe_only)
{
    return callback_admit(type, modes, observe_only) == PANDA_ADMIT_OK;
}

static const char *callback_name(panda_cb_type type)
{
    panda_event_id ev = panda_core_event(type);
    return ev ? panda_event_name(ev) : "(removed type)";
}

static bool panda_callbacks_rr_safe(bool replay, Error **errp)
{
    char *why = NULL;

    if (!panda_events_rr_safe(replay, &why)) {
        error_setg(errp, "%s", why);
        g_free(why);
        return false;
    }
    QEMU_LOCK_GUARD(&panda_cbs_lock);
    for (int type = 0; type < PANDA_CB_LAST; type++) {
        for (panda_cb_list *cb = panda_cbs[type]; cb; cb = cb->next) {
            const PandaCallbackEntry *entry = (const PandaCallbackEntry *)cb;
            if (cb->enabled &&
                (!(entry->modes & PANDA_MODE_RR) ||
                 (!entry->observe_only && type != PANDA_CB_GUEST_HYPERCALL))) {
                error_setg(errp, "PANDA callback %s requires RR compatibility and "
                           "observe-only access for %s", callback_name(type),
                           replay ? "replay" : "recording (mutation effects are not logged)");
                return false;
            }
        }
    }
    return true;
}

bool panda_set_callback_observe_only(void *plugin, panda_cb_type type,
                                     panda_cb cb, bool observe_only)
{
    if (!panda_callback_supported_modes(type)) {
        return false;
    }
    QEMU_LOCK_GUARD(&panda_cbs_lock);
    for (panda_cb_list *node = panda_cbs[type]; node; node = node->next) {
        if (node->owner == plugin &&
            node->entry.cbaddr == panda_get_cb_trampoline(type).cbaddr &&
            ((panda_cb *)node->context)->cbaddr == cb.cbaddr) {
            PandaCallbackEntry *entry = (PandaCallbackEntry *)node;
            if (!callback_mode_valid(type, entry->modes, observe_only)) {
                return false;
            }
            qatomic_set(&entry->observe_only, observe_only);
            return true;
        }
    }
    return false;
}

bool panda_callbacks_replay_safe(Error **errp)
{
    return panda_callbacks_rr_safe(true, errp);
}

bool panda_callbacks_record_safe(Error **errp)
{
    return panda_callbacks_rr_safe(false, errp);
}

// Storage for command line options
gchar *panda_argv[MAX_PANDA_PLUGIN_ARGS];
int panda_argc;

int nb_panda_plugins = 0;
panda_plugin panda_plugins[MAX_PANDA_PLUGINS];

bool panda_plugin_to_unload = false;

bool panda_please_flush_tb = false;
uint32_t panda_loop_hooks;
bool panda_please_break_exec = false;
bool panda_update_pc = false;
bool panda_use_memcb = false;
bool panda_tb_chaining = true;

bool panda_help_wanted = false;
bool panda_plugin_load_failed = false;
bool panda_abort_requested = false;

bool panda_exit_loop = false;

bool panda_add_arg(const char *plugin_name, const char *plugin_arg) {
    if (plugin_name == NULL)    // PANDA argument
        panda_argv[panda_argc++] = g_strdup(plugin_arg);
    else {                       // PANDA plugin argument
        /*  Check if plugin argument is already present and overwrite, if so */
        for (int i = 0; i < panda_argc; i++) {
            if (0 == strncmp(panda_argv[i], plugin_name, strlen(plugin_name))){
                char * p;
                p = strchr(plugin_arg, '=');
                if (0 != p && 0 == strncmp(panda_argv[i]+strlen(plugin_name)+1, plugin_arg, p - plugin_arg)) {
                    g_free(panda_argv[i]);
                    panda_argv[i] = g_strdup_printf("%s:%s", plugin_name, plugin_arg);
                    return true;
                }
            }
        }
        /* We see this argument for the first time, let's add it */
        panda_argv[panda_argc++] = g_strdup_printf("%s:%s", plugin_name, plugin_arg);
    }
    return true;
}

// Forward declaration
static void panda_args_set_help_wanted(const char *);

/*
* This function takes ownership of path.
*/
static char* attempt_normalize_path(char* path){
    char* new_path = g_malloc(PATH_MAX); 
    if (realpath(path, new_path) == NULL) {
        strncpy(new_path, path, PATH_MAX-1);
    }
    g_free((char*)path);
    return new_path;
}

static void *try_open_libpanda(const char *panda_lib) {
    void *libpanda = NULL;
    if(panda_lib != NULL) {
        libpanda = dlopen(panda_lib, RTLD_LAZY | RTLD_NOLOAD | RTLD_GLOBAL);
        if (NULL == libpanda) {
            LOG_ERROR(PANDA_MSG_FMT "Failed to load libpanda: %s from %s\n", PANDA_CORE_NAME, dlerror(), panda_lib);
        }
    }
    return libpanda;
}

// When running as a library, load libpanda
static bool load_libpanda(void) {
    const char *panda_lib = g_getenv("PANDA_LIB"); // Direct path to libpanda
    const char *lib_dir = g_getenv("PANDA_DIR"); // Path to directory containing libpanda
    void *libpanda;
    // We'll search through paths for libpanda. As soon as we find a valid path, we'll call try_open_libpanda on it
    // First: if we have PANDA_LIB set, try that.
    // Next, if we have LIB_DIR set, try to load from there.
    // Next, try loading from standard /usr/local/bin/libpanda-arch.so
    // Finally try the hacky dlopen code that will be removed soon

	// Try PANDA_LIB
    if (panda_lib != NULL) {
        if (g_file_test(panda_lib, G_FILE_TEST_EXISTS)) {
            libpanda = try_open_libpanda(panda_lib);
            return libpanda != NULL;
        }
    }

	// Try relative to PANDA_DIR
    if (lib_dir != NULL) {
        panda_lib = g_strdup_printf("%s%s%s", lib_dir, SOFTMMU_DIR, LIBRARY_NAME);
        if (g_file_test(panda_lib, G_FILE_TEST_EXISTS)) {
            libpanda = try_open_libpanda(panda_lib);
            g_free((char *)panda_lib);
            return libpanda != NULL;
        }
        g_free((char *)panda_lib);
    }

    // Try standard install location
    panda_lib = g_strdup_printf("%s%s", INSTALL_BIN_DIR, LIBRARY_NAME);
    if (g_file_test(panda_lib, G_FILE_TEST_EXISTS)) {
        libpanda = try_open_libpanda(panda_lib);
        g_free((char *)panda_lib);
        return libpanda != NULL;
    }
    g_free((char *)panda_lib);

    // XXX terrible hack: relative path to build directory from the binary(?)
    panda_lib = g_strdup_printf("../../../build/%s%s", SOFTMMU_DIR, LIBRARY_NAME);
    if (g_file_test(panda_lib, G_FILE_TEST_EXISTS)) {
        LOG_WARNING(PANDA_MSG_FMT "WARNING: using hacky dlopen code that will be removed soon\n", PANDA_CORE_NAME);
        libpanda = try_open_libpanda(panda_lib);
        g_free((char *)panda_lib);
        return libpanda != NULL;
    }
    g_free((char *)panda_lib);

    return false;
}

// Internal: remove a plugin from the global array panda_plugins
static void panda_delete_plugin(int i)
{
    g_free(panda_plugins[i].name);
    if (i != nb_panda_plugins - 1) { // not the last element
        memmove(&panda_plugins[i], &panda_plugins[i + 1],
                (nb_panda_plugins - i - 1) * sizeof(panda_plugin));
    }
    nb_panda_plugins--;
}

static void dlclose_plugin(int plugin_idx) {
    void *plugin = panda_plugins[plugin_idx].plugin;
    bool exported_symbols = panda_plugins[plugin_idx].exported_symbols;
    /* init_plugin can register then fail without running uninit_plugin. */
    panda_unregister_transient_reset(plugin);
    panda_events_owner_gone(plugin);
    panda_delete_plugin(plugin_idx);
    dlclose(plugin);
    if(exported_symbols) {
        // This plugin was dlopened twice.  dlclose it twice to fully unload it.
        dlclose(plugin);
    }
}

// Determine if the plugin being loaded wants to export symbols to
// subsequently loaded plugins.  If it does, dlopen it a second time
// with RTLD_GLOBAL.
static void do_check_export_symbols(panda_plugin *panda_plugin, const char *filename) {

    char *export_symbol = g_strdup_printf("PANDA_EXPORT_SYMBOLS_%s", panda_plugin->name);

    if(NULL != dlsym(panda_plugin->plugin, export_symbol)) {
        LOG_DEBUG(PANDA_MSG_FMT "Exporting symbols for plugin %s\n", PANDA_CORE_NAME, panda_plugin->name);
        assert(panda_plugin->plugin == dlopen(filename, RTLD_NOW | RTLD_GLOBAL));
        panda_plugin->exported_symbols = true;
    } else {
        // Error condition is not unexpected, clear dlerror(), 
        // otherwise someone might call it later and be confused
        dlerror();
    }

    g_free(export_symbol);
}

static bool _panda_load_plugin(const char *filename, const char *plugin_name, bool library_mode) {
    // static bool libpanda_loaded = false;

    if ((plugin_name == NULL) || (*plugin_name == '\0')) {
        LOG_ERROR(PANDA_MSG_FMT "Fatal error: plugin_name is required\n", PANDA_CORE_NAME);
        abort();
    }

#ifndef CONFIG_LLVM
    // Taint2 seems to be our most commonly used LLVM plugin and it causes some confusion
    // when users build PANDA without LLVM and then claim taint2 is "missing"
    if (strcmp(plugin_name, "taint2") == 0) {
        LOG_ERROR(PANDA_MSG_FMT "Fatal error: PANDA was built with LLVM disabled but LLVM is required for the taint2 plugin\n", PANDA_CORE_NAME);
    }
#endif

    if ((filename == NULL) || (*filename == '\0')) {
        LOG_ERROR(PANDA_MSG_FMT "Fatal error: could not find path for plugin %s\n", PANDA_CORE_NAME, plugin_name);
        abort();
    }

    // don't load the same plugin twice
    uint32_t i;
    for (i=0; i<nb_panda_plugins; i++) {
        if (strcmp(panda_plugins[i].name, plugin_name) == 0) {
            LOG_DEBUG(PANDA_MSG_FMT "%s already loaded\n", PANDA_CORE_NAME, plugin_name);
            return true;
        }
    }

    // Ensure libpanda has been dlopened so its symbols can be used in the plugin we're
    // now loading. XXX: This should probably happen earlier.
    // if (library_mode && (!libpanda_loaded)) {
    //   if(!load_libpanda()) {
    //     printf("Failed to load libpanda\n");
    //     return false;
    //   }
    //   libpanda_loaded = true;
    // }
    if (false){
        load_libpanda();
    }
    // libpanda_loaded = true;

    void *plugin = dlopen(filename, RTLD_NOW);
    if(!plugin) {
        const char *err = dlerror();
        LOG_ERROR(PANDA_MSG_FMT "Failed to load %s: %s\n", PANDA_CORE_NAME, filename, err);
        if (err && strstr(err, "undefined symbol")) {
            // pandare2 loads engines RTLD_LOCAL, so a plugin finds the engine's symbols only
            // through a DT_NEEDED on it.
            LOG_ERROR(PANDA_MSG_FMT "A plugin must be linked against its engine "
                      "(-l:libpanda-<target>.so, as panda-ng's plugins and the flake's "
                      "buildPandaPlugin are) to resolve panda_* symbols\n", PANDA_CORE_NAME);
        }
        return false;
    }

    const char *init_plugin = "init_plugin";
    bool (*init_fn)(void *) = dlsym(plugin, init_plugin);
    if(!init_fn) {
        LOG_ERROR(PANDA_MSG_FMT "Couldn't get symbol %s: %s\n", PANDA_CORE_NAME, init_plugin, dlerror());
        dlclose(plugin);
        return false;
    }

    // Populate basic plugin info *before* calling init_fn.
    // This allows plugins accessing handles of other plugins before
    // initialization completes. E.g. osi does a panda_require("wintrospection"),
    // and then wintrospection does a PPP_REG_CB("osi", ...) while initializing.
    panda_plugins[nb_panda_plugins].plugin = plugin;
    panda_plugins[nb_panda_plugins].unload = false;
    panda_plugins[nb_panda_plugins].exported_symbols = false;
    panda_plugins[nb_panda_plugins].name = g_strdup(plugin_name);

    do_check_export_symbols(&panda_plugins[nb_panda_plugins], filename);

    nb_panda_plugins++;

    // Call init_fn and check status.
    LOG_INFO(PANDA_MSG_FMT "initializing %s\n", PANDA_CORE_NAME, panda_plugins[nb_panda_plugins-1].name);
    panda_help_wanted = false;
    panda_args_set_help_wanted(plugin_name);
    if (panda_help_wanted) {
        printf("Options for plugin %s:\n", plugin_name);
        printf("PLUGIN              ARGUMENT                REQUIRED        DESCRIPTION\n");
        printf("======              ========                ========        ===========\n");
    }

    if(!init_fn(plugin) || panda_plugin_load_failed) {
        dlclose_plugin(nb_panda_plugins - 1);
        return false;
    }

    return true;
}

bool panda_load_plugin(const char *filename, const char *plugin_name) {
  return _panda_load_plugin(filename, plugin_name, false);
}

/** Obtains the full path to the current executable */
char *this_executable_path(void);
char *this_executable_path(void)
{
    char buf[PATH_MAX] = {0};

    // readlink method, linux only
    // should fail at runtime on other posix-compatible systems
    ssize_t size = readlink("/proc/self/exe", buf, sizeof(buf));
    if (size > 0 && size < sizeof(buf)) {
        return strdup(buf);
    }

    return NULL;
}

char *qemu_file = NULL;
char *extra_plugin_path = NULL;

// Resolve a file in the plugin directory to a path. If the file doesn't
// exist in any of the search paths, then NULL is returned. The search order 
// for files is as follows:
//
//   - Relative to the PANDA_DIR environment variable.
//   - Relative to the QEMU binary
//   - Relative to the standard install location (/usr/local/lib/panda/[arch]/)
//   - Relative to the install prefix directory.
char* resolve_file_from_plugin_directory(const char* file_name_fmt, const char* name){
    char *plugin_path, *name_formatted;
    // makes "taint2" -> "panda_taint2"
    name_formatted = g_strdup_printf(file_name_fmt, name);
    // First try relative to PANDA_PLUGIN_DIR
#ifdef PLUGIN_DIR
    if (g_getenv("PANDA_DIR") != NULL) {
        plugin_path = attempt_normalize_path(g_strdup_printf(
            "%s/%s/%s" , g_getenv("PANDA_DIR"), PLUGIN_DIR, name_formatted));
        if (TRUE == g_file_test(plugin_path, G_FILE_TEST_EXISTS)) {
            return plugin_path;
        }
        g_free(plugin_path);
    }
#endif

    // Note qemu_file is set in the first call to main_aux
    // so if this is called (likely via load_plugin) qemu_file must be set directly
    if (qemu_file == NULL){
        qemu_file = this_executable_path();
    }
    assert(qemu_file != NULL);

    // Second, try relative to PANDA binary as it would be in the build or install directory
    char *dir = g_path_get_dirname(qemu_file);
    plugin_path = attempt_normalize_path(g_strdup_printf(
                                "%s/panda/plugins/%s", dir,
                                  name_formatted));
    // printf("plugin_path: %s\n", plugin_path);

    g_free(dir);
    if (TRUE == g_file_test(plugin_path, G_FILE_TEST_EXISTS)) {
        return plugin_path;
    }
    g_free(plugin_path);


    // Third, check relative to the standard install location.
    plugin_path = attempt_normalize_path(
        g_strdup_printf("%s/%s/%s", INSTALL_PLUGIN_DIR,
                        TARGET_NAME, name_formatted));
    if (TRUE == g_file_test(plugin_path, G_FILE_TEST_EXISTS)) {
        return plugin_path;
    }
    
    // Fourth, check extra plugin path
    if (extra_plugin_path != NULL) {
        plugin_path = attempt_normalize_path(
            g_strdup_printf("%s/%s", extra_plugin_path, name_formatted));
        // printf("plugin_path: %s\n", plugin_path);
        if (TRUE == g_file_test(plugin_path, G_FILE_TEST_EXISTS)) {
            return plugin_path;
        }
        g_free(plugin_path);
    }

    // Finally, try relative to the installation path.
    // plugin_path = attempt_normalize_path(
    //     g_strdup_printf("%s/%s/%s", CONFIG_PANDA_PLUGINDIR,
    //                     TARGET_NAME, name_formatted));
    // if (TRUE == g_file_test(plugin_path, G_FILE_TEST_EXISTS)) {
    //     return plugin_path;
    // }
    // g_free(plugin_path);

    // Return null if plugin resolution failed.
    return NULL;
}

// Resolve a shared library in the plugins directory to a path. If the shared
// object doesn't exist in any of paths, then NULL is returned. The search
// order is the same as panda_plugin_path.
// example: "libso.so" might resolve to to
// /path/to/build/x86_64-softmmu/panda/plugins/libso.so
char* panda_shared_library_path(const char* name){
    return resolve_file_from_plugin_directory("%s", name);
}

// Resolve a plugin in the plugins directory to a path.
// example: "taint2" might resolve to
// /path/to/build/x86_64-softmmu/panda/plugins/panda_taint2.so
char *panda_plugin_path(const char *plugin_name) {
    return resolve_file_from_plugin_directory("libpanda-%s_" TARGET_NAME"-softmmu" CONFIG_HOST_DSOSUF, plugin_name);
}

static void _panda_require(const char *plugin_name, char **plugin_args, uint32_t num_args, bool library_mode) {
    // If we're printing help, panda_require will be a no-op.
    if (panda_help_wanted) return;

    for (uint32_t i=0; i<num_args; i++)
        panda_add_arg(plugin_name, plugin_args[i]);

    LOG_INFO(PANDA_MSG_FMT "loading required plugin %s\n", PANDA_CORE_NAME, plugin_name);

    // translate plugin name into a path to .so
    char *plugin_path = panda_plugin_path(plugin_name); // May be NULL, would abort in in _panda_load_plugin
    if (NULL == plugin_path) {
        LOG_ERROR(PANDA_MSG_FMT "FAILED to find required plugin %s\n", PANDA_CORE_NAME, plugin_name);
        abort();
    }

    // load plugin same as in vl.c
    if (!_panda_load_plugin(plugin_path, plugin_name, library_mode)) {
        LOG_ERROR(PANDA_MSG_FMT "FAILED to load required plugin %s from %s\n", PANDA_CORE_NAME, plugin_name, plugin_path);
        abort();
    }
    g_free(plugin_path);
}

void panda_require_from_library(const char *plugin_name, char **plugin_args, uint32_t num_args) {
    _panda_require(plugin_name, plugin_args, num_args, true);
}

void panda_require(const char *plugin_name) {
    _panda_require(plugin_name, NULL, 0, false);
}

/*
 * Unloading a plugin runs its uninit_plugin and dlcloses it, so no vCPU may be inside its code, and
 * none may reach it afterwards. vCPUs run callbacks without the BQL, so a plugin is only unloaded on
 * the main thread, with the BQL, while the vCPUs are paused: if the VM is running, its vCPUs are
 * paused around the unload (pause_all_vcpus, which waits with the BQL dropped, as vm_stop does) and
 * resumed after, without a runstate change. A request from anywhere else (a vCPU, a thread without
 * the BQL) marks the plugins and leaves the unload to a main-loop bottom half.
 */
/* Depth of main-thread callback walks in progress (cb-support.c): inside one, unloads are deferred. */
int panda_main_walk_depth;
void panda_unload_pending(void);

/* Transition hooks are host-only policy, not callback modes. They are walked only
 * on the main thread with the BQL held and every vCPU stopped (a load or reset).
 * Registration may come from any thread, a plugin loaded from a vCPU's callback
 * included: it only prepends under panda_transient_lock, and the walk never
 * visits an entry newer than the head it started from. Dead entries stay
 * allocated until the outermost walk ends: self-unregister and unregistering a
 * later owner cannot invalidate the iterator. */
typedef struct PandaTransientReset {
    struct PandaTransientReset *next;
    void *owner;
    void (*reset)(void *opaque);
    void *opaque;
    bool dead;
} PandaTransientReset;

static PandaTransientReset *panda_transient_resets;
static unsigned panda_transient_depth;
static QemuMutex panda_transient_lock;

static void __attribute__((constructor)) panda_transient_lock_init(void)
{
    qemu_mutex_init(&panda_transient_lock);
}

/* Caller holds panda_transient_lock. */
static void panda_transient_sweep(void)
{
    PandaTransientReset **at = &panda_transient_resets;
    while (*at) {
        PandaTransientReset *entry = *at;
        if (entry->dead) {
            *at = entry->next;
            g_free(entry);
        } else {
            at = &entry->next;
        }
    }
}

bool panda_register_transient_reset(void *owner, void (*reset)(void *opaque),
                                    void *opaque)
{
    bool loaded = false, registered = false;
    if (!owner || !reset) {
        return false;
    }
    for (int i = 0; i < nb_panda_plugins; i++) {
        loaded |= panda_plugins[i].plugin == owner && !panda_plugins[i].unload;
    }
    if (!loaded) {
        return false;
    }
    qemu_mutex_lock(&panda_transient_lock);
    for (PandaTransientReset *entry = panda_transient_resets; entry; entry = entry->next) {
        registered |= !qatomic_read(&entry->dead) && entry->owner == owner;
    }
    if (!registered) {
        PandaTransientReset *entry = g_new0(PandaTransientReset, 1);
        entry->owner = owner;
        entry->reset = reset;
        entry->opaque = opaque;
        entry->next = panda_transient_resets;
        qatomic_set(&panda_transient_resets, entry);
    }
    qemu_mutex_unlock(&panda_transient_lock);
    return !registered;
}

void panda_unregister_transient_reset(void *owner)
{
    /* Unload can pause all vCPUs without changing the running runstate. */
    if (current_cpu || (first_cpu && (!bql_locked() || !qemu_in_main_thread()))) {
        error_report("PANDA transient reset: unregister requires the main thread/BQL");
        return;
    }
    qemu_mutex_lock(&panda_transient_lock);
    for (PandaTransientReset *entry = panda_transient_resets; entry; entry = entry->next) {
        if (entry->owner == owner) {
            qatomic_set(&entry->dead, true);
        }
    }
    if (!panda_transient_depth) {
        panda_transient_sweep();
    }
    qemu_mutex_unlock(&panda_transient_lock);
}

void panda_analysis_reset(void)
{
    PandaTransientReset *head = qatomic_read(&panda_transient_resets);

    /* Also defer unloads requested from a native consumer's ABORT handler. */
    panda_main_walk_depth++;
    panda_transient_depth++;
    syscall_trap_cancel_all();
    panda_syscall_pair_reset();
    panda_inject_cancel_all();
    for (PandaTransientReset *entry = head; entry; entry = entry->next) {
        if (!qatomic_read(&entry->dead)) {
            entry->reset(entry->opaque);
        }
    }
    if (--panda_transient_depth == 0) {
        qemu_mutex_lock(&panda_transient_lock);
        panda_transient_sweep();
        qemu_mutex_unlock(&panda_transient_lock);
    }
    if (--panda_main_walk_depth == 0) {
        panda_unload_pending();
    }
}


static bool panda_on_main_thread(void)
{
    return bql_locked() && !current_cpu && qemu_in_main_thread() && panda_main_walk_depth == 0;
}

static bool panda_vcpus_pause(void)
{
    if (runstate_is_running()) {
        pause_all_vcpus();
        return true;
    }
    return false;
}

static void panda_vcpus_resume(bool paused)
{
    if (paused) {
        resume_all_vcpus();
    }
}

void panda_do_unload_plugin(int plugin_idx)
{
    void *plugin = panda_plugins[plugin_idx].plugin;
    void (*uninit_fn)(void *) = dlsym(plugin, "uninit_plugin");
    if (!uninit_fn) {
        LOG_ERROR("Couldn't get symbol %s: %s\n", "uninit_plugin",
                dlerror());
    } else {
        uninit_fn(plugin);
    }
    panda_unregister_callbacks(plugin);
    dlclose_plugin(plugin_idx);
}

static void panda_unload_marked(void)
{
    bool paused = panda_vcpus_pause();
    panda_plugin_to_unload = false;
    for (int i = 0; i < nb_panda_plugins;) {
        if (panda_plugins[i].unload) {
            panda_do_unload_plugin(i);
        } else {
            i++;
        }
    }
    panda_vcpus_resume(paused);
}

/* Called when the outermost main-thread walk ends (cb-support.c): unloads requested inside it run
 * now, in the same main-loop iteration (pandare2 queues stop_run right after unload_plugins). */
void panda_unload_pending(void)
{
    if (panda_plugin_to_unload && panda_on_main_thread()) {
        panda_unload_marked();
    }
}

static bool panda_unload_bh_queued;

static void panda_unload_bh(void *opaque)
{
    qatomic_set(&panda_unload_bh_queued, false);
    panda_unload_marked();
}

static void panda_unload_later(void)
{
    panda_plugin_to_unload = true;
    if (!qatomic_xchg(&panda_unload_bh_queued, true)) {
        aio_bh_schedule_oneshot(qemu_get_aio_context(), panda_unload_bh, NULL);
    }
}

void panda_unload_plugin(void *plugin)
{
    int i;
    for (i = 0; i < nb_panda_plugins; i++) {
        if (panda_plugins[i].plugin == plugin) {
            panda_unload_plugin_idx(i);
            break;
        }
    }
}

void panda_unload_plugin_by_name(const char *plugin_name) {
    for (int i = 0; i < nb_panda_plugins; i++) {
        if (strcmp(panda_plugins[i].name, plugin_name) == 0) {
            panda_unload_plugin(panda_plugins[i].plugin);
            break;
        }
    }
}

/* Asynchronous: the plugin goes at the next main-loop iteration (see above). */
void panda_unload_plugin_idx(int plugin_idx)
{
    if (plugin_idx >= nb_panda_plugins || plugin_idx < 0) {
        return;
    }
    panda_plugins[plugin_idx].unload = true;
    panda_unload_later();
}

/* Synchronous on the main thread with the BQL (pandare2 calls it from the main loop); from
 * anywhere else, as panda_unload_plugin_idx for every plugin. */
void panda_unload_plugins(void)
{
    if (!panda_on_main_thread()) {
        for (int i = 0; i < nb_panda_plugins; i++) {
            panda_plugins[i].unload = true;
        }
        panda_unload_later();
        return;
    }
    bool paused = panda_vcpus_pause();
    // Unload them starting from the end to avoid having to shuffle everything
    // down each time
    while (nb_panda_plugins > 0) {
        panda_do_unload_plugin(nb_panda_plugins - 1);
    }
    panda_vcpus_resume(paused);
}

void *panda_get_plugin_by_name(const char *plugin_name)
{
    for (int i = 0; i < nb_panda_plugins; i++) {
        if (strcmp(panda_plugins[i].name, plugin_name) == 0)
            return panda_plugins[i].plugin;
    }
    return NULL;
}

#define CASE_CB_TRAMPOLINE(kind,name) \
    case PANDA_CB_ ## kind: \
        trampoline_cb. name = panda_cb_trampoline_ ## name; \
        break;

panda_cb_with_context panda_get_cb_trampoline(panda_cb_type type) {
    panda_cb_with_context trampoline_cb;
    switch (type) {
        CASE_CB_TRAMPOLINE(BEFORE_BLOCK_TRANSLATE,before_block_translate)
        CASE_CB_TRAMPOLINE(AFTER_BLOCK_TRANSLATE,after_block_translate)
        CASE_CB_TRAMPOLINE(BLOCK_TRANSLATE,block_translate)
        CASE_CB_TRAMPOLINE(BEFORE_BLOCK_EXEC_INVALIDATE_OPT,before_block_exec_invalidate_opt)
        CASE_CB_TRAMPOLINE(BEFORE_TCG_CODEGEN,before_tcg_codegen)
        CASE_CB_TRAMPOLINE(BEFORE_BLOCK_EXEC,before_block_exec)
        CASE_CB_TRAMPOLINE(AFTER_BLOCK_EXEC,after_block_exec)
        CASE_CB_TRAMPOLINE(INSN_TRANSLATE,insn_translate)
        CASE_CB_TRAMPOLINE(INSN_EXEC,insn_exec)
        CASE_CB_TRAMPOLINE(AFTER_INSN_TRANSLATE,after_insn_translate)
        CASE_CB_TRAMPOLINE(AFTER_INSN_EXEC,after_insn_exec)
        CASE_CB_TRAMPOLINE(VIRT_MEM_BEFORE_READ,virt_mem_before_read)
        CASE_CB_TRAMPOLINE(VIRT_MEM_BEFORE_WRITE,virt_mem_before_write)
        CASE_CB_TRAMPOLINE(PHYS_MEM_BEFORE_READ,phys_mem_before_read)
        CASE_CB_TRAMPOLINE(PHYS_MEM_BEFORE_WRITE,phys_mem_before_write)
        CASE_CB_TRAMPOLINE(VIRT_MEM_AFTER_READ,virt_mem_after_read)
        CASE_CB_TRAMPOLINE(VIRT_MEM_AFTER_WRITE,virt_mem_after_write)
        CASE_CB_TRAMPOLINE(PHYS_MEM_AFTER_READ,phys_mem_after_read)
        CASE_CB_TRAMPOLINE(PHYS_MEM_AFTER_WRITE,phys_mem_after_write)
        CASE_CB_TRAMPOLINE(MMIO_AFTER_READ,mmio_after_read)
        CASE_CB_TRAMPOLINE(MMIO_BEFORE_WRITE,mmio_before_write)
        CASE_CB_TRAMPOLINE(HD_READ,hd_read)
        CASE_CB_TRAMPOLINE(HD_WRITE,hd_write)
        CASE_CB_TRAMPOLINE(GUEST_HYPERCALL,guest_hypercall)
        CASE_CB_TRAMPOLINE(MONITOR,monitor)
        CASE_CB_TRAMPOLINE(QMP,qmp)
        CASE_CB_TRAMPOLINE(CPU_RESTORE_STATE,cpu_restore_state)

        //CASE_CB_TRAMPOLINE(BEFORE_LOADVM,before_loadvm)
        CASE_CB_TRAMPOLINE(ASID_CHANGED,asid_changed)
        // CASE_CB_TRAMPOLINE(REPLAY_HD_TRANSFER,replay_hd_transfer)
        // CASE_CB_TRAMPOLINE(REPLAY_NET_TRANSFER,replay_net_transfer)
        // CASE_CB_TRAMPOLINE(REPLAY_SERIAL_RECEIVE,replay_serial_receive)
        // CASE_CB_TRAMPOLINE(REPLAY_SERIAL_READ,replay_serial_read)
        // CASE_CB_TRAMPOLINE(REPLAY_SERIAL_SEND,replay_serial_send)
        // CASE_CB_TRAMPOLINE(REPLAY_SERIAL_WRITE,replay_serial_write)
        // CASE_CB_TRAMPOLINE(REPLAY_BEFORE_DMA,replay_before_dma)
        // CASE_CB_TRAMPOLINE(REPLAY_AFTER_DMA,replay_after_dma)
        // CASE_CB_TRAMPOLINE(REPLAY_HANDLE_PACKET,replay_handle_packet)
        CASE_CB_TRAMPOLINE(AFTER_CPU_EXEC_ENTER,after_cpu_exec_enter)
        CASE_CB_TRAMPOLINE(BEFORE_CPU_EXEC_EXIT,before_cpu_exec_exit)
        CASE_CB_TRAMPOLINE(AFTER_MACHINE_INIT,after_machine_init)
        CASE_CB_TRAMPOLINE(AFTER_LOADVM,after_loadvm)
        CASE_CB_TRAMPOLINE(TOP_LOOP,top_loop)
        CASE_CB_TRAMPOLINE(DURING_MACHINE_INIT,during_machine_init)
        CASE_CB_TRAMPOLINE(MAIN_LOOP_WAIT,main_loop_wait)
        CASE_CB_TRAMPOLINE(PRE_SHUTDOWN,pre_shutdown)
        CASE_CB_TRAMPOLINE(UNASSIGNED_IO_READ,unassigned_io_read)
        CASE_CB_TRAMPOLINE(UNASSIGNED_IO_WRITE,unassigned_io_write)
        CASE_CB_TRAMPOLINE(BEFORE_HANDLE_EXCEPTION,before_handle_exception)
        CASE_CB_TRAMPOLINE(BEFORE_HANDLE_INTERRUPT,before_handle_interrupt)
        CASE_CB_TRAMPOLINE(START_BLOCK_EXEC,start_block_exec)
        CASE_CB_TRAMPOLINE(END_BLOCK_EXEC,end_block_exec)
        CASE_CB_TRAMPOLINE(AFTER_GUEST_HYPERCALL,after_guest_hypercall)
        CASE_CB_TRAMPOLINE(PROC_FILTER_CHANGED,proc_filter_changed)

        default: assert(false);
    }

    return trampoline_cb;
}

/**
 * @brief Adds callback to the tail of the callback list and enables it.
 *
 * The order of callback registration will determine the order in which
 * callbacks of the same type will be invoked.
 *
 * @note Registering a callback function twice from the same plugin will trigger
 * an assertion error.
 */
/*
 * Callback lists are walked without a lock: by vCPUs (inside cpu_exec, an RCU read-side critical
 * section) and by the main thread (with the BQL). Writers (register, unregister, enable, disable)
 * come from any thread, a vCPU's own callback included, and are serialized by panda_cbs_lock. They
 * publish a new entry fully built (qatomic_rcu_set) and unlink an entry without touching its own
 * next pointer, so a walker standing on it continues down the list. An unlinked entry is freed after
 * an RCU grace period, by the call_rcu thread, which holds the BQL while it frees: so neither a vCPU
 * nor a main-loop walk can still be on it (panda_events_call_rcu: an entry unlinked before the
 * machine is up waits until it is). Readers pay nothing for this.
 */

static void __attribute__((constructor)) panda_cbs_lock_init(void)
{
    qemu_mutex_init(&panda_cbs_lock);
}

typedef struct PandaCbRetired {
    struct rcu_head rcu;
    panda_cb_list *node;
} PandaCbRetired;

static void panda_cb_retired_free(struct rcu_head *head)
{
    PandaCbRetired *r = container_of(head, PandaCbRetired, rcu);

    g_free(r->node);
    g_free(r);
}

static void panda_cb_retire(panda_cb_list *node)
{
    PandaCbRetired *r = g_new(PandaCbRetired, 1);
    qatomic_set(&node->enabled, false);     /* a walker still on it doesn't call it again */
    r->node = node;
    panda_events_call_rcu(&r->rcu, panda_cb_retired_free);
}

/* What translated code is instrumented for (the translation shape) follows the registered
 * callbacks. When it gains something (the first instruction callback, a new kind of memory
 * callback), blocks cached before then lack it: a flush, so they are translated again with it.
 * When it loses something, cached blocks carry more than is wanted, which costs time but not
 * correctness (the calls find no callback). Once no instruction callback, or no memory callback,
 * is left, only the blocks that carry that instrumentation are dropped
 * (panda_bridge_drop_instrumented: their pages, or the whole cache when they are most of it). For
 * block callbacks it changes once: the first registration of any block callback turns entry and
 * end instrumentation on for the rest of the run (panda_bridge_wants), so later registrations,
 * unregistrations, enables and disables only set the block gates, which the instrumentation tests
 * at run time: toggling a callback (pandare2's procname filter at every context switch) costs no
 * retranslation. */
static unsigned panda_tb_shape;     /* every cached block carries at least this */

#define PANDA_SHAPE_MEM (0xffu << 8 | 0xffu << 16)

static unsigned panda_translation_shape(void)
{
    /* Which instrumentation translated blocks carry (none of it binds a block to its address). */
    return (panda_bridge_wants() & (PANDA_BRIDGE_INSN | PANDA_BRIDGE_BLOCK | PANDA_BRIDGE_END))
           | (unsigned) panda_memcb_rw(false) << 8
           | (unsigned) panda_memcb_rw(true) << 16;
}

static void panda_cb_list_changed(panda_cb_type type, bool was_registered)
{
    panda_bridge_tb_trans_sync();       /* before any flush below */
    unsigned shape = panda_translation_shape();
    unsigned lost = panda_tb_shape & ~shape;
    if (shape & ~panda_tb_shape) {
        panda_do_flush_tb();
    } else if (lost) {
        unsigned drop = 0;
        if ((lost & PANDA_BRIDGE_INSN)) {
            drop |= PANDA_INSTR_INSN;
        }
        if ((lost & PANDA_SHAPE_MEM) && !(shape & PANDA_SHAPE_MEM)) {
            drop |= PANDA_INSTR_MEM;
        }
        panda_bridge_drop_instrumented(drop);
    }
    panda_tb_shape = shape;
    if (panda_is_block_cb_type(type)) {
        panda_block_gates_update();
    }
    panda_memcb_needs_update();
    if (type == PANDA_CB_BEFORE_HANDLE_EXCEPTION) {
        if (panda_cbs[type]) {
            qatomic_or(&panda_loop_hooks, PANDA_LOOP_EXCEPTION);
        } else {
            qatomic_and(&panda_loop_hooks, ~PANDA_LOOP_EXCEPTION);
        }
    }
}

void panda_block_cbs_changed(void)
{
    panda_cb_list_changed(PANDA_CB_START_BLOCK_EXEC, true);
}

/* A new vCPU's block gates (from the bridge's vCPU init). */
void panda_block_gates_sync(void)
{
    QEMU_LOCK_GUARD(&panda_cbs_lock);
    panda_block_gates_update();
}

/* Why a legacy registration (all supported modes, mutating) was refused. */
static G_NORETURN void callback_refused(panda_cb_type type)
{
    uint32_t supported = panda_callback_supported_modes(type);
    error_report("PANDA callback %s: registration refused: %s", callback_name(type),
                 supported ? panda_admit_reason(callback_admit(type, supported, false))
                           : "this engine has no call site or trampoline for it");
    exit(EXIT_FAILURE);
}

void panda_register_callback(void *plugin, panda_cb_type type, panda_cb cb)
{
    if (!panda_register_callback_modes(plugin, type, cb,
                                      panda_callback_supported_modes(type), false)) {
        callback_refused(type);
    }
}

static bool register_callback_with_context(void *plugin, panda_cb_type type,
    panda_cb_with_context cb, void *context, uint32_t modes, bool observe_only, bool enabled);

static bool register_callback(void *plugin, panda_cb_type type, panda_cb cb,
                              uint32_t modes, bool observe_only, bool enabled)
{
    /* Validate before asking for a trampoline: unsupported types may abort there. */
    if (!modes || (modes & ~panda_callback_supported_modes(type))) {
        return false;
    }
    panda_cb_with_context trampoline = panda_get_cb_trampoline(type);
    panda_cb* cb_context = g_new(panda_cb, 1);
    *cb_context = cb;
    if (!register_callback_with_context(plugin, type, trampoline, cb_context, modes,
                                        observe_only, enabled)) {
        g_free(cb_context);
        return false;
    }
    return true;
}

bool panda_register_callback_modes(void *plugin, panda_cb_type type, panda_cb cb,
                                   uint32_t modes, bool observe_only)
{
    return register_callback(plugin, type, cb, modes, observe_only, true);
}

bool panda_register_callback_disabled(void *plugin, panda_cb_type type, panda_cb cb,
                                      uint32_t modes, bool observe_only)
{
    return register_callback(plugin, type, cb, modes, observe_only, false);
}

/**
 * @brief Adds callback to the tail of the callback list and enables it.
 *
 * The order of callback registration will determine the order in which
 * callbacks of the same type will be invoked. Each callback will recieve the
 * context variable it was passed.
 *
 * @note Registering a callback function twice from the same plugin will trigger
 * an assertion error.
 */
void panda_register_callback_with_context(void *plugin, panda_cb_type type, panda_cb_with_context cb, void* context)
{
    if (!panda_register_callback_with_context_modes(plugin, type, cb, context,
            panda_callback_supported_modes(type), false)) {
        callback_refused(type);
    }
}

bool panda_register_callback_with_context_modes(void *plugin, panda_cb_type type,
    panda_cb_with_context cb, void *context, uint32_t modes, bool observe_only)
{
    return register_callback_with_context(plugin, type, cb, context, modes, observe_only, true);
}

bool panda_register_callback_with_context_disabled(void *plugin, panda_cb_type type,
    panda_cb_with_context cb, void *context, uint32_t modes, bool observe_only)
{
    return register_callback_with_context(plugin, type, cb, context, modes, observe_only, false);
}

/* The entry is published with its enabled flag already set: a callback registered disabled is
 * never called before panda_enable_callback, by a vCPU walking the list meanwhile included. */
static bool register_callback_with_context(void *plugin, panda_cb_type type,
    panda_cb_with_context cb, void *context, uint32_t modes, bool observe_only, bool enabled)
{
    panda_cb_list *plist_last = NULL;
    uint32_t supported = panda_callback_supported_modes(type);

    QEMU_LOCK_GUARD(&panda_cbs_lock);
    if (!modes || (modes & ~supported) || !callback_mode_valid(type, modes, observe_only)) {
        return false;
    }

    PandaCallbackEntry *entry = g_new0(PandaCallbackEntry, 1);
    entry->modes = modes;
    entry->observe_only = observe_only;
    panda_cb_list *new_list = &entry->cb;
    new_list->entry = cb;
    new_list->owner = plugin;
    new_list->enabled = enabled;
    new_list->context = context;
    assert(type < PANDA_CB_LAST);

    bool was_registered = panda_cbs[type] != NULL;
    if (panda_cbs[type] != NULL) {
        for (panda_cb_list *plist = panda_cbs[type]; plist != NULL;
             plist = plist->next) {
            // the same plugin can register the same callback function only once
            assert(!(plist->owner == plugin &&
                     (plist->entry.cbaddr) == cb.cbaddr &&
                     plist->context == context));
            plist_last = plist;
        }
        new_list->prev = plist_last;
        qatomic_rcu_set(&plist_last->next, new_list);
    } else {
        qatomic_rcu_set(&panda_cbs[type], new_list);
    }
    panda_cb_list_changed(type, was_registered);
    return true;
}

/**
 * @brief Determine if the specified callback is enabled
 *
 * @note Querying an unregistered callback returns false
 */
bool panda_is_callback_enabled(void *plugin, panda_cb_type type, panda_cb cb) {
    assert(type < PANDA_CB_LAST);
    panda_cb_with_context trampoline = panda_get_cb_trampoline(type);
    if (panda_cbs[type] != NULL) {
        for (panda_cb_list *plist = panda_cbs[type]; plist != NULL; plist = plist->next) {
            if (plist->owner == plugin &&
                (plist->entry.cbaddr == cb.cbaddr ||
                 (plist->entry.cbaddr == trampoline.cbaddr &&
                  ((panda_cb *)plist->context)->cbaddr == cb.cbaddr))) {
                return plist->enabled;
            }
        }
    }
    return false;
}

#define TRAMP_CTXT(context) \
    (*(panda_cb*)context).cbaddr

/**
 * @brief Disables the execution of the specified callback.
 *
 * This is done by setting the `enabled` flag to `false`. The callback remains
 * in the callback list, so when it is enabled again it will execute in the same
 * relative order.
 *
 * @note Disabling an unregistered callback will trigger an assertion error.
 */
void panda_disable_callback(void *plugin, panda_cb_type type, panda_cb cb) {
    panda_cb_with_context trampoline = panda_get_cb_trampoline(type);
    panda_disable_callback_with_context(plugin, type, trampoline, &cb);
}

/**
 * @brief Disables the execution of the specified callback.
 *
 * This is done by setting the `enabled` flag to `false`. The callback remains
 * in the callback list, so when it is enabled again it will execute in the same
 * relative order.
 *
 * @note Disabling an unregistered callback will trigger an assertion error.
 */
void panda_disable_callback_with_context(void *plugin, panda_cb_type type, panda_cb_with_context cb, void* context)
{
    bool found = false;
    assert(type < PANDA_CB_LAST);
    QEMU_LOCK_GUARD(&panda_cbs_lock);
    if (panda_cbs[type] != NULL) {
        panda_cb_with_context trampoline = panda_get_cb_trampoline(type);
        for (panda_cb_list *plist = panda_cbs[type]; plist != NULL;
             plist = plist->next) {
            if (plist->owner == plugin &&
                ((((plist->entry.cbaddr) == cb.cbaddr) && plist->context == context) ||
                 (
                     // if and only if it's a trampoline, it's safe to dereference the
                     // context in order to do an equality check
                     plist->entry.cbaddr == trampoline.cbaddr
                     && TRAMP_CTXT(context) == TRAMP_CTXT(plist->context)
                ))
            ) {
                found = true;
                qatomic_set(&plist->enabled, false);
                panda_cb_list_changed(type, true);

                // break out of the loop - the same plugin can register the same
                // callback only once
                break;
            }
        }
    }
    // no callback found to disable
    assert(found);
}

bool panda_callback_proc_filter_supported(panda_cb_type type)
{
    switch (type) {
    case PANDA_CB_BEFORE_BLOCK_EXEC_INVALIDATE_OPT:
    case PANDA_CB_BEFORE_BLOCK_EXEC:
    case PANDA_CB_AFTER_BLOCK_EXEC:
    case PANDA_CB_START_BLOCK_EXEC:
    case PANDA_CB_END_BLOCK_EXEC:
    case PANDA_CB_INSN_EXEC:
    case PANDA_CB_VIRT_MEM_BEFORE_READ:
    case PANDA_CB_VIRT_MEM_BEFORE_WRITE:
    case PANDA_CB_VIRT_MEM_AFTER_READ:
    case PANDA_CB_VIRT_MEM_AFTER_WRITE:
    case PANDA_CB_PHYS_MEM_BEFORE_READ:
    case PANDA_CB_PHYS_MEM_BEFORE_WRITE:
    case PANDA_CB_PHYS_MEM_AFTER_READ:
    case PANDA_CB_PHYS_MEM_AFTER_WRITE:
        return true;
    default:
        return false;
    }
}

bool panda_callback_set_proc_filter_with_context(void *plugin, panda_cb_type type,
                                                 panda_cb_with_context cb, void *context,
                                                 uint64_t mask)
{
    if (type >= PANDA_CB_LAST) {
        return false;
    }
    if (mask && !panda_callback_proc_filter_supported(type)) {
        error_report("PANDA callback %s: a process filter is not supported for this type",
                     callback_name(type));
        return false;
    }
    QEMU_LOCK_GUARD(&panda_cbs_lock);
    panda_cb_with_context trampoline = panda_get_cb_trampoline(type);
    for (panda_cb_list *plist = panda_cbs[type]; plist != NULL; plist = plist->next) {
        if (plist->owner == plugin &&
            ((plist->entry.cbaddr == cb.cbaddr && plist->context == context) ||
             (plist->entry.cbaddr == trampoline.cbaddr && cb.cbaddr == trampoline.cbaddr &&
              TRAMP_CTXT(plist->context) == TRAMP_CTXT(context)))) {
            qatomic_set(&((PandaCallbackEntry *)plist)->proc_mask, mask);
            if (panda_is_block_cb_type(type)) {
                panda_block_gates_update();
            }
            return true;
        }
    }
    return false;
}

bool panda_callback_set_proc_filter(void *plugin, panda_cb_type type, panda_cb cb,
                                    uint64_t mask)
{
    if (type >= PANDA_CB_LAST) {
        return false;
    }
    panda_cb_with_context trampoline = panda_get_cb_trampoline(type);
    return panda_callback_set_proc_filter_with_context(plugin, type, trampoline, &cb, mask);
}

uint64_t panda_callback_get_proc_filter(void *plugin, panda_cb_type type, panda_cb cb)
{
    if (type >= PANDA_CB_LAST) {
        return 0;
    }
    QEMU_LOCK_GUARD(&panda_cbs_lock);
    panda_cb_with_context trampoline = panda_get_cb_trampoline(type);
    for (panda_cb_list *plist = panda_cbs[type]; plist != NULL; plist = plist->next) {
        if (plist->owner == plugin &&
            (plist->entry.cbaddr == cb.cbaddr ||
             (plist->entry.cbaddr == trampoline.cbaddr &&
              ((panda_cb *)plist->context)->cbaddr == cb.cbaddr))) {
            return qatomic_read(&((PandaCallbackEntry *)plist)->proc_mask);
        }
    }
    return 0;
}

int panda_callback_type_status(panda_cb_type type, uint64_t mask, PandaWatchStatus *out)
{
    if (mask && (type >= PANDA_CB_LAST || !panda_callback_proc_filter_supported(type))) {
        out->state = PANDA_WATCH_UNAVAILABLE;
        out->code = PANDA_WHY_TYPE_UNFILTERABLE;
        out->source = "engine";
        snprintf(out->reason, sizeof(out->reason), "%s cannot carry a process filter: only the "
                 "block, instruction and memory execution callbacks can",
                 type < PANDA_CB_LAST ? callback_name(type) : "this callback type");
        return out->state;
    }
    return panda_proc_mask_status(mask, out);
}

int panda_callback_status(void *plugin, panda_cb_type type, panda_cb *cb, PandaWatchStatus *out)
{
    uint64_t mask = 0;
    bool found = false, enabled = false;

    if (type >= PANDA_CB_LAST || !cb) {
        return -ENOENT;
    }
    WITH_QEMU_LOCK_GUARD(&panda_cbs_lock) {
        panda_cb_with_context trampoline = panda_get_cb_trampoline(type);
        for (panda_cb_list *plist = panda_cbs[type]; plist != NULL && !found; plist = plist->next) {
            if (plist->owner == plugin &&
                (plist->entry.cbaddr == cb->cbaddr ||
                 (plist->entry.cbaddr == trampoline.cbaddr &&
                  ((panda_cb *)plist->context)->cbaddr == cb->cbaddr))) {
                found = true;
                enabled = plist->enabled;
                mask = qatomic_read(&((PandaCallbackEntry *)plist)->proc_mask);
            }
        }
    }
    if (!found) {
        return -ENOENT;
    }
    if (!enabled) {
        out->state = PANDA_WATCH_DISABLED;
        out->code = PANDA_WHY_DISABLED;
        out->source = "engine";
        snprintf(out->reason, sizeof(out->reason), "disabled (panda_disable_callback); "
                 "panda_enable_callback runs it again");
        return out->state;
    }
    return panda_callback_type_status(type, mask, out);
}

/**
 * @brief Enables the execution of the specified callback.
 *
 * This is done by setting the `enabled` flag to `true`. After enabling the
 * callback, it will execute in the same relative order as before having it
 * disabled.
 *
 * @note Enabling an unregistered callback will trigger an assertion error.
 */
void panda_enable_callback(void *plugin, panda_cb_type type, panda_cb cb) {
    panda_cb_with_context trampoline = panda_get_cb_trampoline(type);
    panda_enable_callback_with_context(plugin, type, trampoline, &cb);
}

/**
 * @brief Enables the execution of the specified callback.
 *
 * This is done by setting the `enabled` flag to `true`. After enabling the
 * callback, it will execute in the same relative order as before having it
 * disabled.
 *
 * @note Enabling an unregistered callback will trigger an assertion error.
 */
void panda_enable_callback_with_context(void *plugin, panda_cb_type type, panda_cb_with_context cb, void* context)
{
    bool found = false;
    QEMU_LOCK_GUARD(&panda_cbs_lock);
    if (panda_cbs[type] != NULL) {
        panda_cb_with_context trampoline = panda_get_cb_trampoline(type);
        for (panda_cb_list *plist = panda_cbs[type]; plist != NULL; plist = plist->next)
        {
            if (plist->owner == plugin && ((
                    (plist->entry.cbaddr) == cb.cbaddr && plist->context == context
                ) ||
                (
                    // if and only if it's a trampoline, it's safe to dereference the
                    // context in order to do an equality check
                    plist->entry.cbaddr == trampoline.cbaddr
                        && TRAMP_CTXT(plist->context) == TRAMP_CTXT(context)
                ))
            ) {
                found = true;
                const PandaCallbackEntry *entry = (const PandaCallbackEntry *)plist;
                if (!callback_mode_valid(type, entry->modes, entry->observe_only)) {
                    error_report("PANDA callback %s: enabling refused: %s", callback_name(type),
                                 panda_admit_reason(callback_admit(type, entry->modes,
                                                                   entry->observe_only)));
                    return;
                }
                qatomic_set(&plist->enabled, true);
                panda_cb_list_changed(type, true);

                // break out of the loop - the same plugin can register the same
                // callback only once
                break;
            }
        }
    }
    // no callback found to enable
    assert(found);
}

/**
 * @brief Unregisters all callbacks owned by this plugin.
 *
 * The register callbacks are removed from their respective callback lists.
 * This means that if they are registered again, their execution order may be
 * different.
 */
void panda_unregister_callbacks(void *plugin)
{
    QEMU_LOCK_GUARD(&panda_cbs_lock);
    for (int i = 0; i < PANDA_CB_LAST; i++) {
        bool was_registered = panda_cbs[i] != NULL;
        panda_cb_list *plist = panda_cbs[i];
        while (plist != NULL) {
            panda_cb_list *plist_next = plist->next;
            if (plist->owner == plugin) {
                // Unlink this entry (its own next stays: a walker on it goes on), free it later
                if (plist->prev) {
                    qatomic_set(&plist->prev->next, plist_next);
                } else {
                    qatomic_set(&panda_cbs[i], plist_next);
                }
                if (plist_next) {
                    plist_next->prev = plist->prev;
                }
                panda_cb_retire(plist);
            }
            plist = plist_next;
        }
        panda_cb_list_changed(i, was_registered);
    }
}

const char *panda_event_owner_name(void *owner)
{
    for (int i = 0; i < nb_panda_plugins; i++) {
        if (panda_plugins[i].plugin == owner) {
            return panda_plugins[i].name;
        }
    }
    return NULL;
}

/* A core callback list in an event listing: its subscribers are the registered callbacks. */
void panda_core_event_describe_subs(int type, GString *out, bool json)
{
    QEMU_LOCK_GUARD(&panda_cbs_lock);
    for (panda_cb_list *cb = panda_cbs[type]; cb; cb = cb->next) {
        const PandaCallbackEntry *entry = (const PandaCallbackEntry *)cb;
        const char *owner = panda_event_owner_name(cb->owner);
        panda_events_describe_sub(out, json, owner ? owner : "?",
                                  cb->enabled ? "active" : "disabled", "panda_register_callback",
                                  entry->observe_only ? "observe" : "mutate", entry->modes);
    }
}

/**
 * @brief Enables the specified plugin.
 *
 * This works by enabling all the callbacks previously registered by
 * the plugin. This means that when execution order of the callbacks
 * is preserved.
 */
void panda_enable_plugin(void *plugin)
{
    QEMU_LOCK_GUARD(&panda_cbs_lock);
    for (int i = 0; i < PANDA_CB_LAST; i++) {
        panda_cb_list *plist;
        plist = panda_cbs[i];
        while (plist != NULL) {
            if (plist->owner == plugin) {
                const PandaCallbackEntry *entry = (const PandaCallbackEntry *)plist;
                if (callback_mode_valid(i, entry->modes, entry->observe_only)) {
                    qatomic_set(&plist->enabled, true);
                } else {
                    error_report("PANDA callback %s: enabling refused: %s", callback_name(i),
                                 panda_admit_reason(callback_admit(i, entry->modes,
                                                                   entry->observe_only)));
                }
            }
            plist = plist->next;
        }
    }
    panda_block_cbs_changed();
}

/**
 * @brief Disables the specified plugin.
 *
 * This works by disabling all the callbacks registered by the plugin.
 * This means that when the plugin is re-enabled, the callback order
 * is preserved.
 */
void panda_disable_plugin(void *plugin)
{
    QEMU_LOCK_GUARD(&panda_cbs_lock);
    for (int i = 0; i < PANDA_CB_LAST; i++) {
        panda_cb_list *plist;
        plist = panda_cbs[i];
        while (plist != NULL) {
            if (plist->owner == plugin) {
                qatomic_set(&plist->enabled, false);
            }
            plist = plist->next;
        }
    }
    panda_block_cbs_changed();
}

/**
 * @brief Allows to navigate the callback linked list skipping disabled
 * callbacks.
 */
panda_cb_list *panda_cb_list_next(panda_cb_list *plist)
{
    return panda_cb_next_enabled(plist);
}

void panda_do_break_exec(void) {
  panda_please_break_exec = true;
}

bool panda_break_exec(void) {
    if (panda_please_break_exec) {
        panda_please_break_exec = false;
        return true;
    } else {
        return false;
    }

}

/* true (and cleared) if a flush was requested and has not run yet */
bool panda_flush_tb(void)
{
    return qatomic_xchg(&panda_please_flush_tb, false);
}

/* The vCPU this thread queued panda_flush_tb_work on, its own, until that work starts. Work
 * queued on a vCPU runs on the thread that runs the vCPU. */
static __thread CPUState *panda_flush_queued_self;

/* Exclusive work: no vCPU is executing translated code. With several requesters there are
 * several of these; the first to run flushes, the others find the flag clear. */
static void panda_flush_tb_work(CPUState *cpu, run_on_cpu_data unused)
{
    if (panda_flush_queued_self == cpu) {
        panda_flush_queued_self = NULL;
    }
    if (panda_flush_tb()) {
        panda_syscall_pair_flushing(cpu);
        tb_flush__exclusive_or_serial();
    }
}

/* The flush runs as exclusive work, so the CPU loop checks nothing for it. A requesting vCPU
 * queues the work on itself; a vCPU runs its queued work before it executes another TB, so it
 * runs no more guest code until a flush that comes after its request: its own work's, or one that
 * found the flag set by its request. A request from outside a vCPU (the main thread: a plugin
 * loaded, unloaded, or a consumer released while the vCPUs are paused) queues the work on every
 * vCPU, so that none of them executes a TB translated before the request: such a TB may call
 * into state or code that is gone once the request's caller returns. The first work to run
 * flushes, the others find the flag clear. The vCPUs are asked to leave their TBs, so the flush
 * comes before any more guest code runs anywhere (a callback registered from a hypercall sees
 * the very next block instrumented). Without a vCPU, or without TCG, nothing is translated and
 * there is nothing to flush. */
void panda_do_flush_tb(void)
{
    CPUState *self = current_cpu, *cpu;

    if (!first_cpu || !tcg_enabled()) {
        return;
    }
    qatomic_set_mb(&panda_please_flush_tb, true);   /* ordered after the change that asked for it */
    RCU_READ_LOCK_GUARD();
    if (!self || !qemu_cpu_is_self(self)) {
        CPU_FOREACH(cpu) {
            async_safe_run_on_cpu(cpu, panda_flush_tb_work, RUN_ON_CPU_NULL);
        }
    } else if (panda_flush_queued_self != self) {
        /* one queued on this vCPU and not yet started serves this request too */
        panda_flush_queued_self = self;
        async_safe_run_on_cpu(self, panda_flush_tb_work, RUN_ON_CPU_NULL);
    }
    CPU_FOREACH(cpu) {
        cpu_exit(cpu);
    }
}

void panda_enable_precise_pc(void)
{
    panda_update_pc = true;
}

void panda_disable_precise_pc(void)
{
    panda_update_pc = false;
}

void panda_enable_memcb(void)
{
    panda_use_memcb = true;
}

void panda_disable_memcb(void)
{
    panda_use_memcb = false;
}

#define PANDA_NO_CHAIN (CF_NO_GOTO_TB | CF_NO_GOTO_PTR)

/* Each vCPU's next TB lookup asks for TBs with or without chaining; nothing to flush. */
static void panda_set_tb_chaining(bool on)
{
    CPUState *cpu;

    qatomic_set(&panda_tb_chaining, on);
    RCU_READ_LOCK_GUARD();
    CPU_FOREACH(cpu) {
        if (on) {
            tcg_cflags_clear(cpu, PANDA_NO_CHAIN);
        } else {
            tcg_cflags_set(cpu, PANDA_NO_CHAIN);
        }
    }
}

void panda_vcpu_init_cflags(CPUState *cpu)
{
    if (!qatomic_read(&panda_tb_chaining)) {
        tcg_cflags_set(cpu, PANDA_NO_CHAIN);
    }
}

void panda_enable_tb_chaining(void)
{
    panda_set_tb_chaining(true);
}

void panda_disable_tb_chaining(void)
{
    panda_set_tb_chaining(false);
}

bool panda_tb_chaining_enabled(void)
{
    return qatomic_read(&panda_tb_chaining);
}

#ifdef CONFIG_LLVM

// Enable translating TCG -> LLVM and executing LLVM
void panda_enable_llvm(void) {
    panda_do_flush_tb();
    execute_llvm = 1;
    generate_llvm = 1;
    tcg_llvm_initialize();
}

// Enable translating TCG -> LLVM, but still execute TCG
void panda_enable_llvm_no_exec(void) {
    panda_do_flush_tb();
    execute_llvm = 0;
    generate_llvm = 1;
    tcg_llvm_initialize();
}

// Disable LLVM translation and execution
void panda_disable_llvm(void) {
    panda_do_flush_tb();
    execute_llvm = 0;
    generate_llvm = 0;
    tcg_llvm_destroy();
    tcg_llvm_translator = NULL;
}

// Enable LLVM helpers
void panda_enable_llvm_helpers(void) {
    init_llvm_helpers();
}

// Disable LLVM helpers
void panda_disable_llvm_helpers(void) {
    uninit_llvm_helpers();
}

// Flush results of latest LLVM bitcode to file
// Reccomend using a RAM-backed path (e.g. /dev/run/, /run/shm, or /dev/shm)
int panda_write_current_llvm_bitcode_to_file(const char* path) {
    int fd = open(path, O_RDWR | O_CREAT | O_TRUNC, S_IRUSR | S_IWUSR);
    if ((tcg_llvm_translator == 0) || (fd == -1)) {
        return -1;
    }

    tcg_llvm_write_module(tcg_llvm_translator, path);
    return 0;
}

uintptr_t panda_get_current_llvm_module(void) {
    return tcg_llvm_get_module_ptr(tcg_llvm_translator);
}
#endif

#ifdef DO_LATER
void panda_memsavep(FILE *f) {
#ifdef CONFIG_SOFTMMU
    if (!f) return;
    uint8_t mem_buf[TARGET_PAGE_SIZE];
    uint8_t zero_buf[TARGET_PAGE_SIZE];
    memset(zero_buf, 0, TARGET_PAGE_SIZE);
    int res;
    ram_addr_t addr;
    for (addr = 0; addr < ram_size; addr += TARGET_PAGE_SIZE) {
        res = panda_physical_memory_rw(addr, mem_buf, TARGET_PAGE_SIZE, 0);
        if (res == -1) { // I/O. Just fill page with zeroes.
            fwrite(zero_buf, TARGET_PAGE_SIZE, 1, f);
        }
        else {
            fwrite(mem_buf, TARGET_PAGE_SIZE, 1, f);
        }
    }
#endif
}

/**
 * @brief Stop and then quit the PANDA VM. Wraps QMP functions for plugins,
 * without having them to pull QMP headers.
 */
int panda_vm_quit(void) {
    qmp_stop(NULL); /* wait for any dumps to finish */
    qmp_quit(NULL); /* quit */
    return RRCTRL_OK;
}


/**
 * @brief Return the name of the current PANDA record/replay
 * 
 * @return char* 
 */
char* panda_get_rr_name(void){
    return rr_control.name;
}

#endif

// Parse out arguments and return them to caller
static panda_arg_list *panda_get_args_internal(const char *plugin_name, bool check_only) {
    panda_arg_list *ret = NULL;
    panda_arg *list = NULL;

    ret = g_new0(panda_arg_list, 1);
    if (ret == NULL) goto fail;

    int i;
    int nargs = 0;
    // one pass to get number of matching args
    for (i = 0; i < panda_argc; i++) {
        if (0 == strncmp(plugin_name, panda_argv[i], strlen(plugin_name))) {
            nargs++;
        }
    }

    if (nargs != 0) {
        ret->nargs = nargs;
        list = (panda_arg *) g_malloc(sizeof(panda_arg)*nargs);
        if (list == NULL) goto fail;
    }

    // Put plugin name in here so we can use it
    ret->plugin_name = g_strdup(plugin_name);

    // second pass to copy and parse each arg into key/value
    int ret_idx = 0;
    for (i = 0; i < panda_argc; i++) {
        if (0 == strncmp(plugin_name, panda_argv[i], strlen(plugin_name))) {
            list[ret_idx].argptr = g_strdup(panda_argv[i]);
            bool found_colon = false;
            bool found_equals = false;
            char *p;
            int j;
            for (p = list[ret_idx].argptr, j = 0;
                    *p != '\0' && j < 256; p++, j++) {
                if (*p == ':') {
                    *p = '\0';
                    list[ret_idx].key = p+1;
                    found_colon = true;
                }
                else if (*p == '=') {
                    *p = '\0';
                    list[ret_idx].value = p+1;
                    found_equals = true;
                    break;
                }
            }
            if (!found_colon) {
                // malformed argument
                goto fail;
            }
            if (!found_equals) {
                list[ret_idx].value = (char *) "";
            }
            ret_idx++;
        }
    }

    ret->list = list;

    for (i = 0; i < ret->nargs; i++) {
        if (strcmp(ret->list[i].key, "help") == 0) {
            panda_help_wanted = true;
            panda_abort_requested = true;
        }
    }

    if (check_only) {
        panda_free_args(ret);
        ret = NULL;
    }

    return ret;

fail:
    if (ret != NULL) g_free(ret);
    if (list != NULL) g_free(list);
    return NULL;
}

static void panda_args_set_help_wanted(const char *plugin_name) {
    panda_get_args_internal(plugin_name, true);
}

panda_arg_list *panda_get_args(const char *plugin_name) {
    return panda_get_args_internal(plugin_name, false);
}

static bool panda_parse_bool_internal(panda_arg_list *args, const char *argname, const char *help, bool required) {
    gchar *val = NULL;
    if (panda_help_wanted) goto help;
    if (!args) goto error_handling;
    for (int i = 0; i < args->nargs; i++) {
        if (g_ascii_strcasecmp(args->list[i].key, argname) == 0) {
            val = args->list[i].value;
            for (const gchar **vp=panda_bool_true_strings; *vp != NULL; vp++) {
                if (g_ascii_strcasecmp(*vp, val) == 0) return true;
            }
            for (const gchar **vp=panda_bool_false_strings; *vp != NULL; vp++) {
                if (g_ascii_strcasecmp(*vp, val) == 0) return false;
            }

            // argument name matched
            break;
        }
    }

error_handling:
    if (val != NULL) { // value provided but not in the list of accepted values
        LOG_ERROR(PANDA_MSG_FMT "FAILED to parse value \"%s\" for bool argument \"%s\"\n", PANDA_CORE_NAME, val, argname);
        panda_plugin_load_failed = true;
    }
    else if (required) { // value not provided but required
        LOG_ERROR(PANDA_MSG_FMT "ERROR finding required bool argument \"%s\"\n", PANDA_CORE_NAME, argname);
        LOG_ERROR(PANDA_MSG_FMT "help for \"%s\": %s\n", PANDA_CORE_NAME, argname, help);
        panda_plugin_load_failed = true;
    }
help:
    if (panda_help_wanted) {
        printf("%-20s%-24sOptional        %s (default=true)\n", args->plugin_name, argname, help);
    }

    // not found
    return false;
}

bool panda_parse_bool_req(panda_arg_list *args, const char *argname, const char *help) {
    bool ret= panda_parse_bool_internal(args, argname, help, true);
    if(panda_plugin_load_failed) abort(); // If a required arg is present but we can't parse, abort
    return ret;
}

bool panda_parse_bool_opt(panda_arg_list *args, const char *argname, const char *help) {
    bool ret= panda_parse_bool_internal(args, argname, help, false);
    if(panda_plugin_load_failed) abort(); // If the optional arg is present but we can't parse, abort
    return ret;
}

bool panda_parse_bool(panda_arg_list *args, const char *argname) {
    return panda_parse_bool_internal(args, argname, "Undocumented option. Complain to the developer!", false);
}

static target_ulong panda_parse_ulong_internal(panda_arg_list *args, const char *argname, target_ulong defval, const char *help, bool required) {
    if (panda_help_wanted) goto help;
    if (!args) goto error_handling;
    int i;
    for (i = 0; i < args->nargs; i++) {
        if (strcmp(args->list[i].key, argname) == 0) {
            return strtoul(args->list[i].value, NULL, 0);
        }
    }

error_handling:
    if (required) {
        LOG_ERROR("ERROR: plugin required ulong argument \"%s\" but you did not provide it\n", argname);
        LOG_ERROR(PANDA_MSG_FMT "Help for \"%s\": %s\n", PANDA_CORE_NAME, argname, help);
        panda_plugin_load_failed = true;
    }
help:
    if (panda_help_wanted) {
        if (required) printf("%-20s%-24sRequired        %s\n", args->plugin_name, argname, help);
        else printf("%-20s%-24sOptional        %s (default=" TARGET_FMT_ld ")\n", args->plugin_name, argname, help, defval);
    }

    return defval;
}

target_ulong panda_parse_ulong_req(panda_arg_list *args, const char *argname, const char *help) {
    return panda_parse_ulong_internal(args, argname, 0, help, true);
}

target_ulong panda_parse_ulong_opt(panda_arg_list *args, const char *argname, target_ulong defval, const char *help) {
    return panda_parse_ulong_internal(args, argname, defval, help, false);
}

target_ulong panda_parse_ulong(panda_arg_list *args, const char *argname, target_ulong defval) {
    return panda_parse_ulong_internal(args, argname, defval, "Undocumented option. Complain to the developer!", false);
}

static uint32_t panda_parse_uint32_internal(panda_arg_list *args, const char *argname, uint32_t defval, const char *help, bool required) {
    if (panda_help_wanted) goto help;
    if (!args) goto error_handling;
    int i;
    for (i = 0; i < args->nargs; i++) {
        if (strcmp(args->list[i].key, argname) == 0) {
            return strtoull(args->list[i].value, NULL, 0);
        }
    }

error_handling:
    if (required) {
        LOG_ERROR("ERROR: plugin required uint32 argument \"%s\" but you did not provide it\n", argname);
        LOG_ERROR("Help for \"%s\": %s\n", argname, help);
        panda_plugin_load_failed = true;
    }
help:
    if (panda_help_wanted) {
        if (required) printf("%-20s%-24sRequired        %s\n", args->plugin_name, argname, help);
        else printf("%-20s%-24sOptional        %s (default=%d)\n", args->plugin_name, argname, help, defval);
    }

    return defval;
}

uint32_t panda_parse_uint32_req(panda_arg_list *args, const char *argname, const char *help) {
    return panda_parse_uint32_internal(args, argname, 0, help, true);
}

uint32_t panda_parse_uint32_opt(panda_arg_list *args, const char *argname, uint32_t defval, const char *help) {
    return panda_parse_uint32_internal(args, argname, defval, help, false);
}

uint32_t panda_parse_uint32(panda_arg_list *args, const char *argname, uint32_t defval) {
    return panda_parse_uint32_internal(args, argname, defval, "Undocumented option. Complain to the developer!", false);
}

static uint64_t panda_parse_uint64_internal(panda_arg_list *args, const char *argname, uint64_t defval, const char *help, bool required) {
    if (panda_help_wanted) goto help;
    if (!args) goto error_handling;
    int i;
    for (i = 0; i < args->nargs; i++) {
        if (strcmp(args->list[i].key, argname) == 0) {
            return strtoull(args->list[i].value, NULL, 0);
        }
    }

error_handling:
    if (required) {
        LOG_ERROR("ERROR: plugin required uint64 argument \"%s\" but you did not provide it\n", argname);
        LOG_ERROR("Help for \"%s\": %s\n", argname, help);
        panda_plugin_load_failed = true;
    }
help:
    if (panda_help_wanted) {
        if (required) printf("%-20s%-24sRequired        %s)\n", args->plugin_name, argname, help);
        else printf("%-20s%-24sOptional        %s (default=%" PRId64 ")\n", args->plugin_name, argname, help, defval);
    }

    return defval;
}

uint64_t panda_parse_uint64_req(panda_arg_list *args, const char *argname, const char *help) {
    return panda_parse_uint64_internal(args, argname, 0, help, true);
}

uint64_t panda_parse_uint64_opt(panda_arg_list *args, const char *argname, uint64_t defval, const char *help) {
    return panda_parse_uint64_internal(args, argname, defval, help, false);
}

uint64_t panda_parse_uint64(panda_arg_list *args, const char *argname, uint64_t defval) {
    return panda_parse_uint64_internal(args, argname, defval, "Undocumented option. Complain to the developer!", false);
}

static double panda_parse_double_internal(panda_arg_list *args, const char *argname, double defval, const char *help, bool required) {
    if (panda_help_wanted) goto help;
    if (!args) goto error_handling;
    int i;
    for (i = 0; i < args->nargs; i++) {
        if (strcmp(args->list[i].key, argname) == 0) {
            return strtod(args->list[i].value, NULL);
        }
    }

error_handling:
    if (required) {
        LOG_ERROR("ERROR: plugin required double argument \"%s\" but you did not provide it\n", argname);
        LOG_ERROR("Help for \"%s\": %s\n", argname, help);
        panda_plugin_load_failed = true;
    }
help:
    if (panda_help_wanted) {
        if (required) printf("%-20s%-24sRequired        %s\n", args->plugin_name, argname, help);
        else printf("%-20s%-24sOptional        %s (default=%f)\n", args->plugin_name, argname, help, defval);
    }

    return defval;
}

double panda_parse_double_req(panda_arg_list *args, const char *argname, const char *help) {
    return panda_parse_double_internal(args, argname, 0, help, true);
}

double panda_parse_double_opt(panda_arg_list *args, const char *argname, double defval, const char *help) {
    return panda_parse_double_internal(args, argname, defval, help, false);
}

double panda_parse_double(panda_arg_list *args, const char *argname, double defval) {
    return panda_parse_double_internal(args, argname, defval, "Undocumented option. Complain to the developer!", false);
}

char** str_split(char* a_str, const char a_delim)  {
    char** result    = 0;
    size_t count     = 0;
    char* tmp        = a_str;
    char* last_comma = 0;
    char delim[2];
    delim[0] = a_delim;
    delim[1] = 0;
    /* Count how many elements will be extracted. */
    while (*tmp) {
        if (a_delim == *tmp) {
            count++;
            last_comma = tmp;
        }
        tmp++;
    }
    /* Add space for trailing token. */
    count += last_comma < (a_str + strlen(a_str) - 1);
    /* Add space for terminating null string so caller
       knows where the list of returned strings ends. */
    count++;
    result = malloc(sizeof(char*) * count);
    if (result) {
        size_t idx  = 0;
        char* token = strtok(a_str, delim);
        while (token)  {
            assert(idx < count);
            *(result + idx++) = strdup(token);
            token = strtok(0, delim);
        }
        assert(idx == count - 1);
        *(result + idx) = 0;
    }
    return result;
}


// Returns pointer to string inside arg list, freed when list is freed.
static const char *panda_parse_string_internal(panda_arg_list *args, const char *argname, const char *defval, const char *help, bool required) {
    if (panda_help_wanted) goto help;
    if (!args) goto error_handling;
    int i;
    for (i = 0; i < args->nargs; i++) {
        if (strcmp(args->list[i].key, argname) == 0) {
            return args->list[i].value;
        }
    }

error_handling:
    if (required) {
        LOG_ERROR("ERROR: plugin required string argument \"%s\" but you did not provide it\n", argname);
        LOG_ERROR("Help for \"%s\": %s\n", argname, help);
        panda_plugin_load_failed = true;
    }
help:
    if (panda_help_wanted) {
        if (required) printf("%-20s%-24sRequired        %s\n", args->plugin_name, argname, help);
        else printf("%-20s%-24sOptional        %s (default=\"%s\")\n", args->plugin_name, argname, help, defval);
    }

    return defval;
}

const char *panda_parse_string_req(panda_arg_list *args, const char *argname, const char *help) {
    return panda_parse_string_internal(args, argname, "", help, true);
}

const char *panda_parse_string_opt(panda_arg_list *args, const char *argname, const char *defval, const char *help) {
    return panda_parse_string_internal(args, argname, defval, help, false);
}

const char *panda_parse_string(panda_arg_list *args, const char *argname, const char *defval) {
    return panda_parse_string_internal(args, argname, defval, "Undocumented option. Complain to the developer!", false);
}

// Free a list of parsed arguments
void panda_free_args(panda_arg_list *args) {
    int i;
    if (!args) return;
    for (i = 0; i < args->nargs; i++) {
        g_free(args->list[i].argptr);
    }
    g_free(args->plugin_name);
    g_free(args);
}

#if defined(CONFIG_SOFTMMU) && defined(QMP_LATER)

// QMP

void qmp_load_plugin(bool has_file_name, const char *file_name, const char *plugin_name, bool has_plugin_args, const char *plugin_args, Error **errp);

void qmp_load_plugin(bool has_file_name, const char *file_name, const char *plugin_name, bool has_plugin_args, const char *plugin_args, Error **errp){

    if(!has_file_name)
        file_name = panda_plugin_path(plugin_name);

    if (has_plugin_args){
        gchar *args = g_strdup(plugin_args);
        char *args_start = args;
        char *args_end = args;

        while (args_end != NULL) {
            args_end = strchr(args_start, ',');
            if (args_end != NULL) *args_end = '\0';

            // panda_add_arg() currently always return true
            assert(panda_add_arg(plugin_name, args_start));

            args_start = args_end + 1;
        }

        g_free(args);
    }

    if(!panda_load_plugin(file_name, plugin_name)) {
        // TODO: do something with errp here?
    }

    if(!has_file_name)
        g_free((char *)file_name);
}
void qmp_unload_plugin(int64_t index, Error **errp);

void qmp_unload_plugin(int64_t index, Error **errp) {
    if (index >= nb_panda_plugins || index < 0) {
        // TODO: errp
    } else {
        panda_unload_plugin_idx(index);
    }
}

PandaPluginInfoList *qmp_list_plugins(Error **errp) {
    PandaPluginInfoList *head = NULL;
    int i;

    for (i = 0; i < nb_panda_plugins; i++) {
        PandaPluginInfoList *list_item = g_new0(typeof(*list_item), 1);
        PandaPluginInfo *plugin_item = g_new0(typeof(*plugin_item), 1);

        plugin_item->index = i;
        plugin_item->name = g_strdup(panda_plugins[i].name);
        plugin_item->address = (unsigned long) panda_plugins[i].plugin;

        list_item->value = plugin_item;
        list_item->next = head;
        head = list_item;
    }
    return head;
}

void qmp_plugin_cmd(const char * cmd, Error **errp) {

}

// HMP
void hmp_panda_load_plugin(Monitor *mon, const QDict *qdict) {
    Error *err;
    const char *file_name   = qdict_get_try_str(qdict, "file_name");
    const char *plugin_name = qdict_get_try_str(qdict, "plugin_name");
    const char *plugin_args = qdict_get_try_str(qdict, "plugin_args");
    bool has_file_name   = file_name ? true : false;
    bool has_plugin_args = plugin_args ? true : false;
    qmp_load_plugin(has_file_name, file_name, plugin_name, has_plugin_args, plugin_args, &err);
}

void hmp_panda_unload_plugin(Monitor *mon, const QDict *qdict) {
    Error *err;
    const int index = qdict_get_try_int(qdict, "index", -1);
    qmp_unload_plugin(index, &err);
}

void hmp_panda_list_plugins(Monitor *mon, const QDict *qdict) {
    Error *err;
    PandaPluginInfoList *plugin_item = qmp_list_plugins(&err);
    monitor_printf(mon, "idx\t%-20s\taddr\n", "name");
    while (plugin_item != NULL){
        monitor_printf(mon, "%" PRId64 "\t%-20s\t%" PRIx64 "\n",
                       plugin_item->value->index, plugin_item->value->name,
                       plugin_item->value->address);
        plugin_item = plugin_item->next;

    }
}

void hmp_panda_plugin_cmd(Monitor *mon, const QDict *qdict) {
    panda_cb_list *plist;
    const char *cmd = qdict_get_try_str(qdict, "cmd");
    for(plist = panda_cbs[PANDA_CB_MONITOR]; plist != NULL; plist = panda_cb_list_next(plist)) {
        if (plist->enabled){
            plist->entry.monitor(plist->context, mon, cmd);
        }
    }
}

#endif // CONFIG_SOFTMMU
