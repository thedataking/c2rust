"""Find changed lines and items, and reject edits outside the listed items."""

import re
import shutil
import subprocess
from collections import namedtuple
from difflib import SequenceMatcher
from itertools import zip_longest
from pathlib import Path

from tree_sitter import Parser, Query, QueryCursor

from .compare import Failure
from .uses import ITEMS, RUST, TYPES, declarations, label, parse, type_name

IN_TRAITS = ("function_signature_item", "associated_type")
IGNORED = {".git", "target", "Cargo.lock", "check.json"}
HINT = rb"#\[(inline(\((always|never)\))?|cold)\]"
DETAILS = Query(
    RUST,
    """
    [(line_comment) (block_comment)] @ignored
    (use_declaration) @import
    (attribute (identifier) @attr)
    ((identifier) @macro . "!")
    (macro_invocation macro: (_) @macro)
    [(ERROR) (macro_definition)] @error
""",
)
BRANCHES = {
    "if_expression",
    "while_expression",
    "for_expression",
    "loop_expression",
    "match_expression",
    "match_arm",
    "closure_expression",
}
Line = namedtuple("Line", "row text kinds firsts")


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


def signature(node):
    """The type of a static, or what the callers of a function rely on."""
    if node.type != "function_item":
        return node.child_by_field_name("type").text
    # Ignore safety and bindings, including mutability and variadic argument names.
    modifiers = b" ".join(c.text for c in node.children if "modifiers" in c.type)
    parameters = [
        (p.child_by_field_name("type") or p).text
        for p in node.child_by_field_name("parameters").named_children
        if not p.is_extra and p.type != "variadic_parameter"
    ]
    rest = [node.child_by_field_name(f) for f in ("type_parameters", "return_type")]
    variadic = b"..." in node.child_by_field_name("parameters").text
    modifiers = modifiers.replace(b"unsafe", b"").split()
    return modifiers, parameters, variadic, [r and r.text for r in rest]


def nodes(root):
    attrs = []
    for node in root.named_children:
        if node.type in ("line_comment", "block_comment"):
            continue
        if node.type == "attribute_item":
            attrs.append(node.text)
            continue
        yield node, tuple(attrs)
        attrs = []
    if attrs:
        raise Failure("scope", "attribute without item")


def item_name(node):
    """The end of an item's path: `name`, `impl::Type` or `impl::Trait::Type`."""
    if node.type == "impl_item":
        found = map(node.child_by_field_name, ("trait", "type"))
        return "::".join(["impl", *(n.text.decode() for n in found if n)])
    name = node.child_by_field_name("name")
    return name.text.decode() if name else ""


def split(path, text, items, public, original=None):
    """The listed items by path, and all the code that has to stay the same."""
    listed, rest = {}, []

    def visit(root, prefix, inside=False):
        for node, attrs in nodes(root):
            body = node.child_by_field_name("body")
            if not attrs and node.text.startswith(b'extern "C" {'):
                visit(body, prefix + "extern::")
                continue
            imported = original and node.type == "use_declaration" and not attrs
            if imported and fresh(node.text, original, replaced):
                continue
            impl = node.type in ("impl_item", "trait_item")
            name = prefix + item_name(node)
            function = node.type in ("function_item", "function_signature_item")
            # Methods and impl blocks can share a name with something public.
            exported = not impl and not (inside and function) and label(node) in public
            if node.type == "function_item" and b"#[no_mangle]" not in attrs:
                exported = False
            why = None
            if not inside and name not in items:
                why = "not listed"
            elif not (impl or node.type in (*ITEMS, *IN_TRAITS)):
                why = "unsupported"
            elif exported and not function:
                why = "part of the C interface"
            if why:
                first = node.text.split(b"\n")[0].decode()
                rest.append((f"{why}: {first}", attrs, node.text))
                continue
            if name in listed or re.search(
                rb"\b(test|cfg|cfg_attr)\b", b"".join(attrs)
            ):
                raise Failure(
                    "scope", f"ambiguous item, test or conditional item {name}"
                )
            for a in attrs:
                on_type = node.type in TYPES and a.startswith(
                    (b"#[derive(", b"#[repr(")
                )
                if a != b"#[no_mangle]" and not on_type and not re.fullmatch(HINT, a):
                    rest.append((f"unsupported attribute: {name}", a))
            if impl:
                # A changed first line replaces all methods.
                first = node.text.split(b"{")[0].decode().strip()
                visit(body, f"{prefix}{first}::", inside=True)
                continue
            listed[name] = node, attrs
            if exported and node.type == "function_item":
                why = f"part of the C interface: {name}"
                rest.append((why, b"#[no_mangle]" in attrs, signature(node)))

    parts = () if path == Path("lib.rs") else path.with_suffix("").parts
    prefix = "".join(p + "::" for p in parts)
    # An import can take the place of a listed item.
    replaced = {i.split("::")[-1].encode() for i in items if i.startswith(prefix)}
    visit(Parser(RUST).parse(text).root_node, prefix)
    return listed, rest


