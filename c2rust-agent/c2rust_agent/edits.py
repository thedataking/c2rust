"""Find changed lines in listed free functions and reject unrelated edits."""

import re
import shutil
import subprocess
from difflib import SequenceMatcher
from itertools import zip_longest
from pathlib import Path

import tree_sitter_rust
from tree_sitter import Language, Parser, Query, QueryCursor

from .compare import Failure

RUST = Language(tree_sitter_rust.language())
IGNORED = {".git", "target", "Cargo.lock", "check.json"}
DETAILS = Query(
    RUST,
    """
    [(line_comment) (block_comment) (use_declaration)] @ignored
    (attribute (identifier) @attr)
    ((identifier) @macro . "!")
    (macro_invocation macro: (_) @macro)
    (ERROR) @error
""",
)


def snapshot(crate, work):
    if work.is_relative_to(crate) or not (crate / ".git").exists():
        raise Failure("setup", "--rust must be the root of a separate Git repository")
    head, current = work / "accepted", work / "current"
    shutil.copytree(
        crate, current, ignore=lambda path, _: IGNORED if Path(path) == crate else set()
    )
    git = ["git", "-c", "advice.detachedHead=false"]
    subprocess.run(
        [*git, "clone", "-q", "--shared", crate, head], check=True, timeout=15
    )
    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=head, text=True, timeout=10
    )
    return head, current, commit.strip()


def signature(fn):
    # Ignore safety and bindings, including mutability and variadic argument names.
    modifiers = [
        c.text
        for m in fn.children
        if m.type == "function_modifiers"
        for c in m.children
        if c.type != "unsafe"
    ]
    types = [
        t.text if (t := p.child_by_field_name("type")) else p.type
        for p in fn.child_by_field_name("parameters").named_children
        if not p.is_extra
    ]
    result = fn.child_by_field_name("return_type")
    return modifiers, types, result and result.text


def split(path, text, items):
    prefix = (
        "" if path == Path("lib.rs") else "::".join(path.with_suffix("").parts) + "::"
    )
    listed, rest, attrs = {}, [], []
    for node in Parser(RUST).parse(text).root_node.children:
        if node.type in ("line_comment", "block_comment"):
            continue
        if node.type == "attribute_item":
            attrs.append(node.text)
            continue
        ident = node.child_by_field_name("name")
        name = prefix + ident.text.decode() if ident and ident.text else None
        if node.type == "function_item" and name in items:
            attributes = b"".join(attrs)
            if name in listed or re.search(rb"\btest\b", attributes):
                raise Failure("scope", f"ambiguous item or test {name}")
            listed[name] = node
            if re.search(rb"\bno_mangle\b", attributes):
                rest.append((name, signature(node)))
            rest.extend((name, a) for a in attrs if a != b"#[inline]")
        elif node.type != "use_declaration":
            first_line = (node.text or b"").split(b"\n")[0].decode()
            rest.append((first_line, attrs, node.text))
        attrs = []
    return listed, rest + [(a.decode(),) for a in attrs]


def changed(node, lines, start, end):
    if start == end:
        return
    # Repeated lines can make several placements of a hunk equally valid.
    size = end - start
    while start and lines[start - 1] == lines[start - 1 + size]:
        start -= 1
    while end < len(lines) and lines[end] == lines[end - size]:
        end += 1
    # Brackets often have no coverage of their own. If nothing else changed,
    # they count, because moving one can disable the code next to it.
    hunk = [i for i in range(start, end) if lines[i].strip()]
    for i in [i for i in hunk if lines[i].strip(b" \t\r[]{}();,")] or hunk:
        yield node.start_point.row + i + 1


def code(fn, name):
    if not fn:
        return []
    details = QueryCursor(DETAILS).captures(fn)
    # The grammar flags the < after a generated cast in some <= comparisons.
    if any(e.text != b"<" for e in details.get("error", [])):
        raise Failure("scope", f"cannot parse function {name}")
    for attr in details.get("attr", []):
        if (attr.text or b"").removeprefix(b"r#") in (b"cfg", b"cfg_attr"):
            raise Failure("scope", f"conditional compilation in {name}")
    for m in details.get("macro", []):
        macro = (m.text or b"").split(b"::")[-1].removeprefix(b"r#")
        if macro == b"cfg":
            raise Failure("scope", f"cfg! in {name}")
        if macro in (b"todo", b"unimplemented"):
            raise Failure("stub", name)
    text = bytearray(fn.text)
    for c in details.get("ignored", []):
        text[c.start_byte - fn.start_byte : c.end_byte - fn.start_byte] = re.sub(
            rb"[^\n]", b" ", c.text or b""
        )
    return bytes(text).split(b"\n")


def edits(head, current, items):
    old, new = set(), set()
    before, after = (
        {
            p.relative_to(root)
            for p in root.rglob("*")
            if p.is_file() and p.relative_to(root).parts[0] not in IGNORED
        }
        for root in (head, current)
    )
    for path in sorted(before | after):
        if path not in before and path.parts[0] == "tests" and path.suffix == ".rs":
            continue
        if path not in before or path not in after:
            raise Failure("scope", f"new or deleted file {path}")
        a, b = (head / path).read_bytes(), (current / path).read_bytes()
        if a == b:
            continue
        if path != Path("lib.rs") and not (
            path.parts[0] == "src" and path.suffix == ".rs"
        ):
            raise Failure("scope", f"changed file {path}")
        left, rest = split(path, a, items)
        right, other = split(path, b, items)
        if rest != other:
            x, y = next(p for p in zip_longest(rest, other) if p[0] != p[1])
            item = x if x and x not in other else y
            raise Failure(
                "scope", f"{path}: not listed, or part of the C interface: {item[0]}"
            )
        for name in left.keys() | right.keys():
            x, y = left.get(name), right.get(name)
            if x and y and x.text == y.text:
                continue
            before_lines, after_lines = code(x, name), code(y, name)
            for tag, i, j, k, n in SequenceMatcher(
                None, before_lines, after_lines, autojunk=False
            ).get_opcodes():
                if tag != "equal":
                    old.update((path, line) for line in changed(x, before_lines, i, j))
                    new.update((path, line) for line in changed(y, after_lines, k, n))
    return old, new
