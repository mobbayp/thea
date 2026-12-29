# CPU sensor pipeline

This example reads JSON from a file or over HTTP, groups samples by sensor,
and writes both a SQLite database and a CSV report. It uses libcurl and SQLite.
`examples/data_pipeline/thea.toml` supports `thea build --release` directly on
Linux (where `library/net/http_adapter.c` and `library/data/sqlite_adapter.c` auto-link);
on macOS, pass those adapters explicitly after `--` from the repository root.

After `make` and `make install`, build and run from the repository root:

```sh
thea build examples/data_pipeline/main.th -o build/pipeline --release -- \
    library/net/http_adapter.c library/data/sqlite_adapter.c -lcurl -lsqlite3
printf '%s\n' '{"samples":[{"sensor":"north","value":12.5},{"sensor":"south","value":-2}]}' > build/input.json
./build/pipeline build/input.json build/measurements.sqlite build/summary.csv
./build/pipeline --crc32 build/summary.csv
```

The first argument can also be an HTTP or HTTPS URL. Relative paths resolve
from the working directory. Create the output directory before running.

`--crc32 FILE` prints the unsigned decimal IEEE CRC-32 of a local regular
file. Use it to compare an exported CSV with a transferred copy. It reads
256 KiB chunks without opening SQLite. CRC-32 detects accidental corruption;
it does not authenticate data.

## Inspect readings without writing outputs

```sh
./build/pipeline --view build/input.json
./build/pipeline --view build/input.json --interactive
./build/pipeline --view build/input.json --filter north --ax
```

The view reads a local JSON file and uses the same validation and compensated
aggregates as ingestion. It does not open a database, write CSV, or fetch a
URL. By default it prints a 12-row page and all statistics for the selected
sensor. Use `--interactive` to enter `n` / `p` for next / previous (wrapping
at the ends), `s NUMBER` for a one-based row number in the filtered list,
`f TEXT` for a case-sensitive substring filter, `f` to clear it, or `q` to
quit. Press Enter after a command. End-of-file also exits. A filter keeps the
selected sensor if it still matches; otherwise it selects the first match.
Commands longer than 256 bytes are rejected. For a filter starting with
`--`, use the equals form, such as `--filter=--rack`.

The view uses `ui.scene` for focus and its logical accessibility tree, with
no window, Metal or display server. `--ax` prints one TSV snapshot for all
matching sensors (stable ID, role, name, statistics, x/y/w/h, focus flag),
followed by an empty line. With `--interactive`, it emits a snapshot after
each effective command. This is usable from CI or a terminal; it does not
register a live platform accessibility tree.

## Data format

Input is exactly:

```json
{"samples":[{"sensor":"north,温度","value":12.5},{"sensor":"north,温度","value":13.0},{"sensor":"south","value":-2}]}
```

The input needs 1..400 samples and at most 128 distinct sensors. Sensor names
contain 1..128 UTF-8 bytes and no ASCII controls, NUL or DEL. UTF-8 is strict;
names retain their exact bytes without Unicode normalization. CSV rows use
UTF-8 byte order, matching SQLite `COLLATE BINARY`. Commas and quotes are valid
sensor bytes and are quoted by the CSV package. Duplicate/unknown/missing
fields and non-number values are rejected. JSON numbers become binary64;
ordinary decimal-to-binary64 rounding is explicit rather than exact decimal
arithmetic. Values, intermediate sums, compensation, totals and absolute sums
must remain finite. Statistics use Neumaier compensated summation.

JSON parsing is limited to 1 MiB, depth four and 2,000 values. HTTP uses a
five-second timeout, verified TLS and a hard 1 MiB body cap. Local files use bounded I/O and reject files exceeding 1 MiB before decoding.
CSV construction is capped at 256 KiB and completes before opening SQLite.

One parameterized transaction replaces `pipeline_samples` (zero-based input
sequence, sensor, value) and `pipeline_summary` (sensor, count, total, minimum,
maximum, mean). The application directly changes only these two tables;
preexisting schema constraints and triggers retain their normal SQLite effects,
including possible changes to other tables. Before commit, an
independent SQLite `GROUP BY` recomputes statistics from raw samples and a
`CHECK` constraint compares them against the Map-produced summary. Floating
SUM/AVG comparisons allow `1e-12 + 8*epsilon*count*sum(abs(value))` error, divided
by count for averages, to accommodate older SQLite summation algorithms during
cancellation. Counts and extrema must match exactly. Failed checks roll back
both tables. CSV columns are `sensor,count,total,minimum,maximum,mean` with CRLF.

Malformed input, arithmetic overflow, failed HTTP requests and failed database
transactions leave existing database/output bytes unchanged. CSV is written
after commit with `io.write_atomic`: a same-directory private file (mode 0600
subject to umask) is synced, closed and renamed over the output. Failure before
the rename leaves any previous CSV intact but does not roll back SQLite.
The two outputs are not one transaction. The destination directory must allow
temporary files and replacement. A final symlink is replaced, not followed;
old permissions, inode and hard-link identity are not preserved. This is
atomic publication, not crash durability of the containing directory.
Lexically equal paths are rejected; avoid aliases between inputs and outputs.
