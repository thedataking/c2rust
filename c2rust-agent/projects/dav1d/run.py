import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from c2rust_agent.build import compiler, source
from c2rust_agent.compare import Failure, run

PROJECT = Path(__file__).resolve().parent
BASE = "https://code.videolan.org/videolan"
REPO = f"{BASE}/dav1d.git"
REVISION = "5d6387559f488f5f5216b8d057a917979c768e2b"
EXTRA_SOURCES = [
    (f"{BASE}/dav1d-test-data.git", "1095ef05918659c7b8a310ab24bf59cac6ac15e3"),
    (f"{BASE}/checkasm.git", "0df02535c7435cf3969ca141c9e3ff7b1c1e6c28"),
]
BUILD_SYSTEM = "meson"
HEADERS = [
    f"include/dav1d/{n}.h" for n in ("common", "data", "dav1d", "headers", "picture")
]
FUZZERS = ("dav1d_fuzzer", "dav1d_fuzzer_mt")


def prepare(src, build, args, sanitize=False):
    data, checkasm = (
        source(*s, offline=args.command == "check") for s in EXTRA_SOURCES
    )
    # Meson writes subprojects/.wraplock and expects both dependencies in-tree.
    tree = build / "source"
    if tree.exists():
        shutil.rmtree(tree)
    # Without .git the version string doesn't depend on the clone's tags.
    shutil.copytree(src, tree, ignore=shutil.ignore_patterns(".git"))
    (tree / "tests/dav1d-test-data").symlink_to(data)
    (tree / "subprojects/checkasm").symlink_to(checkasm)
    fuzzer = tree / "tests/libfuzzer/dav1d_fuzzer.c"
    last = '#include "dav1d_fuzzer.h"\n'
    text = fuzzer.read_text().replace(last, f'{last}#include "{PROJECT}/trace.h"\n')
    fuzzer.write_text(text)

    # --cpumask 0 still calls NEON directly in arm/msac.h.
    asm = args.project == "dav1d-asm"
    out = build / "meson"
    setup = [
        BUILD_SYSTEM,
        "setup",
        out,
        tree,
        "--wipe",
        "--wrap-mode=nodownload",
        "--force-fallback-for=checkasm",
        "-Ddefault_library=static",
        "-Dtrim_dsp=false",  # Keep the C functions that assembly replaces.
        "-Dtestdata_tests=true",
        "-Dxxhash_muxer=disabled",
        f"-Denable_asm={str(asm).lower()}",
    ]
    env = os.environ.copy()
    if sanitize:
        env["CC"] = shlex.join(compiler(False, sanitize))
    targets = ["tools/dav1d", *(f"tests/libfuzzer/{p}" for p in FUZZERS)]
    if asm:
        targets.append("tests/checkasm")
    with (build / "build.log").open("w") as log:
        for cmd in (setup, ["ninja", "-C", out, *targets]):
            if subprocess.run(
                cmd, stdout=log, stderr=subprocess.STDOUT, timeout=180, env=env
            ).returncode:
                raise SystemExit(f"C build failed, see {log.name}")

    db = json.loads((out / "compile_commands.json").read_text())
    rows = [
        r for r in db if r["output"].startswith("src/") and r["file"].endswith(".c")
    ]
    assembly = list(out.glob("src/libdav1d.a.p/*.S.o"))
    if bool(assembly) != asm or len(rows) != (52 if asm else 51):
        # Counted on macOS arm64. Other systems compile other files.
        raise SystemExit(f"unexpected dav1d library in {out}")
    programs = {"dav1d": list(out.glob("tools/*.p/*.o"))}
    for prog in FUZZERS:
        programs[prog] = list(out.glob(f"tests/libfuzzer/{prog}.p/*.o"))
    if asm:
        programs["checkasm"] = [
            *out.glob("tests/*.p/checkasm_*.o"),
            out / "subprojects/checkasm/src/libcheckasm.a",
        ]
        for objs in programs.values():
            objs.extend(assembly)
    return rows, out / "src/libdav1d.a", programs


def cases(src, work, programs, args):
    # The first CLI object is under tools/*.p/ in both fresh and cached builds.
    out = Path(programs["dav1d"][0]).parents[2]
    tests = json.loads((out / "meson-info/intro-tests.json").read_text())
    commands = {}
    for test in tests:
        exe, *params = test["cmd"]
        prog = Path(exe).name
        name = test["name"]
        if prog == "checkasm":
            commands[name] = [prog, "42"]
            # Seed 42 keeps direction 0 at 8 bits and misses some clipping.
            # Seeds 768–775 change the winner and hit both limits at both depths.
            commands[f"{name}/cdef"] = [prog, "--test=cdef_*", "--repeat=8", "768"]
        elif prog in FUZZERS:
            # These drivers skip damaged IVF headers that stop the CLI.
            for driver in FUZZERS:
                commands[f"{driver}/{name}"] = [driver, *params]
        elif prog == "dav1d":
            if params[:4] != ["-q", "--threads", "1", "-i"] or params[-2] != "--verify":
                raise Failure("inputs", f"unexpected dav1d arguments: {params}")
            path = Path(params[4]).resolve()
            depth, group, file = path.parts[-3:]
            if (
                not args.all
                and (depth, group) == ("8-bit", "data")
                and file > "00000400.ivf"
            ):
                continue
            # Replace --verify and its stored checksum. framemd5 defaults to
            # grain on, so preserve Meson's explicit grain tests and its default.
            flags = params[5:-2]
            if "--filmgrain" not in flags:
                flags += ["--filmgrain", "0"]
            if args.all and "--limit=300" in flags:
                flags.remove("--limit=300")
            output = ["--muxer", "framemd5", "-o", "-"]
            runs = {"t1": ["--threads", "1"], "t4": ["--threads", "4"]}
            if group == "quantizer" or depth == "12-bit":
                # Pictures stored bottom-up, which callers of the library can ask for.
                # These clips are short and cover every bit depth.
                runs["negstride"] = ["--threads", "1", "--negstride"]
            if (depth, group, file) == ("8-bit", "data", "00000000.ivf"):
                # Without --threads, dav1d asks how many processors there are.
                runs["auto"] = []
            for run_name, options in runs.items():
                commands[f"{depth}/{name}/{run_name}"] = [
                    prog,
                    "-q",
                    *options,
                    "-i",
                    path,
                    *flags,
                    *output,
                ]

    threads = 2 * ((804 if args.all else 567) + 149)
    negstride, auto, checkasm = 178, 1, 2 * ("checkasm" in programs)
    expected = threads + negstride + auto + checkasm
    if len(commands) != expected:
        raise Failure("inputs", f"unexpected dav1d test set ({len(commands)} inputs)")

    async def execute(directory, name, env):
        prog, *params = commands[name]
        # Closing descriptors makes starting these 1,400 programs much slower.
        out, err = await run(
            directory / prog, *params, timeout=180, close_fds=False, env=env
        )
        if prog == "dav1d":
            if not out:
                raise Failure("output", "no frames decoded")
            # The shared diff starts at the first unequal byte.
            out = b"".join(
                b"%s frame %d\n" % (h, i) for i, h in enumerate(out.splitlines(), 1)
            )
        if prog in FUZZERS and not out:
            raise Failure("output", "no results from the fuzz driver")
        if prog == "checkasm" and b"tests passed" not in err:
            raise Failure("output", f"checkasm did not run: {err!r}")
        return out, err

    return list(commands), execute


if __name__ == "__main__":
    from c2rust_agent.__main__ import main

    main(["compare", PROJECT.name, *sys.argv[1:]])
