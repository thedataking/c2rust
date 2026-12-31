"""Run all included callers and combine their Rust coverage regions."""

import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

from .build import compile_rust, link
from .compare import Failure, compare

# Lines without a region of their own. They ran if the next line with one did.
NO_REGION = re.compile(
    r"(^[^|]*=>|\belse|\bloop|\bunsafe|'\w+:) \{$"  # `} else {`
    r"|^(static|const) |^[-(\[]*\d[^|]*$"  # a local table and its numbers
)


def llvm(*args):
    prefix = ["xcrun"] if sys.platform == "darwin" else []
    p = subprocess.run([*prefix, *args], capture_output=True, timeout=60)
    # Even a successful export may warn about a mismatched profile.
    if p.returncode or p.stderr:
        raise Failure("coverage", p.stderr.decode(errors="replace") or str(args))
    return p.stdout


async def covered(crate, build, programs, cases, execute, expected):
    build.mkdir()
    archive = await compile_rust(crate, build, coverage=True)
    binaries = build / "bin"
    await link(binaries, archive, programs, coverage=True)
    profiles = build / "profiles"
    profiles.mkdir()
    await compare(binaries, cases, execute, expected, profiles)
    merged = build / "merged.profdata"
    llvm("llvm-profdata", "merge", "-sparse", profiles, "-o", merged)
    data = json.loads(
        llvm(
            "llvm-cov",
            "export",
            f"-instr-profile={merged}",
            *(f"-object={binaries / name}" for name in programs),
        )
    )
    return covered_lines(crate, data)


def covered_lines(crate, data):
    # A line with both a taken and an untaken arm is still untested. Region
    # ends are exclusive. Don't count gaps or LLVM's skipped regions.
    hit, missed = defaultdict(set), defaultdict(set)
    for unit in data["data"]:
        for function in unit["functions"]:
            for start, _, end, col, count, file_id, _, kind in function["regions"]:
                path = Path(function["filenames"][file_id])
                if kind == 0 and path.is_relative_to(crate):
                    lines = range(start, end + (col > 1))
                    (hit if count else missed)[path.relative_to(crate)].update(lines)
            for start, _, end, col, yes, no, file_id, *_ in function["branches"]:
                path = Path(function["filenames"][file_id])
                if path.is_relative_to(crate) and not (yes and no):
                    missed[path.relative_to(crate)].update(
                        range(start, end + (col > 1))
                    )
    if not hit:
        raise Failure("coverage", "no Rust coverage recorded")
    for path, lines in hit.items():
        known, ran = lines | missed[path], False
        source = (crate / path).read_text().split("\n")
        for n in range(len(source), 0, -1):
            if n in known:
                ran = n in lines
            elif ran and NO_REGION.search(source[n - 1].strip()):
                lines.add(n)
        lines -= missed[path]
    return dict(hit)
