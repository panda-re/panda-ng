"""Small guest images for the arches no distribution cloud image covers: a linux_builder kernel, a
busybox initramfs and an empty qcow2 disk, ext2-formatted and mounted on /root, with a `root`
snapshot at the shell. They boot in seconds, so tests that only need a shell, a disk and
record/replay (taint, rr) can run on every arch.

Run: panda-python tests/mkbusybox.py <arch>... -o <dir> --kernels <dir> --busybox <dir>
  arch       x86_64 aarch64 armel mipsel mipseb mips64el mips64eb powerpc powerpc64 powerpc64le
             riscv32 riscv64 loongarch64 i386, or "all"
  --kernels  linux_builder's kernels, extracted (contains 6.13/); default $KERNEL_DIR. i386 has
             none: tests/busybox.sh i386 puts Debian 12's 686 kernel, the modules MODULES names and
             its ISF in debian-6.1/.
  --busybox  rehosting/busybox #dist (<arch>/busybox); default $BUSYBOX_DIST. It has no 32-bit
             powerpc or i386: put Debian's (busybox-static) at powerpc/busybox and i386/busybox
             (tests/busybox.sh fetches them).
  --kernel   another kernel than linux_builder's 6.13 (one arch only), e.g. an older one with its
             own ISF for tests/osi_isf_proc.py
  --no-snapshot  write the image without its root snapshot: enough for tests/testmachine.py
             machines, which boot it themselves (a kernel without the disk driver has no /root)
Writes busybox-<arch>.json, .qcow2 and .initrd to <dir>. The pins are engine/tests/guest/prepare.sh's
(linux_builder v4.0.1, rehosting/busybox eeba468aa), which also fetches them. As with
pandare2.mkimage, build the images with the PANDA that will run them: it takes the snapshot.
"""
import argparse
import gzip
import io
import json
import os
import struct
import sys
from os import path

PANDA_TEST = None   # the busybox-<arch> fixtures builder

# arch: (pandare2 arch, kernel, console, machine args, word size)
ARCHES = {
    "x86_64": ("x86_64", "bzImage.x86_64", "ttyS0", ["-M", "pc"], 64),
    "aarch64": ("aarch64", "zImage.arm64", "ttyAMA0", ["-M", "virt", "-cpu", "cortex-a57"], 64),
    "armel": ("arm", "zImage.armel", "ttyAMA0", ["-M", "virt"], 32),
    "mipsel": ("mipsel", "vmlinux.mipsel", "ttyS0", ["-M", "malta"], 32),
    "mipseb": ("mips", "vmlinux.mipseb", "ttyS0", ["-M", "malta"], 32),
    "mips64el": ("mips64el", "vmlinux.mips64el", "ttyS0", ["-M", "malta", "-cpu", "MIPS64R2-generic"], 64),
    "mips64eb": ("mips64", "vmlinux.mips64eb", "ttyS0", ["-M", "malta", "-cpu", "MIPS64R2-generic"], 64),
    "powerpc64": ("ppc64", "vmlinux.powerpc64", "hvc0", ["-M", "pseries", "-cpu", "power9"], 64),
    "powerpc64le": ("ppc64", "vmlinux.powerpc64le", "hvc0", ["-M", "pseries", "-cpu", "power9"], 64),
    "riscv32": ("riscv32", "Image.riscv32", "ttyS0", ["-M", "virt"], 32),
    "riscv64": ("riscv64", "Image.riscv64", "ttyS0", ["-M", "virt"], 64),
    "powerpc": ("ppc", "vmlinux.powerpc", "ttyS0", ["-M", "ppce500", "-cpu", "e500mc"], 32),
    "loongarch64": ("loongarch64", "vmlinuz.efi.loongarch64", "ttyS0",
                    ["-M", "virt", "-cpu", "la464", "-bios", "{biospath}/edk2-loongarch64-code.fd"], 64),
    "i386": ("i386", "bzImage.i386", "ttyS0", ["-M", "pc"], 32),
}

