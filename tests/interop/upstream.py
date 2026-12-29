"""Build pinned SQLite and LZ4 sources and link the Thea integration program."""
import argparse
import hashlib
import io
import json
import os
import random
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[2]
HOST = {"darwin": "mac", "win32": "win", "linux": "linux"}[sys.platform]
EXT = ".exe" if HOST == "win" else ""
ARCHIVES = {
    "sqlite.zip": (
        "https://www.sqlite.org/2024/sqlite-amalgamation-3460100.zip",
        "77823cb110929c2bcb0f5d48e4833b5c59a8a6e40cdea3936b99e199dbbe5784",
        ["sqlite-amalgamation-3460100/sqlite3.c"],
    ),
    "lz4.zip": (
        "https://codeload.github.com/lz4/lz4/zip/refs/tags/v1.10.0",
        "3224b4c80f351f194984526ef396f6079bd6332dd9825c72ac0d7a37b3cdc565",
        ["lz4-1.10.0/lib/lz4.c", "lz4-1.10.0/lib/lz4.h"],
    ),
}


def prepare(work, archives, names):
    for name in names:
        url, digest, members = ARCHIVES[name]
        if archives:
            data = (archives / name).read_bytes()
        else:
            with urllib.request.urlopen(url, timeout=90) as response:
                data = response.read(16 << 20)
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"Unexpected SHA-256 for {name}")
        print(name, digest, flush=True)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for member in members:
                (work / Path(member).name).write_bytes(archive.read(member))


def search_corpus(path):
    # Equal document lengths mean SQLite's default BM25 score is monotonic
    # in the number of matches for each single term, prefix or phrase here.
    vocab = ["memory", "cache", "compiler", "compile", "package", "windows", "editor"]
    rng = random.Random(137)
    docs = []
    for i in range(96):
        words = rng.choices(vocab, k=10)
        title = f'Note "{i:03}"'
        docs.append({"title": title, "body": " ".join(words)})
    path.write_bytes("".join(json.dumps(doc) + "\r\n" for doc in docs).encode("utf-8"))
    queries = ["cache", '"memory cache"', "comp*", "absent"]
    expected = []
    for query in queries:
        expected.append("query " + query)
        term = query.strip('"').split()
        matches = []
        for row, doc in enumerate(docs):
            words = doc["body"].split()
            if query.endswith("*"):
                count = sum(word.startswith(query[:-1]) for word in words)
            else:
                count = sum(words[j:j + len(term)] == term for j in range(len(words)))
            if count:
                matches.append((-count, row, doc["title"]))
        expected.extend(title for _, _, title in sorted(matches)[:15])
    return queries, expected


