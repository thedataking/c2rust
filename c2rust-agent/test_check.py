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

    def prepare(src, out, args, sanitize=False):
        def obj(name, source, *flags):
            dest = out / f"{name}.o"
            subprocess.run(
                [
                    *build.compiler(False, sanitize),
                    "-c",
                    src / source,
                    *flags,
                    "-o",
                    dest,
                ],
                check=True,
                timeout=10,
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
        HEADERS=["lib.c"],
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
    # Both sides of one line ran, in different binaries. After filling the cache
    # only the failing input was replayed against C, by one or both Rust runs.
    verify(tiny, crate, RUST.replace("41 }", "40 + 1 }"), "pass")
    replayed = tiny.calls.count("c")
    assert replayed in (11, 12)
    (tiny.PROJECT / "exclude").write_text("2 omitted\n3 omitted\n")
    partial = verify(tiny, crate, RUST.replace("42 }", "43 }"), "untested")
    assert partial["untested"][0]["line"] == 8
    assert tiny.calls.count("c") == replayed + 5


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
        (guard, "    static N: i32 = 7;\n" + guard, "pass"),
        (guard, "    const N: i32 = 7;\n" + guard, "pass"),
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
            # The line itself and the `if` around it.
            assert report["untested"] == [
                {"version": v, "file": "lib.rs", "line": n}
                for v in (["current", "HEAD"] if b else ["HEAD"])
                for n in (3, 5)
            ]
        if verdict == "compiler" and b != missing:
            assert "--> lib.rs:8" in report["detail"]
        if verdict == "panic":
            assert "attempt to add with overflow" in report["detail"]
            assert "backtrace" not in report["detail"]
        if b == missing:
            assert "missing_symbol" in report["detail"]


def test_internal_function(tiny, crate):
    # Not in a header, but a C caller links to it.
    tiny.HEADERS = []
    verify(tiny, crate, RUST.replace("(x: i32", "(x: i32, y: i32"), "scope")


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
        assert report["untested"][0]["version"] == side


def test_moved_bracket(tiny, crate):
    first = "    if x == 1 {\n        return 41;\n    }\n"
    end = "        return unused;\n    }\n"
    before = RUST.replace("    if x == 3", first + "    if x == 3")
    (crate / "lib.rs").write_text(before)
    git_init(crate)
    # The second guard moves behind the return of the first.
    after = before.replace(first, first[:-6]).replace(end, end + "    }\n")
    verify(tiny, crate, after, "untested")


def test_branches(tiny, crate):
    # Only 1 and 2 run, so `x < 3` is always true and the 9 is never added.
    always = "    if x < 3 {\n        y += 1;\n"
    also = always.replace("y += 1", "y = y + 1")
    never = "    } else {\n        y += 9;\n"
    add = "    y += 39;\n"
    last = "    if x\n        == 2\n    {\n        y += 1;\n    }\n"
    table = "    static mut N: [i32; 1] = [\n        0,\n    ];\n"
    inner = (
        "        if x == 3 {\n            y = 9;\n        }\n        y += 1;\n    }\n"
    )
    loop = f"    while y < 1 {{\n{inner}"
    body = (
        f"{table}    let mut y = N[0];\n{loop}{always}{never}    }}\n{add}{last}    y\n"
    )
    before = RUST.replace("    if x == 1 { 41 } else { 42 }\n", body)
    (crate / "lib.rs").write_text(before)
    git_init(crate)
    value = "    y += if x == 2 {\n        1\n    } else {\n        0\n    };\n"
    for old, new, verdict in [
        # Moved into the branch that always runs, and into the other.
        (f"{never}    }}\n{add}", f"{add}{never}    }}\n", "untested"),
        (f"    }}\n{add}{last}", f"{add}{last}    }}\n", "output"),
        (f"{always}{never}    }}\n{add}", f"{also}{add}{never}    }}\n", "untested"),
        ("    y\n}", "    return y;\n    y += 1;\n    y\n}", "untested"),
        # Other brackets and indentation, and lines without coverage.
        (add + last, f"    unsafe {{\n    {add}    {last}    }}\n", "pass"),
        (last, value, "pass"),
        (last, last.replace("y += 1", "y = y + 1"), "pass"),
        ("    y\n}", "    loop {\n        break y;\n    }\n}", "pass"),
        (loop, f"    for _ in y..1 {{\n{inner}", "pass"),
        (
            "static mut N: [i32; 1] = [\n        0,",
            "static N: [i32; 1] = [\n        1 - 1,",
            "pass",
        ),
    ]:
        assert old in before
        verify(tiny, crate, before.replace(old, new), verdict)


def test_trait(tiny, crate):
    # One default method runs, the other doesn't.
    text = """trait Pixel {
    fn half() -> i32 { 20 }
    fn rest() -> i32 { 0 }
}
impl Pixel for u8 {
    fn rest() -> i32 { 1 }
}
"""
    after = RUST.replace("41 }", "2 * u8::half() + u8::rest() }") + text
    names = ["answer", "Pixel", "impl::Pixel::u8"]
    report = verify(tiny, crate, after, "untested", names)
    assert untested(report) == {("current", "lib.rs", 15)}
    after = after.replace("rest() -> i32 { 0 }", "rest() -> i32;")
    verify(tiny, crate, after, "pass", names)


def test_unused(tiny, crate):
    """A helper can go once nothing uses it, and so can an import."""
    before = "use std::mem;\n" + RUST.replace("helper() {}", "helper() { todo(3) }")
    before += "fn todo(x: i32) {}\n"
    (crate / "lib.rs").write_text(before)
    git_init(crate)
    after = before.replace("use std::mem;\n", "")
    verify(
        tiny, crate, after.replace("fn helper() { todo(3) }\n", ""), "pass", ["helper"]
    )
    after = after.replace("fn todo(x: i32) {}\n", "")
    verify(tiny, crate, after, "compiler", ["todo"])
    # An import can take the place of a listed item.
    before = before.replace("41 }", "todo(41) }").replace("todo(3)", "")
    before = before.replace("(x: i32) {}", "(x: i32) -> i32 { x }")
    (crate / "lib.rs").write_text(before)
    git_init(crate)
    after = before.replace(
        "fn todo(x: i32) -> i32 { x }", "use std::convert::identity as todo;"
    )
    verify(tiny, crate, after, "scope", ["answer"])
    verify(tiny, crate, after, "pass", ["todo"])


def test_ordinary_edits(tiny, crate):
    (crate / "target").mkdir()
    (crate / "target/out").touch()
    (crate / "Cargo.lock").touch()
    (crate / "tests/new.rs").write_text("#[test] fn fresh() {}")
    renamed = RUST.replace("x: i32) -> i32 {", "arg: i32) -> i32 {\n    let x = arg;")
    helper = "\n// helper\nuse std::mem;\n\n/// Value\n#[cold]\n#[inline(never)]\n"
    helper += "fn value() -> i32 { 41 }\n"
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

    monkeypatch.setattr(check, "snapshot", broken)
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


def test_memory_errors(tiny, crate, monkeypatch):
    monkeypatch.setenv("ASAN_OPTIONS", "detect_leaks=0")
    # The last pointer can survive in a register, which hides that one leak.
    leak = """
    extern "C" { fn malloc(n: usize) -> *mut u8; fn free(p: *mut u8); }
    let f: unsafe fn() -> *const [i32; 9] = saved;
    let mut p = malloc(37);
    for _ in 0..3 { p = std::hint::black_box(malloc(37)); }
    """
    for extra, label in [
        ("p.write_volatile(1);", "LeakSanitizer"),
        ("free(p); p.read_volatile();", "heap-use-after-free"),
        ("free(p); free(p);", "double-free"),
        ("p.add(37).read_volatile(); free(p);", "heap-buffer-overflow"),
        (
            "free(p); std::hint::black_box(f)().read_volatile();",
            "stack-use-after-return",
        ),
    ]:
        text = RUST.replace("if x == 3", leak + extra + "\n    if x == 3")
        text += """
static mut SAVED: *const [i32; 9] = std::ptr::null();
unsafe fn saved() -> *const [i32; 9] { let a = [7; 9]; SAVED = &a; SAVED }
"""
        report = verify(tiny, crate, text, "sanitizer", ["answer", "SAVED", "saved"])
        assert label in report["detail"]


def test_bad_reference(tiny, crate):
    src = build.WORK / "src/tiny"
    main = src / "main.c"
    original = "#include <stdlib.h>\n" + main.read_text()
    for error in [
        "for (int i = 0; i < 4; i++) { volatile char *p = malloc(37); *p = 1; }",
        "volatile char *p = malloc(37); free((void *)p); (void)*p;",
        "volatile int x = 2147483647; x++;",
    ]:
        main.write_text(original.replace("printf", error + " printf"))
        git_init(src)
        tiny.REVISION = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=src, text=True, timeout=5
        ).strip()
        report = verify(tiny, crate, RUST, "sanitizer")
        assert report["detail"].startswith("C reference:")
        assert not list(build.WORK.rglob("results.json"))