# The kernel's directory under --kernels, where it isn't linux_builder's 6.13.
KERNEL_SUBDIR = {"i386": "debian-6.1"}
KERNEL_DESC = {"i386": "Debian 12 6.1 686"}
# Modules the initramfs loads, in order, from <kernel dir>/modules/<name>.ko: Debian's kernel builds
# the disk and its file system as modules.
MODULES = {"i386": ["virtio", "virtio_ring", "virtio_pci_legacy_dev", "virtio_pci_modern_dev", "virtio_pci",
                    "virtio_blk", "crc16", "crc32c_generic", "mbcache", "jbd2", "ext4"]}

# The disk device, where pandare2's default for the arch doesn't fit the kernel: linux_builder's
# x86_64 kernel has no ATA driver.
DISK = {"x86_64": "virtio-blk-pci", "powerpc": "virtio-blk-pci", "i386": "virtio-blk-pci"}

INIT = """#!/bin/sh
/bin/busybox --install -s /bin
export PATH=/bin HOME=/root
{insmod}mount -t proc proc /proc
mount -t sysfs sys /sys
mount -t devtmpfs dev /dev 2>/dev/null
mkdir -p /dev/shm && mount -t tmpfs shm /dev/shm
cd /root
export PS1='root@{arch}:~# '
while true; do sh -i </dev/console >/dev/console 2>&1; done
"""


def cpio_newc(entries):
    """A gzipped newc cpio archive of (name, mode, data) entries (data: bytes, or a link target)."""
    out = io.BytesIO()
    for ino, (name, mode, data) in enumerate(entries + [("TRAILER!!!", 0, b"")], 1):
        nb = name.encode() + b"\0"
        hdr = b"070701" + b"".join(b"%08X" % v for v in (
            ino, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(nb), 0))
        out.write(hdr + nb + b"\0" * (-(len(hdr) + len(nb)) % 4))
        out.write(data + b"\0" * (-len(data) % 4))
    return gzip.compress(out.getvalue(), 9)