def check_search(work, inputs, env, cli):
    project = work / "notes project"
    shutil.copytree(Path(__file__).with_name("search"), project)
    app = project / "app"
    native = app / "native"
    native.mkdir()
    for obj in inputs:
        if obj.stem in ("sqlite3", "sqlite_adapter"):
            shutil.copyfile(obj, native / obj.name)

    data = app / "notes.jsonl"
    queries, expected = search_corpus(data)
    lock = app / "thea.lock"
    for profile in ("debug", "release"):
        flags = [] if profile == "debug" else ["--release", "--locked"]
        subprocess.run([cli, "build", *flags], cwd=app, env=env, check=True, timeout=180)
        if profile == "debug":
            original = lock.read_bytes()
            if any(f"path+../{dep}".encode() not in original for dep in ("catalogue", "fulltext")):
                raise AssertionError("missing locked package")
        elif lock.read_bytes() != original:
            raise AssertionError("locked build changed the lockfile")
        exe = app / "target" / profile / ("search" + EXT)
        args = [exe, data.name, profile + ".sqlite", *queries]
        lines = subprocess.check_output(args, cwd=app, env=env, text=True, timeout=60).splitlines()
        if lines != expected:
            raise AssertionError((profile, lines, expected))
        bad = app / "invalid.jsonl"
        bad.write_bytes(b'{"title":"incomplete"}\n')
        result = subprocess.run([exe, bad.name, "invalid.sqlite", "test"], cwd=app,
                                env=env, capture_output=True, text=True, timeout=60)
        if result.returncode != 1 or "missing text field body" not in result.stderr or (app / "invalid.sqlite").exists():
            raise AssertionError((profile, result))
        # A valid first line must not be committed if a later line cannot be parsed.
        bad.write_bytes(b'{"title":"ok","body":"valid"}\n{"title":\n')
        result = subprocess.run([exe, bad.name, "invalid.sqlite", "test"], cwd=app,
                                env=env, capture_output=True, text=True, timeout=60)
        if result.returncode != 1 or not result.stderr or (app / "invalid.sqlite").exists():
            raise AssertionError(("malformed NDJSON", profile, result))
        print(f"PASS {profile} SQLite FTS5 search, 96 JSON records, four ranked queries and invalid input")

    source = project / "catalogue" / "src" / "lib.th"
    source.write_bytes(source.read_bytes().replace(b"missing text field", b"missing field"))
    drift = subprocess.run([cli, "build", "--locked"], cwd=app, env=env, text=True,
                           capture_output=True, timeout=120)
    if (drift.returncode != 1 or "out of date" not in drift.stdout + drift.stderr
            or "catalogue" not in drift.stdout + drift.stderr or lock.read_bytes() != original):
        raise AssertionError(("dependency drift", drift))
    print("PASS two-package lockfile and drift rejection")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--archives", type=Path, help="directory containing sqlite.zip and lz4.zip")
    source.add_argument("--download", action="store_true", help="download pinned archives into memory")
    parser.add_argument("--clang", default=os.environ.get("THEA_CLANG") or shutil.which("clang"))
    parser.add_argument("--search-only", action="store_true", help="run just the SQLite FTS5 application")
    parser.add_argument("--installed", type=Path, help="unpacked release root containing bin and library")
    args = parser.parse_args()
    root = args.installed.resolve() if args.installed else ROOT
    cli = (root / "bin" if args.installed else root / "build" / HOST) / ("thea" + EXT)
    if not cli.is_file():
        parser.error(f"missing Thea CLI at {cli}")
    if not args.clang:
        parser.error("supply --clang or set THEA_CLANG")
    with tempfile.TemporaryDirectory(prefix="thea-upstream-") as tmp:
        work = Path(tmp).resolve()
        prepare(work, args.archives, ["sqlite.zip"] if args.search_only else ARCHIVES)
        inputs = []
        sources = [work / "sqlite3.c", root / "library/data/sqlite_adapter.c"]
        if not args.search_only:
            sources.append(work / "lz4.c")
        for path in sources:
            obj = work / (path.stem + (".obj" if HOST == "win" else ".o"))
            flags = []
            if path.stem == "sqlite3":
                flags = ["-DSQLITE_THREADSAFE=0", "-DSQLITE_OMIT_LOAD_EXTENSION", "-DSQLITE_ENABLE_FTS5"]
            subprocess.run([args.clang, "-O1", *flags, "-c", path, "-o", obj],
                           cwd=work, check=True, timeout=180)
            inputs.append(obj)
        env = {k: v for k, v in os.environ.items() if not k.startswith("THEA_")}
        env["THEA_CLANG"] = args.clang
        if not args.installed:
            env["THEA_LIBRARY_ROOT"] = str(root / "library")
        else:
            print("Using the installed CLI and its own SDK", flush=True)
        check_search(work, inputs, env, cli)
        if args.search_only:
            return
        for mode in ("dev", "release"):
            cwd = work / mode
            cwd.mkdir()
            exe = cwd / ("integration" + EXT)
            cmd = [cli, "build", "--" + mode, Path(__file__).resolve().with_suffix(".th"),
                   "-o", exe, "--", *inputs]
            subprocess.run(cmd, cwd=cwd, env=env, check=True, timeout=180)
            lines = subprocess.check_output([exe], cwd=cwd, timeout=60, text=True).splitlines()
            if lines != ["11000", "3046001", "lz4-ok", "sqlite-ok"]:
                raise AssertionError((mode, lines))
            print(f"PASS {mode} LZ4 1.10.0 bidirectional (10 sizes), SQLite 3.46.1 blob and rollback")


if __name__ == "__main__":
    main()
