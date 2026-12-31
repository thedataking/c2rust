"""Ask rustc where a crate uses changed items.

In a scratch copy the changed items become #[deprecated], and rustc reports
their uses. It sees through imports, patterns and macros, but can't report code
that handles a value without naming its type, such as a drop or the cast before
a free. Those lines come from the types in the MIR.
"""

import json
import re
import shutil
from pathlib import Path

import tree_sitter_rust
from tree_sitter import Language, Parser, Query, QueryCursor

from .build import ROOT, rustc_args
from .compare import Failure, run

RUST = Language(tree_sitter_rust.language())
TYPES = ("struct_item", "enum_item", "union_item", "type_item")
ITEMS = (*TYPES, "const_item", "static_item", "function_item")
DECLARATIONS = (*ITEMS, "function_signature_item", "field_declaration")
QUERY = Query(RUST, "[" + " ".join(f"({kind})" for kind in DECLARATIONS) + "] @found")
INDIRECT = {"pointer_type", "reference_type", "function_type"}
# In MIR, a type behind a pointer or the type of a field that is looked into.
INDIRECT_TYPE = re.compile(
    r"(?:(?:\*const|\*mut|&(?:'\w+ )?(?:mut)?) ?)+[\w:]+|: [\w:]+\)"
    r"|null(?:_mut)?::<[\w:]+>"
)
LOCAL = re.compile(r"\s*let (?:mut )?(_\d+): (.*); +//")
SPAN = re.compile(r"// .*scope \d+ at (.+?):(\d+):(\d+): ")


def parse(crate):
    paths = [Path("lib.rs"), *(p.relative_to(crate) for p in crate.glob("src/**/*.rs"))]
    return {p: Parser(RUST).parse((crate / p).read_bytes()).root_node for p in paths}


def declarations(root):
    found = QueryCursor(QUERY).captures(root).get("found", [])
    return sorted(found, key=lambda node: node.start_byte)


def label(node):
    """`name`, `Type::name` in an impl or `Type.field`. None in a trait's impl."""
    name, outer = node.child_by_field_name("name"), node.parent.parent
    if not name:
        return None
    name = name.text.decode()
    if node.type == "field_declaration":
        return f"{label(outer)}.{name}" if outer.type == "struct_item" else None
    if outer and outer.type == "impl_item":
        trait = outer.child_by_field_name("trait")
        return None if trait else f"{type_name(outer)}::{name}"
    return name


def type_name(impl):
    return impl.child_by_field_name("type").text.decode().split("<")[0]


def mark(root, marks):
    """Add the attributes. Returns the new text and the names of marked types."""
    text, types = bytearray(root.text), set()
    names = {m.split(".")[0] for m in marks}
    for node in reversed(declarations(root)):
        name = label(node)
        if name not in names | marks:
            continue
        # The fields of a struct inherit this. The note tells them from marked ones.
        inner = node.type in ("struct_item", "type_item") and name not in marks
        note = b'(note = "name")' if inner else b""
        text[node.start_byte : node.start_byte] = b"#[deprecated" + note + b"] "
        if node.type in TYPES:
            types.add(name)
    return text, types


def owner(root, line, column):
    """The declaration around a use, and the kinds of nodes in between."""
    point = (line - 1, column - 1)
    node, between = root.descendant_for_point_range(point, point), set()
    while node and (
        node.type not in DECLARATIONS
        or (node.type == "field_declaration" and not label(node))
    ):
        null = node.type == "generic_function" and b"ptr::null" in node.text
        between.add("pointer_type" if null else node.type)
        node = node.parent
    return node, between


async def rustc(crate, *flags):
    cmd = ["rustc", *rustc_args(crate / "lib.rs"), *flags, "-o", crate / "out"]
    return await run(*cmd, kind="compiler", cwd=ROOT)


async def named(crate):
    """Every use of a deprecated item, and whether that is a type with fields."""
    flags = ["--emit=metadata", "--force-warn=deprecated", "--error-format=json"]
    _, err = await rustc(crate, *flags)
    for line in err.splitlines():
        warning = json.loads(line)
        kind = re.match(r"use of deprecated (\w+)", warning["message"])
        inner = warning["message"].endswith(": name")
        if not kind or (inner and kind[1] == "field"):
            continue
        span = warning["spans"][0]
        while span["expansion"]:
            span = span["expansion"]["span"]
        path = Path(span["file_name"]).relative_to(crate)
        fields = inner or kind[1] in ("struct", "union", "enum")
        yield path, span["line_start"], span["column_start"], fields


async def handled(crate, types):
    """Where a value of a type is created, moved or copied, a pointer to one is
    cast, or a trait of the type is used."""
    await rustc(crate, "--emit=mir", "-Zmir-opt-level=0", "-Zmir-include-spans=yes")
    names = re.compile(rf"\b(?:{'|'.join(types)})\b")
    for body in (crate / "out").read_text().split("\n}\n"):
        pointers = set()
        for line in body.split("\n") if names.search(body) else ():
            found = names.search(INDIRECT_TYPE.sub("", line))
            if (local := LOCAL.match(line)) and names.search(local[2]):
                pointers.add(local[1])
            elif re.search("PtrToPtr|::cast::<|transmute", line):
                found = found or pointers.intersection(re.findall(r"_\d+", line))
            if found and (at := SPAN.search(line)) and at[1].startswith(f"{crate}/"):
                yield Path(at[1]).relative_to(crate), int(at[2]), int(at[3])


async def uses(crate, marks, public, scratch):
    """Lines of functions that use a marked item, or an item that contains one.

    A mark is a file and a label. `Type.` stands for a struct without its fields."""
    lines, marks, done, types = set(), set(marks), set(), set()
    if not marks:
        return lines
    shutil.copytree(crate, scratch)
    original = parse(crate)
    while marks != done:
        done = set(marks)
        for path, root in original.items():
            text, found = mark(root, {name for file, name in marks if file == path})
            module = path.parent.name if path.name == "mod.rs" else path.stem
            prefix = "" if module == "lib" else rf"{module}::(?:\w+::)*"
            types.update(prefix + name for name in found)
            (scratch / path).write_bytes(text)
        roots = parse(scratch)
        async for path, line, column, fields in named(scratch):
            node, between = owner(roots[path], line, column)
            # Skip imports and the first line of an impl. A pointer to a changed
            # struct is still a pointer, and what happens to it is found below.
            if not node or (fields and between & INDIRECT):
                continue
            if node.type == "function_item":
                lines.add((path, line))
                if "block" in between:
                    continue
            if name := label(node):
                if name.split(".")[0] in public:
                    raise Failure("scope", f"changes {name} in the C interface")
                if fields and node.type in ("field_declaration", "type_item"):
                    name = name.split(".")[0] + "."
                marks.add((path, name))
    if types:
        for path, root in original.items():
            (scratch / path).write_bytes(root.text)
        async for path, line, column in handled(scratch, types):
            node, _ = owner(original[path], line, column)
            if node and node.type == "function_item":
                lines.add((path, line))
    return lines
