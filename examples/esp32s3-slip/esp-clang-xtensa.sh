#!/usr/bin/env bash
# Wrapper around esp-clang that passes -mtext-section-literals for Xtensa ESP32-S3
# so LLVM emits literal pools inline in .text.<fn> instead of .rodata.<fn>.literal.
set -euo pipefail
ESP_CLANG="${ESP_CLANG:-/home/mutatrum/.espressif/tools/esp-clang/esp-20.1.1_20250829/esp-clang/bin/clang}"
exec "${ESP_CLANG}" -mtext-section-literals "$@"