ITEMS = (
    RUST.replace("41 }", "item(0).value() as i32 }")
    + """
const BASE: i32 = 41;
static NUMBER: i32 = BASE;
#[derive(Clone, Copy)]
struct Data { field: i32, other: i32 }
struct Outer { data: Data, pointer: *mut Data }
impl Data {
    fn value(self) -> i32 { self.field }
    fn rare(self) -> i32 { self.other }
}
#[no_mangle]
pub extern "C" fn item(n: i32) -> Data { Data { field: NUMBER + n, other: 0 } }
extern "C" { fn free(p: *mut u8); fn abs(n: i32) -> i32; }
mod src { mod other; }
"""
)
# Nothing runs this file. The number is the line that a change should report.
OTHER = """use crate::{Data, Outer, BASE};
fn two() -> i32 { BASE }
fn three(d: &Data) -> i32 { d.field as i32 }
fn four(d: *mut Data) { unsafe { crate::free(d as *mut u8) } }
fn five(o: &Outer) -> i32 { let Outer { data, .. } = o; 0 }
fn six(o: &mut Outer) { o.pointer = std::ptr::null_mut::<Data>(); }
fn seven(d: &Data) -> i32 { d.other }
fn eight() -> i32 { unsafe { crate::abs(1) } }
fn nine() { crate::item(1); }
"""


