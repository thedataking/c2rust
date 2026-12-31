"""Record five agreeing C runs, then check each Rust run against that record."""

import asyncio
import hashlib
import os
import re
import subprocess
import sys
from itertools import batched
from pathlib import Path


class Failure(RuntimeError):
    def __init__(self, kind, message, test=None):
        super().__init__(message)
        self.kind = kind
        self.test = test


async def run(*cmd, timeout=120, expected=0, input=None, kind="output", **options):
    p = subprocess.Popen[bytes](
        cmd,
        stdin=subprocess.PIPE if input is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **options,
    )
    try:
        out, err = await asyncio.to_thread(p.communicate, input, timeout=timeout)
    finally:
        # asyncio.run cancels outstanding work on the first failed test.
        if p.returncode is None:
            p.kill()
            p.wait()
    if kind != "compiler" and "ASAN_OPTIONS" in options.get("env", {}):
        # Children that start without PATH can't find the symbolizer.
        err = re.sub(rb"(?m)^==\d+==(?:WARN|HINT): .*\n", b"", err)
        # A CLI test can expect failure. xmlwf.py echoes child stderr to stdout.
        for stream in (err, out) if cmd[0] == sys.executable else (err,):
            report = re.search(
                rb"(?:Address|Leak|UndefinedBehavior)Sanitizer:|runtime error:", stream
            )
            if report:
                detail = stream[report.start() :][:1200].decode(errors="replace")
                raise Failure("sanitizer", detail)
    if p.returncode != expected:
        if kind == "compiler":
            raise Failure(
                kind, err.decode(errors="replace") or f"{cmd[0]} exited {p.returncode}"
            )
        if b"panicked at" in err:
            panic = err[err.index(b"panicked at") :].splitlines()
            raise Failure("panic", b"\n".join(panic[:2]).decode(errors="replace"))
        raise Failure(
            kind,
            f"{cmd[0]} exited {p.returncode}, expected {expected}, "
            f"stdout {out[:400]!r}, stderr {err[:400]!r}",
        )
    return out, err


def included(cases, path: Path):
    excluded = {}
    for line in path.read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        name, _, reason = line.partition(" ")
        if not reason.strip() or name in excluded:
            raise SystemExit(f"{path}: expected unique input and reason, got {line!r}")
        excluded[name] = reason.strip()
    names = [name for name in cases if name not in excluded]
    for name in sorted(excluded.keys() & set(cases)):
        print(f"excluded {name} — {excluded[name]}")
    if not names or len(set(cases)) != len(cases):
        raise Failure("inputs", "empty comparison or duplicate cases")
    print(f"{len(cases)} inputs, {len(cases) - len(names)} excluded")
    return names


def difference(stream, c, rust):
    offset = next(
        (i for i, (a, b) in enumerate(zip(c, rust, strict=False)) if a != b),
        min(len(c), len(rust)),
    )
    return (
        f"{stream} differs at byte {offset}: "
        f"C {c[offset : offset + 100]!r}, Rust {rust[offset : offset + 100]!r}"
    )


async def compare(
    directory, cases, execute, reference=None, profiles=None, *, sanitize=False
):
    slots = asyncio.Semaphore(8)
    c_dir, results = reference or (None, {})
    if c_dir and set(results) != set(cases):
        raise Failure("inputs", "test cases disagree with stored C results")

    async def invoke(i, name):
        async with slots:
            env = os.environ.copy()
            if sanitize:
                env.update(
                    ASAN_OPTIONS="detect_leaks=1:abort_on_error=0:exitcode=86:detect_stack_use_after_return=1",
                    UBSAN_OPTIONS="halt_on_error=1",
                    LSAN_OPTIONS="",
                )
            env.pop("LLVM_PROFILE_FILE", None)
            if profiles:
                raw = profiles / f"{i}.profraw"
                env["LLVM_PROFILE_FILE"] = str(raw)
            try:
                streams = await execute(directory, name, env)
                hashes = [hashlib.sha256(s).hexdigest() for s in streams]
                expected = results.setdefault(name, hashes)
                if hashes != expected:
                    j = 0 if hashes[0] != expected[0] else 1
                    stream = ("stdout", "stderr")[j]
                    if not c_dir:
                        raise Failure("output", f"C varied: {stream}")
                    env.pop("LLVM_PROFILE_FILE", None)
                    c = await execute(c_dir, name, env)
                    raise Failure("output", difference(stream, c[j], streams[j]))
                if profiles and (not raw.is_file() or not raw.stat().st_size):
                    raise Failure("coverage", "missing profile")
            except subprocess.TimeoutExpired as e:
                raise Failure("timeout", f"timed out after {e.timeout}s", name) from e
            except Failure as e:
                e.test = name
                raise

    # Bound task count on full corpora. Only retain digests of large traces.
    repeats = range(1 if c_dir else 5)
    for batch in batched(enumerate(cases), 2048):
        await asyncio.gather(*(invoke(i, n) for i, n in batch for _ in repeats))
    return directory, results
