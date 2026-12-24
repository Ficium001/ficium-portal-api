"""No database call may run on the event loop.

The API is one process with one event loop. SQLAlchemy sessions here are synchronous, so a
query made inside an `async def` stops every other request of every bank until it returns.
FastAPI runs a plain `def` endpoint or dependency in a worker thread, where waiting is
harmless, so the rule is simple: code that touches the database is `def`. Async code that
needs it hands it over (`await run_in_threadpool(f, ...)`, `asyncio.to_thread(f, ...)`), and a
`def` endpoint that needs an async helper uses `from_thread.run(helper, ...)`.

This reads the source: an async function that calls the database, or any function that
(however deep) calls the database, fails here with its name.
"""
from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"
# What touching the database looks like in this code base.
SESSION_CALLS = {"execute", "commit", "rollback", "scalars"}
OPENS = {"service_session", "tenant_session", "connector_session", "_svc"}
# These only name the session; _held() opens it in a worker thread.
HANDED_OVER = {("deps.py", "tenant_conn"), ("deps.py", "service_conn")}
Fn = ast.FunctionDef | ast.AsyncFunctionDef


def _own_calls(fn: Fn) -> Iterator[tuple[str, str | None]]:
    """(name, what it is called on) for each call in fn itself, not in functions inside it:
    f() -> ("f", None), four_eyes.required() -> ("required", "four_eyes")."""
    stack: list[ast.AST] = list(fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                on = node.func.value
                yield node.func.attr, on.id if isinstance(on, ast.Name) else ""
            elif isinstance(node.func, ast.Name):
                yield node.func.id, None
        stack.extend(ast.iter_child_nodes(node))


def _module_names(tree: ast.Module) -> dict[str, str]:
    """Names imported into a module -> what they are called where they are defined."""
    out: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            out |= {a.asname or a.name: a.name for a in node.names}
    return out


def _scan(root: Path) -> list[str]:
    fns: dict[tuple[str, str], Fn] = {}        # (file, name) -> function
    imports: dict[str, dict[str, str]] = {}
    by_name: dict[str, list[tuple[str, str]]] = {}
    for path in sorted(root.rglob("*.py")):
        file = str(path.relative_to(root))
        tree = ast.parse(path.read_text())
        imports[file] = _module_names(tree)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fns[(file, node.name)] = node
                by_name.setdefault(node.name, []).append((file, node.name))

    def targets(file: str, name: str, on: str | None) -> list[tuple[str, str]]:
        if on is None:
            if (file, name) in fns:
                return [(file, name)]
            return by_name.get(imports[file].get(name, ""), [])
        module = imports[file].get(on)          # from ..core import four_eyes
        return [k for k in by_name.get(name, []) if module and Path(k[0]).stem == module]

    direct = {k for k, fn in fns.items() if k not in HANDED_OVER
              and any((on is not None and n in SESSION_CALLS) or n in OPENS
                      for n, on in _own_calls(fn))}
    touches = {k for k in direct if isinstance(fns[k], ast.FunctionDef)}
    grew = True
    while grew:
        grew = False
        for k, fn in fns.items():
            if k in touches or not isinstance(fn, ast.FunctionDef):
                continue
            if any(t in touches for n, on in _own_calls(fn) for t in targets(k[0], n, on)):
                touches.add(k)
                grew = True
    bad = []
    for k, fn in fns.items():
        if not isinstance(fn, ast.AsyncFunctionDef) or k in HANDED_OVER:
            continue
        via = sorted({n for n, on in _own_calls(fn)
                      if any(t in touches for t in targets(k[0], n, on))})
        if k in direct or via:
            bad.append(f"{k[0]}:{fn.lineno} async {k[1]}"
                       + (f" (through {', '.join(via)})" if via else ""))
    return bad


def test_no_async_function_touches_the_database() -> None:
    bad = _scan(APP)
    assert bad == [], "make these `def`, or hand the call to a thread:\n" + "\n".join(bad)


def test_the_scan_sees_direct_and_indirect_calls(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text(
        "def deep(conn):\n    conn.execute('x')\n"
        "def middle(conn):\n    deep(conn)\n"
        "async def direct(conn):\n    conn.execute('x')\n"
        "async def indirect(conn):\n    middle(conn)\n"
        "async def handed_over(conn):\n    await run_in_threadpool(middle, conn)\n"
        "def plain(conn):\n    middle(conn)\n")
    assert [b.split(" ", 1)[1] for b in _scan(tmp_path)] == [
        "async direct", "async indirect (through middle)"]