def untested(report):
    return {(r["version"], r["file"], r["line"]) for r in report["untested"]}


@pytest.fixture
def items(crate):
    (crate / "src").mkdir()
    (crate / "src/other.rs").write_text(OTHER)
    (crate / "lib.rs").write_text(ITEMS)
    git_init(crate)
    return crate


@pytest.mark.parametrize(
    ("edits", "listed", "lines"),
    [
        ({"= 41;": "= 40 + 1;"}, "BASE", {2}),
        ({"= BASE;": "= BASE + 0;"}, "NUMBER", set()),
        (
            {
                "field: i32": "field: i64",
                "-> i32 { self.field }": "-> i64 { self.field }",
                "NUMBER + n": "(NUMBER + n) as i64",
            },
            "Data impl::Data item",
            {3, 4, 5, 9},
        ),
        ({"struct Data": "#[repr(C)] struct Data"}, "Data", {4, 5, 9}),
        (
            {'#[no_mangle]\npub extern "C" fn item(n: i32)': "fn item(n: i32)"},
            "item",
            {9},
        ),
        ({"abs(n: i32)": "abs(n: core::ffi::c_int)"}, "extern::abs", {8}),
        ({"mod src": "const UNUSED: i32 = 3; mod src"}, "UNUSED", set()),
    ],
)
def test_items(tiny, items, edits, listed, lines):
    text = ITEMS
    for a, b in edits.items():
        assert a in text
        text = text.replace(a, b)
    report = verify(tiny, items, text, "untested" if lines else "pass", listed.split())
    assert untested(report) == {
        (version, "src/other.rs", line)
        for version in ("HEAD", "current")
        for line in lines
    }


