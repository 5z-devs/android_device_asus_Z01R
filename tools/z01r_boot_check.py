#!/usr/bin/env python3
"""Verify Z01R's boot.img carries the kernel and the init rc this tree builds.

Unpacks out/target/product/Z01R/boot.img, then compares the kernel blob against
out/target/product/Z01R/kernel and the ramdisk's
system/etc/init/init.recovery.qcom.rc against device/asus/Z01R/init/init.recovery.qcom.rc.

Exit: 0 both match, 1 a mismatch, 2 a missing file, missing tool or ramdisk this
script cannot unpack (it handles gzip + newc cpio, which is what this device
builds).
"""

import argparse
import gzip
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time

DEVICE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # device/asus/Z01R
RC_PATH = "system/etc/init/init.recovery.qcom.rc"


def sha_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def find_tree(start):
    """Nearest directory at or above `start` that holds build/envsetup.sh."""
    d = start
    while True:
        if os.path.isfile(os.path.join(d, "build/envsetup.sh")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def ramdisk_member(ramdisk, member):
    """Contents of `member` in a gzip'd newc cpio archive, or None."""
    with open(ramdisk, "rb") as f:
        data = f.read()
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    elif data[:6] not in (b"070701", b"070702"):
        raise RuntimeError("ramdisk is not gzip + newc cpio (lz4/zstd unsupported)")

    off, total, found = 0, len(data), None
    while off + 110 <= total and data[off : off + 6] in (b"070701", b"070702"):
        size = int(data[off + 54 : off + 62], 16)
        namesize = int(data[off + 94 : off + 102], 16)
        name = data[off + 110 : off + 110 + namesize - 1].decode("utf-8", "replace")
        off = (off + 110 + namesize + 3) & ~3
        if name == "TRAILER!!!":
            break
        body = data[off : off + size]
        off = (off + size + 3) & ~3
        if name == member:
            found = body  # hardlink entries carry the data on the last one
    return found


def main():
    tree = os.environ.get("ANDROID_TREE") or find_tree(DEVICE)
    if not tree:
        print("ERROR: no Android tree above %s; set ANDROID_TREE" % DEVICE, file=sys.stderr)
        return 2

    product_out = os.path.join(tree, "out/target/product/Z01R")
    kernel_ref = os.path.join(product_out, "kernel")
    rc_src = os.path.join(DEVICE, "init/init.recovery.qcom.rc")

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--boot-img", default=os.path.join(product_out, "boot.img"))
    args = ap.parse_args()
    boot_img = os.path.abspath(args.boot_img)

    for path in (boot_img, kernel_ref, rc_src):
        if not os.path.isfile(path):
            print("ERROR: missing %s" % path, file=sys.stderr)
            return 2

    unpacker = os.path.join(tree, "system/tools/mkbootimg/unpack_bootimg.py")
    if not os.path.isfile(unpacker):
        unpacker = shutil.which("unpack_bootimg")
    if not unpacker:
        print("ERROR: no unpack_bootimg (tree script or PATH)", file=sys.stderr)
        return 2

    st = os.stat(boot_img)
    print("boot.img  %s" % boot_img)
    print(
        "          %d B, mtime %s, sha256 %s"
        % (
            st.st_size,
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
            sha_of(boot_img),
        )
    )

    failures = []
    with tempfile.TemporaryDirectory(prefix="z01r-boot-check-") as tmp:
        proc = subprocess.run(
            [unpacker, "--boot_img", boot_img, "--out", tmp],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            print("ERROR: unpack_bootimg: %s" % (proc.stderr or proc.stdout).strip(),
                  file=sys.stderr)
            return 2
        info = dict(l.split(": ", 1) for l in proc.stdout.splitlines() if ": " in l)
        print(
            "          header v%s, kernel %s B, ramdisk %s B"
            % (
                info.get("boot image header version", "?"),
                info.get("kernel_size", "?"),
                info.get("ramdisk size", "?"),
            )
        )

        kernel = os.path.join(tmp, "kernel")
        if os.path.isfile(kernel) and sha_of(kernel) == sha_of(kernel_ref):
            print("\nPASS  kernel   %s" % sha_of(kernel_ref))
        else:
            print("\nFAIL  kernel   boot.img %s (%s B)"
                  % (sha_of(kernel) if os.path.isfile(kernel) else "missing",
                     os.path.getsize(kernel) if os.path.isfile(kernel) else 0))
            print("               != tree   %s (%d B) %s"
                  % (sha_of(kernel_ref), os.path.getsize(kernel_ref),
                     os.path.relpath(kernel_ref, tree)))
            failures.append("kernel")

        ramdisk = os.path.join(tmp, "ramdisk")
        want = open(rc_src, "rb").read()
        try:
            got = ramdisk_member(ramdisk, RC_PATH) if os.path.isfile(ramdisk) else None
        except (RuntimeError, OSError) as exc:
            print("ERROR: %s" % exc, file=sys.stderr)
            return 2
        if got is None:
            print("\nFAIL  ramdisk  %s not in the ramdisk" % RC_PATH)
            failures.append("ramdisk rc")
        elif got == want:
            print("\nPASS  ramdisk  %s %s" % (RC_PATH, hashlib.sha256(got).hexdigest()))
        else:
            print("\nFAIL  ramdisk  %s %s (%d B)"
                  % (RC_PATH, hashlib.sha256(got).hexdigest(), len(got)))
            print("               != source %s (%d B) %s"
                  % (hashlib.sha256(want).hexdigest(), len(want), os.path.relpath(rc_src, tree)))
            failures.append("ramdisk rc")

    if failures:
        print("\nRESULT: FAIL (%s) — rebuild before flashing this image."
              % ", ".join(failures))
        return 1
    print("\nRESULT: PASS — boot.img carries the current kernel and the current rc.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
