"""Build a C archive, translate its compile commands and relink callers."""

import argparse
import fcntl
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
WORK = HERE.parent / "work"
TOOLS = ROOT / "target/release"


def arguments():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--rust", type=Path, help="rebuild a copy instead of transpiling")
    mode.add_argument("--refactored", action="store_true", help="also run both passes")
    return parser


@contextmanager
def locked_build(build):
    # The archive and both sets of executables are reused across runs.
    build.mkdir(parents=True, exist_ok=True)
    with (build / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(f"comparison already running in {build}") from None
        yield build


def source(repo, revision):
    path = WORK / "src" / repo.split("/")[-1]
    if not path.exists():
        subprocess.run(
            [
                "git",
                "clone",
                "--depth=1",
                f"--revision={revision}",
                f"https://github.com/{repo}.git",
                path,
            ],
            check=True,
            timeout=180,
        )
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, timeout=10)
    dirty = subprocess.check_output(
        ["git", "status", "--porcelain"], cwd=path, timeout=10
    )
    if head.decode().strip() != revision or dirty:
        raise SystemExit(f"expected clean {repo} at {revision} in {path}")
    return path


def cmake(src, build, *options):
    flags = "-O2"
    if sys.platform == "darwin":
        flags += f' -D_DONT_USE_CTYPE_INLINE_ -I"{HERE / "sdk"}"'
        sdk = subprocess.check_output(["xcrun", "--show-sdk-path"], text=True).strip()
        options = (*options, f"-DCMAKE_OSX_SYSROOT={sdk}")
    with (build / "build.log").open("w") as log:
        for command in [
            [
                "cmake",
                "--fresh",
                "-S",
                src,
                "-B",
                build,
                "-G",
                "Ninja",
                *options,
                "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON",
                f"-DCMAKE_C_FLAGS={flags}",
            ],
            ["cmake", "--build", build],
        ]:
            if subprocess.run(
                command, stdout=log, stderr=subprocess.STDOUT, timeout=180
            ).returncode:
                raise SystemExit(f"C build failed, see {log.name}")
    return json.loads((build / "compile_commands.json").read_text())


def objects(db, target):
    return [row for row in db if f"CMakeFiles/{target}.dir/" in row["output"]]


def rustc_args(lib="lib.rs"):
    return [
        "--edition=2021",
        "--crate-type=staticlib",
        "-Awarnings",
        "-O",
        "--extern",
        f"c2rust_bitfields={TOOLS}/libc2rust_bitfields.rlib",
        "-L",
        f"dependency={TOOLS}/deps",
        lib,
    ]


def translate(build, rows, refactor):
    crate = build / ("refactored" if refactor else "untouched")
    db = build / "library/compile_commands.json"
    db.parent.mkdir(exist_ok=True)
    if not rows:
        raise SystemExit("empty library compilation database")
    db.write_text(json.dumps(rows, indent=2))
    command = [
        TOOLS / "c2rust-transpile",
        "--disable-refactoring",
        "--fail-on-error",
        "--overwrite-existing",
        "--c2rust-dir",
        ROOT,
        "-e",
        "-o",
        crate,
        db,
    ]
    if refactor:
        command.append("-r")
    result = subprocess.run(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=ROOT, timeout=180
    )
    (build / "transpile.log").write_bytes(result.stdout)
    if result.returncode or b"Error while processing" in result.stdout:
        raise SystemExit(result.stdout.decode(errors="replace") + "\ntranspile failed")
    if refactor:
        # Invoke the same passes directly. The driver can report success even
        # when --cargo fails to recover a rustc invocation.
        for transform in ("rename_unnamed", "reorganize_definitions"):
            result = subprocess.run(
                [
                    TOOLS / "c2rust-refactor",
                    "--rewrite-mode",
                    "inplace",
                    transform,
                    "--",
                    *rustc_args(),
                ],
                cwd=crate,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=120,
            )
            if result.stdout:
                log = build / f"{transform}.log"
                log.write_bytes(result.stdout)
                print(f"{transform} produced diagnostics, see {log}", file=sys.stderr)
            result.check_returncode()
    return crate


def link(build, library, programs, crate):
    # No incremental cache or Cargo target shared between generated crates.
    rust = build / "libtranslated.a"
    subprocess.run(
        ["rustc", *rustc_args(crate.resolve() / "lib.rs"), "-o", rust],
        cwd=ROOT,
        check=True,
        timeout=120,
    )

    def link_pair(item):
        name, objs = item
        if not objs:
            raise SystemExit(f"no objects for {name}")
        for variant, archive in [("c", library), ("rust", rust)]:
            binary = build / variant / name
            binary.parent.mkdir(parents=True, exist_ok=True)
            compiler = "c++" if any(str(o).endswith(".cc.o") for o in objs) else "cc"
            subprocess.run(
                [compiler, *objs, archive, "-lm", "-lpthread", "-o", binary],
                check=True,
                timeout=30,
            )

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(link_pair, programs.items()))


def compile_fuzzer(build, src, includes, *flags):
    obj = build / (src.name + ".o")
    compiler = ["c++", "-std=c++17"] if src.suffix == ".cc" else ["cc"]
    subprocess.run(
        [*compiler, "-O2", *(f"-I{x}" for x in includes), *flags, "-c", src, "-o", obj],
        check=True,
        timeout=30,
    )
    return obj
