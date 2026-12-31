# Compare transpiled libraries with C

Both commands link the same C tests and fuzz targets against the C and Rust
libraries. `compare` prepares a project and reference translation. `check`
tests edits in a separate Git repository against its HEAD and the original C.

## Set up and compare

On macOS use Xcode (including `xcrun llvm-profdata` and `xcrun llvm-cov`),
Homebrew LLVM 23, CMake 3.24+, Ninja, Git 2.49+, uv and the repository Rust
toolchain. Install ShellCheck for json-c's shell lint test. Start at the
repository root.

```sh
llvm="$(brew --prefix llvm)"
export LLVM_CONFIG_PATH="$llvm/bin/llvm-config" LIBCLANG_PATH="$llvm/lib"
export CLANG_PATH="$llvm/bin/clang" SDKROOT="$(xcrun --show-sdk-path)"
export BINDGEN_EXTRA_CLANG_ARGS="-nostdinc++ -isystem $llvm/include/c++/v1 -isysroot $SDKROOT"
cargo build --locked --release -p c2rust -p c2rust-refactor -p c2rust-bitfields
cd c2rust-agent
uv sync
uv run c2rust-agent compare json-c
uv run c2rust-agent compare libexpat
```

The two `projects/*/run.py` scripts also call `compare`. Add `--refactored` to run
both refactoring passes or `--rust PATH` to compare an existing crate.
A translation is regenerated in `work/compare/<project>/{untouched,refactored}`.
Only one comparison can use each build at a time.

One input is a fixture invocation, a fuzz target and seed, or a whole Expat
suite (`runtests` or `test_xmlwf.py`). Expat takes the first 512 sorted files
per archive plus regressions. For `compare libexpat` use `--all` for both
complete archives or `--internal` for the separate XML_TESTING suite alone.

`compare` fetches missing clean clones in `work/src/` (json-c `c378624`,
libexpat `fcdb953`) and `work/downloads/expat-{parse,parsebuffer}/public.zip`.
The archives are unpinned, so a new download can change the inputs.

## Check a change offline

Make a copy once. Commit the starting translation in the copy and leave the
proposed changes uncommitted. For example, remove the explicit `return` and
semicolon in `json_c_version_num` before running the last command.

```sh
cp -R work/compare/json-c/untouched work/edited
git -C work/edited init
git -C work/edited add .
git -C work/edited commit -m 'Accept starting translation'
uv run --offline c2rust-agent check json-c --rust work/edited \
    --items src::json_c_version::json_c_version_num
```

`--rust` defaults to the current directory. Use a separate Git repository.
List free functions in `lib.rs` or `src/*.rs` by their `tools/split_rust` paths,
including new helpers. Helpers can have `#[inline]`. Top-level comments,
whitespace and `use` declarations may change. A `use` that gives a name another
meaning can affect functions that aren't listed, and the check doesn't see that. Other items and existing tests
must stay intact. New `tests/*.rs` files are allowed but don't run here.
The checker ignores `target/` and `Cargo.lock`.

Keep `extern` declarations, `#[no_mangle]`, exported parameter and return
types and ABI. Parameter names and safety may change. New top-level constants
or types, conditional compilation in edited functions, `todo!` and
`unimplemented!` are unsupported.

The command removes any old `check.json` first, even if tracked. It checks a
private copy, then writes the result and the accepted commit (`head`) to
`check.json`. Commit only accepted edits before the next check.

| Exit | Result | Meaning |
| --- | --- | --- |
| 0 | `pass` | All comparisons matched and all changed code had coverage. |
| 1 | `fail` | A check or setup failed. See `kind`, `detail` and, when known, `test`. |
| 2 | `untested` | Comparisons matched. `untested` lists version, file and 1-based line. |

Failure kinds are `scope`, `stub`, `compiler` (including linking), `output`
(including exit status), `panic`, `timeout`, `inputs`, `coverage` and `setup`.
Exit status 3 means wrong usage or an internal error. There is no verdict then.

- Five C runs must agree. `work/check/` caches test objects and output digests
  by source, build settings, tool versions, harness, fixtures and input bytes.
  Separate checks can share this cache. A stream mismatch replays that C input.
- Both optimized Rust and Rust with branch coverage and debug assertions
  must match C. Removed lines use instrumented HEAD. Replacements check both
  sides. The first failure stops the remaining runs.
- Merge profiles from all callers except inputs listed with reasons in
  `exclude`. Missing profiles fail. Skip lines with only comments, `use` or
  brackets, unless only brackets changed.
  Every other changed line needs a code region, all its regions executed and
  both outcomes of every recorded branch. In Expat, `dtdCopy` counts and
  the lines reached in `copyEntityTable` can vary slightly between runs.

Coverage cannot prove equivalence. This check does not detect undefined
behavior or leaks. Run the small local tests with `uv run --offline pytest`.
