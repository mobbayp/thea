# Freestanding x86-64 Page Metadata Microbenchmark (Archived)

> **Archived:** This microbenchmark was written for the removed AnorOS guest kernel (`os/kernel/memory/virtual.th`, `os/kernel/memory/bytes.th`) and the legacy pre-LLVM `--target freestanding-x86_64` / `linux_recovery_host.py freestanding-x86_64-object` backend flags, which are no longer part of the unified LLVM 23 compiler.

The C, Rust, and Thea source kernels (`retag.c`, `retag.rs`, `retag.th`, `copy.c`, `copy.rs`) remain here for historical reference. For current freestanding `no_alloc` / `no_block` usage, see [`docs/language/freestanding.md`](../../docs/language/freestanding.md).
