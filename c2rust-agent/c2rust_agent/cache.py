"""Immutable C test objects and expected outputs for the regular project suite."""

import fcntl
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

from .build import CLANG, HERE, WORK, link, sdk, source
from .compare import Failure, compare, included


def cache_key(project, src):
    # Includes driver/trace, project flags, exclusions, inline seeds, upstream
    # fixtures and test code. Hash the archives themselves, not zip metadata.
    extra = [source(*s, offline=True) for s in getattr(project, "EXTRA_SOURCES", ())]
    files = [
        path
        for root in (src, project.PROJECT, HERE / "sdk", *extra)
        for path in root.rglob("*")
        if not {".git", "__pycache__"}.intersection(path.relative_to(root).parts)
        and path.is_file()
    ]
    files.extend(
        HERE / name
        for name in ("fuzz.c", "build.py", "compare.py", "cache.py", "__main__.py")
    )
    files.extend(getattr(project, "ARCHIVES", ()))
    if sys.platform == "darwin":
        files.append(Path(sdk()) / "SDKSettings.json")
    build_system = getattr(project, "BUILD_SYSTEM", "cmake")
    versions = [
        subprocess.check_output([cmd, "--version"], text=True, timeout=10)
        for cmd in ("cc", "c++", CLANG, CLANG + "++", build_system, "ninja")
    ]
    keys = (
        "CC CXX CLANG_PATH CFLAGS CXXFLAGS CPPFLAGS LDFLAGS SDKROOT DEVELOPER_DIR "
        "MACOSX_DEPLOYMENT_TARGET LANG TZ CPATH C_INCLUDE_PATH CPLUS_INCLUDE_PATH "
        "LIBRARY_PATH"
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if k in keys.split() or k.startswith(("CMAKE_", "LC_", "DYLD_", "LD_"))
    }
    inputs = [versions, platform.platform(), sys.version, env]
    h = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode())
    for path in sorted(files):
        h.update(os.fsencode(path) + b"\0")
        with path.open("rb") as f:
            h.update(hashlib.file_digest(f, "sha256").digest())
    return h.hexdigest()


async def reference(project, src, args, work):
    build = WORK / "check" / args.project / cache_key(project, src)
    build.mkdir(parents=True, exist_ok=True)
    manifest = build / "results.json"
    output = build / "build"
    c = output / "c"
    # Lock only a cold build and publish after all five runs agree.
    with (build / ".lock").open("a") as lock:
        if not manifest.exists():
            fcntl.flock(lock, fcntl.LOCK_EX)
        if manifest.exists():
            programs, instrumented, expected = json.loads(manifest.read_text())
        else:
            if output.exists():
                shutil.rmtree(output)
            output.mkdir()
            _, library, programs = project.prepare(src, output, args)
            await link(c, library, programs)
            expected = None
        cases, execute = project.cases(src, work, programs, args)
        cases = included(cases, project.PROJECT / "exclude")
        if expected is None:
            _, expected = await compare(c, cases, execute)
            san = output / "sanitized"
            san.mkdir()
            _, library, instrumented = project.prepare(src, san, args, sanitize=True)
            if instrumented.keys() != programs.keys():
                raise Failure("inputs", "different programs in sanitized build")
            await link(san / "bin", library, instrumented, sanitize=True)
            try:
                await compare(san / "bin", cases, execute, (c, expected), sanitize=True)
            except Failure as e:
                raise Failure(e.kind, f"C reference: {e}", e.test) from e
            tmp = manifest.with_suffix(".tmp")
            tmp.write_text(json.dumps([programs, instrumented, expected], default=str))
            tmp.replace(manifest)
    return programs, instrumented, cases, execute, (c, expected)
