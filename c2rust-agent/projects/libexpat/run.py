import os
import re
import subprocess
import sys
from pathlib import Path

from c2rust_agent.build import (
    HERE,
    WORK,
    cmake,
    compile_caller,
    objects,
)
from c2rust_agent.compare import run
from projects.libexpat.corpora import TARGETS, inputs

PROJECT = Path(__file__).resolve().parent
HEADERS = ["expat/lib/expat.h", "expat/lib/expat_external.h"]
REPO = "libexpat/libexpat"
ARCHIVES = [WORK / "downloads" / f"expat-{name}/public.zip" for name in TARGETS]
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


def prepare(src, build, args, sanitize=False):
    src = src / "expat"
    db = cmake(
        src,
        build,
        "-DEXPAT_SHARED_LIBS=OFF",
        "-DEXPAT_BUILD_DOCS=OFF",
        "-DEXPAT_BUILD_EXAMPLES=OFF",
        f"-DEXPAT_BUILD_INTERNAL_TESTS={'ON' if args.internal else 'OFF'}",
        sanitize=sanitize,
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
            ["ar", "rcs", library, *(build / r["output"] for r in rows)],
            timeout=30,
            check=True,
        )
    else:
        rows = objects(db, "expat")
    # CMake also compiles lib/xcs.c into both executables. Get it from the
    # selected archive instead so the Rust version is actually tested.
    programs = {
        name: [
            build / r["output"]
            for r in objects(db, name)
            if Path(r["file"]).parent != src / "lib"
        ]
        for name in (["runtests"] if args.internal else ["runtests", "xmlwf"])
    }
    if args.refactored:
        expand_includes(build, rows)
    if args.internal:
        return rows, library, programs
    programs["input_context"] = [
        compile_caller(
            build, PROJECT / "input_context.c", [src / "lib"], sanitize=sanitize
        )
    ]
    driver = compile_caller(build, HERE / "fuzz.c", [], sanitize=sanitize)
    for name in TARGETS:
        obj = compile_caller(
            build,
            src / f"fuzz/xml_{name}_fuzzer.c",
            [src / "lib", build],
            "-DENCODING_FOR_FUZZING=UTF-8",
            "-Wno-deprecated-declarations",  # trace.h exercises XML_GetInputContext
            "-include",
            PROJECT / "trace.h",
            sanitize=sanitize,
        )
        programs[name] = [driver, obj]
    return rows, library, programs


def cases(src, work, programs, args):
    if args.internal:
        return ["internal"], lambda d, _, env: run(d / "runtests", timeout=180, env=env)
    files = inputs(ARCHIVES, work, args.all, args.command == "check")

    async def execute(bin_dir, name, env):
        if name in ("runtests", "input_context"):
            return await run(bin_dir / name, timeout=600, env=env)
        if name == "test_xmlwf.py":
            env = dict(env, TMPDIR=str(work), PATH=f"{bin_dir}:{os.environ['PATH']}")
            out, err = await run(
                sys.executable,
                PROJECT / "xmlwf.py",
                src / "expat/tests" / name,
                timeout=300,
                env=env,
            )
            # The banner contains shutil.which("xmlwf") and unittest prints time.
            out = out.replace(os.fsencode(bin_dir / "xmlwf"), b"xmlwf")
            err = re.sub(rb"(?m)^(Ran \d+ tests) in [0-9.]+s$", rb"\1", err)
            return out, err
        # Allow posix_spawn on Python 3.12. Forking a large process while
        # other threads drain long callback traces can stall the readers.
        return await run(
            bin_dir / name.split("/")[0], files[name], close_fds=False, env=env
        )

    return ["input_context", "runtests", "test_xmlwf.py", *files], execute


if __name__ == "__main__":
    from c2rust_agent.__main__ import main

    main(["compare", PROJECT.name, *sys.argv[1:]])
