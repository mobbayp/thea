#!/usr/bin/env python3
"""Live End-to-End Suite for Default Turnkey TLS, Multi-FD Poll, Safe FS & HIP Runtime.

Verifies:
  0. Static hygiene & C compilation:
     - `sys.c` compiles with `-std=c11 -O3 -Wall -Wextra -Werror` (zero warnings, zero extra flags)
     - All TLS/poll/lstat/mkdtemp/HIP symbols exported in `sys.o` by default (no `THEA_ENABLE_TLS`)
     - Owned `.th` files obey repo rules (0 legacy `^export`, 0 `import gpu`)
  1. Live Turnkey HTTPS/TLS (ZERO extra linker flags — no `-framework Security`, `-lssl`, `-lcurl`):
     - Local CA-signed TLS 1.2+ server (`DNS:localhost`, `IP:127.0.0.1`)
     - `net.tls_connect` (DNS + IP SAN) + `http.http_request` / `http.request` / `http.get_https` / `http.http_request_follow`
     - GET, binary POST (incl. embedded NUL), chunked + trailers, keep-alive framing, HEAD, HTTPS 302 redirect
     - Rejects untrusted self-signed cert without `ca_bundle` (fail-closed)
     - Rejects wrong hostname even with trusted CA (fail-closed)
     - Rejects HTTPS->HTTP redirect downgrade & oversized response body
     - Default `http.get(url)` links & executes with zero extra flags (no libcurl)
     - Live `net.tls_accept` loopback TLS echo (PKCS#12 on macOS / PEM on Linux)
  2. Live Multi-FD Polling (`net.poll_many` via `kqueue`/`epoll`/`WSAPoll` + reusable `net.Poller`):
     - Multiplexing 16 simultaneous loopback TCP sockets (idle timeout, odd/even wakeups, peer HUP)
     - Duplicate fd handling + invalid/negative/mismatched/closed fd rejection
     - Reusable `net.poller_new()` register / wait / unregister / close across 8 sockets
  3. Live Cycle-Safe Filesystem (`io.lstat`, `io.is_symlink`, `io.make_temp_dir`, `io.walk_dir`):
     - `io.make_temp_dir`: 8 unique dirs, `0700` mode on POSIX, rejects NUL and path traversal prefixes
     - `io.lstat` vs `io.stat` + `io.is_symlink` on regular files, dirs, dir-symlinks, broken symlinks
     - `io.walk_dir`: survives symlink cycles + broken symlinks, enforces `max_depth`, `max_entries`, rejects symlink root & NUL
  4. Live HIP Runtime Compilation & Hardening (`library/cuda/hip.th`):
     - Compiler `hip.kernel` / `hip.hip_source` lowering + LLVM IR emission check
     - Live mock `libhiprtc` + `libamdhip64`: HIPRTC compile -> binary HSACO (with embedded NULs!) -> `hipModuleLoadData` -> `hipModuleLaunchKernel`
     - Proves `grid.x = 2000000` passes UNTRUNCATED (zero 20-bit masking bug!)
     - Surfaces HIPRTC compiler log on bad kernel source
     - Dimension overflow validation (`validate_dims`)
     - Buffer ownership, double-free, use-after-free, cross-device, and closed-device checks
"""
from __future__ import annotations

import os
import platform
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
IS_MAC = platform.system() == "Darwin"
IS_LINUX = platform.system() == "Linux"
IS_WIN = platform.system() == "Windows"

if IS_MAC:
    DRIVER = [str(ROOT / "build" / "mac" / "thea")]
elif IS_LINUX:
    DRIVER = [str(ROOT / "build" / "linux" / "thea")]
else:
    DRIVER = [str(ROOT / "build" / "win" / "thea.exe")]


def find_clang() -> str:
    for cand in (
        os.environ.get("THEA_MAC_CC"),
        os.environ.get("THEA_LINUX_CC"),
        "/opt/homebrew/opt/llvm/bin/clang",
        str(Path.home() / ".local" / "llvm-23" / "bin" / "clang"),
        "/usr/local/opt/llvm/bin/clang",
        "/usr/bin/clang",
        shutil.which("clang"),
    ):
        if cand and os.path.isfile(cand):
            return cand
    raise RuntimeError("clang not found")


