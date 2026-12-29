# SQLite and HTTP

Build the native programs from the repository root after `make` and `make install`.
Both examples also include `thea.toml` manifests. The default `http.get` path
uses Thea's native HTTP/1.1 + OS TLS backend with zero extra linker flags; the
SQLite example links the system SQLite library (`-lsqlite3`) and
`library/data/sqlite_adapter.c` (auto-linked on Linux; pass explicitly after `--` on
macOS).

```sh
# HTTP (zero extra flags — native HTTP/1.1 + OS TLS):
cd examples/native_libraries/http && thea build --release
./target/release/get https://example.com/

# SQLite (from repository root):
thea build examples/native_libraries/sqlite/main.th -o build/notes --release -- library/data/sqlite_adapter.c -lsqlite3
(cd build && ./notes)
```

For legacy libcurl-based `get_with_ca` / `get_with_limits` calls, pass
`library/net/http_adapter.c -lcurl` after `--` (auto-linked on Linux when libcurl
headers are installed).

SQLite's 64-bit change counters require SQLite 3.37 or newer. `query` and
`execute` open, prepare, bind, step, copy, finalize and close inside one call.
`transaction` shares one connection for a list of statements and commits them
together. Its C authorizer rejects caller transaction/savepoint operations
before execution, so caller SQL cannot commit the wrapper's transaction early.
`batch` shares a connection without that atomicity guarantee: earlier successful
writes remain committed if a later statement fails. Both batch functions link
`library/data/sqlite_adapter.c`; query/execute need only the SQLite library.

Parameters use `SqlNull()`, `SqlInt(Int)`, `SqlFloat(Float)`, `SqlText(String)`
and `SqlBlob(String)`. A blob String preserves arbitrary bytes, including NUL
and 255; use `SqlBlob(byte_string(array))` for an `Array[U8]`. Text uses SQLite's UTF-8 conventions. SQLite copies bound text/blob bytes before returning from bind; returned rows and column names are copied before statement destruction. One-shot `query`/`execute`/`transaction`/`batch` helpers manage connections automatically; `library/data/sqlite.th` also exposes `opaque class Db` (`open`, `close`, `with_db`, `query_params`, `exec_params`, `with_transaction`, `migrate_up`) when a persistent handle is needed.

`QueryOk(Rows)` / `QueryError(SqlError)` and
`BatchOk(List[Rows])` / `BatchError(SqlError)` make ordinary failures recoverable.
`Rows` contains `columns`, `values`, `changes` and `last_insert_id`; `changes`
is the statement's total-change delta, including triggers. Each Statement
contains exactly one SQL statement; comments after it are accepted. SQL is
limited to 1 MiB, parameters to 16 MiB per statement, and results to 1,024
columns, 10,000 rows, 100,000 cells and 16 MiB of copied payload across a batch. Column names
count toward that byte budget; scalar/null cells count as eight bytes.
`query_limited` can lower the row and byte limits. These are result-copy limits,
not a CPU or SQLite internal-memory sandbox. Ordinary SQLite lock contention
waits for at most the configured five-second busy timeout.

`library/net/http.th` provides a full pure-Thea HTTP/1.1 client and `HttpServer` (`get`, `request`, `get_https`), alongside legacy libcurl wrappers (`get_with_limits`, `get_with_ca`). `get(url)` defaults to ten seconds and a 1 MiB body. `get_with_limits(url, timeout_ms, max_bytes)` accepts 1..300,000 ms and 0..64 MiB; `get_with_ca` adds an explicit CA-bundle path. An empty CA path uses system/libcurl trust. Certificate-chain and hostname verification remain enabled. Initial requests and up to five redirects allow only HTTP/HTTPS. The byte cap is enforced on every body chunk, including chunked and close-delimited responses, independently of Content-Length.

`HttpResponse(Response)` includes the HTTP `status` and binary-safe `body`. `response.success()` means 2xx. A 404 is a response with its body; `HttpError(code, message)` means transport/TLS/configuration failure. Pure-Thea `get(url)` returns `-1` with a descriptive message on all errors; legacy libcurl `get_with_limits`/`get_with_ca` return positive libcurl codes, `-1` for invalid input, `-2` for the body limit, and `-3` for allocation failure. Responses are detached from C storage before all handles, owned option strings and callback buffers are released. No Thea callback or foreign pointer is exposed by either public package.
