"""Check a frozen copy of a proposed edit against its Git HEAD and the C."""

import asyncio
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from .build import WORK, compile_rust, link, source
from .cache import reference
from .compare import Failure, compare
from .coverage import covered
from .edits import edits, snapshot


async def check(project, args, work, head, current):
    old, new = edits(head, current, args.items)
    archive = await compile_rust(current, work)
    src = source(project.REPO, project.REVISION, offline=True)
    programs, cases, execute, expected = await reference(project, src, args, work)

    async def ordinary():
        await link(work / "rust", archive, programs)
        await compare(work / "rust", cases, execute, expected)

    async def missing(version, root, changes):
        lines = await covered(
            root, work / f"{version}-build", programs, cases, execute, expected
        )
        return [
            {"version": version, "file": str(path), "line": line}
            for path, line in sorted(changes)
            if line not in lines.get(path, ())
        ]

    tasks = [ordinary(), missing("current", current, new)]
    if old:
        tasks.append(missing("HEAD", head, old))
    _, *results = await asyncio.gather(*tasks)
    return [line for result in results for line in result]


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
