#!/usr/bin/env python3
"""Rename esp-clang `.rodata.<name>.literal` sections to `.literal.<name>` in an Xtensa staticlib.

ESP-IDF's default linker script places `.literal*` in `.flash.text` (within Xtensa `l32r`
-256 KiB PC-relative range) but places `.rodata.*` in `.flash.rodata` (DROM, out of range).
"""

import os
import subprocess
import sys
import tempfile


def fix_archive(archive_path: str) -> int:
    archive_path = os.path.abspath(archive_path)
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["xtensa-esp32s3-elf-ar", "x", archive_path], cwd=tmp, check=True)
        objs = sorted(f for f in os.listdir(tmp) if f.endswith(".o"))
        renamed_total = 0
        for obj in objs:
            obj_path = os.path.join(tmp, obj)
            out = subprocess.check_output(
                ["xtensa-esp32s3-elf-objdump", "-h", obj_path], text=True
            )
            renames = []
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[1].startswith(".rodata.") and parts[1].endswith(".literal"):
                    old = parts[1]
                    stem = old[len(".rodata.") : -len(".literal")]
                    new = f".literal.{stem}"
                    renames.extend(["--rename-section", f"{old}={new}"])
                    renamed_total += 1
            if renames:
                subprocess.run(["xtensa-esp32s3-elf-objcopy", *renames, obj_path], check=True)
        if renamed_total > 0:
            subprocess.run(["xtensa-esp32s3-elf-ar", "rcs", archive_path, *objs], cwd=tmp, check=True)
        print(f"Renamed {renamed_total} Xtensa .rodata.*.literal section(s) in {archive_path}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(f"usage: {sys.argv[0]} <archive.a>", file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(fix_archive(sys.argv[1]))
