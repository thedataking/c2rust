import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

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
REVISION = "c378624bcd0beb4b47ff4869c954f6603e9963e0"
FORMATS = ("plain", "spaced", "pretty", "spaced pretty", "spaced pretty pretty_tab")

# Include separators and trailing choices for FuzzedDataProvider as well as
# complete and truncated JSON documents for the plain tokener target.
SEEDS = {
    "empty": b"",
    "null": b"null",
    "nested": b'{"a":[true,2,null]}',
    "array": b"[0,1,2]",
    "number": b"-12.5e+3 ",
    "truncated": b'{"a":[',
    "binary": b'"\x00\xff"',
    "long": bytes(range(256)),
    "values": b"1\\!2\\!3\\!" + bytes(range(32)),
    "pointer": b'/a\\!42\\!{"a":0}\0\0\0\0\x1f',
    "format": b"/0\\!true\\![0]\1\1\1\1\x1f",
}

# Mirror test_json_parse_cli.test, keeping stderr separate. None means fd 0
# must be closed, which differs from a pipe at EOF.
CLI = {
    "test_json_parse_cli.1": (
        "-u -N -n",
        b'"tenant=blue;note=CANARY_STACK_WINDOW_2026;status=ok""'
        + b"A" * 16
        + b"\0\xe2",
        1,
    ),
    "test_json_parse_cli.2": ("-N -n", b"{", 1),
    "test_json_parse_cli.3": ("-N -n", b"123", 0),
    "test_json_parse_cli.4": ("-N -n", None, 1),
    "test_json_parse_cli.5": ("-N", b'null\n{"a":1}\nnull', 0),
}


def main():
    args = arguments().parse_args()
    with locked_build(WORK / "compare/json-c") as build:
        compare_json(args, build)


def compare_json(args, build):
    src = source("json-c/json-c", REVISION)
    db = cmake(
        src, build, "-DBUILD_SHARED_LIBS=OFF", "-DDISABLE_WERROR=ON", "-DBUILD_APPS=ON"
    )
    crate = args.rust or translate(build, objects(db, "json-c"), args.refactored)

    # Check upstream's fixtures too, including the shell-only tests. Replay
    # the C programs directly below because .test merges stdout and stderr.
    if not shutil.which("shellcheck"):
        print("ShellCheck unavailable, upstream skips its shell lint test")
    suite = subprocess.run(
        ["ctest", "-j8", "--output-on-failure", "--no-tests=error"],
        cwd=build,
        capture_output=True,
        text=True,
        timeout=90,
    )
    if suite.returncode:
        raise SystemExit(suite.stdout + suite.stderr)
    print("C tests passed")
    tests = src / "tests"
    programs = {}
    for row in db:
        if "/json-c.dir/" not in row["output"]:
            target = Path(row["output"]).parent.stem
            programs.setdefault(target, []).append(row["output"])
    cases = {}
    for name in programs:
        if name.endswith("Formatted"):
            for flags in FORMATS:
                cases[name + "_" + flags.replace(" ", "_")] = [name, *flags.split()]
        elif name != "json_parse":
            # test_basic.test and the file-based tests take the fixture directory.
            script = (tests / f"{name}.test").read_text()
            cases[name] = [name, tests] if '"$filename" "$srcdir"' in script else [name]

    fixtures = {p.stem for p in tests.glob("*.expected")}
    if sys.platform == "darwin":
        # Upstream disables allocator interposition on macOS.
        fixtures -= {"test_tokener_oom", "test_serialize_oom"}
    missing = fixtures.symmetric_difference(cases.keys() | CLI.keys())
    if missing:
        raise SystemExit(
            f"test cases disagree with upstream fixtures: {sorted(missing)}"
        )

    driver = compile_fuzzer(build, HERE / "fuzz.c", [])
    for seed, data in SEEDS.items():
        (build / f"{seed}.seed").write_bytes(data)
    fuzzers = sorted((src / "fuzz").glob("*_fuzzer.cc"))
    if len(fuzzers) != 4:
        raise SystemExit("expected four json-c fuzz targets")
    for fuzzer in fuzzers:
        name = fuzzer.stem
        programs[name] = [
            driver,
            compile_fuzzer(
                build, fuzzer, [build, src], "-include", PROJECT / "trace.h"
            ),
        ]
        for seed in SEEDS:
            cases[f"{name}/{seed}"] = [name, build / f"{seed}.seed"]
    link(build, build / "libjson-c.a", programs, crate)

    def execute(bin_dir, name):
        if name in CLI:
            flags, data, expected = CLI[name]
            cmd = [bin_dir / "json_parse", *flags.split(), "-"]
            if data is None:
                cmd = ["sh", "-c", 'exec "$@" <&-', "sh", *cmd]
            return run(*cmd, input=data, expected=expected)
        exe, *params = cases[name]
        if "/" in name:
            return run(bin_dir / exe, *params)
        with TemporaryDirectory(dir=build) as tmp:
            shutil.copy(tests / "valid.json", tmp)
            env = os.environ.copy()
            if tests in params:
                env["_JSON_C_STRERROR_ENABLE"] = "1"
            return run(bin_dir / exe, *params, cwd=tmp, env=env)

    compare(build, [*cases, *CLI], execute, PROJECT / "exclude")


if __name__ == "__main__":
    main()
