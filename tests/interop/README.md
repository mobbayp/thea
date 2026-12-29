# Native dependency integration

Build the self-hosted toolchain. Run from the repository root with a working
Clang installation and system SDK. On Windows use `python` in an x64
developer prompt. Supply `--clang /path/to/clang` to choose a compiler.

```sh
python3 tests/interop/upstream.py --download
python3 tests/interop/upstream.py --archives /path/to/archives
```

Choose one command. For an offline test, put these files in the archives
directory. The script checks the SHA-256 values pinned in [upstream.py](upstream.py)
before reading individual source files.

- Save [SQLite amalgamation 3.46.1](https://www.sqlite.org/2024/sqlite-amalgamation-3460100.zip) as `sqlite.zip`.
- Save [LZ4 1.10.0](https://codeload.github.com/lz4/lz4/zip/refs/tags/v1.10.0) as `lz4.zip`.

To use a release archive, unpack it to a temporary directory and add
`--installed /path/to/unpacked/thea-v0.1.0-OS-ARCH`. The driver uses that
directory's CLI and SQLite adapter and lets the CLI discover its library.
A local bootstrap is optional for this mode.

Clang compiles the upstream sources. Both development and release Thea
builds link those objects, check the runtime version numbers, cross-decode
ten binary inputs with LZ4, bind a compressed blob to a SQLite parameter
and verify rollback after a duplicate key. Each run uses a new temporary
database. This tests Thea's ABI and library interoperability. It covers a
single-threaded SQLite configuration with loadable extensions disabled.
The routine test runner stays offline. Manually dispatched platform CI
jobs also execute the upstream test.

## Full-text search application

The same command also builds [a notes search app](search/app/src/main.th)
against the pinned SQLite with FTS5 enabled. Its two local dependencies
parse a stream of JSON records and build the SQL statements for indexing
and searching. The driver copies the project to a temporary directory,
compiles its native objects, builds a debug binary, then builds a release
binary with `--locked`. Both ingest 96 records and run a term, a phrase,
a prefix and a query with no matches. Python calculates the expected titles
and their order independently. The test rejects missing fields and malformed
JSON after a valid record before opening the database. It also verifies
that a dependency edit fails a locked build.

To run only this application, supply just `sqlite.zip` or allow the driver
to download it.

```sh
python3 tests/interop/upstream.py --search-only --archives /path/to/archives
python3 tests/interop/upstream.py --search-only --download
```