def empty_qcow2(file, size):
    """An empty qcow2 (version 3, 64 KiB clusters): header, refcount table, refcount block, L1."""
    c = 1 << 16
    l1_size = -(-size // (c * (c // 8)))
    hdr = struct.pack(">4sIQIIQIIQQIIQQQQII", b"QFI\xfb", 3, 0, 0, 16, size, 0, l1_size, 3 * c,
                      c, 1, 0, 0, 0, 0, 0, 4, 104)
    with open(file, "wb") as f:
        f.write(hdr + b"\0" * 8)                     # no header extensions
        f.seek(c)
        f.write(struct.pack(">Q", 2 * c))            # refcount table -> block at cluster 2
        f.seek(2 * c)
        f.write(struct.pack(">4H", 1, 1, 1, 1))      # clusters 0-3 in use
        f.truncate(4 * c)                            # L1 at cluster 3: all zero


def build(arch, out_dir, kernels, busybox, kernel=None, dtb_randomness=True):
    parch, kfile, console, machine, bits = ARCHES[arch]
    if not dtb_randomness:
        machine = [m + ",dtb-randomness=off" if m == "virt" else m for m in machine]
    name = f"busybox-{arch}"
    default = path.join(kernels or "", KERNEL_SUBDIR.get(arch, "6.13"), kfile)
    kernel = kernel or default
    bb = open(path.join(busybox, arch, "busybox"), "rb").read()
    dirs = ["bin", "dev", "proc", "sys", "tmp", "root", "var", "var/tmp"]
    mods = MODULES.get(arch, []) if kernel == default else []
    if mods:
        dirs += ["lib", "lib/modules"]
    initrd = path.abspath(path.join(out_dir, name + ".initrd"))
    with open(initrd, "wb") as f:
        f.write(cpio_newc([(d, 0o40755, b"") for d in dirs] + [
            ("bin/busybox", 0o100755, bb), ("bin/sh", 0o120777, b"busybox"),
            ("init", 0o100755, INIT.format(arch=arch, insmod=f"for m in {' '.join(mods)}; do insmod /lib/modules/$m.ko; done\n" if mods else "").encode())] + [
            (f"lib/modules/{m}.ko", 0o100644, open(path.join(path.dirname(kernel), "modules", m + ".ko"), "rb").read())
            for m in mods]))
    qcow = path.join(out_dir, name + ".qcow2")
    empty_qcow2(qcow, 64 << 20)
    desc = {
        "arch": parch, "os": f"linux-{bits}-generic", "prompt": f"root@{arch}:~# ", "cdrom": None,
        "snapshot": "root", "url": None, "alternate_urls": None, "extra_files": None,
        "qcow": path.basename(qcow), "default_mem": "512M",
        "extra_args": machine + ["-kernel", path.abspath(kernel), "-initrd", initrd,
                                 "-append", f"console={console} rdinit=/init panic=-1 quiet",
                                 "-display", "none", "-net", "none", "-no-reboot"],
        "hashes": None, "source": None, "isf": None, "kconf_file": None, "disk_device": DISK.get(arch),
        "description": f"{KERNEL_DESC.get(arch, 'linux_builder 6.13') if kernel == default else path.basename(kernel)} "
                       f"{arch} kernel, "
                       "busybox initramfs, /root on ext2",
    }
    jpath = path.join(out_dir, name + ".json")
    with open(jpath, "w") as f:
        json.dump(desc, f, indent=1)
    return jpath


def snapshot(jpath):
    """In a child process (one Panda per process): format the disk, mount it on /root, savevm."""
    from pandare2 import Panda
    panda = Panda(generic=jpath, capabilities=["record"])

    @panda.queue_blocking
    def snap():
        panda.serial_console.expect(timeout=300)
        out = panda.run_serial_cmd(
            "for d in vda sda; do [ -b /dev/$d ] && break; done; "
            "mke2fs -q /dev/$d && mount -t ext2 /dev/$d /root && cd /root && "
            "echo 1 > /proc/sys/kernel/printk && sync && grep -c ' /root ext2' /proc/mounts", timeout=120)
        ok = out.strip().endswith("1")
        if ok:
            panda.run_monitor_cmd("savevm root")
        print(f"{jpath}: {'snapshot root' if ok else 'disk not mounted: ' + out}", flush=True)
        panda.end_analysis()
        if not ok:
            os._exit(1)

    panda.run()


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("arch", nargs="+")
    p.add_argument("-o", "--out", required=True)
    p.add_argument("--kernels", default=os.environ.get("KERNEL_DIR"))
    p.add_argument("--busybox", default=os.environ.get("BUSYBOX_DIST"))
    p.add_argument("--kernel")
    p.add_argument("--no-snapshot", action="store_true")
    # An arm64 kernel that reads /chosen/rng-seed but maps the early FDT read-only (Debian's
    # 4.19.249, for one) faults clearing the seed, before the console is up, and panics. Without
    # the seeds an arm64 kernel boots without KASLR.
    p.add_argument("--no-dtb-randomness", action="store_true",
                   help="virt machines: no rng-seed or kaslr-seed in the device tree")
    p.add_argument("--snapshot-only", help=argparse.SUPPRESS)
    a = p.parse_args()
    if a.snapshot_only:
        snapshot(a.snapshot_only)
        return
    if not (a.kernels or a.kernel) or not a.busybox:
        p.error("--kernels (or --kernel) and --busybox (or KERNEL_DIR and BUSYBOX_DIST) are required")
    arches = list(ARCHES) if a.arch == ["all"] else a.arch
    if a.kernel and len(arches) != 1:
        p.error("--kernel is for one arch")
    os.makedirs(a.out, exist_ok=True)
    import subprocess
    failed = []
    for arch in arches:
        jpath = build(arch, a.out, a.kernels, a.busybox, a.kernel and path.abspath(a.kernel),
                      dtb_randomness=not a.no_dtb_randomness)
        if a.no_snapshot:
            continue
        rc = subprocess.run([sys.executable, __file__, "x", "-o", a.out, "--snapshot-only", jpath]).returncode
        if rc:
            failed.append(arch)
    if failed:
        sys.exit(f"no snapshot for: {' '.join(failed)}")


if __name__ == "__main__":
    main()
