"""Two C callers take different branches. Only an excluded input takes the third."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from c2rust_agent import build, cache, check
from c2rust_agent.__main__ import main
from c2rust_agent.compare import Failure, compare, run

RUST = """#[no_mangle]
pub unsafe extern "C" fn answer(x: i32) -> i32 {
    if x == 3 {
        let mut unused = 7;
        unused += 1;
        return unused;
    }
    if x == 1 { 41 } else { 42 }
}
fn helper() {}
#[test]
fn verify() { assert_eq!(answer(1), 41); }
"""


def git_init(path):
    for args in [
        ["init", "-q"],
        ["add", "."],
        [
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "fixture",
        ],
    ]:
        subprocess.run(["git", *args], cwd=path, check=True, timeout=10)


@pytest.fixture
def crate(tmp_path):
    root = tmp_path / "rust"
    root.mkdir()
    (root / "lib.rs").write_text(RUST)
    (root / "Cargo.toml").touch()
    (root / "tests").mkdir()
    (root / "tests/old.rs").write_text("#[test] fn old() {}")
    git_init(root)
    return root


@pytest.fixture
def tiny(tmp_path, monkeypatch):
    work = tmp_path / "work"
    for module in build, cache, check:
        monkeypatch.setattr(module, "WORK", work)
    src = work / "src/tiny"
    src.mkdir(parents=True)
    (src / "lib.c").write_text("int answer(int x) {return x==3 ? 8 : 40+x;}")
    (src / "main.c").write_text(
        "#include <stdio.h>\nint answer(int);\n"
        'int main(void) { printf("%d",answer(X)); return 0; }'
    )
    git_init(src)
    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=src, text=True, timeout=5
    ).strip()
    project = tmp_path / "project"
    project.mkdir()
    (project / "exclude").write_text("3 excluded for this test\n")
    calls = []

    def prepare(src, out, args):
        def obj(name, source, *flags):
            dest = out / f"{name}.o"
            subprocess.run(
                ["cc", "-c", src / source, *flags, "-o", dest], check=True, timeout=10
            )
            return dest

        programs = {n: [obj(n, "main.c", f"-DX={n}")] for n in "123"}
        return [], obj("lib", "lib.c"), programs

    def cases(src, work, programs, args):
        def execute(directory, name, env):
            calls.append(directory.name)
            return run(directory / name, env=env)

        return list(programs), execute

    return SimpleNamespace(
        REPO="tiny",
        REVISION=revision,
        PROJECT=project,
        cases=cases,
        prepare=prepare,
        calls=calls,
    )


def verify(project, crate, text, verdict, items=("answer",)):
    (crate / "lib.rs").write_text(text)
    args = SimpleNamespace(project="tiny", rust=crate, items=items)
    status = check.check_project(project, args)
    report = json.loads((crate / "check.json").read_text())
    assert report["result"] == ("pass", "fail", "untested")[status]
    assert report.get("kind", report["result"]) == verdict, report
    assert (
        report["head"]
        == subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=crate, text=True, timeout=5
        ).strip()
    )
    return report


def test_check(tiny, crate, tmp_path):
    other = shutil.copytree(crate, tmp_path / "other")
    with ThreadPoolExecutor(2) as pool:
        a = pool.submit(verify, tiny, crate, RUST, "pass")
        b = pool.submit(verify, tiny, other, RUST.replace("41 }", "40 }"), "output")
        a.result()
        result = b.result()
    assert result["test"] == "1"
    assert "stdout differs at byte 1" in result["detail"]
    assert "C b'1', Rust b'0'" in result["detail"]
    # Both sides of one line ran, in different binaries. Only the failing
    # input was replayed against C after filling the cache.
    verify(tiny, crate, RUST.replace("41 }", "40 + 1 }"), "pass")
    replays = tiny.calls.count("c") - 10
    assert replays in (1, 2)  # Both Rust builds can fail before one is canceled.
    (tiny.PROJECT / "exclude").write_text("2 omitted\n3 omitted\n")
    partial = verify(tiny, crate, RUST.replace("42 }", "43 }"), "untested")
    assert partial["untested"][0]["line"] == 8
    assert tiny.calls.count("c") == 15 + replays


def test_edits(tiny, crate):
    guard = "    if x == 3 {"
    line = "        unused += 1;\n"
    missing = 'extern "C" { fn missing_symbol() -> i32; } missing_symbol() }'
    for a, b, verdict in [
        (line, "", "untested"),
        (line, "        unused += 2;\n", "untested"),
        ("x == 3", "false", "untested"),
        ("x == 3", "x >= 3", "untested"),
        (guard, "    #[cfg(any())] return 9;\n" + guard, "scope"),
        (guard, "    if cfg!(any()) {return 9;}\n" + guard, "scope"),
        ("41 }", "(i32::MAX + x).wrapping_sub(i32::MAX).wrapping_add(40) }", "panic"),
        ("x: i32", "x: u32", "scope"),
        ("-> i32", "-> u32", "scope"),
        ('extern "C" ', "", "scope"),
        ('extern "C"', 'extern "system"', "scope"),
        ("unsafe ", "", "pass"),
        (line, "        // dead code\n" + line, "pass"),
        (guard, "    /* explanation */\n    {\n    }\n" + guard, "pass"),
        (guard, "    static N: i32 = 7;\n" + guard, "untested"),
        (guard, "    const N: i32 = 7;\n" + guard, "untested"),
        (guard, "    fn unused() {}\n" + guard, "untested"),
        ("41 }", "undefined }", "compiler"),
        ("41 }", missing, "compiler"),
        ("41 }", "todo!() }", "stub"),
        ("41 }", "std::unimplemented!() }", "stub"),
        (guard, "    use std::cmp::max;\n" + guard, "pass"),
        ("#[no_mangle]", "", "scope"),
        ("fn helper() {}", "fn helper() { let x = 1; }", "scope"),
    ]:
        report = verify(tiny, crate, RUST.replace(a, b, 1), verdict)
        if a == line and verdict == "untested":
            assert report["untested"] == [
                {"version": v, "file": "lib.rs", "line": 5}
                for v in (["current", "HEAD"] if b else ["HEAD"])
            ]
        if verdict == "compiler" and b != missing:
            assert "--> lib.rs:8" in report["detail"]
        if verdict == "panic":
            assert "attempt to add with overflow" in report["detail"]
            assert "backtrace" not in report["detail"]
        if b == missing:
            assert "missing_symbol" in report["detail"]


def test_ambiguous_guard(tiny, crate):
    # The long suffix makes SequenceMatcher align the second return
    # with the first. Only the first return ran.
    guard = "    if x == 1 {\n        return 41;\n    }\n"
    one = RUST.replace("    if x == 3", guard + "    if x == 3")
    both = one.replace(guard, guard + guard.replace("== 1", "== 4"))
    for before, after, side in [(one, both, "current"), (both, one, "HEAD")]:
        (crate / "lib.rs").write_text(before)
        git_init(crate)
        report = verify(tiny, crate, after, "untested")
        assert {"version": side, "file": "lib.rs", "line": 7} in report["untested"]


def test_moved_bracket(tiny, crate):
    first = "    if x == 1 {\n        return 41;\n    }\n"
    end = "        return unused;\n    }\n"
    before = RUST.replace("    if x == 3", first + "    if x == 3")
    (crate / "lib.rs").write_text(before)
    git_init(crate)
    # The second guard moves behind the return of the first.
    after = before.replace(first, first[:-6]).replace(end, end + "    }\n")
    verify(tiny, crate, after, "untested")


def test_ordinary_edits(tiny, crate):
    (crate / "target").mkdir()
    (crate / "target/out").touch()
    (crate / "Cargo.lock").touch()
    (crate / "tests/new.rs").write_text("#[test] fn fresh() {}")
    renamed = RUST.replace("x: i32) -> i32 {", "arg: i32) -> i32 {\n    let x = arg;")
    helper = (
        "\n// helper\nuse std::mem;\n\n/// Value\n#[inline]\nfn value() -> i32 { 41 }\n"
    )
    verify(
        tiny,
        crate,
        renamed.replace("41 }", "value() }") + helper,
        "pass",
        ["answer", "value"],
    )
    for extra in ["fn new() {}", "const N: usize = 1;", "struct S;"]:
        report = verify(tiny, crate, RUST + extra, "scope")
        assert report["detail"].endswith(": " + extra)
    verify(tiny, crate, RUST + "fn generic<T>(x:T) -> T { x }", "untested", ["generic"])
    verify(tiny, crate, RUST.replace(", 41);", ", 40);"), "scope", ["verify"])
    verify(
        tiny,
        crate,
        RUST.replace("helper() {}", 'helper() { panic!("stub"); }'),
        "untested",
        ["helper"],
    )


def test_snapshot_and_stale_report(tiny, crate, monkeypatch):
    report = crate / "check.json"
    report.write_text('{"result":"pass"}')
    git_init(crate)
    original = check.edits

    def race(*args):
        assert not report.exists()
        changes = original(*args)
        (crate / "lib.rs").write_text(RUST)
        return changes

    monkeypatch.setattr(check, "edits", race)
    verify(tiny, crate, RUST.replace("41 }", "40 }"), "output")

    def stop(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(check, "edits", stop)
    report.write_text('{"result":"pass"}')
    with pytest.raises(KeyboardInterrupt):
        verify(tiny, crate, RUST, "pass")
    assert not report.exists()


def test_unexpected_error(tiny, crate, monkeypatch, capsys):
    def broken(*args):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(check, "edits", broken)
    with pytest.raises(SystemExit) as error:
        main(["check", "json-c", "--rust", str(crate), "--items", "answer"])
    assert error.value.code == 3
    with pytest.raises(SystemExit) as error:
        main(["check", "json-c", "--rust", str(crate)])
    assert error.value.code == 3
    assert "Traceback" in capsys.readouterr().err
    assert not (crate / "check.json").exists()


@pytest.mark.parametrize(
    ("path", "edit"),
    [
        ("Cargo.toml", "x=1"),
        ("new.rs", ""),
        ("tests/old.rs", ""),
        ("tests/old.rs", None),
    ],
)
def test_scope(tiny, crate, path, edit):
    file = crate / path
    if edit is None:
        file.unlink()
    else:
        file.write_text(edit)
    verify(tiny, crate, RUST, "scope")


def test_no_profile(tmp_path):
    def execute(directory, name, env):
        return run(sys.executable, "-c", "import os; os._exit(0)", env=env)

    with pytest.raises(Failure, match="missing profile"):
        asyncio.run(compare(tmp_path, ["early"], execute, profiles=tmp_path))


def test_cache_key_includes_inputs_and_build(tiny, tmp_path, monkeypatch):
    src = build.WORK / "src/tiny"
    archive = tmp_path / "inputs.zip"
    tiny.ARCHIVES = [archive]
    paths = [
        src / "lib.c",
        src / "main.c",
        tiny.PROJECT / "trace.h",
        tiny.PROJECT / "run.py",
        archive,
    ]
    for path in paths:
        path.write_bytes(b"old")
    initial = cache.cache_key(tiny, src)
    for path in paths:
        path.write_bytes(b"new")
        assert cache.cache_key(tiny, src) != initial
        path.write_bytes(b"old")
    assert cache.cache_key(tiny, src) == initial
    monkeypatch.setenv("PATH", str(tmp_path) + ":" + os.environ["PATH"])
    assert cache.cache_key(tiny, src) == initial
    monkeypatch.setenv("CFLAGS", "-DOTHER")
    assert cache.cache_key(tiny, src) != initial


def test_extra_source_url(tiny, tmp_path):
    src = build.WORK / "src/tiny"
    origin = shutil.copytree(src, tmp_path / "data.git")
    repo = origin.as_uri()
    initial = cache.cache_key(tiny, src)
    tiny.EXTRA_SOURCES = [(repo, tiny.REVISION)]
    with pytest.raises(SystemExit, match="missing source"):
        cache.cache_key(tiny, src)
    data = build.source(repo, tiny.REVISION, offline=False)
    assert data == build.WORK / "src/data"
    assert cache.cache_key(tiny, src) != initial
    (data / "lib.c").write_text("changed")
    with pytest.raises(SystemExit, match="expected clean"):
        cache.cache_key(tiny, src)


def test_timeout(tmp_path):
    def execute(directory, name, env):
        return run(sys.executable, "-c", "import time; time.sleep(2)", timeout=0.01)

    with pytest.raises(Failure) as error:
        asyncio.run(compare(tmp_path, ["sleep"], execute))
    assert (error.value.kind, error.value.test) == ("timeout", "sleep")


def test_first_failure_cancels_other_runs(tmp_path):
    marker = tmp_path / "finished"

    async def execute(directory, name, env):
        if name == "fail":
            raise Failure("output", "wrong answer")
        await run(
            sys.executable,
            "-c",
            "import time, sys; time.sleep(2); open(sys.argv[1], 'w')",
            marker,
        )

    with pytest.raises(Failure, match="wrong answer"):
        asyncio.run(compare(tmp_path, ["slow", "fail"], execute))
    assert not marker.exists()
