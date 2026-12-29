"""The bootstrap and developer tools share the compiler's bare module aliases."""
from __future__ import annotations

# Mirror src/language/program/library_layout.th for the first imports, before
# the self-hosted resolver can run. Do not search by basename across packages.
SHIPPED_STEMS = {
    name: (domain, name)
    for domain, leaves in {
        "core": "option integers bits bytes strings format regex testing",
        "collections": "lists maps sets ordered_maps ordered_sets queue deque heap byte_ring",
        "sys": "os io path windows_path process time cli log project",
        "concurrency": "threads tasks async_io",
        "net": "net url http http_router",
        "data": "json toml csv formats binary encoding compress crypto uuid kv sqlite",
        "math": "bigint random linalg blas accelerate",
        "cuda": "cuda cuda_tensor cuda_nn cuda_continual cuda_quant cuda_raytrace hip",
    }.items()
    for name in leaves.split()
}
SHIPPED_STEMS["arena"] = ("memory", "byte_arena")

FACADES = frozenset("collections math memory numerics numthea metal thorch gfx ui".split())
LEGACY_FACADES = frozenset("threads http formats sqlite blas accelerate".split())


def moved_stem(dotted: str) -> tuple[str, str] | None:
    first, dot, rest = dotted.partition(".")
    if dot and (first != rest or first not in LEGACY_FACADES):
        return None
    return SHIPPED_STEMS.get(first)
