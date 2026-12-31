# Compare transpiled libraries with C

Both commands link the same C tests and fuzz targets against the C and Rust
libraries. `compare` prepares a project and reference translation. `check`
tests edits in a separate Git repository against its HEAD and the original C.

## Set up and compare

On macOS use Xcode (including `xcrun llvm-profdata` and `xcrun llvm-cov`),
Homebrew LLVM 23, CMake 3.24+, Ninja, Git 2.49+, uv and the repository Rust
toolchain. Install Meson for dav1d and ShellCheck for json-c's shell lint
test. Start at the repository root.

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
uv run c2rust-agent compare dav1d
uv run c2rust-agent compare dav1d-asm
```

The `projects/*/run.py` scripts also call `compare`. Add `--refactored` to run
both refactoring passes or `--rust PATH` to compare an existing crate.
`--refactored` doesn't work for dav1d yet, the refactored crate doesn't compile.
A translation is regenerated in `work/compare/<project>/{untouched,refactored}`.
Only one comparison can use each build at a time.

One input is a fixture invocation, a fuzz target and seed, or a whole Expat
suite (`runtests` or `test_xmlwf.py`). Expat takes the first 512 sorted files
per archive plus regressions. For `compare libexpat` use `--all` for both
complete archives or `--internal` for the separate XML_TESTING suite alone.

dav1d runs on macOS arm64 only so far. `dav1d` builds without assembly.
`dav1d-asm` links Meson's assembly objects and also runs checkasm, which compares
single functions of the library with their assembly versions. Both compare the
checksum of every frame at one and four threads, and the results of the upstream
fuzz cases. 178 clips also run with bottom-up pictures. The default leaves out 237
of the 358 clips in `8-bit/data` and stops one clip after 300 frames. Add `--all`
for all clips at full length.

`compare` fetches missing clean clones in `work/src/` (json-c `c378624`,
libexpat `fcdb953`, dav1d `5d638755`, dav1d-test-data `1095ef05`, checkasm
`0df02535`) and `work/downloads/expat-{parse,parsebuffer}/public.zip`.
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

An edit to dav1d has to pass in both builds, because each finds mistakes that the
other misses. Copy each crate separately, apply the edit to both and check each
with its own project name. Each crate contains both bit depths. For example, use
`src::cdef_tmpl::cdef_find_dir_c` for 8 bits and `src::cdef_tmpl_2::cdef_find_dir_c`
for 10 and 12 bits.

`--rust` defaults to the current directory. Use a separate Git repository.

### What can change

List every new, changed or deleted item in `lib.rs` or `src/*.rs`. Put a long
list in a file, one item per line, and pass `--items @file`.

| Item | Name |
| --- | --- |
| function, struct, enum, union, type alias, constant, static | `src::linkhash::lh_table_resize` |
| declaration in an `extern "C"` block | `src::linkhash::extern::json_c_get_random_seed` |
| all of an `impl` block | `src::linkhash::impl::Data`, `src::linkhash::impl::Drop::Data<T>` |
| all of a trait | `src::linkhash::Pixel` |

Everything else must stay as it is, except comments, whitespace, new `tests/*.rs`
files, which don't run here, and imports. A new import can't use `*` or `{self}`,
and may only bind names that don't occur in the old file or that belong to a listed
item that it replaces. An import can go once nothing uses it. Add a new `use` line
instead of extending one. The checker ignores `target/` and `Cargo.lock`.

Anything named in the public C headers (`HEADERS` in `projects/*/run.py`) or used by
the C test programs keeps its type, value, ABI and `#[no_mangle]`. Only function
bodies, parameter names and safety may change. For example, json-c's `struct
array_list` is public, so its fields stay. A struct that these headers declare but
don't define is private. The check compares words, so a private type or constant
with the name of a public parameter can't change either.

Other functions can lose `#[no_mangle]` and change their signature. Other files
declare the same C types and functions again. A changed type must change in all of
them, and nothing may still declare a function that lost `#[no_mangle]` or changed
its signature, or a changed static.

Unsupported are new or deleted files, modules, macros, conditional compilation,
`todo!`, `unimplemented!`, and attributes other than `#[no_mangle]`, `#[cold]`,
`#[inline]` with its variants, and `derive` and `repr` on types.

### Results

The command removes any old `check.json` first, even if tracked. It checks a
private copy, then writes the result and the accepted commit (`head`) to
`check.json`. Commit only accepted edits before the next check.

| Exit | Result | Meaning |
| --- | --- | --- |
| 0 | `pass` | All comparisons matched and all changed code had coverage. |
| 1 | `fail` | A check or setup failed. See `kind`, `detail` and, when known, `test`. |
| 2 | `untested` | Comparisons matched. `untested` lists version, file and 1-based line. |

| `kind` | Meaning |
| --- | --- |
| `scope` | The edit changes something that isn't listed, public or unsupported. |
| `stub` | An edited function contains `todo!` or `unimplemented!`. |
| `compiler` | Compiling or linking failed. |
| `output`, `panic`, `timeout` | Output or exit status differs from C, Rust panicked, or a program hung. |
| `sanitizer` | A memory error or leak. If `detail` starts with `C reference`, it is in C and the input has to be excluded. |
| `inputs`, `coverage`, `setup` | The check itself couldn't run. |

After `untested`, add an input or a C test program that runs the listed lines, such as
`projects/json-c/put_idx.c`, or make a smaller change. There is no way yet to accept
lines that no input can reach, such as a branch that the C never takes.

Exit status 3 means wrong usage or an internal error. There is no verdict then.

### What is checked

- Five C runs must agree, and a sixth with ASan, UBSan and leak detection must
  match and report nothing. `work/check/` caches test programs and output digests
  by source, build settings, tool versions, harness, fixtures and input bytes.
  Separate checks can share this cache. A stream mismatch replays that C input.
- Optimized Rust with ASan and leak detection, and Rust with branch coverage and
  debug assertions, must match C. Removed lines use instrumented HEAD.
  Replacements check both sides. The first failure stops the remaining runs.
- Every changed line needs a code region, all its regions executed and both outcomes
  of every recorded branch. Profiles from all callers are merged, except inputs
  listed with reasons in `exclude`. In Expat, `dtdCopy` counts and the lines reached
  in `copyEntityTable` can vary slightly between runs.
- The same holds for unchanged lines that use a changed item, in HEAD for the old
  version and in the edit for the new one. `rustc` finds them: lines that name the
  item, and for a type also those that create, move, drop or cast a value of it. If
  a constant, static or type uses the item, its users count too. A changed item
  without users needs no test.
- Comments, imports, indentation and lines with only brackets don't count as
  changes. A line also counts as changed if it is now inside another kind of branch
  or loop. The `if`s around a changed line need both outcomes too, because moved
  code no longer runs when the `if` isn't taken. If it moved between `match` arms,
  all arms must have run.
- Each type that a generic function is used with is judged alone. A branch on the
  type itself never has both outcomes, so put such code in a trait.

This can't prove equivalence. A `pass` can still hide:

- a wrong result that no input shows, such as a changed boundary in a comparison
- a path that no test takes and whose own lines didn't change, but which now gets
  another value or type from a changed line or local constant, or skips code that
  moved behind a `return` or `break`
- code that moved into a `for` loop or closure that a test always runs
- a new pattern in a `match` arm or `matches!` that is on one line with another
- reads of uninitialized memory, data races, and undefined behavior in Rust that
  ASan doesn't report, such as aliasing. On macOS this includes reads past the end
  of a Rust static.

Run the small local tests with `uv run --offline pytest`.
