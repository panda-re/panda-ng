#pragma once

// BEGIN_PYPANDA_NEEDS_THIS -- do not delete this comment bc pypanda
// api autogen needs it.  And don't put any compiler directives
// between this and END_PYPANDA_NEEDS_THIS except includes of other
// files in this directory that contain subsections like this one.

// The capability report as JSON: each capability's status, strategy, inputs (with their
// provenance) and the strategies considered, and whether the ISF is paired with the running
// kernel. Valid until the next call.
const char *osi_isf_report(void);

// 2: available, 1: available from untrusted inputs (allow_untrusted), 0: not available (also
// before the ISF is paired with the kernel, or when it doesn't match, or for lifecycle,
// exit_codes, reparent and pid_reuse without lifecycle=true), -1: no such capability.
int osi_isf_capability(const char *name);

// Facts about process pid (its thread group) as JSON: which is a comma-separated list of threads,
// cmdline, environ, exe, fs, creds, caps, files, vmas, or "all". A fact that isn't available is
// {"unavailable": "<why>"}. With start_time not 0, the process must have started then (a pid
// reused since is another process). NULL before the ISF is paired with the kernel. Free the
// result with osi_isf_free.
char *osi_isf_facts(CPUState *cpu, int32_t pid, uint64_t start_time, const char *which);
void osi_isf_free(char *s);

// The current process's key (its pid and start time; ids are reused, start times are not).
// Cheap: kept per CPU between task switches and execs. false before the ISF is paired or without
// a current task; *start_time is 0 when start times aren't available.
bool osi_isf_current_process_key(CPUState *cpu, int32_t *pid, uint64_t *start_time);

// The current process's name (comm) into buf (len bytes, NUL-terminated). false as above.
bool osi_isf_current_process_name(CPUState *cpu, char *buf, size_t len);

// The program files mapped in the process of task taskd (0: the current task): one entry per
// file, by lowest address, with the extent of its executable mappings. Sets *count; NULL when
// there are none or mappings aren't available. Free with osi_isf_free_images.
OsiIsfImage *osi_isf_get_images(CPUState *cpu, uint64_t taskd, uint32_t *count);
void osi_isf_free_images(OsiIsfImage *images, uint32_t count);

// END_PYPANDA_NEEDS_THIS -- do not delete this comment!
