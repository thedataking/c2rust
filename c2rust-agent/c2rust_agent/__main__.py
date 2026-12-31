import argparse
import asyncio
import sys
import traceback
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory

from .build import WORK, compile_rust, link, locked_build, source, translate
from .compare import Failure, compare, included


async def comparison(project, args):
    name = args.project + ("-internal" if args.internal else "")
    src = source(project.REPO, project.REVISION, offline=False)
    with (
        locked_build(WORK / "compare" / name) as build,
        TemporaryDirectory(dir=build) as tmp,
    ):
        rows, library, programs = project.prepare(src, build, args)
        crate = args.rust or translate(build, rows, args.refactored)
        rust = await compile_rust(crate, build)
        await link(build / "c", library, programs)
        await link(build / "rust", rust, programs)
        cases, execute = project.cases(src, Path(tmp), programs, args)
        cases = included(cases, project.PROJECT / "exclude")
        expected = await compare(build / "c", cases, execute)
        await compare(build / "rust", cases, execute, expected)
        print(f"{len(cases)} equal")


def main(argv=None):
    try:
        return cli(argv)
    except SystemExit as e:
        # argparse exits with 2, which means untested here.
        sys.exit(3 if e.code == 2 else e.code)
    except Exception:
        traceback.print_exc()
        sys.exit(3)


def cli(argv):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser(
        "check", help="check edits against HEAD and C", fromfile_prefix_chars="@"
    )
    check.add_argument("--rust", type=Path, default=Path.cwd())
    check.add_argument("--items", nargs="+", required=True)
    check.set_defaults(internal=False, all=False, refactored=False)
    original = commands.add_parser("compare", help="translate and compare with C")
    mode = original.add_mutually_exclusive_group()
    mode.add_argument("--rust", type=Path, help="rebuild a copy instead of transpiling")
    mode.add_argument("--refactored", action="store_true", help="also run both passes")
    suite = original.add_mutually_exclusive_group()
    suite.add_argument("--all", action="store_true", help="run the full input set")
    suite.add_argument(
        "--internal", action="store_true", help="only XML_TESTING runtests"
    )
    for command in (check, original):
        command.add_argument(
            "project", choices=["json-c", "libexpat", "dav1d", "dav1d-asm"]
        )
    args = parser.parse_args(argv)
    if args.internal and args.project != "libexpat":
        parser.error("--internal requires libexpat")
    if args.all and args.project == "json-c":
        parser.error("--all requires libexpat or dav1d")
    if args.rust and not args.rust.is_dir():
        parser.error(f"no directory {args.rust}")
    project = import_module(f"projects.{args.project.removesuffix('-asm')}.run")
    if args.command == "check":
        from .check import check_project

        return check_project(project, args)
    try:
        asyncio.run(comparison(project, args))
    except Failure as e:
        sys.exit(f"FAIL {e.test or ''} — {e}")


if __name__ == "__main__":
    sys.exit(main())