def run_cmd(cmd: list[str], *, cwd: Path = ROOT, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        raise AssertionError(
            f"Command failed (rc={res.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    return res


def check_static_and_c_hygiene(work: Path) -> None:
    print("[Suite 0] Auditing owned .th files & strict sys.c compilation...", flush=True)
    for rel in ("library/net/net.th", "library/sys/io.th", "library/net/http.th", "library/cuda/hip.th"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        legacy = [(i + 1, ln) for i, ln in enumerate(text.splitlines()) if re.match(r"^\s*export\b", ln)]
        assert not legacy, f"Legacy export lines in {rel}: {legacy}"
        for forbidden in ("import gpu", "from gpu"):
            assert forbidden not in text, f"Forbidden {forbidden!r} in {rel}"

    sys_c_path = ROOT / "src" / "bridge" / "ffi" / "sys.c"
    sys_c = sys_c_path.read_text(encoding="utf-8")
    assert "#ifdef THEA_ENABLE_TLS" not in sys_c, "TLS must no longer be gated behind #ifdef THEA_ENABLE_TLS"

    clang = find_clang()
    obj = work / "sys_check.o"
    run_cmd([clang, "-std=c11", "-O3", "-Wall", "-Wextra", "-Werror", "-c", str(sys_c_path), "-o", str(obj)])
    nm = shutil.which("nm")
    if nm:
        syms = run_cmd([nm, "-g", str(obj)]).stdout
        for req in (
            "thea_sys_tls_connect",
            "thea_sys_tls_read",
            "thea_sys_tls_write",
            "thea_sys_tls_close",
            "thea_sys_tls_accept",
            "thea_sys_poll_many",
            "thea_sys_poller_new",
            "thea_sys_poller_set",
            "thea_sys_poller_remove",
            "thea_sys_poller_wait",
            "thea_sys_poller_close",
            "thea_sys_lstat",
            "thea_sys_mkdtemp",
            "thea_sys_hiprtc_compile",
            "thea_sys_gpu_launch_dims",
            "thea_sys_hip_tracker_new",
        ):
            assert req in syms, f"Missing exported symbol {req} in sys.o"
    obj.unlink(missing_ok=True)
    print("  [PASS] Suite 0: static hygiene + sys.c -std=c11 -O3 -Wall -Wextra -Werror + all 16 symbols", flush=True)


# ============================================================================
# Suite 1: Live Turnkey HTTPS/TLS (Local CA + Cert + Wrong-Host Cert + PKCS12)
# ============================================================================
def generate_test_pki(work: Path) -> dict[str, Path]:
    openssl = shutil.which("openssl")
    assert openssl, "openssl CLI required to generate local test CA/certs"

    ca_key = work / "ca.key"
    ca_crt = work / "ca.crt"
    srv_key = work / "srv.key"
    srv_csr = work / "srv.csr"
    srv_crt = work / "srv.crt"
    srv_ext = work / "srv.ext"
    srv_p12 = work / "srv.p12"

    bad_key = work / "bad.key"
    bad_csr = work / "bad.csr"
    bad_crt = work / "bad.crt"
    bad_ext = work / "bad.ext"

    ca_cfg = work / "ca.cnf"
    ca_cfg.write_text(
        "[req]\n"
        "distinguished_name = dn\n"
        "x509_extensions = v3_ca\n"
        "prompt = no\n"
        "[dn]\n"
        "CN = Thea Local Test Root CA\n"
        "[v3_ca]\n"
        "basicConstraints = critical,CA:TRUE\n"
        "keyUsage = critical,keyCertSign,cRLSign\n"
        "subjectKeyIdentifier = hash\n"
        "authorityKeyIdentifier = keyid:always,issuer\n",
        encoding="utf-8",
    )
    run_cmd([
        openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(ca_key), "-out", str(ca_crt),
        "-days", "7", "-config", str(ca_cfg),
    ])

    srv_ext.write_text(
        "basicConstraints = CA:FALSE\n"
        "keyUsage = critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage = serverAuth\n"
        "subjectKeyIdentifier = hash\n"
        "authorityKeyIdentifier = keyid,issuer\n"
        "subjectAltName = DNS:localhost,IP:127.0.0.1,IP:::1\n",
        encoding="utf-8",
    )
    run_cmd([
        openssl, "req", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(srv_key), "-out", str(srv_csr),
        "-subj", "/CN=localhost",
    ])
    run_cmd([
        openssl, "x509", "-req", "-in", str(srv_csr),
        "-CA", str(ca_crt), "-CAkey", str(ca_key), "-CAcreateserial",
        "-out", str(srv_crt), "-days", "7", "-extfile", str(srv_ext),
    ])

    # Export PKCS#12 identity for macOS SecPKCS12Import (use -legacy if OpenSSL 3 supports it)
    p12_cmd = [
        openssl, "pkcs12", "-export", "-out", str(srv_p12),
        "-inkey", str(srv_key), "-in", str(srv_crt), "-certfile", str(ca_crt),
        "-passout", "pass:theapass",
    ]
    res_p12 = subprocess.run(p12_cmd + ["-legacy"], capture_output=True, text=True)
    if res_p12.returncode != 0:
        run_cmd(p12_cmd)

    bad_ext.write_text(
        "basicConstraints = CA:FALSE\n"
        "keyUsage = critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage = serverAuth\n"
        "subjectKeyIdentifier = hash\n"
        "authorityKeyIdentifier = keyid,issuer\n"
        "subjectAltName = DNS:wronghost.invalid\n",
        encoding="utf-8",
    )
    run_cmd([
        openssl, "req", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(bad_key), "-out", str(bad_csr),
        "-subj", "/CN=wronghost.invalid",
    ])
    run_cmd([
        openssl, "x509", "-req", "-in", str(bad_csr),
        "-CA", str(ca_crt), "-CAkey", str(ca_key), "-CAcreateserial",
        "-out", str(bad_crt), "-days", "7", "-extfile", str(bad_ext),
    ])

    exp_key = work / "exp.key"
    exp_csr = work / "exp.csr"
    exp_crt = work / "exp.crt"
    run_cmd([
        openssl, "req", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(exp_key), "-out", str(exp_csr),
        "-subj", "/CN=localhost",
    ])
    res_exp = subprocess.run([
        openssl, "x509", "-req", "-in", str(exp_csr),
        "-CA", str(ca_crt), "-CAkey", str(ca_key), "-CAcreateserial",
        "-out", str(exp_crt),
        "-not_before", "20200101000000Z", "-not_after", "20200102000000Z",
        "-extfile", str(srv_ext),
    ], capture_output=True, text=True)

    return {
        "ca_crt": ca_crt,
        "srv_crt": srv_crt,
        "srv_key": srv_key,
        "srv_p12": srv_p12,
        "bad_crt": bad_crt,
        "bad_key": bad_key,
        "exp_crt": exp_crt if res_exp.returncode == 0 else None,
        "exp_key": exp_key if res_exp.returncode == 0 else None,
    }


class _LocalHttpsServer:
    def __init__(self, cert_path: Path | None, key_path: Path | None, plain_port: int = 0, ipv6: bool = False) -> None:
        self.tls_ctx: ssl.SSLContext | None = None
        if cert_path and key_path:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(str(cert_path), str(key_path))
            self.tls_ctx = ctx
        self.plain_port = plain_port
        self.sock = socket.socket(socket.AF_INET6 if ipv6 else socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("::1" if ipv6 else "127.0.0.1", 0))
        self.sock.listen(32)
        self.sock.settimeout(0.2)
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
                raw_conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(raw_conn,), daemon=True).start()

    def _handle(self, raw_conn: socket.socket) -> None:
        conn: socket.socket = raw_conn
        skip_close_notify = False
        try:
            raw_conn.settimeout(3.0)
            if self.tls_ctx is not None:
                try:
                    conn = self.tls_ctx.wrap_socket(raw_conn, server_side=True)
                except (ssl.SSLError, OSError):
                    return
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                data += chunk
            hdr_end = data.find(b"\r\n\r\n")
            head = data[:hdr_end]
            body = data[hdr_end + 4:]
            lines = head.split(b"\r\n")
            parts = lines[0].decode("latin1").split(" ")
            method, target = parts[0], parts[1]
            hdrs: dict[str, str] = {}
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

            if target == "/hello":
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 14\r\nX-Tls: yes\r\n\r\nhello-over-tls")
            elif target == "/echo":
                resp = f"{method}:{len(body)}:{hdrs.get('x-token', '')}:{body[0]}:{body[1]}:{body[2]}".encode()
                conn.sendall(f"HTTP/1.1 200 OK\r\nContent-Length: {len(resp)}\r\n\r\n".encode() + resp)
            elif target == "/chunked":
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                    b"5\r\ntheas\r\n1\r\n-\r\n3\r\ntls\r\n0\r\nX-Trailer: ok\r\n\r\n"
                )
            elif target == "/keepalive":
                skip_close_notify = True
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 12\r\nConnection: keep-alive\r\n\r\nka-tls-frame"
                )
                time.sleep(2.0)
            elif target == "/head":
                skip_close_notify = True
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 99999\r\nConnection: keep-alive\r\n\r\n"
                )
                time.sleep(2.0)
            elif target == "/redir":
                conn.sendall(
                    b"HTTP/1.1 302 Found\r\nLocation: /hello\r\nContent-Length: 0\r\n\r\n"
                )
            elif target == "/downgrade":
                loc = f"http://127.0.0.1:{self.plain_port}/hello".encode()
                conn.sendall(
                    b"HTTP/1.1 302 Found\r\nLocation: " + loc + b"\r\nContent-Length: 0\r\n\r\n"
                )
            elif target == "/oversized":
                payload = b"Z" * 1024
                conn.sendall(
                    f"HTTP/1.1 200 OK\r\nContent-Length: {len(payload)}\r\n\r\n".encode() + payload
                )
            elif target == "/truncate-eof":
                skip_close_notify = True
                conn.sendall(b"PARTIAL_NO_CLOSE_NOTIFY")
            elif target == "/truncate-mid":
                skip_close_notify = True
                conn.sendall(b"BEFORE_MID_TRUNC")
                # Inject a truncated raw TLS ApplicationData record (claims 64 bytes, only sends 10)
                raw_conn.sendall(b"\x17\x03\x03\x00\x40" + b"\xaa" * 10)
            elif target == "/slow-read":
                skip_close_notify = True
                # Drip 1 byte of an incomplete TLS ApplicationData record every 80ms
                drip = b"\x17\x03\x03\x00\x64" + b"\xbb" * 100
                for idx in range(len(drip)):
                    if self._stop.is_set():
                        break
                    raw_conn.sendall(drip[idx:idx + 1])
                    time.sleep(0.08)
            else:
                conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 3\r\n\r\n404")

            if self.tls_ctx is not None and not skip_close_notify and isinstance(conn, ssl.SSLSocket):
                try:
                    conn.settimeout(1.0)
                    conn.unwrap()
                except (ssl.SSLError, OSError):
                    pass
        except (ssl.SSLError, OSError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


class _SlowlorisTlsServer:
    """Drips 1 byte every 80ms during TLS handshake to verify monotonic timeout enforcement."""
    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.2)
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
            threading.Thread(target=self._drip, args=(conn,), daemon=True).start()

    def _drip(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(1.0)
            try:
                conn.recv(4096)
            except OSError:
                pass
            # Send a TLS 1.2 Handshake record header claiming 100 bytes, then drip 1 byte every 80ms
            payload = b"\x16\x03\x03\x00\x64" + b"\x02" * 100
            for i in range(len(payload)):
                if self._stop.is_set():
                    break
                conn.sendall(payload[i:i + 1])
                time.sleep(0.08)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


TLS_CLIENT_SOURCE = r'''
import net
import http
import os
import strings
from option import Result, Ok, Err, Some, None

must[T](res: Result[T, String], label: String) -> T
  match res
    Ok(v) => v
    Err(e) => abort(label + " failed: " + e)

reject[T](res: Result[T, String], label: String) -> Unit
  match res
    Ok(_) => abort(label + " unexpectedly succeeded")
    Err(_) => unit

check_eq(got: String, want: String, label: String) -> Unit
  if got != want
    abort(label + ": got='" + got + "' want='" + want + "'")
  unit

parse_u_int(s: String) -> Int
  mut v = 0
  mut i = 0
  while i < len(s)
    v = v * 10 + (byte_at(s, i) - 48)
    i = i + 1
  v

main() -> Unit
  args = arguments()
  good_port_s = args[0]
  bad_port_s = args[1]
  plain_port_s = args[2]
  ca_path = args[3]
  slow_port_s = args[4]
  exp_port_s = args[5]
  v6_port_s = args[6]
  empty_ca = args[7]
  good_port = parse_u_int(good_port_s)
  bad_port = parse_u_int(bad_port_s)
  slow_port = parse_u_int(slow_port_s)
  exp_port = parse_u_int(exp_port_s)
  v6_port = parse_u_int(v6_port_s)

  // 1. Direct net.tls_connect via DNS name ("localhost") with custom CA (clean close_notify EOF)
  ts = must(net.tls_connect("localhost", good_port, 5000, ca_path), "tls_connect_localhost")
  _ = must(ts.write_all("GET /hello HTTP/1.1\r\nHost: localhost:" + good_port_s + "\r\nConnection: close\r\n\r\n"), "tls_write")
  mut raw = ""
  mut done = false
  while not done
    ch = must(ts.read(4096), "tls_read")
    if len(ch) == 0
      done = true
    else
      raw = raw + ch
  _ = must(ts.close(), "tls_close")
  // Double-close and use-after-close MUST fail cleanly (zero UAF / double-free)
  reject(ts.close(), "tls_double_close")
  reject(ts.read(64), "tls_read_after_close")
  reject(ts.write_all("x"), "tls_write_after_close")
  if not strings.contains(raw, "hello-over-tls")
    abort("direct tls_connect missing body: " + raw)

  // 2. Direct net.tls_connect via IP SAN ("127.0.0.1") + huge read cap check
  ts_ip = must(net.tls_connect("127.0.0.1", good_port, 5000, ca_path), "tls_connect_ip")
  _ = must(ts_ip.write_all("GET /hello HTTP/1.1\r\nHost: 127.0.0.1:" + good_port_s + "\r\nConnection: close\r\n\r\n"), "tls_ip_write")
  ch_ip = must(ts_ip.read(2147483647), "tls_ip_read_huge_cap")
  _ = must(ts_ip.close(), "tls_ip_close")
  if not strings.contains(ch_ip, "hello-over-tls")
    abort("direct tls_connect IP SAN missing body")

  // 2b. IPv6 literal + bracketed IPv6 ("[::1]" and "::1") with RFC 6066 SNI skip
  if v6_port > 0
    ts_v6a = must(net.tls_connect("::1", v6_port, 5000, ca_path), "tls_connect_ipv6")
    _ = must(ts_v6a.write_all("GET /hello HTTP/1.1\r\nHost: [::1]:" + v6_port_s + "\r\nConnection: close\r\n\r\n"), "tls_v6a_write")
    ch_v6a = must(ts_v6a.read(4096), "tls_v6a_read")
    _ = must(ts_v6a.close(), "tls_v6a_close")
    if not strings.contains(ch_v6a, "hello-over-tls")
      abort("tls_connect ::1 missing body")
    ts_v6b = must(net.tls_connect("[::1]", v6_port, 5000, ca_path), "tls_connect_ipv6_bracket")
    _ = must(ts_v6b.write_all("GET /hello HTTP/1.1\r\nHost: [::1]:" + v6_port_s + "\r\nConnection: close\r\n\r\n"), "tls_v6b_write")
    ch_v6b = must(ts_v6b.read(4096), "tls_v6b_read")
    _ = must(ts_v6b.close(), "tls_v6b_close")
    if not strings.contains(ch_v6b, "hello-over-tls")
      abort("tls_connect [::1] missing body")

  // 3. Fail-closed: untrusted self-signed cert WITHOUT ca_path MUST fail!
  reject(net.tls_connect("localhost", good_port, 3000, ""), "untrusted_ca_tls_connect")
  reject(http.http_request("GET", "https://localhost:" + good_port_s + "/hello", [], "", 3000, ""), "untrusted_ca_http")

  // 3b. Fail-closed: missing CA file, 0-cert CA file, invalid bracketed non-IPv6 host
  reject(net.tls_connect("localhost", good_port, 3000, empty_ca + ".does_not_exist"), "missing_ca_file")
  reject(net.tls_connect("localhost", good_port, 3000, empty_ca), "empty_ca_file")
  reject(net.tls_connect("[localhost]", good_port, 3000, ca_path), "invalid_bracket_host")

  // 4. Fail-closed: wrong hostname & expired cert WITH trusted ca_path MUST fail!
  reject(net.tls_connect("localhost", bad_port, 3000, ca_path), "wrong_host_tls_connect")
  reject(http.request("GET", "https://localhost:" + bad_port_s + "/hello", [], "", 3000, ca_path), "wrong_host_http")
  if exp_port > 0
    reject(net.tls_connect("localhost", exp_port, 3000, ca_path), "expired_cert_tls_connect")

  // 4b. Fail-closed: TLS truncation attacks (missing close_notify AND mid-record truncation) MUST error!
  ts_tr1 = must(net.tls_connect("localhost", good_port, 3000, ca_path), "tls_trunc_eof_conn")
  _ = must(ts_tr1.write_all("GET /truncate-eof HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"), "tls_trunc_eof_wr")
  mut saw_trunc_err1 = false
  mut tries = 0
  while not saw_trunc_err1 and tries < 10
    match ts_tr1.read(4096)
      Err(_)
        saw_trunc_err1 = true
      Ok(s)
        if len(s) == 0
          abort("TLS truncation without close_notify was silently swallowed as clean EOF!")
    tries = tries + 1
  if not saw_trunc_err1
    abort("TLS truncation without close_notify did not return error")
  _ = ts_tr1.close()

  ts_tr2 = must(net.tls_connect("localhost", good_port, 3000, ca_path), "tls_trunc_mid_conn")
  _ = must(ts_tr2.write_all("GET /truncate-mid HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"), "tls_trunc_mid_wr")
  mut saw_trunc_err2 = false
  tries = 0
  while not saw_trunc_err2 and tries < 10
    match ts_tr2.read(4096)
      Err(_)
        saw_trunc_err2 = true
      Ok(s)
        if len(s) == 0
          abort("TLS mid-record truncation was silently swallowed as clean EOF!")
    tries = tries + 1
  if not saw_trunc_err2
    abort("TLS mid-record truncation did not return error")
  _ = ts_tr2.close()

  // 4c. Slowloris handshake & mid-read timeout bounds: dripping 1 byte / 80ms MUST abort near 300ms (< 1.5s)
  ts_sl0 = os.monotonic_ns()
  reject(net.tls_connect("127.0.0.1", slow_port, 300, ca_path), "slowloris_handshake_timeout")
  ts_sl1 = os.monotonic_ns()
  if (ts_sl1 - ts_sl0) > 1500000000
    abort("slowloris TLS handshake exceeded monotonic timeout bound")

  ts_sr = must(net.tls_connect("localhost", good_port, 300, ca_path), "slowloris_read_conn")
  _ = must(ts_sr.write_all("GET /slow-read HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"), "slowloris_read_wr")
  sr_t0 = os.monotonic_ns()
  reject(ts_sr.read(4096), "slowloris_mid_read_timeout")
  sr_t1 = os.monotonic_ns()
  _ = ts_sr.close()
  if (sr_t1 - sr_t0) > 1500000000
    abort("slowloris TLS mid-read exceeded monotonic timeout bound")

  // 5. Full HTTP/1.1 over TLS: GET, binary POST, chunked, keep-alive, HEAD, redirect, downgrade block, size cap
  base = "https://localhost:" + good_port_s
  r_get = must(http.http_request("GET", base + "/hello", [], "", 5000, ca_path), "https_get")
  check_eq(r_get.body, "hello-over-tls", "https_get_body")
  if r_get.status != 200
    abort("https_get bad status")

  r_post = must(http.request("POST", base + "/echo", [http.HttpHeader("X-Token", "abc99")], "A" + byte_text(0) + "Z", 5000, ca_path), "https_post")
  check_eq(r_post.body, "POST:3:abc99:65:0:90", "https_post_body")

  r_ch = must(http.request("GET", base + "/chunked", [], "", 5000, ca_path), "https_chunked")
  check_eq(r_ch.body, "theas-tls", "https_chunked_body")

  t0 = os.monotonic_ns()
  r_ka = must(http.request("GET", base + "/keepalive", [], "", 5000, ca_path), "https_keepalive")
  t1 = os.monotonic_ns()
  check_eq(r_ka.body, "ka-tls-frame", "https_keepalive_body")
  if (t1 - t0) > 1200000000
    abort("https keep-alive stalled waiting for EOF")

  th0 = os.monotonic_ns()
  r_hd = must(http.request("HEAD", base + "/head", [], "", 5000, ca_path), "https_head")
  th1 = os.monotonic_ns()
  check_eq(r_hd.body, "", "https_head_body")
  if (th1 - th0) > 1200000000
    abort("https HEAD stalled waiting for EOF")

  r_red = must(http.get_https(base + "/redir", 5000, ca_path), "https_redirect")
  check_eq(r_red.body, "hello-over-tls", "https_redirect_body")

  reject(http.http_request_follow("GET", base + "/downgrade", [], "", 5000, ca_path), "https_downgrade_reject")
  reject(http.request("GET", base + "/oversized", [], "", 5000, ca_path, 128), "https_oversized_reject")

  // 6. Default zero-flag http.get(url) over http:// and fail-closed over untrusted https://
  match http.get("http://127.0.0.1:" + plain_port_s + "/hello")
    http.HttpResponse(resp)
      check_eq(resp.body, "hello-over-tls", "http_get_plain")
    http.HttpError(_, msg)
      abort("http.get plain failed: " + msg)
  match http.get(base + "/hello")
    http.HttpResponse(_)
      abort("http.get should fail closed on untrusted self-signed cert")
    http.HttpError(_, _)
      unit

  // 7. Embedded NUL guards
  reject(net.tls_connect("local" + byte_text(0) + "host", good_port, 1000, ca_path), "nul_host")
  reject(net.tls_connect("localhost", good_port, 1000, ca_path + byte_text(0)), "nul_ca")

  print("TLS_SUITE_OK")
  unit

main()
'''


TLS_ACCEPT_SOURCE = r'''
import net
import io
from option import Result, Ok, Err

must[T](res: Result[T, String], label: String) -> T
  match res
    Ok(v) => v
    Err(e) => abort(label + " failed: " + e)

main() -> Unit
  args = arguments()
  port_file = args[0]
  cert_path = args[1]
  key_or_pass = args[2]

  listener = must(net.tcp_listen("127.0.0.1", 0, 16), "listen")
  port = must(listener.local_port(), "local_port")
  _ = io.write(port_file, number_text(port))

  tcp = must(listener.accept(5000), "accept")
  tls = must(net.tls_accept(tcp, cert_path, key_or_pass), "tls_accept")
  msg = must(tls.read(4096), "tls_srv_read")
  _ = must(tls.write_all("ECHO:" + msg), "tls_srv_write")
  _ = must(tls.close(), "tls_srv_close")
  _ = listener.close()
  print("TLS_ACCEPT_OK:" + msg)
  unit

main()
'''


def test_suite1_tls(work: Path) -> None:
    print("[Suite 1] Live Turnkey HTTPS/TLS (zero extra linker flags)...", flush=True)
    pki = generate_test_pki(work)
    plain_srv = _LocalHttpsServer(None, None)
    good_srv = _LocalHttpsServer(pki["srv_crt"], pki["srv_key"], plain_port=plain_srv.port)
    bad_srv = _LocalHttpsServer(pki["bad_crt"], pki["bad_key"], plain_port=plain_srv.port)
    slow_srv = _SlowlorisTlsServer()
    exp_srv = _LocalHttpsServer(pki["exp_crt"], pki["exp_key"]) if pki["exp_crt"] and pki["exp_key"] else None
    v6_srv = None
    try:
        v6_srv = _LocalHttpsServer(pki["srv_crt"], pki["srv_key"], ipv6=True)
    except OSError:
        v6_srv = None
    empty_ca = work / "empty_ca.pem"
    empty_ca.write_text("not a valid certificate\n", encoding="utf-8")
    plain_srv.start()
    good_srv.start()
    bad_srv.start()
    slow_srv.start()
    if exp_srv:
        exp_srv.start()
    if v6_srv:
        v6_srv.start()
    try:
        src = work / "tls_client.th"
        src.write_text(TLS_CLIENT_SOURCE, encoding="utf-8")
        res = run_cmd([
            *DRIVER, "run", str(src),
            str(good_srv.port), str(bad_srv.port), str(plain_srv.port), str(pki["ca_crt"]),
            str(slow_srv.port), str(exp_srv.port if exp_srv else 0),
            str(v6_srv.port if v6_srv else 0), str(empty_ca),
        ])
        assert res.stdout.strip() == "TLS_SUITE_OK", f"Unexpected output: {res.stdout!r}\n{res.stderr}"

        # Live server-side net.tls_accept test (macOS PKCS#12 or Linux PEM)
        if IS_MAC or IS_LINUX:
            srv_src = work / "tls_accept_srv.th"
            srv_exe = work / "tls_accept_srv"
            srv_src.write_text(TLS_ACCEPT_SOURCE, encoding="utf-8")
            run_cmd([*DRIVER, "compile", str(srv_src), str(srv_exe)])
            port_file = work / "tls_accept_port.txt"
            cert_arg = str(pki["srv_p12"]) if IS_MAC else str(pki["srv_crt"])
            key_arg = "theapass" if IS_MAC else str(pki["srv_key"])
            proc = subprocess.Popen(
                [str(srv_exe), str(port_file), cert_arg, key_arg],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                deadline = time.time() + 5.0
                while not port_file.exists() and time.time() < deadline:
                    time.sleep(0.02)
                assert port_file.exists(), "tls_accept server failed to bind"
                port = int(port_file.read_text().strip())
                cctx = ssl.create_default_context(cafile=str(pki["ca_crt"]))
                with socket.create_connection(("127.0.0.1", port), timeout=5.0) as raw_s:
                    with cctx.wrap_socket(raw_s, server_hostname="localhost") as ss:
                        ss.sendall(b"ping-tls-accept")
                        reply = ss.recv(4096)
                        assert reply == b"ECHO:ping-tls-accept", f"Bad tls_accept reply: {reply!r}"
                out, err = proc.communicate(timeout=5)
                assert proc.returncode == 0 and "TLS_ACCEPT_OK:ping-tls-accept" in out, f"rc={proc.returncode} out={out!r} err={err!r}"
            finally:
                if proc.poll() is None:
                    proc.kill()
    finally:
        if v6_srv:
            v6_srv.stop()
        if exp_srv:
            exp_srv.stop()
        slow_srv.stop()
        bad_srv.stop()
        good_srv.stop()
        plain_srv.stop()
    print("  [PASS] Suite 1: Turnkey TLS client + HTTPS/1.1 + fail-closed CA/hostname + tls_accept (ZERO extra linker flags)", flush=True)


# ============================================================================
# Suite 2: Multi-FD Readiness Polling (16 sockets + timeout + HUP + Poller)
# ============================================================================
POLL_MANY_SOURCE = r'''
import net
import os
from option import Result, Ok, Err

must[T](res: Result[T, String], label: String) -> T
  match res
    Ok(v) => v
    Err(e) => abort(label + " failed: " + e)

reject[T](res: Result[T, String], label: String) -> Unit
  match res
    Ok(_) => abort(label + " unexpectedly succeeded")
    Err(_) => unit

main() -> Unit
  listener = must(net.tcp_listen("127.0.0.1", 0, 64), "listen")
  port = must(listener.local_port(), "local_port")

  // Establish 16 simultaneous loopback TCP socket pairs
  mut clients: List[net.TcpStream] = []
  mut servers: List[net.TcpStream] = []
  mut srv_fds: List[Int] = []
  mut want_r: List[Int] = []
  mut i = 0
  while i < 16
    c = must(net.tcp_connect("127.0.0.1", port, 3000), "connect_" + number_text(i))
    s = must(listener.accept(3000), "accept_" + number_text(i))
    _ = must(c.set_nodelay(true), "nodelay_c")
    _ = must(s.set_nodelay(true), "nodelay_s")
    _ = must(s.set_nonblocking(true), "nb_s")
    clients = clients + [c]
    servers = servers + [s]
    srv_fds = srv_fds + [s.fd()]
    want_r = want_r + [net.POLL_READ]
    i = i + 1

  // 1. Idle timeout check (60 ms -> all 16 masks == 0)
  t0 = os.monotonic_ns()
  idle_masks = must(net.poll_many(srv_fds, want_r, 60), "poll_idle")
  t1 = os.monotonic_ns()
  if len(idle_masks) != 16
    abort("idle_masks wrong length")
  if (t1 - t0) < 30000000 or (t1 - t0) > 2000000000
    abort("idle timeout duration out of bounds")
  i = 0
  while i < 16
    if idle_masks[i] != 0
      abort("idle socket reported ready at index " + number_text(i))
    i = i + 1

  // 2. Wake odd sockets {1, 3, 5, 7, 9, 11, 13, 15}
  i = 1
  while i < 16
    _ = must(clients[i].write_all("odd-" + number_text(i)), "write_odd_" + number_text(i))
    i = i + 2

  // Wait until all 8 odd sockets report POLL_READ (loop in case loopback delivers in >1 batch)
  mut odd_seen = 0
  mut rounds = 0
  mut odd_got: List[Bool] = []
  i = 0
  while i < 16
    odd_got = odd_got + [false]
    i = i + 1
  while odd_seen < 8 and rounds < 20
    ms = must(net.poll_many(srv_fds, want_r, 500), "poll_odd")
    mut next_got: List[Bool] = []
    i = 0
    while i < 16
      if (i % 2 == 0) and (ms[i] != 0)
        abort("even socket spuriously ready at " + number_text(i))
      if (i % 2 == 1) and ((ms[i] & net.POLL_READ) != 0) and not odd_got[i]
        got = must(servers[i].read(64, 0), "read_odd_" + number_text(i))
        want = "odd-" + number_text(i)
        if got != want
          abort("odd payload mismatch: " + got + " vs " + want)
        odd_seen = odd_seen + 1
        next_got = next_got + [true]
      else
        next_got = next_got + [odd_got[i]]
      i = i + 1
    odd_got = next_got
    rounds = rounds + 1
  if odd_seen != 8
    abort("expected 8 odd wakeups, got " + number_text(odd_seen))

  // 3. Wake even sockets {0, 2, ..., 14}
  i = 0
  while i < 16
    _ = must(clients[i].write_all("even-" + number_text(i)), "write_even_" + number_text(i))
    i = i + 2
  mut even_seen = 0
  rounds = 0
  mut even_got: List[Bool] = []
  i = 0
  while i < 16
    even_got = even_got + [false]
    i = i + 1
  while even_seen < 8 and rounds < 20
    ms = must(net.poll_many(srv_fds, want_r, 500), "poll_even")
    mut next_got: List[Bool] = []
    i = 0
    while i < 16
      if (i % 2 == 1) and (ms[i] != 0)
        abort("odd socket spuriously ready at " + number_text(i))
      if (i % 2 == 0) and ((ms[i] & net.POLL_READ) != 0) and not even_got[i]
        got = must(servers[i].read(64, 0), "read_even_" + number_text(i))
        want = "even-" + number_text(i)
        if got != want
          abort("even payload mismatch: " + got + " vs " + want)
        even_seen = even_seen + 1
        next_got = next_got + [true]
      else
        next_got = next_got + [even_got[i]]
      i = i + 1
    even_got = next_got
    rounds = rounds + 1
  if even_seen != 8
    abort("expected 8 even wakeups, got " + number_text(even_seen))

  // 4. Peer hangup detection (POLL_HUP): close client sockets 0, 5, 10, 15
  _ = must(clients[0].close(), "close_c0")
  _ = must(clients[5].close(), "close_c5")
  _ = must(clients[10].close(), "close_c10")
  _ = must(clients[15].close(), "close_c15")
  mut hup_count = 0
  rounds = 0
  while hup_count < 4 and rounds < 20
    ms = must(net.poll_many(srv_fds, want_r, 300), "poll_hup")
    mut hc = 0
    for idx in [0, 5, 10, 15]
      if (ms[idx] & net.POLL_HUP) != 0
        hc = hc + 1
    hup_count = hc
    if hup_count < 4
      os.sleep_ms(10)
    rounds = rounds + 1
  if hup_count != 4
    abort("expected 4 POLL_HUP events, got " + number_text(hup_count))

  // 5. Duplicate fd handling + write readiness
  dup_fds = [srv_fds[1], srv_fds[1]]
  dup_wants = [net.POLL_WRITE, net.POLL_READ | net.POLL_WRITE]
  dup_res = must(net.poll_many(dup_fds, dup_wants, 200), "poll_dup")
  if (dup_res[0] & net.POLL_WRITE) == 0 or (dup_res[1] & net.POLL_WRITE) == 0
    abort("duplicate fd poll_many missed POLL_WRITE")

  // 6. Reusable Poller handle across 8 still-live sockets {1,2,3,4,6,7,8,9}
  poller = must(net.poller_new(), "poller_new")
  live_idx = [1, 2, 3, 4, 6, 7, 8, 9]
  for idx in live_idx
    _ = must(poller.register(srv_fds[idx], net.POLL_READ), "poller_reg")
  idle_evs = must(poller.wait(30, 16), "poller_idle")
  if len(idle_evs) != 0
    abort("poller idle returned events")
  _ = must(clients[3].write_all("poller-msg-3"), "write_p3")
  _ = must(clients[8].write_all("poller-msg-8"), "write_p8")
  mut p_hits = 0
  rounds = 0
  while p_hits < 2 and rounds < 20
    evs = must(poller.wait(500, 16), "poller_wait")
    for ev in evs
      if ev.fd == srv_fds[3] and (ev.events & net.POLL_READ) != 0
        d3 = must(servers[3].read(64, 0), "read_p3")
        if d3 != "poller-msg-3"
          abort("poller payload 3 mismatch")
        p_hits = p_hits + 1
      elif ev.fd == srv_fds[8] and (ev.events & net.POLL_READ) != 0
        d8 = must(servers[8].read(64, 0), "read_p8")
        if d8 != "poller-msg-8"
          abort("poller payload 8 mismatch")
        p_hits = p_hits + 1
    rounds = rounds + 1
  if p_hits != 2
    abort("expected 2 reusable Poller wakeups, got " + number_text(p_hits))
  _ = must(poller.unregister(srv_fds[3]), "poller_unreg")
  _ = must(poller.close(), "poller_close")
  // Double-close and use-after-close on Poller MUST fail cleanly (zero double-free / fd-reuse bug)
  reject(poller.close(), "poller_double_close")
  reject(poller.register(srv_fds[1], net.POLL_READ), "poller_reg_after_close")
  reject(poller.wait(0, 8), "poller_wait_after_close")

  // 6b. Large duplicate-fd batch (512 copies) must be strictly O(N) and filter masks per slot
  mut many_dup_fds: List[Int] = []
  mut many_dup_wants: List[Int] = []
  i = 0
  while i < 512
    many_dup_fds = many_dup_fds + [srv_fds[1]]
    many_dup_wants = many_dup_wants + [if (i % 2) == 0 then net.POLL_WRITE else net.POLL_READ]
    i = i + 1
  many_dup_out = must(net.poll_many(many_dup_fds, many_dup_wants, 200), "poll_many_512_dups")
  if len(many_dup_out) != 512 or (many_dup_out[0] & net.POLL_WRITE) == 0 or (many_dup_out[1] & net.POLL_WRITE) != 0
    abort("512 duplicate fd poll_many per-slot mask filter failed")

  // 7. Error & validation checks
  empty_res = must(net.poll_many([], [], 0), "poll_empty")
  if len(empty_res) != 0
    abort("empty poll_many should return []")
  reject(net.poll_many([srv_fds[1]], [net.POLL_READ, net.POLL_READ], 0), "mismatch_len")
  reject(net.poll_many([-1], [net.POLL_READ], 0), "neg_fd")
  reject(net.poll_many([srv_fds[1]], [net.POLL_READ], -5), "bad_timeout")

  // Close all remaining sockets, then confirm closed fd is rejected cleanly
  closed_fd = servers[1].fd()
  i = 0
  while i < 16
    if i != 0 and i != 5 and i != 10 and i != 15
      _ = clients[i].close()
    _ = servers[i].close()
    i = i + 1
  _ = listener.close()
  reject(net.poll_many([closed_fd], [net.POLL_READ], 0), "closed_fd")

  print("POLL_MANY_16_SOCKETS_OK")
  unit

main()
'''


def test_suite2_poll_many(work: Path) -> None:
    print("[Suite 2] Live Multi-FD Poll (kqueue/epoll 16 sockets + HUP + Poller)...", flush=True)
    src = work / "poll_many.th"
    src.write_text(POLL_MANY_SOURCE, encoding="utf-8")
    res = run_cmd([*DRIVER, "run", str(src)])
    assert res.stdout.strip() == "POLL_MANY_16_SOCKETS_OK", f"Unexpected output: {res.stdout!r}\n{res.stderr}"
    print("  [PASS] Suite 2: Multi-FD poll_many (16 sockets + timeout + odd/even + HUP + dups) + reusable Poller", flush=True)


# ============================================================================
# Suite 3: Cycle-Safe FS (lstat, is_symlink, make_temp_dir, walk_dir)
# ============================================================================
SAFE_FS_SOURCE = r'''
import io
import strings
from option import Result, Ok, Err

must[T](res: Result[T, String], label: String) -> T
  match res
    Ok(v) => v
    Err(e) => abort(label + " failed: " + e)

reject[T](res: Result[T, String], label: String) -> Unit
  match res
    Ok(_) => abort(label + " unexpectedly succeeded")
    Err(_) => unit

main() -> Unit
  args = arguments()
  tree_root = args[0]
  loop_link = args[1]
  broken_link = args[2]
  file_link = args[3]
  reg_file = args[4]
  unreadable_tree = args[5]

  // 1. io.make_temp_dir: 8 unique dirs, mode 0700, reject traversal/NUL prefixes
  mut temps: List[String] = []
  mut i = 0
  while i < 8
    d = must(io.make_temp_dir("thea_mkdtemp_"), "mkdtemp_" + number_text(i))
    st = must(io.lstat(d), "lstat_temp")
    if not st.is_dir or st.is_symlink
      abort("temp dir is not real dir: " + d)
    if (st.mode & 511) != 448
      abort("temp dir mode is not 0700: " + number_text(st.mode))
    for prev in temps
      if prev == d
        abort("duplicate temp dir created: " + d)
    temps = temps + [d]
    i = i + 1
  for d in temps
    _ = must(io.remove(d), "cleanup_temp")

  reject(io.make_temp_dir("../escape"), "mkdtemp_dotdot")
  reject(io.make_temp_dir("."), "mkdtemp_dot")
  reject(io.make_temp_dir(".."), "mkdtemp_dotdot_bare")
  reject(io.make_temp_dir("a..b"), "mkdtemp_embed_dotdot")
  reject(io.make_temp_dir("a/b"), "mkdtemp_slash")
  reject(io.make_temp_dir("a\\b"), "mkdtemp_backslash")
  reject(io.make_temp_dir("bad" + byte_text(0) + "pref"), "mkdtemp_nul")

  // 2. lstat vs stat + is_symlink
  st_reg = must(io.lstat(reg_file), "lstat_reg")
  if not st_reg.is_file or st_reg.is_dir or st_reg.is_symlink or st_reg.size != 5
    abort("bad lstat on regular file")
  if io.is_symlink(reg_file)
    abort("regular file reported as symlink")

  st_root = must(io.lstat(tree_root), "lstat_root")
  if not st_root.is_dir or st_root.is_file or st_root.is_symlink
    abort("bad lstat on dir")

  st_loop = must(io.lstat(loop_link), "lstat_loop")
  if not st_loop.is_symlink or st_loop.is_dir or st_loop.is_file
    abort("bad lstat on dir symlink")
  if not io.is_symlink(loop_link)
    abort("is_symlink false on dir symlink")
  st_loop_follow = must(io.stat(loop_link), "stat_loop")
  if not st_loop_follow.is_dir or st_loop_follow.is_symlink
    abort("stat should follow dir symlink")

  st_broken = must(io.lstat(broken_link), "lstat_broken")
  if not st_broken.is_symlink or st_broken.is_file or st_broken.is_dir
    abort("bad lstat on broken symlink")
  if not io.is_symlink(broken_link)
    abort("is_symlink false on broken symlink")
  reject(io.stat(broken_link), "stat_broken_should_err")

  if not io.is_symlink(file_link)
    abort("is_symlink false on file symlink")

  reject(io.lstat(reg_file + byte_text(0)), "lstat_nul")
  if io.is_symlink(reg_file + byte_text(0))
    abort("is_symlink true on NUL path")

  // 3. walk_dir: cycle-safe, broken-symlink-safe, depth-capped, entry-capped
  // Tree layout created by Python:
  //   depth 1: a.txt (file), sub (dir), loop_root (symlink->root), broken (broken symlink), link_a (symlink->a.txt)
  //   depth 2: sub/b.txt (file), sub/deep (dir), sub/back_root (symlink->root), sub/self_sub (symlink->sub)
  //   depth 3: sub/deep/c.txt (file)
  // Total = 10 entries!
  all_entries = must(io.walk_dir(tree_root, 16, 1000), "walk_full")
  if len(all_entries) != 10
    abort("expected 10 walk entries, got " + number_text(len(all_entries)))
  mut n_files = 0
  mut n_dirs = 0
  mut n_links = 0
  mut saw_broken = false
  mut saw_c = false
  for e in all_entries
    if e.is_file
      n_files = n_files + 1
    if e.is_dir
      n_dirs = n_dirs + 1
    if e.is_symlink
      n_links = n_links + 1
    if e.name == "broken" and e.is_symlink and e.depth == 1
      saw_broken = true
    if e.name == "c.txt" and e.is_file and e.depth == 3
      saw_c = true
  if n_files != 3 or n_dirs != 2 or n_links != 5 or not saw_broken or not saw_c
    abort("walk_full counts mismatch: f=" + number_text(n_files) + " d=" + number_text(n_dirs) + " l=" + number_text(n_links))

  // Depth cap = 1 (5 immediate children only)
  d1 = must(io.walk_dir(tree_root, 1, 1000), "walk_d1")
  if len(d1) != 5
    abort("expected 5 entries at max_depth=1, got " + number_text(len(d1)))
  for e in d1
    if e.depth != 1
      abort("entry exceeded max_depth=1")

  // Depth cap = 0 -> []
  d0 = must(io.walk_dir(tree_root, 0, 1000), "walk_d0")
  if len(d0) != 0
    abort("expected 0 entries at max_depth=0")

  // Entry cap exceeded -> Err; max_entries=0 -> Ok([]) on empty dir, Err on non-empty dir
  reject(io.walk_dir(tree_root, 16, 4), "walk_max_entries")
  reject(io.walk_dir(tree_root, 16, 0), "walk_max_entries_zero_nonempty")
  empty_tmp = must(io.make_temp_dir("thea_empty_walk_"), "mkdtemp_empty_walk")
  empty_walk = must(io.walk_dir(empty_tmp, 16, 0), "walk_empty_zero_cap")
  if len(empty_walk) != 0
    abort("expected 0 entries walking empty dir")
  _ = must(io.remove(empty_tmp), "rm_empty_walk")

  // Trailing slash on real dir succeeds, trailing slash on symlink root STILL rejected!
  slash_entries = must(io.walk_dir(tree_root + "/", 16, 1000), "walk_trailing_slash")
  if len(slash_entries) != 10
    abort("expected 10 entries with trailing slash")
  reject(io.walk_dir(loop_link + "/", 16, 1000), "walk_symlink_root_trailing_slash")

  // Symlink as root -> Err (never follow root symlink!)
  reject(io.walk_dir(loop_link, 16, 1000), "walk_symlink_root")

  // Regular file as root -> Err
  reject(io.walk_dir(reg_file, 16, 1000), "walk_file_root")

  // NUL path & negative limits -> Err
  reject(io.walk_dir(tree_root + byte_text(0), 16, 1000), "walk_nul_root")
  reject(io.walk_dir(tree_root, -1, 1000), "walk_neg_depth")
  reject(io.walk_dir(tree_root, 16, -1), "walk_neg_entries")

  // Unreadable subdirectory -> Err (when non-root on POSIX)
  if len(unreadable_tree) > 0
    reject(io.walk_dir(unreadable_tree, 16, 1000), "walk_unreadable_subdir")

  print("SAFE_FS_OK")
  unit

main()
'''


def test_suite3_safe_fs(work: Path) -> None:
    print("[Suite 3] Live Cycle-Safe FS (lstat, is_symlink, make_temp_dir, walk_dir)...", flush=True)
    tree = work / "fs_tree"
    sub = tree / "sub"
    deep = sub / "deep"
    deep.mkdir(parents=True)
    a_txt = tree / "a.txt"
    a_txt.write_bytes(b"hello")
    (sub / "b.txt").write_bytes(b"world!")
    (deep / "c.txt").write_bytes(b"deep")

    loop_link = tree / "loop_root"
    broken_link = tree / "broken"
    file_link = tree / "link_a"
    os.symlink(tree, loop_link)
    os.symlink(work / "does_not_exist_target", broken_link)
    os.symlink(a_txt, file_link)
    os.symlink(tree, sub / "back_root")
    os.symlink(sub, sub / "self_sub")

    unreadable_tree = work / "unreadable_tree"
    unreadable_sub = unreadable_tree / "locked"
    unreadable_sub.mkdir(parents=True)
    (unreadable_sub / "secret.txt").write_bytes(b"x")
    use_unreadable = (not IS_WIN) and hasattr(os, "geteuid") and os.geteuid() != 0
    if use_unreadable:
        os.chmod(unreadable_sub, 0o000)
    try:
        src = work / "safe_fs.th"
        src.write_text(SAFE_FS_SOURCE, encoding="utf-8")
        res = run_cmd([
            *DRIVER, "run", str(src),
            str(tree), str(loop_link), str(broken_link), str(file_link), str(a_txt),
            str(unreadable_tree) if use_unreadable else "",
        ])
        assert res.stdout.strip() == "SAFE_FS_OK", f"Unexpected output: {res.stdout!r}\n{res.stderr}"
    finally:
        if use_unreadable:
            os.chmod(unreadable_sub, 0o755)
    print("  [PASS] Suite 3: lstat, is_symlink, make_temp_dir (0700 + unique), walk_dir (cycles + broken symlinks + caps)", flush=True)


# ============================================================================
# Suite 4: HIP Runtime Compilation (HIPRTC -> HSACO) & Hardening
# ============================================================================
MOCK_HIP_C = r'''
#define _POSIX_C_SOURCE 200809L
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
#include <stdio.h>

static uint32_t g_last_gx = 0, g_last_gy = 0, g_last_gz = 0;
static uint32_t g_last_bx = 0, g_last_by = 0, g_last_bz = 0;
static int g_free_count = 0;
static int g_saw_elf_hsaco = 0;

struct mock_prog {
    char *src;
    char *log;
    unsigned char *code;
    size_t code_sz;
};

int hiprtcCreateProgram(void **prog, const char *src, const char *name, int numHeaders, const char *const *headers, const char *const *includeNames) {
    (void)name; (void)numHeaders; (void)headers; (void)includeNames;
    if (!prog || !src) return 1;
    struct mock_prog *p = calloc(1, sizeof(*p));
    p->src = strdup(src);
    *prog = p;
    return 0;
}

int hiprtcCompileProgram(void *prog, int numOptions, const char *const *options) {
    struct mock_prog *p = (struct mock_prog *)prog;
    if (!p || !p->src) return 1;
    if (strstr(p->src, "SYNTAX_ERROR_TRIGGER")) {
        p->log = strdup("mock_hiprtc: error: intentional syntax error in HIP kernel");
        return 6; /* HIPRTC_ERROR_COMPILATION */
    }
    int saw_arch = 0;
    for (int i = 0; i < numOptions; ++i) {
        if (options[i] && strstr(options[i], "--offload-arch=")) saw_arch = 1;
    }
    /* Produce synthetic AMDGCN HSACO ELF header WITH embedded NUL bytes! */
    static const unsigned char hsaco_hdr[24] = {
        0x7f, 'E', 'L', 'F', 2, 1, 1, 0,
        0, 0, 0, 0, 0, 0, 0, 0,
        'H', 'S', 'A', 'C', 'O', 0, 0, 1
    };
    p->code_sz = sizeof(hsaco_hdr) + (saw_arch ? 4u : 0u);
    p->code = calloc(1, p->code_sz);
    memcpy(p->code, hsaco_hdr, sizeof(hsaco_hdr));
    if (saw_arch) memcpy(p->code + sizeof(hsaco_hdr), "GFX!", 4);
    return 0;
}

int hiprtcGetProgramLogSize(void *prog, size_t *sz) {
    struct mock_prog *p = (struct mock_prog *)prog;
    if (!p || !sz) return 1;
    *sz = p->log ? (strlen(p->log) + 1) : 1;
    return 0;
}

int hiprtcGetProgramLog(void *prog, char *log) {
    struct mock_prog *p = (struct mock_prog *)prog;
    if (!p || !log) return 1;
    if (p->log) strcpy(log, p->log); else log[0] = '\0';
    return 0;
}

int hiprtcGetCodeSize(void *prog, size_t *sz) {
    struct mock_prog *p = (struct mock_prog *)prog;
    if (!p || !sz || !p->code) return 1;
    *sz = p->code_sz;
    return 0;
}

int hiprtcGetCode(void *prog, char *code) {
    struct mock_prog *p = (struct mock_prog *)prog;
    if (!p || !code || !p->code) return 1;
    memcpy(code, p->code, p->code_sz);
    return 0;
}

int hiprtcDestroyProgram(void **prog) {
    if (!prog || !*prog) return 1;
    struct mock_prog *p = (struct mock_prog *)(*prog);
    free(p->src); free(p->log); free(p->code); free(p);
    *prog = NULL;
    return 0;
}

int hipSetDevice(int dev) { (void)dev; return 0; }
int hipDeviceSynchronize(void) { return 0; }
int hipMalloc(void **ptr, size_t bytes) {
    void *p = calloc(1, bytes ? bytes : 1);
    if (!p) return 2;
    *ptr = p;
    return 0;
}
int hipFree(void *ptr) { g_free_count++; free(ptr); return 0; }
int hipMemcpy(void *dst, const void *src, size_t bytes, int kind) {
    (void)kind;
    memcpy(dst, src, bytes);
    return 0;
}
int hipModuleLoadData(void **mod, const void *image) {
    const unsigned char *b = (const unsigned char *)image;
    if (!b) return 1;
    /* Require genuine ELF HSACO magic with embedded NUL bytes intact */
    if (b[0] == 0x7f && b[1] == 'E' && b[2] == 'L' && b[3] == 'F' && b[7] == 0 && b[16] == 'H' && b[20] == 'O') {
        g_saw_elf_hsaco = 1;
    } else {
        return 300;
    }
    if (mod) *mod = (void *)(uintptr_t)0x55AA1122ULL;
    return 0;
}
int hipModuleGetFunction(void **fn, void *mod, const char *name) {
    (void)mod; (void)name;
    if (!g_saw_elf_hsaco) return 301;
    if (fn) *fn = (void *)(uintptr_t)0x77BB3344ULL;
    return 0;
}
int hipModuleLaunchKernel(void *fn, unsigned int gx, unsigned int gy, unsigned int gz,
                          unsigned int bx, unsigned int by, unsigned int bz,
                          unsigned int smem, void *stream, void **params, void **extra) {
    (void)fn; (void)smem; (void)stream; (void)extra;
    g_last_gx = gx; g_last_gy = gy; g_last_gz = gz;
    g_last_bx = bx; g_last_by = by; g_last_bz = bz;
    if (!params) return 0;
    /* Write observed gx into dst[0] so Thea can assert ZERO 20-bit truncation! */
    uint32_t *dst = (uint32_t *)(uintptr_t)(*(uint64_t *)params[0]);
    const uint32_t *src = (const uint32_t *)(uintptr_t)(*(uint64_t *)params[1]);
    int64_t n = *(int64_t *)params[2];
    if (n >= 2) {
        dst[0] = gx;
        dst[1] = src[0] + bx;
    }
    return 0;
}
'''

HIP_HARDENING_SOURCE = r'''
import hip
import os
import bytes
import strings
from option import Result, Ok, Err

must[T](res: Result[T, String], label: String) -> T
  match res
    Ok(v) => v
    Err(e) => abort(label + " failed: " + e)

reject[T](res: Result[T, String], label: String) -> Unit
  match res
    Ok(_) => abort(label + " unexpectedly succeeded")
    Err(_) => unit

u32_le_at(s: String, off: Int) -> Int
  byte_at(s, off) | (byte_at(s, off + 1) << 8) | (byte_at(s, off + 2) << 16) | (byte_at(s, off + 3) << 24)

vec_scale_hip(t: hip.Thread) -> Unit
  n = hip.int_arg(0)
  if t.x < n
    v = hip.load_f32(0, t.x)
    hip.store_f32(1, t.x, v * 2.0)
    unit
  else
    unit

main() -> Unit
  args = arguments()
  mock_lib_path = args[0]

  // 1. Compiler lowering check (hip.kernel + hip.hip_source)
  k_lowered = hip.kernel(vec_scale_hip)
  src_emitted = hip.hip_source(vec_scale_hip)
  if hip.kernel_name(k_lowered) != "vec_scale_hip" or hip.kernel_source(k_lowered) != src_emitted
    abort("hip.kernel / hip.hip_source mismatch")
  if not strings.contains(src_emitted, "__global__ void vec_scale_hip")
    abort("emitted HIP source missing kernel signature")

  // 2. Host-side validate_dims overflow & bounds checks (NO silent 20-bit masking!)
  _ = must(hip.validate_dims(hip.dim3(2000000, 65535, 65535), hip.dim3(256, 4, 1)), "valid_large_grid")
  reject(hip.validate_dims(hip.dim3(0, 1, 1), hip.dim3(1, 1, 1)), "zero_gx")
  reject(hip.validate_dims(hip.dim3(-1, 1, 1), hip.dim3(1, 1, 1)), "neg_gx")
  reject(hip.validate_dims(hip.dim3(2147483648, 1, 1), hip.dim3(1, 1, 1)), "overflow_gx")
  reject(hip.validate_dims(hip.dim3(1, 65536, 1), hip.dim3(1, 1, 1)), "overflow_gy")
  reject(hip.validate_dims(hip.dim3(1, 1, 65536), hip.dim3(1, 1, 1)), "overflow_gz")
  reject(hip.validate_dims(hip.dim3(1, 1, 1), hip.dim3(1025, 1, 1)), "overflow_bx")
  reject(hip.validate_dims(hip.dim3(1, 1, 1), hip.dim3(1, 1, 65)), "overflow_bz")
  reject(hip.validate_dims(hip.dim3(1, 1, 1), hip.dim3(32, 32, 2)), "overflow_block_product")

  // 3. Live mock libhiprtc + libamdhip64 pipeline
  dev1 = must(hip.open_library(mock_lib_path, 0), "open_dev1")
  dev2 = must(hip.open_library(mock_lib_path, 0), "open_dev2")
  rtc_lib = must(os.dlopen(mock_lib_path), "open_mock_hiprtc")

  // 3a. Compile lowered HIP C++ source -> binary HSACO (with embedded NUL bytes) -> load via hipModuleLoadData
  loaded_k = must(hip.compile_kernel_with_library(dev1, rtc_lib, k_lowered, ["--offload-arch=gfx1100"]), "compile_kernel")
  hsaco = hip.kernel_code_object(loaded_k)
  if len(hsaco) != 28 or byte_at(hsaco, 0) != 127 or byte_at(hsaco, 1) != 69 or byte_at(hsaco, 7) != 0
    abort("HSACO binary bytes corrupted or truncated at NUL")

  // 3b. Bad HIP C++ source -> surfaces HIPRTC compiler error log
  bad_k = hip.kernel_from_source("broken", "SYNTAX_ERROR_TRIGGER")
  match hip.compile_kernel_with_library(dev1, rtc_lib, bad_k, [])
    Ok(_) => abort("broken HIP kernel should fail compilation")
    Err(msg)
      if not strings.contains(msg, "intentional syntax error")
        abort("missing HIPRTC compile log: " + msg)

  // 3c. Alloc + upload + launch with grid.x = 2000000 (> 2^20 = 1048576!) -> PROVES ZERO 20-BIT TRUNCATION!
  b_src = must(hip.alloc(dev1, 2, "u32"), "alloc_src")
  b_dst = must(hip.alloc(dev1, 2, "u32"), "alloc_dst")
  reject(hip.alloc(dev1, 4, "bogus_dtype"), "bad_dtype")
  _ = must(hip.upload_bytes(dev1, b_src, bytes.encode_u32_le(42) + bytes.encode_u32_le(0)), "upload_src")
  _ = must(hip.launch(dev1, loaded_k, hip.dim3(2000000, 1, 1), hip.dim3(64, 1, 1), [b_dst, b_src], [2]), "launch_large_gx")
  _ = must(hip.sync(dev1), "sync_dev1")
  raw_out = must(hip.download_bytes(dev1, b_dst), "download_dst")
  if u32_le_at(raw_out, 0) != 2000000
    abort("grid.x truncated! got=" + number_text(u32_le_at(raw_out, 0)))
  if u32_le_at(raw_out, 4) != 106
    abort("kernel output mismatch! got=" + number_text(u32_le_at(raw_out, 4)))

  // 4. Buffer ownership & cross-device checks
  reject(hip.upload_bytes(dev2, b_src, bytes.encode_u32_le(1)), "cross_dev_upload")
  reject(hip.download_bytes(dev2, b_src), "cross_dev_download")
  reject(hip.free_buffer(dev2, b_src), "cross_dev_free")
  reject(hip.launch(dev2, loaded_k, hip.dim3(1, 1, 1), hip.dim3(1, 1, 1), [b_dst, b_src], [2]), "cross_dev_launch")

  // 5. Freed-handle & double-free checks
  _ = must(hip.free_buffer(dev1, b_src), "free_src_once")
  reject(hip.free_buffer(dev1, b_src), "double_free_src")
  reject(hip.upload_bytes(dev1, b_src, bytes.encode_u32_le(1)), "use_after_free_upload")
  reject(hip.download_bytes(dev1, b_src), "use_after_free_download")
  reject(hip.launch(dev1, loaded_k, hip.dim3(1, 1, 1), hip.dim3(1, 1, 1), [b_dst, b_src], [2]), "use_after_free_launch")

  // 6. Closed-device checks (no UAF, idempotent close)
  _ = must(hip.free_buffer(dev1, b_dst), "free_dst")
  hip.close(dev1)
  hip.close(dev1)
  reject(hip.alloc(dev1, 4, "f32"), "closed_dev_alloc")
  reject(hip.sync(dev1), "closed_dev_sync")
  reject(hip.launch(dev1, loaded_k, hip.dim3(1, 1, 1), hip.dim3(1, 1, 1), [], []), "closed_dev_launch")

  hip.close(dev2)
  _ = os.dlclose(rtc_lib)
  print("HIP_RTC_AND_HARDENING_OK")
  unit

main()
'''


def test_suite4_hip(work: Path) -> None:
    print("[Suite 4] Live HIP Runtime Compilation (HIPRTC->HSACO) & Hardening...", flush=True)
    clang = find_clang()
    mock_c = work / "mock_hip.c"
    mock_ext = ".dylib" if IS_MAC else ".so"
    mock_lib = work / f"libmock_hip{mock_ext}"
    mock_c.write_text(MOCK_HIP_C, encoding="utf-8")
    run_cmd([clang, "-std=c11", "-O2", "-shared", "-fPIC", str(mock_c), "-o", str(mock_lib)])

    src = work / "hip_hardening.th"
    src.write_text(HIP_HARDENING_SOURCE, encoding="utf-8")

    # Verify LLVM IR emission explicitly via thea-compiler if present
    compiler = ROOT / "build" / ("mac" if IS_MAC else "linux") / "thea-compiler"
    if compiler.is_file():
        ll_out = work / "hip_hardening.ll"
        run_cmd([str(compiler), "llvm", str(src), str(ll_out)])
        assert ll_out.is_file() and ll_out.stat().st_size > 0, "Empty LLVM IR for hip_hardening.th"

    res = run_cmd([*DRIVER, "run", str(src), str(mock_lib)])
    assert res.stdout.strip() == "HIP_RTC_AND_HARDENING_OK", f"Unexpected output: {res.stdout!r}\n{res.stderr}"
    print("  [PASS] Suite 4: HIPRTC->HSACO (embedded NULs) + grid.x=2000000 untruncated + ownership/freed-handle/dim checks", flush=True)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="thea_tls_poll_fs_") as td:
        work = Path(td)
        check_static_and_c_hygiene(work)
        test_suite1_tls(work)
        test_suite2_poll_many(work)
        test_suite3_safe_fs(work)
        test_suite4_hip(work)
    print("\nALL 5 SUITES PASSED (TLS + Multi-FD Poll + Safe FS + HIPRTC/Hardening)!", flush=True)


if __name__ == "__main__":
    main()
