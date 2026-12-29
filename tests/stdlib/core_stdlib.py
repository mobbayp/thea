"""Cross-platform native stdlib tests (macOS, Linux, Windows). No external packages or GPU required."""

from __future__ import annotations

import base64
import datetime as dt
import random
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if sys.platform == "win32":
    DRIVER = [str(ROOT / "build" / "win" / "thea.exe")]
elif sys.platform.startswith("linux"):
    DRIVER = [str(ROOT / "build" / "linux" / "thea")]
else:
    DRIVER = [str(ROOT / "build" / "mac" / "thea")]
MASK = (1 << 64) - 1
MIN_INT = -(1 << 63)
MAX_INT = (1 << 63) - 1

VECTORS = r'''
import encoding
import integers
import random
import strings
import time
import option

bytes_case(text: String) -> Unit
  data = option.result_expect(encoding.hex_decode(text), "hex")
  b64 = encoding.base64_encode(data)
  url64 = encoding.base64url_encode(data)
  pct = encoding.percent_encode(data)
  if option.result_expect(encoding.base64_decode(b64), "base64") != data
    abort("base64 round trip")
  if option.result_expect(encoding.base64url_decode(url64), "url64") != data
    abort("base64url round trip")
  if option.result_expect(encoding.base64url_decode(encoding.base64url_encode(data, true)), "padded") != data
    abort("padded base64url round trip")
  if option.result_expect(encoding.percent_decode(pct), "percent") != data
    abort("percent round trip")
  print(encoding.hex_encode(data) + "|" + b64 + "|" + url64 + "|" + pct)

vectors(path: String) -> Unit
  for row in strings.split(read_file(path), "\n")
    if strings.starts_with(row, "B")
      bytes_case(row[1:])
    elif strings.starts_with(row, "T")
      cols = strings.split(row[1:], "|")
      ns = match integers.parse(cols[0])
        integers.ParsedInt(v)
          v
        integers.InvalidInt(e)
          abort(e)
      parsed = option.optional_expect(time.parse_rfc3339(cols[1]), "offset parse")
      print(time.format_iso8601_utc(ns) + "|" + number_text(parsed))
  for seed in [-1, 0, 42, 9223372036854775807]
    mut state = random.seed(seed)
    lo = -9223372036854775807 - 1
    for i in 0..128
      raw = state.next_u64()
      a = raw.rng.next_int(lo, 1)
      b = a.rng.next_int(lo, 9223372036854775807)
      c = b.rng.next_int(-127, 130)
      print(number_text(i64_bits(raw.value)) + "|" + number_text(a.value) + "|" + number_text(b.value) + "|" + number_text(c.value))
      state = c.rng
  unit

vectors(arguments()[0])
'''

TRAPS = r'''
import testing
import random
import memory.scalar_buffer as scratch

outside(buf: scratch.Buffer[Int]) -> Int = buf.at(-1)
escape(buf: scratch.Buffer[Int]) -> scratch.Buffer[Int] = buf

run(mode: String) -> Unit
  if mode == "eq"
    testing.assert_eq(1, 2, "wrong value")
  elif mode == "contains"
    testing.assert_contains("abc", "z")
  elif mode == "nan"
    testing.assert_near(0.0 / 0.0, 0.0, 0.1)
  elif mode == "inf"
    testing.assert_near(1.0 / 0.0, 1.0 / 0.0, 0.0)
  elif mode == "negative"
    testing.assert_near(1.0, 1.0, -0.1)
  elif mode == "cases"
    testing.check_cases(10, |i| i < 7)
  elif mode == "bench"
    testing.bench_ns(0, |i| i)
    unit
  elif mode == "range"
    print(random.seed(42).next_int(8, 8).value)
  elif mode == "normal"
    print(random.normal(random.seed(42), 0.0, -1.0).value)
  elif mode == "zero"
    print(random.Rng(U64(0), U64(0), U64(0), U64(0)).next_int(0, 3).value)
  elif mode == "bounds"
    print(scratch.with_ints(4, 0, outside))
  elif mode == "lifetime"
    saved = scratch.with_ints(1, 0, escape)
    print(saved.at(0))
  unit

run(arguments()[0])
'''