def fresh(use, original, replaced=()):
    """Whether an import only binds names that the file didn't contain before."""
    names = set(re.findall(rb"(\w+)\s*(?=[,;}])", use)).difference(replaced)
    return not re.search(rb"[*/]|\bself\s*[,}]", use) and not any(
        re.search(rb"\b" + name + rb"\b", original) for name in names
    )


def code(node, name, original):
    """The lines of an item with more than brackets, comments and new imports."""
    if not node:
        return []
    details = QueryCursor(DETAILS).captures(node)
    # The grammar flags the < after a generated cast in some <= comparisons.
    if any(e.text != b"<" for e in details.get("error", [])):
        raise Failure("scope", f"unsupported syntax in {name}")
    for attr in details.get("attr", []):
        if (attr.text or b"").removeprefix(b"r#") in (b"cfg", b"cfg_attr", b"test"):
            raise Failure("scope", f"conditional compilation in {name}")
    for m in details.get("macro", []):
        macro = (m.text or b"").split(b"::")[-1].removeprefix(b"r#")
        if macro == b"cfg":
            raise Failure("scope", f"cfg! in {name}")
        if macro in (b"todo", b"unimplemented"):
            raise Failure("stub", name)
    imports = [i for i in details.get("import", []) if i.text not in original]
    if not all(fresh(i.text, original) for i in imports):
        raise Failure("scope", f"unsupported import in {name}")
    text = bytearray(node.text)
    for c in details.get("ignored", []) + imports:
        text[c.start_byte - node.start_byte : c.end_byte - node.start_byte] = re.sub(
            rb"[^\n]", b" ", c.text or b""
        )
    around, top = branches(node), node.start_point.row
    return [
        Line(top + i, line.strip(), *around.get(top + i, ((), {})))
        for i, line in enumerate(bytes(text).split(b"\n"))
        if line.strip(b" \t\r[]{}();,")
    ]


def branches(item):
    """By row, the kinds of branches and loops around it, and the rows of their
    first lines by text."""
    found = {}
    stack: list[tuple] = [(item, (), {})]
    while stack:
        node, kinds, firsts = stack.pop()
        parent, kind = node.parent, None
        if node == parent.child_by_field_name("alternative"):
            kind = "else"
        elif node.type == "block" and node.child(0).type == "label":
            kind = "label"
        elif node.type in ("block", "match_block") and parent.type in BRANCHES:
            # A `for` in place of a `while` doesn't change the lines inside.
            kind = re.sub("for|while", "loop", parent.type)
        if kind:
            # For an `else` the first line is the one with the `if`.
            body = parent.child_by_field_name("consequence") or node
            first = parent.text[: body.start_byte - parent.start_byte].rstrip()
            start = parent.start_point.row
            rows = range(start, start + first.count(b"\n") + 1)
            if kind == "match_arm":
                arms = parent.parent.named_children
                rows = [arm.start_point.row for arm in arms if arm.type == kind]
            kinds, firsts = (*kinds, kind), {**firsts, (kind, first): rows}
            for row in range(node.start_point.row + 1, node.end_point.row):
                found[row] = kinds, firsts
        stack.extend((child, kinds, firsts) for child in node.children)
    return found


