"""Build a C archive, translate its compile commands and relink callers."""

import asyncio
import fcntl
import json
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from functools import cache
from pathlib import Path

from .compare import Failure, run

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
WORK = HERE.parent / "work"
TOOLS = ROOT / "target/release"
CLANG = os.environ.get(
    "CLANG_PATH",
    "/opt/homebrew/opt/llvm/bin/clang" if sys.platform == "darwin" else "clang",
)
SANITIZE = "-fsanitize=address,undefined"


@cache
def sdk():
    return subprocess.check_output(
        ["xcrun", "--show-sdk-path"], text=True, timeout=10
    ).strip()


def compiler(cxx, sanitize):
    if not sanitize:
        return ["c++" if cxx else "cc"]
    # Apple's Clang has no leak detector. Use one runtime even with a Rust archive.
    flags = ["-isysroot", sdk()] if sys.platform == "darwin" else []
    return [CLANG + ("++" if cxx else ""), SANITIZE, *flags]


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


def source(repo, revision, *, offline):
    path = WORK / "src" / repo.split("/")[-1].removesuffix(".git")
    if not path.exists():
        if offline:
            raise SystemExit(f"missing source checkout {path}")
        subprocess.run(
            [
                "git",
                "clone",
                "--depth=1",
                f"--revision={revision}",
                repo if "://" in repo else f"https://github.com/{repo}.git",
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


def cmake(src, build, *options, sanitize=False):
    flags = "-O2"
    if sanitize:
        options = (*options, f"-DCMAKE_C_COMPILER={CLANG}")
        flags += " " + SANITIZE
    if sys.platform == "darwin":
        flags += f' -D_DONT_USE_CTYPE_INLINE_ -I"{HERE / "sdk"}"'
        options = (*options, f"-DCMAKE_OSX_SYSROOT={sdk()}")
    options = (*options, "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON")
    configure = ["cmake", "--fresh", "-S", src, "-B", build, "-G", "Ninja", *options]
    with (build / "build.log").open("w") as log:
        for command in [
            [*configure, f"-DCMAKE_C_FLAGS={flags}"],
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
    # The transpiler pins an older Rust than the one that compiles the crate here.
    shutil.copy(ROOT / "rust-toolchain.toml", crate)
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


async def compile_rust(crate, build, coverage=False, sanitize=False):
    archive = build / "libtranslated.a"
    flags = (
        ["-Cinstrument-coverage", "-Zcoverage-options=branch", "-Cdebug-assertions"]
        if coverage
        else []
    )
    if sanitize:
        flags += ["-Zsanitizer=address", "-Cforce-frame-pointers"]
        if sys.platform == "darwin":
            # Apple's linker rejects ASan's initializer pointers in both crates.
            flags.append("-Cllvm-args=-asan-globals=0")
    cmd = ["rustc", *rustc_args(crate.resolve() / "lib.rs"), *flags, "-o", archive]
    await run(*cmd, kind="compiler", cwd=ROOT, timeout=120)
    return archive


async def link(directory, library, programs, coverage=False, sanitize=False):
    directory.mkdir(exist_ok=True)
    flags = []
    if coverage:
        # With a C main the linker can discard Rust's profiling runtime.
        libdir = subprocess.check_output(
            ["rustc", "--print", "target-libdir"], cwd=ROOT, text=True, timeout=10
        )
        runtimes = list(Path(libdir.strip()).glob("libprofiler_builtins-*.rlib"))
        if len(runtimes) != 1:
            raise Failure("setup", f"expected one profiler runtime in {libdir.strip()}")
        prefix = "_" if sys.platform == "darwin" else ""
        flags = [f"-Wl,-u,{prefix}__llvm_profile_runtime", runtimes[0]]

    slots = asyncio.Semaphore(8)

    async def link_program(name, objs):
        if not objs:
            raise Failure("setup", f"no objects for {name}")
        cxx = any(str(o).endswith(".cc.o") for o in objs)
        async with slots:
            args = [*objs, library, *flags, "-lm", "-lpthread", "-o", directory / name]
            await run(*compiler(cxx, sanitize), *args, kind="compiler")

    await asyncio.gather(*(link_program(n, objs) for n, objs in programs.items()))


def compile_caller(build, src, includes, *flags, sanitize=False):
    obj = build / (src.name + ".o")
    cmd = compiler(src.suffix == ".cc", sanitize)
    if src.suffix == ".cc":
        cmd.append("-std=c++17")
    subprocess.run(
        [*cmd, "-O2", *(f"-I{x}" for x in includes), *flags, "-c", src, "-o", obj],
        check=True,
        timeout=30,
    )
    return obj
