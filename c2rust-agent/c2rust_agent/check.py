"""Check a frozen copy of a proposed edit against its Git HEAD and the C."""

import asyncio
import json
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from .build import WORK, compile_rust, link, source
from .cache import reference
from .compare import Failure, compare
from .coverage import covered
from .edits import edits, snapshot
from .uses import uses


def public_names(headers):
    # Every word counts, so a private item that shares one can't change either.
    code = re.sub(r"(?s)/\*.*?\*/|//[^\n]*", "", headers)
    declared = set(re.findall(r"struct (\w+)", code))
    defined = set(re.findall(r"(\w+)\s*\{", code))
    # C callers can't look into a struct that is only declared.
    return set(re.findall(r"\w+", code)) - (declared - defined)


def called(programs):
    """What the C callers link to, because tests also use internal functions."""
    objects = {o for objs in programs.values() for o in objs}
    out = subprocess.check_output(["nm", "-u", *objects], text=True, timeout=30)
    prefix = "_" if sys.platform == "darwin" else ""
    return {name.removeprefix(prefix) for name in re.findall(r"(?m)\w+$", out)}


async def check(project, args, work, head, current):
    src = source(project.REPO, project.REVISION, offline=True)
    programs, instrumented, cases, execute, expected = await reference(
        project, src, args, work
    )
    public = public_names("\n".join((src / h).read_text() for h in project.HEADERS))
    public |= called(programs)
    old, new = edits(head, current, args.items, public)
    archive = await compile_rust(current, work, sanitize=True)

    async def sanitized():
        await link(work / "rust", archive, instrumented, sanitize=True)
        await compare(work / "rust", cases, execute, expected, sanitize=True)
        return []

    async def missing(version, root, lines, marks):
        ran, used = await asyncio.gather(
            covered(
                root, work / f"{version}-build", programs, cases, execute, expected
            ),
            uses(root, marks, public, work / f"{version}-marked"),
        )
        return [
            {"version": version, "file": str(path), "line": line}
            for path, line in sorted(lines | used)
            if line not in ran.get(path, ())
        ]

    runs = [sanitized(), missing("current", current, *new)]
    if any(old):
        runs.append(missing("HEAD", head, *old))
    # A sanitizer explains a crash better than the other runs, so wait for it first.
    tasks = [asyncio.create_task(run) for run in runs]
    for task in tasks:
        # Looking at the exception keeps asyncio from printing it as unhandled.
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
    return [line for task in tasks for line in await task]


def check_project(project, args):
    report = args.rust / "check.json"
    report.unlink(missing_ok=True)
    commit = None
    WORK.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=WORK) as tmp:
        work = Path(tmp)
        try:
            head, current, commit = snapshot(args.rust.resolve(), work)
            lines = asyncio.run(check(project, args, work, head, current))
            result = {"result": "untested" if lines else "pass", "untested": lines}
            for item in lines:
                print(f"{item['version']} {item['file']}:{item['line']}")
        except (Failure, OSError, subprocess.SubprocessError, SystemExit) as e:
            kind, test = "setup", None
            if isinstance(e, Failure):
                kind, test = e.kind, e.test
            elif isinstance(e, (TimeoutError, subprocess.TimeoutExpired)):
                kind = "timeout"
            detail = str(e).replace(f"{work}/current/", "")
            result = {"result": "fail", "kind": kind, "test": test, "detail": detail}
            print(f"{kind} {test or ''}".rstrip(), "—", detail)
    report.write_text(json.dumps({"head": commit, **result}, indent=2) + "\n")
    print(result["result"])
    return {"pass": 0, "fail": 1, "untested": 2}[result["result"]]
