#pragma once

#include <stdbool.h>

// BEGIN_PYPANDA_NEEDS_THIS -- do not delete this comment bc pypanda
// api autogen needs it.  And don't put any compiler directives
// between this and END_PYPANDA_NEEDS_THIS except includes of other
// files in this directory that contain subsections like this one.

// Finish the database now, as unloading the plugin would: stop logging, write every buffered call,
// the calls left without a return (UNPAIRED) and the meta table, and close it. Call it while the
// guest is stopped (after run() returns, or from the main loop). The plugin logs nothing more; a
// later unload only frees it. Returns false if the database was already finished.
bool syscalls_logger_flush(void);

// END_PYPANDA_NEEDS_THIS -- do not delete this comment!
