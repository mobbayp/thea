# Delivery planner — a Thea user experience exercise

A 274-line application across six Thea modules (295 lines with `profile.th`), plus small reproducers. It reads a delivery manifest, validates rows, packs
capacity-limited trips, improves each route by reversing contiguous stop ranges,
and writes a human-readable report. It uses ordinary public Thea APIs.

From the repository root, after `make`:

```sh
./build/thea run examples/delivery_planner/main.th -- examples/delivery_planner/orders.txt build/delivery-plan.txt 12
```

Or compile once:

```sh
./build/thea build examples/delivery_planner/main.th -o build/delivery-planner
./build/delivery-planner examples/delivery_planner/orders.txt build/delivery-plan.txt 12
```

The included 24-delivery manifest produces:

```text
Deliveries: 24
Units: 66
Trips: 6
Before: 32.4 km
After: 28.4 km
Saved: 4.0 km
Cost: $101.00
```

## Input and policy

Each non-comment row is `id|x|y|units|priority`. Spaces around fields are allowed;
blank lines, `#` comments, CRLF, and a missing final newline are supported. This
is a deliberately simple pipe-delimited format, without quoting or escapes.
IDs must be nonempty and unique. Coordinates are integers from -10000 through
10000; one grid block is 100 meters. Demand must fit the chosen capacity,
which ranges from 1 through 100. Priorities range from 0 through 9.

The depot is `(0, 0)`. Distances use a rectangular street grid, not a real map.
At each packing step the planner prefers the highest-priority delivery that
fits, then the nearest, then its original input order. Priority influences
packing; it does not promise a strict priority order after route improvement.
Every trip returns to the depot. Cost is $5 per trip plus $0.25 per grid block.
These are illustrative fixed prices, not quotes from a delivery service.

Route improvement repeatedly takes the greatest strictly positive two-edge
reversal saving, with deterministic tie-breaking. This is a heuristic, not a
global optimum guarantee: exhaustive search finds a 6.0 km ordering for sample
trip 5, while this heuristic stops at 6.4 km. The sample's six trips attain the
simple capacity lower bound, but the overall routing problem is not solved
optimally.

Bad rows are collected with their input line numbers; no report is written if
any row is invalid. The workflow uses recoverable standard-library I/O and chooses an application-specific
error message on failure. Duplicate-ID detection uses the persistent standard-library String set.
The original short-circuit reproducers now pass with tail calls preserved.

## Files

- `main.th`: command-line arguments, workflow, output.
- `model.th`: immutable Stop, Trip, and Schedule records.
- `text.th`: aliases for shared standard-library text and integer utilities.
- `input.th`: schema checks, duplicate IDs, row diagnostics.
- `planner.th`: packing, distances, route improvement.
- `report.th`: ByteBuffer output and exact decimal/money formatting.
- `profile.th`: stage markers for timestamping with an external clock.
- `repros/`: short-circuit tail recursion, an equivalent `if` control, and a list traversal experiment.

## Verification

```sh
python3 examples/delivery_planner/verify.py
```

The Python reference recomputes whole-route lengths for each reversal.
It checks optimized and unoptimized native reports on eight fixtures and
verifies rejection of six malformed manifests. The suite also checks CLI
and file errors, compares sample trips with exact optima, and times three
runs each at 24, 128, 512, and 2,048 deliveries. Reports, fixtures, and
command logs go to `build/delivery-planner-fixed/`.
