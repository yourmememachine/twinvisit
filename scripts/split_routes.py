#!/usr/bin/env python3
"""Move route handlers out of app/main.py into app/routes_<name>.py.

Usage: split_routes.py NAME URL_PREFIX [URL_PREFIX ...]
Names still defined in main are reached as core.<name>, looked up at
call time. Request models used only by the moved routes move too.
"""
import ast
import sys
from pathlib import Path


def main(name, *prefixes):
    path = Path("app/main.py")
    source = path.read_text()
    lines = source.split("\n")
    tree = ast.parse(source)

    def route(node):
        for d in getattr(node, "decorator_list", []):
            if (isinstance(d, ast.Call) and getattr(d.func, "value", None)
                    and getattr(d.func.value, "id", "") == "app" and d.args
                    and isinstance(d.args[0], ast.Constant)
                    and d.args[0].value.startswith(prefixes)):
                return True
        return False

    moved = [n for n in tree.body if route(n)]
    if not moved:
        raise SystemExit("no routes match")

    def names(node):
        return {x.id for x in ast.walk(node) if isinstance(x, ast.Name)}
    used = set().union(*map(names, moved))
    rest = [n for n in tree.body if n not in moved]
    for node in list(rest):
        if (isinstance(node, ast.ClassDef) and node.name in used and not any(
                node.name in names(o) for o in rest if o is not node)):
            moved.append(node)
            rest.remove(node)
    used = set().union(*map(names, moved))  # now including moved models
    moved.sort(key=lambda n: (not isinstance(n, ast.ClassDef), n.lineno))
    defined, imports = set(), []
    for node in rest:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.append(node)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            for t in getattr(node, "targets", [getattr(node, "target", None)]):
                defined |= names(t)

    def block(node):
        first = min([node.lineno] + [d.lineno for d in node.decorator_list])
        return first - 1, node.end_lineno

    chunks = []
    for node in moved:
        a, b = block(node)
        text = [l.encode() for l in lines[a:b]]
        edits = [(x.lineno - 1 - a, x.col_offset, x.id) for x in ast.walk(node)
                 if isinstance(x, ast.Name) and x.id in defined]
        for row, col, ident in sorted(edits, reverse=True):
            text[row] = text[row][:col] + b"core." + text[row][col:]
        chunk = "\n".join(l.decode() for l in text)
        # one clock for the whole app: main's, which tests can pin
        chunk = chunk.replace("datetime.now(", "core.datetime.now(")
        chunks.append(chunk.replace("@app.", "@router."))
    head = []
    for node in imports:
        seg = ast.get_source_segment(source, node)
        bound = {(a.asname or a.name).split(".")[0] for a in node.names}
        if bound & used and getattr(node, "module", "") != "__future__":
            head.append(seg)
    body = "\n\n\n".join(chunks)
    body = "\n".join(("    " + l) if l.strip() else "" for l in body.split("\n"))
    Path(f"app/routes_{name}.py").write_text(
        f'"""{name} routes, moved out of main.py."""\n' + "\n".join(head)
        + "\nfrom fastapi import APIRouter\n\n\ndef build(core) -> APIRouter:\n"
        + "    router = APIRouter()\n\n" + body + "\n\n    return router\n")
    for node in sorted(moved, key=lambda n: -n.lineno):
        a, b = block(node)
        del lines[a:b]
    out = "\n".join(lines)
    marker = "# ---------- frontend ----------"
    out = out.replace(marker, f"from . import routes_{name}  # noqa: E402\n"
                      f"app.include_router(routes_{name}.build(sys.modules[__name__]))\n\n\n" + marker, 1)
    if "\nimport sys\n" not in out:
        out = out.replace("\nimport os\n", "\nimport os\nimport sys\n", 1)
    path.write_text(out)
    print(f"moved {len(moved)} definitions to app/routes_{name}.py")


if __name__ == "__main__":
    main(*sys.argv[1:])
