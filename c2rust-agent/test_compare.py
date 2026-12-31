import asyncio
import shutil
import subprocess
import sys

import pytest

from c2rust_agent.build import compile_rust, link, locked_build, translate
from c2rust_agent.compare import Failure, compare, included, run


def test_change_in_rust_copy_fails(tmp_path):
    lib = tmp_path / "answer.c"
    lib.write_text("int answer(void) { return 42; }\n")
    caller = tmp_path / "main.c"
    caller.write_text(
        "#include <stdio.h>\nint answer(void);\n"
        'int main(void) { printf("%d\\n", answer()); return 0; }\n'
    )
    command = ["cc", "-c", lib, "-o", "answer.o"]
    for cmd in [
        command,
        ["ar", "rcs", "answer.a", "answer.o"],
        ["cc", "-c", caller, "-o", "main.o"],
    ]:
        subprocess.run(cmd, cwd=tmp_path, check=True, timeout=20)
    rows = [
        {
            "file": str(lib),
            "directory": str(tmp_path),
            "arguments": list(map(str, command)),
        }
    ]
    original = translate(tmp_path, rows, False)
    programs = {"main": [tmp_path / "main.o"]}
    asyncio.run(link(tmp_path / "c", tmp_path / "answer.a", programs))

    def execute(d, name, env):
        return run(d / name, env=env)

    expected = asyncio.run(compare(tmp_path / "c", ["main"], execute))

    async def check(crate):
        await link(tmp_path / "rust", await compile_rust(crate, tmp_path), programs)
        await compare(tmp_path / "rust", ["main"], execute, expected)

    asyncio.run(check(original))
    copy = shutil.copytree(original, tmp_path / "changed")
    rust = copy / "src/answer.rs"
    text = rust.read_text()
    assert "42" in text
    rust.write_text(text.replace("42", "43"))
    with pytest.raises(Failure, match="stdout") as failure:
        asyncio.run(check(copy))
    assert failure.value.test == "main"


def test_fifth_c_run_must_agree(tmp_path, capsys):
    exclude = tmp_path / "exclude"
    exclude.write_text("unstable Known random output\n")
    outputs = iter([b"same"] * 4 + [b"changed"])

    async def execute(directory, name, env):
        assert name == "probe"
        return b"", next(outputs) if directory == tmp_path / "c" else b"same"

    with pytest.raises(Failure, match="C varied: stderr"):
        asyncio.run(
            compare(tmp_path / "c", included(["unstable", "probe"], exclude), execute)
        )
    assert "1 excluded" in capsys.readouterr().out


def test_unexpected_exit():
    with pytest.raises(RuntimeError, match="exited 7"):
        asyncio.run(run(sys.executable, "-c", "raise SystemExit(7)"))


def test_exclusion_requires_reason(tmp_path):
    exclude = tmp_path / "exclude"
    exclude.write_text("test1\n")
    with pytest.raises(SystemExit, match="reason"):
        included(["test1"], exclude)


def test_clang_errors_are_fatal(tmp_path):
    src = tmp_path / "invalid.c"
    src.write_text('#include "missing.h"\n')
    rows = [
        {
            "file": str(src),
            "directory": str(tmp_path),
            "arguments": ["cc", "-c", str(src)],
        }
    ]
    with pytest.raises(SystemExit, match="Error while processing"):
        translate(tmp_path, rows, False)


def test_build_lock(tmp_path):
    with (
        locked_build(tmp_path),
        pytest.raises(SystemExit, match="already running"),
        locked_build(tmp_path),
    ):
        pytest.fail("second run acquired the same lock")
    with locked_build(tmp_path) as build:
        assert build == tmp_path
