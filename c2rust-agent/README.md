# Compare transpiled libraries with C

Each command builds the C library and its untouched translation, then links
the same test and fuzz objects against both. On macOS use Xcode, LLVM 23,
CMake 3.24+, Ninja, Git 2.49+, uv and the repository Rust toolchain. Install
ShellCheck for json-c's shell lint test. Start at the repository root.

```sh
llvm="$(brew --prefix llvm)"
export LLVM_CONFIG_PATH="$llvm/bin/llvm-config" LIBCLANG_PATH="$llvm/lib"
export CLANG_PATH="$llvm/bin/clang" SDKROOT="$(xcrun --show-sdk-path)"
export BINDGEN_EXTRA_CLANG_ARGS="-nostdinc++ -isystem $llvm/include/c++/v1 -isysroot $SDKROOT"
cargo build --locked --release -p c2rust -p c2rust-refactor -p c2rust-bitfields
cd c2rust-agent
uv run projects/json-c/run.py
uv run projects/libexpat/run.py
```

Add `--refactored` to run both refactoring passes. To check your own edits,
copy a generated crate first. A normal run regenerates it.

```sh
cp -R work/compare/json-c/untouched work/edited
# Edit work/edited/src/*.rs
uv run projects/json-c/run.py --rust work/edited
```

One input is a fixture invocation, a fuzz target and seed, or a whole Expat
suite (`runtests` or `test_xmlwf.py`). Expat takes the first 512 sorted files
per archive plus regressions. Use `--all` for both complete archives or
`--internal` for the separate XML_TESTING suite alone.

Equal means five C runs and one Rust run returned the expected status and
matched on stdout and stderr, including the fuzz traces. Each excluded input
needs a name and reason on one line of the project's `exclude`. Differences,
unstable output, timeouts and empty comparisons fail the command.

The scripts reuse clean clones in `work/src/` (json-c `c378624`, libexpat
`fcdb953`) and `work/downloads/expat-{parse,parsebuffer}/public.zip`, fetching
missing files. The archives are unpinned, so a new download can change the inputs.
Builds and logs are under `work/compare/`. Only one run can use each build at a time.