def changed_lines(old, new):
    """1-based numbers of the lines that differ, or that are in other branches."""
    keys = [[(line.text, line.kinds) for line in lines] for lines in (old, new)]
    removed, added = [], []
    for tag, i, j, k, n in SequenceMatcher(None, *keys, autojunk=False).get_opcodes():
        if tag != "equal":
            removed += old[i:j]
            added += new[k:n]
    rows = [{line.row for line in lines} for lines in (removed, added)]
    for side, lines, others in (rows[0], removed, added), (rows[1], added, removed):
        elsewhere = {first for line in others for first in line.firsts}
        for line in lines:
            for first, around in line.firsts.items():
                # The `if`s around a changed line decide whether it runs. Loops and
                # other arms of a `match` only matter if code moved in or out.
                moved = others and first not in elsewhere
                if moved or first[0] in ("if_expression", "else"):
                    side.update(around)
    return [{row + 1 for row in side} for side in rows]


def fields(node):
    body = node.child_by_field_name("body")
    if node.type != "struct_item" or not body or body.type != "field_declaration_list":
        return {}
    found = (f for f in body.named_children if f.type == "field_declaration")
    return {label(f): f.child_by_field_name("type").text for f in found}


def marks(node, other):
    """What uses.py has to look for in the version of the crate that has `node`."""
    name = label(node)
    function = node.type == "function_item"
    if not name:
        # Adding or removing a trait can affect every value of the type.
        target = type_name(node.parent.parent)
        return set() if function and other else {target + "."}
    if function and other and signature(node) == signature(other):
        return set()
    if mine := fields(node):
        theirs = fields(other) if other else {}
        return {name + "."} | {f for f, t in mine.items() if theirs.get(f) != t}
    return {name}


def edits(head, current, items, public):
    """Changed lines and marks in HEAD, then in the current version."""
    removed, added = (set(), set()), (set(), set())
    replaced, linked = set(), set()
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
        left, rest = split(path, a, set(items), public, original=b)
        right, other = split(path, b, set(items), public, original=a)
        if rest != other:
            x, y = next(p for p in zip_longest(rest, other) if p[0] != p[1])
            item = x if x and x not in other else y
            raise Failure("scope", f"{path}: {item[0]}")
        for name in left.keys() | right.keys():
            x, ax = left.get(name, (None, ()))
            y, ay = right.get(name, (None, ()))
            old, new = code(x, name, a), code(y, name, a)
            if x and y and ax == ay:
                texts = [[line.text for line in lines] for lines in (old, new)]
                if x.text == y.text or (x.type in TYPES and texts[0] == texts[1]):
                    continue
            if b"#[no_mangle]" in ay and b"#[no_mangle]" not in ax:
                raise Failure("scope", f"new #[no_mangle] on {name}")
            if not y and label(x) and unused(head, before, x, ax):
                continue
            if (x or y).type == "function_item":
                gone, came = changed_lines(old, new)
                removed[0].update((path, line) for line in gone)
                added[0].update((path, line) for line in came)
            if x:
                removed[1].update((path, m) for m in marks(x, y))
            if y:
                added[1].update((path, m) for m in marks(y, x))
            if x and y and x.type in TYPES:
                replaced.add((x.text, ax))
            static = x and x.type == "static_item"
            function = x and x.type == "function_item"
            hidden = b"#[no_mangle]" in ax and b"#[no_mangle]" not in ay
            if static or (
                function and (not y or hidden or signature(x) != signature(y))
            ):
                linked.add(label(x))
    if replaced or linked:
        check_copies(current, replaced, linked)
    return removed, added


def unused(crate, paths, node, attrs):
    """Whether a function can go because its name occurs nowhere else."""
    word = re.compile(rb"\b" + node.child_by_field_name("name").text + rb"\b")
    files = [(crate / p).read_bytes() for p in paths if p.suffix == ".rs"]
    everywhere = sum(len(word.findall(text)) for text in files)
    return b"#[no_mangle]" not in attrs and everywhere == len(word.findall(node.text))


def check_copies(crate, replaced, linked):
    """rustc doesn't notice when files disagree about a C type or function."""
    for path, root in parse(crate).items():
        for node, attrs in nodes(root):
            if (node.text, attrs) in replaced:
                raise Failure("scope", f"{path} has the old version of {label(node)}")
        for node in declarations(root):
            outer = node.parent.parent
            if outer and outer.type == "foreign_mod_item" and label(node) in linked:
                raise Failure("scope", f"{path} still declares {label(node)}")