def xoshiro(seed: int):
    """Independent unsigned reference using SplitMix64 and xoshiro256** 1.0."""
    def rotl(x: int, k: int) -> int:
        return ((x << k) | (x >> (64 - k))) & MASK

    state = []
    for _ in range(4):
        seed = (seed + 0x9E3779B97F4A7C15) & MASK
        z = ((seed ^ (seed >> 30)) * 0xBF58476D1CE4E5B9) & MASK
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & MASK
        state.append(z ^ (z >> 31))
    a, b, c, d = state
    while True:
        yield (rotl((b * 5) & MASK, 7) * 9) & MASK
        a, b, c, d = a ^ d ^ b, b ^ c ^ a, c ^ a ^ ((b << 17) & MASK), rotl(d ^ b, 45)


def draw(stream, lo: int, hi: int) -> int:
    width = hi - lo
    threshold = (1 << 64) % width
    while True:
        value = next(stream)
        if value >= threshold:
            return lo + value % width


def timestamp(ns: int, offset_minutes: int | None = None) -> str:
    seconds, frac = divmod(ns, 10**9)
    t = dt.datetime(1970, 1, 1) + dt.timedelta(seconds=seconds, minutes=offset_minutes or 0)
    digits = f".{frac:09d}" if frac else ""
    if digits and frac % 10**6 == 0:
        digits = digits[:4]
    zone = "Z"
    if offset_minutes is not None:
        h, m = divmod(abs(offset_minutes), 60)
        zone = ("-" if offset_minutes < 0 else "+") + f"{h:02d}:{m:02d}"
    return t.isoformat() + digits + zone


