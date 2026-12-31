"""Compare each invocation with five independent runs of the C executable."""

import subprocess
from concurrent.futures import ThreadPoolExecutor
from itertools import batched
from pathlib import Path


def run(*cmd, timeout=30, expected=0, **kwargs):
    p = subprocess.run(cmd, capture_output=True, timeout=timeout, **kwargs)
    # Even matching crashes or failed test suites must fail the comparison.
    if p.returncode != expected:
        raise RuntimeError(
            f"{cmd[0]} exited {p.returncode}, expected {expected}, "
            f"stdout {p.stdout[-400:]!r}, stderr {p.stderr[-400:]!r}"
        )
    return p.stdout, p.stderr


def exclusions(path: Path):
    excluded = {}
    for line in path.read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        name, _, reason = line.partition(" ")
        if not reason.strip() or name in excluded:
            raise SystemExit(f"{path}: expected unique input and reason, got {line!r}")
        excluded[name] = reason.strip()
    return excluded


def difference(expected, actual):
    for stream, a, b in zip(("stdout", "stderr"), expected, actual, strict=True):
        if a != b:
            pos = next(
                (j for j, (x, y) in enumerate(zip(a, b, strict=False)) if x != y),
                min(len(a), len(b)),
            )
            return (
                f"{stream} byte {pos}: {a[pos : pos + 100]!r} vs {b[pos : pos + 100]!r}"
            )
    return ""


def compare(build, cases, execute, exclude):
    excluded = exclusions(exclude)
    passed = skipped = failed = 0

    def check(runs):
        try:
            expected, *repeats, actual = [f.result() for f in runs]
            for other in repeats:
                if diff := difference(expected, other):
                    return f"C varied: {diff}"
            return difference(expected, actual)
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            return str(e)

    # Run the long test suites concurrently. Bound the number of traces held
    # in memory even when comparing the full corpora.
    with ThreadPoolExecutor(8) as pool:
        for batch in batched(cases, 64):
            runs = {
                name: [
                    pool.submit(execute, build / v, name) for v in ["c"] * 5 + ["rust"]
                ]
                for name in batch
                if name not in excluded
            }
            for name in batch:
                if name in excluded:
                    print(f"excluded {name} — {excluded[name]}")
                    skipped += 1
                elif result := check(runs.pop(name)):
                    print(f"FAIL {name} — {result}", flush=True)
                    failed += 1
                else:
                    passed += 1
            if (passed + skipped + failed) % 5120 == 0:
                print(f"{passed} equal so far", flush=True)
    print(
        f"{passed + skipped + failed} inputs, {passed} equal, "
        f"{skipped} excluded, {failed} failed"
    )
    if failed or not passed:
        raise SystemExit(1)
