# The 32-bit MIPS SMP test kernels: linux_builder's 6.13 mipsel and mipseb kernels (its patch
# series, configs and toolchains, pinned below to the release tests/busybox.sh downloads) with
# mips32-smp.inc on top: MIPS32 release 2 and MT SMP, so a malta with -cpu 34Kf boots several
# VPEs (tests/testmachine.py, smp_kernel and smp_args). linux_builder's own mipsel/mipseb kernels
# are release 1 and boot one CPU. Laid out as tests/busybox.sh's download directory expects:
#   kernels/6.13/vmlinux.<arch>_smp, cosi.<arch>_smp.json.xz (its ISF), config.<arch>_smp
# Built with linux_builder's flake (its own lock: nixpkgs, kernelsmith), x86_64-linux only.
{ arch }:
let
  rev = "b87fad4abe85c6f6cdee0ab9e892f9bee5d21798"; # v4.0.1, tests/busybox.sh's LB_VERSION
  narHash = "sha256-oLZVUeaYA6mO1aCZeE24LM1qUVY13NPHS54wrIA45So=";
  lb = builtins.getFlake "github:rehosting/linux_builder/${rev}?narHash=${narHash}";
  pkgs = lb.inputs.nixpkgs.legacyPackages.x86_64-linux;
  version = "6.13";
  target = "${arch}_smp";
  mkKernel = import "${lb}/nix/kernel.nix" {
    inherit pkgs;
    inherit (lb.inputs) kernelsmith;
  };
  configLib = import "${lb}/nix/config.nix" { inherit pkgs; };
  # linux_builder's configs with the variant beside its base: configs/6.13/<arch>_smp includes
  # configs/6.13/<arch>, then mips32-smp.inc.
  configs = pkgs.runCommand "linux-builder-configs-${target}" { } ''
    cp -r ${lb}/configs $out
    chmod -R u+w $out
    cp ${./mips32-smp.inc} $out/${version}/mips32-smp.inc
    printf '#include "%s"\n#include "mips32-smp.inc"\n' ${arch} > $out/${version}/${target}
  '';
  # Built as the base target (its ARCH, toolchain and artifact names), from the variant's config.
  kernel = mkKernel {
    inherit version;
    target = arch;
    src = lb.sources.${version};
    config = configLib.rawConfig {
      configsSrc = configs;
      inherit version target;
    };
  };
in
pkgs.runCommand "kernel-${arch}-smp-${version}"
  {
    nativeBuildInputs = [
      lb.packages.x86_64-linux.dwarf2json
      pkgs.xz
    ];
  }
  ''
    d=$out/kernels/${version}
    mkdir -p $d
    cp ${kernel}/vmlinux.${arch} $d/vmlinux.${target}
    cp ${kernel.dev}/.config $d/config.${target}
    dwarf2json linux --elf ${kernel.vmlinux}/vmlinux.${arch} | xz -c > $d/cosi.${target}.json.xz
    grep -qx CONFIG_MIPS_MT_SMP=y $d/config.${target}
    grep -qx CONFIG_CPU_MIPS32_R2=y $d/config.${target}
  ''
