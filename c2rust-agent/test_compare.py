import shutil
import subprocess
import sys

import pytest

from c2rust_agent.build import link, locked_build, translate
from c2rust_agent.compare import compare, run


def test_change_in_rust_copy_fails(tmp_path, capsys):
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
    exclude = tmp_path / "exclude"
    exclude.touch()

    def check(crate):
        link(tmp_path, tmp_path / "answer.a", {"main": [tmp_path / "main.o"]}, crate)
        compare(tmp_path, ["main"], lambda d, n: run(d / n), exclude)

    check(original)
    copy = shutil.copytree(original, tmp_path / "changed")
    rust = copy / "src/answer.rs"
    text = rust.read_text()
    assert "42" in text
    rust.write_text(text.replace("42", "43"))
    with pytest.raises(SystemExit) as failure:
        check(copy)
    assert failure.value.code == 1
    assert "FAIL main — stdout" in capsys.readouterr().out


def test_fifth_c_run_must_agree(tmp_path, capsys):
    exclude = tmp_path / "exclude"
    exclude.write_text("unstable Known random output\n")
    outputs = iter([b"same"] * 4 + [b"changed"])

    def execute(directory, name):
        assert name == "probe"
        return b"", next(outputs) if directory == tmp_path / "c" else b"same"

    with pytest.raises(SystemExit):
        compare(tmp_path, ["unstable", "probe"], execute, exclude)
    output = capsys.readouterr().out
    assert "C varied: stderr" in output and "1 excluded" in output


def test_unexpected_exit():
    with pytest.raises(RuntimeError, match="exited 7"):
        run(sys.executable, "-c", "raise SystemExit(7)")


def test_exclusion_requires_reason(tmp_path):
    exclude = tmp_path / "exclude"
    exclude.write_text("test1\n")
    with pytest.raises(SystemExit, match="reason"):
        compare(tmp_path, ["test1"], run, exclude)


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