def run(*args: str | Path) -> str:
    proc = subprocess.run([*DRIVER, *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    if proc.returncode:
        raise AssertionError(f"{args} failed\n{proc.stdout[-500:]}\n{proc.stderr}")
    return proc.stdout


def differential(work: Path) -> None:
    rnd = random.Random(0x7EA)
    cases, expected = [], []
    blobs = [bytes(range(256)), *[rnd.randbytes(n) for n in [*range(130), 511, 512, 513, 4096]]]
    for blob in blobs:
        cases.append("B" + blob.hex().upper())
        expected.append("|".join([blob.hex(), base64.b64encode(blob).decode(),
                                  base64.urlsafe_b64encode(blob).decode().rstrip("="),
                                  urllib.parse.quote_from_bytes(blob, safe="")]))
    times = [MIN_INT, MIN_INT + 1, -1, 0, 1, MAX_INT - 1, MAX_INT]
    times.extend(rnd.randint(MIN_INT, MAX_INT) for _ in range(512))
    for ns in times:
        cases.append(f"T{ns}|{timestamp(ns, rnd.randint(-1439, 1439))}")
        expected.append(f"{timestamp(ns)}|{ns}")
    for seed in [-1, 0, 42, MAX_INT]:
        stream = xoshiro(seed)
        for _ in range(128):
            raw = next(stream)
            row = [raw if raw <= MAX_INT else raw - (1 << 64),
                   draw(stream, MIN_INT, 1), draw(stream, MIN_INT, MAX_INT), draw(stream, -127, 130)]
            expected.append("|".join(map(str, row)))
    source, data = work / "vectors.th", work / "inputs.txt"
    source.write_text(VECTORS, encoding="utf-8", newline="\n")
    data.write_text("\n".join(cases), encoding="utf-8", newline="\n")
    actual = run("run", "--release", source, data).splitlines()
    if len(actual) != len(expected):
        raise AssertionError(f"got {len(actual)} rows, expected {len(expected)}")
    for i, (got, want) in enumerate(zip(actual, expected)):
        if got != want:
            raise AssertionError(f"row {i} got {got[:160]!r}, expected {want[:160]!r}")
    print(f"PASS {len(blobs)} byte vectors, {len(times)} timestamps, 512 PRNG rows")


def expected_failures(work: Path) -> None:
    source = work / "traps.th"
    exe = work / ("traps.exe" if sys.platform == "win32" else "traps")
    source.write_text(TRAPS, encoding="utf-8", newline="\n")
    run("compile", "--release", source, exe)
    messages = {
        "eq": "wrong value expected 2, got 1", "contains": "missing substring z",
        "nan": "assert_near expected", "inf": "assert_near expected",
        "negative": "nonnegative absolute tolerance", "cases": "failed at case 7",
        "bench": "positive iterations", "range": "requires min < max",
        "normal": "nonnegative standard deviation", "zero": "all zero",
        "bounds": "out of bounds", "lifetime": "outside its lifetime",
    }
    for mode, msg in messages.items():
        proc = subprocess.run([str(exe), mode], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        if proc.returncode != 1 or msg not in proc.stderr:
            raise AssertionError(f"{mode} exited {proc.returncode} with {proc.stdout!r} {proc.stderr!r}")
    print(f"PASS {len(messages)} expected failure diagnostics")


LIVE_HTTP = r'''
import http
import option

must[T](res: Result[T, String], label: String) -> T
  match res
    Ok(v)
      v
    Err(e)
      abort(label + " failed: " + e)

reject[T](res: Result[T, String], label: String) -> Unit
  if option.result_is_ok(res)
    abort(label + " should have failed")
  unit

check_eq(got: String, want: String, label: String) -> Unit
  if got != want
    abort(label + " expected " + want + ", got " + got)
  unit

run_live(p4: String, p6: String) -> Unit
  b4 = "http://127.0.0.1:" + p4
  b6 = "http://[::1]:" + p6
  r_get = must(http.request_plain("GET", b4 + "/ok", [], "", 1000), "get_ok")
  check_eq(r_get.body, "hello", "get_ok")
  r_ka = must(http.request_plain("GET", b4 + "/ok-ka", [], "", 800), "get_keepalive")
  check_eq(r_ka.body, "keepalive", "get_keepalive")
  r_post = must(http.request_plain("POST", b4 + "/post", [http.HttpHeader("X-Custom", "v1")], "A" + byte_text(0), 1000), "post_ok")
  check_eq(r_post.body, "POST:2:v1:65:0", "post_ok")
  r_ch = must(http.request_plain("GET", b4 + "/chunked", [], "", 1000), "chunked")
  check_eq(r_ch.body, "hello world", "chunked")
  r_chka = must(http.request_plain("GET", b4 + "/chunked-ka", [], "", 800), "chunked_ka")
  check_eq(r_chka.body, "ok", "chunked_ka")
  r_hc = must(http.request_plain("HEAD", b4 + "/head-close", [], "", 1000), "head_close")
  check_eq(r_hc.body, "", "head_close")
  r_hka = must(http.request_plain("HEAD", b4 + "/head-ka", [], "", 800), "head_ka")
  check_eq(r_hka.body, "", "head_ka")
  r_204 = must(http.request_plain("GET", b4 + "/204-ka", [], "", 800), "204_ka")
  if r_204.status != 204 or r_204.body != ""
    abort("204_ka bad reply")
  r_304 = must(http.request_plain("GET", b4 + "/304-ka", [], "", 800), "304_ka")
  if r_304.status != 304 or r_304.body != ""
    abort("304_ka bad reply")
  r_cd = must(http.request_plain("GET", b4 + "/close-delimited", [], "", 1000), "close_delimited")
  check_eq(r_cd.body, "part1-part2", "close_delimited")
  reject(http.request_plain("GET", b4 + "/oversized", [], "", 1000, 64), "oversized")
  for path in ["/bad-chunk-neg", "/bad-chunk-overflow", "/bad-chunk-intmax", "/bad-chunk-hex", "/bad-nul-hdr", "/bad-smuggle", "/bad-dup-cl", "/bad-trunc-cl"]
    reject(http.request_plain("GET", b4 + path, [], "", 1000), path)
  reject(http.request_plain("GET", b4 + "/ok", [http.HttpHeader("X-Test", "a\r\nEvil: 1")], "", 1000), "inj_crlf_hdr")
  reject(http.request_plain("GET", b4 + "/ok", [http.HttpHeader("X-Test", "a" + byte_text(0) + "b")], "", 1000), "inj_nul_hdr")
  reject(http.request_plain("GET", b4 + "/ok\r\nEvil: 1", [], "", 1000), "inj_url")
  reject(http.request_plain("GET\r\n", b4 + "/ok", [], "", 1000), "inj_method")
  r_v6 = must(http.request_plain("GET", b6 + "/v6?k=1#frag", [], "", 1000), "ipv6")
  check_eq(r_v6.body, "[::1]:" + p6 + "|/v6?k=1", "ipv6")
  print("LIVE_HTTP_OK")

run_live(arguments()[0], arguments()[1])
'''


class _LoopbackHttpServer:
    def __init__(self, family: int, host: str) -> None:
        self.sock = socket.socket(family, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((host, 0))
        self.sock.listen(32)
        self.sock.settimeout(0.25)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=3)
        self.sock.close()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(2.0)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            hdr_end = data.find(b"\r\n\r\n")
            if hdr_end < 0:
                return
            head = data[:hdr_end]
            body = data[hdr_end + 4:]
            lines = head.split(b"\r\n")
            parts = lines[0].decode("latin1").split(" ")
            method, target = parts[0], parts[1]
            hdrs = {}
            for ln in lines[1:]:
                if b":" in ln:
                    k, v = ln.split(b":", 1)
                    hdrs[k.decode("latin1").lower()] = v.decode("latin1").strip()
            cl = int(hdrs.get("content-length", "0"))
            while len(body) < cl:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                body += chunk
            body = body[:cl]

            if target == "/ok":
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello")
            elif target == "/ok-ka":
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\nConnection: keep-alive\r\n\r\nkeepalive")
                time.sleep(2.0)
            elif target == "/post":
                resp = f"{method}:{len(body)}:{hdrs.get('x-custom', '')}:{body[0]}:{body[1]}".encode()
                conn.sendall(f"HTTP/1.1 200 OK\r\nContent-Length: {len(resp)}\r\n\r\n".encode() + resp)
            elif target == "/chunked":
                conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5;e=1\r\nhello\r\n1\r\n \r\n5\r\nworld\r\n0\r\nX-Tr: ok\r\n\r\n")
            elif target == "/chunked-ka":
                conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: keep-alive\r\n\r\n2\r\nok\r\n0\r\n\r\n")
                time.sleep(2.0)
            elif target == "/head-close":
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 99999\r\n\r\n")
            elif target == "/head-ka":
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 99999\r\nConnection: keep-alive\r\n\r\n")
                time.sleep(2.0)
            elif target == "/204-ka":
                conn.sendall(b"HTTP/1.1 204 No Content\r\nConnection: keep-alive\r\n\r\n")
                time.sleep(2.0)
            elif target == "/304-ka":
                conn.sendall(b"HTTP/1.1 304 Not Modified\r\nContent-Length: 88888\r\nConnection: keep-alive\r\n\r\n")
                time.sleep(2.0)
            elif target == "/close-delimited":
                conn.sendall(b"HTTP/1.1 200 OK\r\n\r\npart1-")
                time.sleep(0.03)
                conn.sendall(b"part2")
            elif target == "/oversized":
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n" + b"A" * 500)
            elif target == "/bad-chunk-neg":
                conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n-5\r\nhello\r\n0\r\n\r\n")
            elif target == "/bad-chunk-overflow":
                conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nffffffffffffffff\r\nabc\r\n0\r\n\r\n")
            elif target == "/bad-chunk-intmax":
                conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n7fffffffffffffff\r\nabc\r\n0\r\n\r\n")
            elif target == "/bad-chunk-hex":
                conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nZZ\r\nabc\r\n0\r\n\r\n")
            elif target == "/bad-nul-hdr":
                conn.sendall(b"HTTP/1.1 200 OK\r\nX-Evil: a\x00b\r\nContent-Length: 2\r\n\r\nok")
            elif target == "/bad-smuggle":
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n")
            elif target == "/bad-dup-cl":
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Length: 2\r\n\r\nok")
            elif target == "/bad-trunc-cl":
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nabc")
            elif target == "/v6?k=1":
                resp = f"{hdrs.get('host', '')}|{target}".encode()
                conn.sendall(f"HTTP/1.1 200 OK\r\nContent-Length: {len(resp)}\r\n\r\n".encode() + resp)
            else:
                conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 3\r\n\r\n404")
        finally:
            try:
                conn.close()
            except OSError:
                pass


def live_http_loopback(work: Path) -> None:
    try:
        srv4 = _LoopbackHttpServer(socket.AF_INET, "127.0.0.1")
        srv6 = _LoopbackHttpServer(socket.AF_INET6, "::1")
    except PermissionError:
        print("SKIP live loopback HTTP test (loopback sockets blocked by sandbox)")
        return
    srv4.start()
    srv6.start()
    try:
        source = work / "live_http.th"
        source.write_text(LIVE_HTTP, encoding="utf-8", newline="\n")
        output = run("run", "--release", source, str(srv4.port), str(srv6.port))
        if output.strip() != "LIVE_HTTP_OK":
            raise AssertionError(output)
        print("PASS live loopback HTTP/1.1 (IPv4 + IPv6 + keep-alive framing + adversarial replies)")
    finally:
        srv4.stop()
        srv6.stop()


def main() -> None:
    for path, marker in [("tests/stdlib/core_stdlib_test.th", "CORE_STDLIB_OK suites=10"),
                         ("tests/stdlib/gpu_host_check.th", "GPU_HOST_OK kernels=17")]:
        output = run("run", path)
        if output.strip() != marker:
            raise AssertionError(output)
        print(marker)
    with tempfile.TemporaryDirectory(dir=ROOT / "tests", prefix="stdlib_cases_") as td:
        differential(Path(td))
        expected_failures(Path(td))
        live_http_loopback(Path(td))


if __name__ == "__main__":
    main()
