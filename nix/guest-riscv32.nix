# The riscv32 test guest: Linux (nixpkgs' linux_latest source, the one syscalls2's tables come
# from; rv32_defconfig, SMP) with its ISF, and a static busybox, laid out as tests/busybox.sh's
# download directory expects:
#   kernels/6.13/Image.riscv32, kernels/6.13/cosi.riscv32.json.xz, busybox/riscv32/busybox
# (the 6.13 directory is linux_builder's layout; the riscv32 kernel in it is linux_latest's).
# linux_builder ships no 32-bit riscv kernel, so the flake builds this one (tests/busybox.sh
# copies it in). The options are linux_builder's that the tests rely on: DWARF for the ISF,
# KALLSYMS_ALL, ftrace's syscall events, devtmpfs, virtio, initrd; no preemption (as linux_builder's
# kernels: syscall_truth's ftrace order).
# Symbol count: riscv's assembler keeps every local label a relocation names (relaxation), DWARF's
# included, and an ELF32 relocation's symbol index has 24 bits. rv32_defconfig with full debug info
# overflows it in vmlinux.o (modpost then reports exported local symbols and references to .LVL
# labels). So: no variable locations (-fno-var-tracking: the ISF needs types and symbols only),
# debug strings inline where that is no bigger (-fno-merge-debug-strings), and no built-in sound,
# USB, MMC, ATA or NFS.
{ pkgs }:
let
  cross = pkgs.pkgsCross.riscv32.pkgsStatic;
  cc = cross.stdenv.cc;
  make = "make ARCH=riscv CROSS_COMPILE=${cc.targetPrefix} \"KCFLAGS=-Wno-error -fno-var-tracking -fno-merge-debug-strings\"";
  # hwclock calls settimeofday, which rv32 (time64 system calls only) does not have.
  busybox = cross.busybox.override { extraConfig = "CONFIG_HWCLOCK n"; };
  kernel = pkgs.stdenv.mkDerivation {
    pname = "linux-riscv32-guest";
    inherit (pkgs.linux_latest) version src;
    nativeBuildInputs = with pkgs; [
      cc
      bc
      bison
      flex
      perl
      python3
      openssl
      elfutils
      dwarf2json
      xz
    ];
    hardeningDisable = [ "all" ];
    dontStrip = true;
    postPatch = "patchShebangs scripts";
    configurePhase = ''
      runHook preConfigure
      ${make} rv32_defconfig
      scripts/config -e SMP --set-val NR_CPUS 8 \
        -d DEBUG_INFO_NONE -e DEBUG_INFO -e DEBUG_INFO_DWARF4 -d DEBUG_INFO_REDUCED \
        -e KALLSYMS -e KALLSYMS_ALL -e FTRACE -e FTRACE_SYSCALLS -e GENERIC_TRACER \
        -e DEVTMPFS -e DEVTMPFS_MOUNT -e BLK_DEV_INITRD -e RD_GZIP -e TMPFS \
        -e EXT4_FS -e EXT4_USE_FOR_EXT2 -e VIRTIO_BLK -e VIRTIO_MMIO -e VIRTIO_PCI \
        -e SERIAL_8250 -e SERIAL_8250_CONSOLE -e SERIAL_OF_PLATFORM -d WERROR \
        -e PREEMPT_NONE -d PREEMPT_VOLUNTARY -d PREEMPT \
        -d SOUND -d USB_SUPPORT -d MMC -d ATA -d NFS_FS -d MEDIA_SUPPORT -d DRM
      ${make} olddefconfig
      runHook postConfigure
    '';
    buildPhase = ''
      runHook preBuild
      ${make} -j$NIX_BUILD_CORES Image vmlinux
      runHook postBuild
    '';
    installPhase = ''
      runHook preInstall
      mkdir -p $out/kernels/6.13
      cp arch/riscv/boot/Image $out/kernels/6.13/Image.riscv32
      cp .config $out/kernels/6.13/config.riscv32
      dwarf2json linux --elf vmlinux | xz -c > $out/kernels/6.13/cosi.riscv32.json.xz
      runHook postInstall
    '';
  };
in
pkgs.runCommand "guest-riscv32" { } ''
  mkdir -p $out/busybox/riscv32
  cp -r ${kernel}/kernels $out/
  cp ${busybox}/bin/busybox $out/busybox/riscv32/busybox
''
