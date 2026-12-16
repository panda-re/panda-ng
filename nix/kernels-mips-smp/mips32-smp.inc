/* Several CPUs on QEMU's malta as the MT VPEs of a 34K (-cpu 34Kf -smp N).
 * MT SMP needs MIPS32 release 2, so these kernels do not run on release 1 CPUs;
 * linux_builder's mipsel/mipseb kernels stay release 1. */
CONFIG_CPU_MIPS32_R2=y
CONFIG_MIPS_MT_SMP=y
CONFIG_NR_CPUS=8