def test_impl(tiny, items):
    drop = "impl Drop for Outer { fn drop(&mut self) {} }\n"
    report = verify(tiny, items, drop + ITEMS, "untested", ["impl::Drop::Outer"])
    assert untested(report) == {
        ("current", "lib.rs", 1),
        ("current", "src/other.rs", 5),
    }
    # Only the changed method counts, not the rest of the block.
    for old, new, lines in [
        ("self.field }", "self.field + 0 }", set()),
        ("self.other }", "self.other + 0 }", {21}),
    ]:
        text = ITEMS.replace(old, new)
        report = verify(
            tiny, items, text, "untested" if lines else "pass", ["impl::Data"]
        )
        assert {number for *_, number in untested(report)} == lines


@pytest.mark.parametrize(
    ("old", "new", "listed", "verdict"),
    [
        ("const BASE", "use std::collections::HashMap;\nconst BASE", "", "pass"),
        (
            "const BASE",
            "use std::ffi::{c_int as A, c_long as B};\nconst BASE",
            "",
            "pass",
        ),
        ("const BASE", "use std::ffi::c_long as i32;\nconst BASE", "", "scope"),
        ("const BASE", "use std::ffi::*;\nconst BASE", "", "scope"),
        ("const BASE", "use std::ffi::{self};\nconst BASE", "", "scope"),
        ("other: i32 }", "other: i32, more: () }", "", "scope"),
        ("fn free(p: *mut u8);", "", "extern::free", "compiler"),
        ('extern "C" fn answer(', 'extern "C" fn answer(y: i64, ', "answer", "scope"),
    ],
)
def test_items_scope(tiny, items, old, new, listed, verdict):
    assert old in ITEMS
    verify(tiny, items, ITEMS.replace(old, new), verdict, listed.split())


def test_copies(tiny, items):
    """Every translated file declares the C types and functions that it uses."""
    text = ITEMS.replace("#[derive(Clone, Copy)]\nstruct", "pub struct")
    (items / "lib.rs").write_text(text)
    (items / "src/other.rs").write_text(
        "pub struct Data { field: i32, other: i32 }\n"
        'extern "C" { static NUMBER: i32; fn item(n: i32) -> i32; }'
    )
    git_init(items)
    for old, new, item, detail in [
        ("other: i32 }", "other: i64 }", "Data", "has the old version of Data"),
        ("#[no_mangle]\npub extern", "pub extern", "item", "still declares item"),
        ("NUMBER: i32 = BASE", "NUMBER: i32 = 42", "NUMBER", "still declares NUMBER"),
    ]:
        report = verify(tiny, items, text.replace(old, new), "scope", [item])
        assert report["detail"] == f"src/other.rs {detail}"
    cold = text.replace("#[no_mangle]\npub extern", "#[cold]\n#[no_mangle]\npub extern")
    verify(tiny, items, cold, "pass", ["item"])


def test_match_arm(tiny, crate):
    arms = "match x {\n1 => {\n41\n}\n_ => {\n42\n}\n}\n}"
    (crate / "lib.rs").write_text(RUST.replace("if x == 1 { 41 } else { 42 }\n}", arms))
    git_init(crate)
    text = (crate / "lib.rs").read_text()
    verify(tiny, crate, text.replace("1 => {", "0x1 => {"), "pass")
    verify(tiny, crate, text.replace("1 => {", "1 | 7 => {"), "untested")
    verify(tiny, crate, text.replace("1 => {", "7 |\n1 => {"), "untested")
