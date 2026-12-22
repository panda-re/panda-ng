#include <stdio.h>
#include <stdint.h>
#include <assert.h>
#include <dlfcn.h>
#include <glib.h>
#include "panda.h"
#include "syscalls2_info.h"
#include "syscalls_ext_typedefs.h"
#include "syscalls2_int_fns.h"

#if defined(_WIN32) || defined(_WIN64)
    #define HOST_DLL_EXTENSION ".dll"
#elif defined(__APPLE__) && defined(__MACH__)
    #define HOST_DLL_EXTENSION ".dylib"
#else
    #define HOST_DLL_EXTENSION ".so"
#endif

void load_syscall_info(const gchar *arch, syscall_info_t **syscall_info, syscall_meta_t **syscall_meta) {
    gchar *syscall_info_dlname = NULL;

    assert((panda_os_bits == 32) || (panda_os_bits == 64));
    syscall_info_dlname = g_strdup_printf("%s/lib%s_dso_info_%s_%s" HOST_DLL_EXTENSION, PLUGIN_NAME, PLUGIN_NAME, panda_os_family, arch);

    dlerror();  // clear errors

    char* sys_info_dlname_path = panda_shared_library_path(syscall_info_dlname);
    if (sys_info_dlname_path == NULL) {
        fprintf(stderr, "Could not find %s\n", syscall_info_dlname);
    }

    void *syscall_info_dl = dlopen(sys_info_dlname_path, RTLD_NOW|RTLD_NODELETE);
    if (syscall_info_dl == NULL) {
        LOG_ERROR("%s", dlerror());
        g_free(syscall_info_dlname);
    }

    dlerror();  // clear errors
    *syscall_info = (syscall_info_t *)dlsym(syscall_info_dl, "__syscall_info_a");
    if (*syscall_info == NULL) {
        LOG_ERROR("%s", dlerror());
        dlclose(syscall_info_dl);
        g_free(syscall_info_dlname);
    }

    dlerror();  // clear errors
    *syscall_meta = (syscall_meta_t *)dlsym(syscall_info_dl, "__syscall_meta");
    if (*syscall_meta == NULL) {
        LOG_ERROR("%s", dlerror());
        dlclose(syscall_info_dl);
        g_free(syscall_info_dlname);
    }

    LOG_INFO("loaded syscalls info from %s", syscall_info_dlname);
    dlclose(syscall_info_dl);
    g_free(syscall_info_dlname);
}

/* vim:set tabstop=4 softtabstop=4 expandtab: */
