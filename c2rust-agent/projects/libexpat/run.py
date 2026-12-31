import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from corpora import TARGETS, inputs

from c2rust_agent.build import (
    HERE,
    WORK,
    arguments,
    cmake,
    compile_fuzzer,
    link,
    locked_build,
    objects,
    source,
    translate,
)
from c2rust_agent.compare import compare, run

PROJECT = Path(__file__).resolve().parent
REVISION = "fcdb953df4be9088f9e07ed513364329639e2a06"


def expand_includes(build, rows):
    # reorganize_definitions loses the enum import in xmltok_ns.c. Expand
    # its two textual inclusions before translation for this variant alone.
    row = next(r for r in rows if Path(r["file"]).name == "xmltok.c")
    src = Path(row["file"])
    body = src.with_name("xmltok_ns.c").read_text()
    text, count = re.subn(
        r'^#\s*include "xmltok_ns\.c"', lambda _: body, src.read_text(), flags=re.M
    )
    if count != 2:
        raise SystemExit("expected two xmltok_ns.c inclusions")
    path = build / src.name
    path.write_text(text)
    row["command"] = row["command"].replace(str(src), str(path))
    row["file"] = str(path)


def main():
    parser = arguments()
    suite = parser.add_mutually_exclusive_group()
    suite.add_argument("--all", action="store_true", help="run both entire corpora")
    suite.add_argument(
        "--internal", action="store_true", help="only XML_TESTING runtests"
    )
    args = parser.parse_args()
    name = "libexpat-internal" if args.internal else "libexpat"
    with locked_build(WORK / "compare" / name) as build:
        compare_expat(args, build)


def compare_expat(args, build):
    src = source("libexpat/libexpat", REVISION) / "expat"
    db = cmake(
        src,
        build,
        "-DEXPAT_SHARED_LIBS=OFF",
        "-DEXPAT_BUILD_DOCS=OFF",
        "-DEXPAT_BUILD_EXAMPLES=OFF",
        f"-DEXPAT_BUILD_INTERNAL_TESTS={'ON' if args.internal else 'OFF'}",
    )
    # With XML_TESTING, CMake compiles the library again inside runtests.
    # Keep those compile flags and archive only that set of library objects.
    library = build / "libexpat.a"
    if args.internal:
        rows = [
            r for r in objects(db, "runtests") if Path(r["file"]).parent == src / "lib"
        ]
        if not rows or not all("-DXML_TESTING" in row["command"] for row in rows):
            raise SystemExit("missing XML_TESTING compilation commands")
        library = build / "libinternal.a"
        subprocess.run(
            ["ar", "rcs", library, *(r["output"] for r in rows)], timeout=30, check=True
        )
    else:
        rows = objects(db, "expat")
    # CMake also compiles lib/xcs.c into both executables. Get it from the
    # selected archive instead so the Rust version is actually tested.
    programs = {
        name: [
            r["output"]
            for r in objects(db, name)
            if Path(r["file"]).parent != src / "lib"
        ]
        for name in (["runtests"] if args.internal else ["runtests", "xmlwf"])
    }
    if args.refactored:
        expand_includes(build, rows)
    crate = args.rust or translate(build, rows, args.refactored)
    if args.internal:
        link(build, library, programs, crate)
        compare(
            build,
            ["internal"],
            lambda d, _: run(d / "runtests", timeout=180),
            PROJECT / "exclude",
        )
        return
    driver = compile_fuzzer(build, HERE / "fuzz.c", [])
    for name in TARGETS:
        obj = compile_fuzzer(
            build,
            src / f"fuzz/xml_{name}_fuzzer.c",
            [src / "lib", build],
            "-DENCODING_FOR_FUZZING=UTF-8",
            "-Wno-deprecated-declarations",  # trace.h exercises XML_GetInputContext
            "-include",
            PROJECT / "trace.h",
        )
        programs[name] = [driver, obj]
    link(build, library, programs, crate)

    def execute(bin_dir, name):
        if name == "runtests":
            return run(bin_dir / name, timeout=120)
        if name == "test_xmlwf.py":
            env = dict(
                os.environ, TMPDIR=str(build), PATH=f"{bin_dir}:{os.environ['PATH']}"
            )
            out, err = run(
                sys.executable, PROJECT / "xmlwf.py", src / "tests" / name, env=env
            )
            # The banner contains shutil.which("xmlwf") and unittest prints time.
            out = out.replace(os.fsencode(bin_dir / "xmlwf"), b"xmlwf")
            err = re.sub(rb"(?m)^(Ran \d+ tests) in [0-9.]+s$", rb"\1", err)
            return out, err
        # Allow posix_spawn on Python 3.12. Forking a large process while
        # other threads drain long callback traces can stall the readers.
        return run(bin_dir / name.split("/")[0], files[name], close_fds=False)

    with TemporaryDirectory(dir=build) as tmp:
        files = inputs(WORK / "downloads", Path(tmp), args.all)
        compare(
            build, ["runtests", "test_xmlwf.py", *files], execute, PROJECT / "exclude"
        )


if __name__ == "__main__":
    main()
