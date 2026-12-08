"""The port guard: no code under services/, bench/ or scripts/ picks a port by binding a
socket to port 0, reading the number and closing the socket before the number is used.

Such a number is free in the kernel's ephemeral range from the close until something
binds it, and any `bind(0)` or outgoing connection on the machine can take it in between
(issue #45: `OSError: [Errno 98] Address already in use` on CI). Tests take their ports
from `loom_platform.testing_ports` instead (CLAUDE.md, "Python"), or hand a socket bound
to port 0 to the server itself; the local pod backend holds its ports
(`loom_poolmgr.local._reserve`).

The scan parses every `*.py` file under services/, bench/ and scripts/ with `ast` (no
imports, no execution; it runs the same on Linux and native Windows), skipping only
`__pycache__`, `node_modules` and directories whose name starts with a dot. A file it
cannot read or parse is a finding, never a skip. It fails, naming file:line, on:

- G1, pick and close. In one function (or a module's or class's own top level): a socket
  bound to a literal port 0 (`s.bind((host, 0))`, or `socket.create_server((host, 0))`),
  its port read with `s.getsockname()` (a name assigned from it, index 1 of a tuple
  unpacked from it, a value built from it such as an f-string URL, a local container it
  was added to), and the number escaping the socket's life. It escapes when it is:
  - used after the socket is closed: read in code that runs after `s.close()` or after
    the `with` block that closes the socket (`with socket.socket() as s:`, `with s:`,
    `with closing(s):`), on the same path (the rest of the close's block and the code
    after its enclosing statements, unless that block ends in `return` or `raise`);
  - returned from inside the `with` block that closes the socket, or from a `try` whose
    `finally` closes it (the socket is closed on the way out);
  - stored where it outlives the function (an attribute, a subscript, a global, a
    container the function did not make) inside such a block, or on a path on which
    `s.close()` runs after the store;
  - for a socket never closed explicitly that only the function's local name holds (made
    there by `socket.socket(...)` or `socket.create_server(...)`, and used only through
    plain socket calls such as `s.bind`, `s.setsockopt`, `s.listen`, `s.getsockname`:
    never passed, returned, yielded, stored, aliased, kept as a bound method or named by
    a nested function), so that CPython closes it when the function returns: returned,
    or stored where it outlives the function, anywhere in the function; and after
    `del s`, which closes it there, used as after `s.close()` (`yield`ed included).
  Not flagged (each has a self-test below): the port read and checked while the socket
  is open (inside the `with` block, before `s.close()`), or `yield`ed from inside the
  block or from a generator that still holds the socket (the socket stays open while the
  caller holds the number); a socket kept open (on an object, in a list, returned, handed
  to a thread, kept by a bound method or a closure) however its port is used; a bound
  socket handed to a server (`serve(sockets=[s])`) and closed only after the server
  stopped; port 0 passed to a server that binds it and reports its port
  (`asyncio.start_server(..., 0)`, then `server.sockets[0].getsockname()`); the host
  half of `getsockname()`.
- G2, the held block: a literal port in [HELD_PORTS_FROM, 32768), testing_ports' block up
  to the start of Linux's default ephemeral range (the block's end on CI), given to
  something that binds it: `x.bind((host, N))`, `socket.create_server((host, N))`, an
  `http.server`/`socketserver` server's address, `asyncio.start_server` /
  `loop.create_server` / `start_http_server` / `start_wsgi_server` (positional or
  `port=`), `uvicorn.run` / `uvicorn.Config` / `make_server` (`port=`), or a command
  line's `--port`-style flag (`"--port", "27001"`, `"--port", str(27001)`,
  `"--metrics-port=27001"`). Such a number could be the one testing_ports hands to
  another test.
- G3, the old helpers: a function, class, variable, import or pytest fixture named
  `free_port`, `_free_port` or `closed_port` (deleted by the port PRs). Under any other
  name, G1 catches the shapes it describes above, and only those: see below.

What it cannot see (it is a floor, not a proof; review catches these):
- a stop and restart on one port: a process stopped and the same number bound again
  later (the shape of a TCP proxy restarted on its old port);
- a port picked by a subprocess, a shell script or another language, or by code outside
  services/, bench/ and scripts/;
- a socket bound to port 0 in one function and closed in another, or closed through an
  `ExitStack`, a callback or a helper;
- the port handed, inside the block that closes the socket (or before `s.close()`, or in
  a function that drops a never-closed socket), to any call whose result is not used
  after that point: a subprocess started on it (`subprocess.Popen([..., "--port",
  str(port)])` not kept), a thread or server started on it
  (`threading.Thread(target=uvicorn.run, kwargs={"port": port}).start()`), a call that
  stores it (`monkeypatch.setenv`, `os.environ.update`). The process or thread binds
  after the close, the same race, but the scan only follows the number through names,
  containers, returns and stores, not into what a call does with it;
- a never-closed socket that something other than its local name may hold (made by
  another factory, passed anywhere, aliased); a socket dropped by reassigning its name
  (the scan sees only the function's end and `del`);
- port 0 bound through a variable (`addr = (host, 0); s.bind(addr)`), or a socket reached
  by anything other than a name or an attribute chain;
- a loop's back edge (a close late in a loop body, the port read earlier in the next
  turn) and branches (a port assigned in one branch, read after both);
- a server closed and its reported port used afterwards (a refused-after-close check);
- a check-then-use of a fixed port (prodstack's `port_free`).
No exception is named: the scan reports 0 findings on the tree as it is.
"""

from __future__ import annotations

import ast
import os
import re
import textwrap
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from loom_platform.testing_ports import HELD_PORTS_FROM

REPO = Path(__file__).resolve().parents[3]
ROOTS = ("services", "bench", "scripts")
SKIP_DIRS = frozenset({"__pycache__", "node_modules"})  # and every dot directory
# The start of Linux's default ip_local_port_range: the held block's end on CI.
LINUX_EPHEMERAL_START = 32768
BANNED_NAMES = frozenset({"free_port", "_free_port", "closed_port"})

Pos = tuple[int, int]


@dataclass(frozen=True)
class Finding:
    rule: str
    path: str
    line: int
    what: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.rule}: {self.what}"


# ------------------------------------------------------------------ the scan


def python_files(repo: Path = REPO, roots: Iterable[str] = ROOTS) -> list[Path]:
    files: list[Path] = []
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(repo / root):
            dirnames[:] = sorted(
                d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")
            )
            files.extend(Path(dirpath) / f for f in sorted(filenames) if f.endswith(".py"))
    return files


def scan_files(files: Iterable[Path], repo: Path = REPO) -> list[Finding]:
    findings: list[Finding] = []
    for path in files:
        rel = path.relative_to(repo).as_posix() if path.is_relative_to(repo) else str(path)
        try:
            source = path.read_bytes()
            tree = ast.parse(source, filename=rel)
        except (OSError, SyntaxError, ValueError) as e:
            line = getattr(e, "lineno", None) or 0
            findings.append(Finding("parse", rel, line, f"cannot read or parse: {e}"))
            continue
        findings.extend(scan_tree(tree, rel))
    return findings


def scan_source(source: str, path: str = "snippet.py") -> list[Finding]:
    return scan_tree(ast.parse(textwrap.dedent(source), filename=path), path)


def scan_tree(tree: ast.Module, path: str) -> list[Finding]:
    found: set[Finding] = set()
    for scope in _scopes(tree):
        found.update(_PickAndClose(scope, path).findings())
    found.update(_held_block_literals(tree, path))
    found.update(_banned_names(tree, path))
    return sorted(found, key=lambda f: (f.path, f.line, f.rule, f.what))


# ------------------------------------------------------------------ AST helpers

_SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
_TERMINATORS = (ast.Return, ast.Raise)
_MUTATORS = frozenset(
    {"append", "add", "extend", "insert", "update", "setdefault", "appendleft", "extendleft"}
)
# A socket made by one of these and held only by a local name is closed when the
# function returns (CPython's reference counting).
_SOCKET_FACTORIES = frozenset({"socket", "create_server"})
# Calls on a socket that keep no reference to it: a socket used only through these
# stays held by the local name alone. Anything else (`detach`, `dup`, `makefile`,
# `fileno`, a bound method kept) is treated as keeping it open.
_PLAIN_SOCKET_METHODS = frozenset(
    {
        "bind",
        "getsockname",
        "getpeername",
        "setsockopt",
        "getsockopt",
        "listen",
        "setblocking",
        "settimeout",
        "connect",
        "connect_ex",
        "shutdown",
    }
)


def _scopes(
    tree: ast.Module,
) -> Iterator[ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef]:
    yield tree
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            yield node


def _own(node: ast.AST) -> Iterator[ast.AST]:
    """`node` and its descendants, not entering nested functions, classes or lambdas."""
    yield node
    for child in ast.iter_child_nodes(node):
        if not isinstance(child, _SCOPE_NODES):
            yield from _own(child)


def _own_all(nodes: Iterable[ast.AST]) -> Iterator[ast.AST]:
    for node in nodes:
        yield from _own(node)


def _key(expr: ast.AST) -> str | None:
    """`name` or `a.b.c` for a name or an attribute chain on a name; None otherwise."""
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        base = _key(expr.value)
        return None if base is None else f"{base}.{expr.attr}"
    return None


def _pos(node: ast.AST) -> Pos:
    return (getattr(node, "lineno", 0), getattr(node, "col_offset", 0))


def _end(node: ast.AST) -> Pos:
    return (getattr(node, "end_lineno", 0) or 0, getattr(node, "end_col_offset", 0) or 0)


def _int_literal(node: ast.AST | None) -> int | None:
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    return None


def _call_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    if isinstance(call.func, ast.Name):
        return call.func.id
    return None


def _port_of_address(node: ast.AST | None) -> ast.AST | None:
    """The port element of an address tuple literal `(host, port, ...)`."""
    if isinstance(node, ast.Tuple) and len(node.elts) >= 2:
        return node.elts[1]
    return None


# ------------------------------------------------------------------ G1


@dataclass(eq=False)
class _Def:
    """One binding of a name (or attribute chain) in a scope."""

    key: str
    at: Pos
    value: ast.AST | None = None
    index: int | None = None  # its place in a tuple target unpacked from `value`
    with_stmt: ast.With | ast.AsyncWith | None = None  # bound by `with ... as key`
    local: bool = True  # False: a parameter, a global, an attribute
    aug: bool = False  # `key op= value`: keeps what it had
    socket0_line: int | None = None  # set when this binding is a socket bound to port 0
    taint: set[_Def] = field(default_factory=set)  # the port-0 sockets whose port it holds


@dataclass
class _Store:
    """A store of `value` into a container or attribute (`target`), at `stmt`."""

    stmt: ast.stmt
    at: Pos
    value: ast.AST
    base: ast.AST | None  # the container or object stored into
    global_name: bool = False  # an assignment to a `global` / `nonlocal` name


@dataclass
class _Close:
    socket: _Def
    stmt: ast.stmt  # the `with`, the `try` (a `finally` close) or the `s.close()` statement
    line: int
    region: list[ast.stmt] | None  # with body / try body: closed on the way out of it


class _PickAndClose:
    """G1 within one scope (module docstring)."""

    def __init__(
        self,
        scope: ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
        path: str,
    ) -> None:
        self.scope = scope
        self.path = path
        self.loc: dict[ast.stmt, tuple[ast.stmt | None, list[ast.stmt], int]] = {}
        self.stmt_of: dict[ast.AST, ast.stmt] = {}
        self.parent: dict[ast.AST, ast.AST] = {}
        self.defs: dict[str, list[_Def]] = {}
        self.stores: list[_Store] = []
        self.globals: set[str] = set()
        self._index(scope.body, None)
        # The innermost statement of each node: `loc` lists outer statements first.
        for stmt in self.loc:
            for node in _own(stmt):
                self.stmt_of[node] = stmt
        for node in self._nodes():
            for child in ast.iter_child_nodes(node):
                self.parent[child] = node
        self._collect()

    def _nodes(self) -> Iterator[ast.AST]:
        """Every node of the scope's own code, once."""
        return _own_all(self.scope.body)

    # ---- statement structure

    def _index(self, stmts: list[ast.stmt], parent: ast.stmt | None) -> None:
        for i, stmt in enumerate(stmts):
            self.loc[stmt] = (parent, stmts, i)
            if isinstance(stmt, _SCOPE_NODES):
                continue
            for name in ("body", "orelse", "finalbody"):
                block = getattr(stmt, name, None)
                if isinstance(block, list) and block and isinstance(block[0], ast.stmt):
                    self._index(block, stmt)
            for handler in getattr(stmt, "handlers", None) or []:
                self._index(handler.body, stmt)
            if isinstance(stmt, ast.Match):
                for case in stmt.cases:
                    self._index(case.body, stmt)

    def _after(self, stmt: ast.stmt) -> list[ast.stmt]:
        """The statements that run after `stmt` on its path: the rest of its block, then
        what follows each enclosing statement, stopping at a block that returns or
        raises."""
        out: list[ast.stmt] = []
        cur: ast.stmt | None = stmt
        while cur is not None and cur in self.loc:
            parent, block, i = self.loc[cur]
            rest = block[i + 1 :]
            out.extend(rest)
            if any(isinstance(s, _TERMINATORS) for s in rest):
                break
            cur = parent
        return out

    # ---- bindings

    def _bind(
        self,
        target: ast.AST,
        value: ast.AST | None,
        at: Pos,
        *,
        index: int | None = None,
        with_stmt: ast.With | ast.AsyncWith | None = None,
        aug: bool = False,
    ) -> None:
        if isinstance(target, ast.Tuple | ast.List):
            for i, elt in enumerate(target.elts):
                self._bind(elt, value, at, index=i if index is None else index)
            return
        if isinstance(target, ast.Starred):
            self._bind(target.value, value, at, index=index)
            return
        key = _key(target)
        if key is None:
            return
        local = isinstance(target, ast.Name) and key not in self.globals
        d = _Def(key, at, value, index=index, with_stmt=with_stmt, local=local, aug=aug)
        self.defs.setdefault(key, []).append(d)

    def _store_targets(self, stmt: ast.stmt, targets: Sequence[ast.AST], value: ast.AST) -> None:
        for target in targets:
            for t in ast.walk(target):
                if isinstance(t, ast.Subscript | ast.Attribute) and isinstance(t.ctx, ast.Store):
                    self.stores.append(_Store(stmt, _end(stmt), value, t.value))
                elif isinstance(t, ast.Name) and t.id in self.globals:
                    self.stores.append(_Store(stmt, _end(stmt), value, None, global_name=True))

    def _collect(self) -> None:
        scope = self.scope
        for node in _own_all(scope.body):
            if isinstance(node, ast.Global | ast.Nonlocal):
                self.globals.update(node.names)
        if isinstance(scope, ast.FunctionDef | ast.AsyncFunctionDef):
            a = scope.args
            for arg in [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]:
                if arg is not None:
                    self.defs.setdefault(arg.arg, []).append(_Def(arg.arg, (0, 0), local=False))
        for stmt in self.loc:
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    self._bind(target, stmt.value, _end(stmt))
                self._store_targets(stmt, stmt.targets, stmt.value)
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                self._bind(stmt.target, stmt.value, _end(stmt))
                self._store_targets(stmt, [stmt.target], stmt.value)
            elif isinstance(stmt, ast.AugAssign):
                self._bind(stmt.target, stmt.value, _end(stmt), aug=True)
                self._store_targets(stmt, [stmt.target], stmt.value)
            elif isinstance(stmt, ast.For | ast.AsyncFor):
                self._bind(stmt.target, stmt.iter, _end(stmt.iter))
            elif isinstance(stmt, ast.With | ast.AsyncWith):
                for item in stmt.items:
                    if item.optional_vars is not None:
                        self._bind(
                            item.optional_vars,
                            item.context_expr,
                            _end(item.optional_vars),
                            with_stmt=stmt,
                        )
            elif isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                self.defs.setdefault(stmt.name, []).append(_Def(stmt.name, _pos(stmt)))
            elif isinstance(stmt, ast.Import | ast.ImportFrom):
                for alias in stmt.names:
                    name = (alias.asname or alias.name).split(".")[0]
                    self.defs.setdefault(name, []).append(_Def(name, _end(stmt)))
            elif isinstance(stmt, ast.Try | ast.TryStar):
                for handler in stmt.handlers:
                    if handler.name:
                        d = _Def(handler.name, _pos(handler.body[0]))
                        self.defs.setdefault(handler.name, []).append(d)
        for node in self._nodes():
            if isinstance(node, ast.NamedExpr):
                self._bind(node.target, node.value, _end(node))
            elif isinstance(node, ast.comprehension):
                self._bind(node.target, node.iter, _end(node.iter))
            elif isinstance(node, ast.Call):
                call_stmt = self.stmt_of.get(node)
                if (
                    _call_name(node) in _MUTATORS
                    and isinstance(node.func, ast.Attribute)
                    and node.args
                    and call_stmt is not None
                ):
                    value = ast.Tuple(elts=[*node.args], ctx=ast.Load())
                    self.stores.append(_Store(call_stmt, _pos(node), value, node.func.value))
        for defs in self.defs.values():
            defs.sort(key=lambda d: d.at)
        # Sockets bound to port 0.
        for node in self._nodes():
            if not isinstance(node, ast.Call):
                continue
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "bind"
                and node.args
                and _int_literal(_port_of_address(node.args[0])) == 0
            ):
                key = _key(node.func.value)
                if key is None:
                    continue
                sock = self.reaching(key, _pos(node))
                if sock is None:  # a global or a name bound out of sight
                    sock = _Def(key, (0, 0), local=False)
                    self.defs.setdefault(key, []).insert(0, sock)
                sock.socket0_line = node.lineno
        for defs in self.defs.values():
            for d in defs:
                if isinstance(d.value, ast.Call) and self._is_create_server0(d.value):
                    d.socket0_line = d.value.lineno

    @staticmethod
    def _is_create_server0(call: ast.Call) -> bool:
        """`socket.create_server((host, 0))`: an address tuple, not asyncio's
        `loop.create_server(factory, host, port)`."""
        if _call_name(call) != "create_server":
            return False
        address = call.args[0] if call.args else None
        for kw in call.keywords:
            if kw.arg == "address":
                address = kw.value
        return isinstance(address, ast.Tuple) and _int_literal(_port_of_address(address)) == 0

    def reaching(self, key: str, at: Pos) -> _Def | None:
        """The binding of `key` that a read at `at` sees: the last one before it."""
        found = None
        for d in self.defs.get(key, ()):
            if d.at < at:
                found = d
            else:
                break
        return found

    # ---- taint

    def _port_read(self, node: ast.AST) -> _Def | None:
        """The port-0 socket whose port `node` reads (`s.getsockname()`, not `[0]`)."""
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "getsockname"
        ):
            return None
        key = _key(node.func.value)
        d = None if key is None else self.reaching(key, _pos(node))
        if d is None or d.socket0_line is None:
            return None
        parent = self.parent.get(node)
        if isinstance(parent, ast.Subscript) and parent.value is node:
            index = _int_literal(parent.slice)
            if index is not None and index != 1:
                return None  # the host, not the port
        return d

    def carries(self, expr: ast.AST | None) -> set[_Def]:
        out: set[_Def] = set()
        if expr is None:
            return out
        for node in _own(expr):
            read = self._port_read(node)
            if read is not None:
                out.add(read)
            elif isinstance(node, ast.Name | ast.Attribute) and isinstance(node.ctx, ast.Load):
                key = _key(node)
                d = None if key is None else self.reaching(key, _pos(node))
                if d is not None:
                    out |= d.taint
        return out

    def _taint_of(self, d: _Def) -> set[_Def]:
        if d.value is None:
            return set()
        if d.index is not None and isinstance(d.value, ast.Call):
            read = self._port_read(d.value)
            if read is not None:  # `host, port = s.getsockname()`: only index 1
                return {read} if d.index == 1 else set()
        out = self.carries(d.value)
        if d.aug:
            defs = self.defs[d.key]
            i = defs.index(d)
            if i > 0:  # what the name held before `op=`
                out |= defs[i - 1].taint
        return out

    def _propagate(self) -> None:
        changed = True
        while changed:
            changed = False
            for defs in self.defs.values():
                for d in defs:
                    new = self._taint_of(d) - d.taint
                    if new:
                        d.taint |= new
                        changed = True
            for store in self.stores:
                container = self._local_container(store)
                if container is None:
                    continue
                new = self.carries(store.value) - container.taint
                if new:
                    container.taint |= new
                    changed = True

    def _local_container(self, store: _Store) -> _Def | None:
        """The function's own binding stored into, or None when the store leaves the
        function (an attribute of a parameter, a global, a container made elsewhere)."""
        if store.global_name or store.base is None:
            return None
        key = _key(store.base)
        d = None if key is None else self.reaching(key, store.at)
        return d if d is not None and d.local else None

    # ---- closes and findings

    def _closes(self, sock: _Def) -> list[_Close]:
        closes: list[_Close] = []
        if sock.with_stmt is not None:
            w = sock.with_stmt
            closes.append(_Close(sock, w, _end(w)[0], w.body))
        for stmt in self.loc:
            if isinstance(stmt, ast.With | ast.AsyncWith) and stmt is not sock.with_stmt:
                for item in stmt.items:
                    expr = item.context_expr
                    if isinstance(expr, ast.Call) and _call_name(expr) == "closing" and expr.args:
                        expr = expr.args[0]
                    key = _key(expr)
                    if key is not None and self.reaching(key, _pos(expr)) is sock:
                        closes.append(_Close(sock, stmt, _end(stmt)[0], stmt.body))
        for node in self._nodes():
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "close"
                and not node.args
            ):
                continue
            key = _key(node.func.value)
            if key is None or self.reaching(key, _pos(node)) is not sock:
                continue
            stmt = self.stmt_of[node]
            closes.append(_Close(sock, stmt, node.lineno, None))
            parent, block, _ = self.loc[stmt]
            if isinstance(parent, ast.Try | ast.TryStar) and block is parent.finalbody:
                region = [*parent.body, *parent.orelse]
                for handler in parent.handlers:
                    region.extend(handler.body)
                closes.append(_Close(sock, parent, node.lineno, region))
        return closes

    def _dropped(self, sock: _Def) -> bool:
        """True when nothing but this function's own local name holds the socket, so
        it is closed when the function returns (or at `del`): a socket the function
        made (`socket.socket(...)`, `socket.create_server(...)`) and only ever called
        a plain socket method on (`s.bind(...)`, `s.getsockname()`, ...). Any other
        use (an argument, a return, a yield, a store, an alias, a bound method kept,
        a nested function or lambda naming it) may keep it open: not dropped."""
        if not isinstance(self.scope, ast.FunctionDef | ast.AsyncFunctionDef):
            return False  # a module's or class's names outlive the code that runs
        if not sock.local or "." in sock.key or sock.index is not None:
            return False
        if sock.with_stmt is not None:
            return False
        if not (isinstance(sock.value, ast.Call) and _call_name(sock.value) in _SOCKET_FACTORIES):
            return False
        for node in self._nodes():
            if not (
                isinstance(node, ast.Name)
                and node.id == sock.key
                and isinstance(node.ctx, ast.Load)
                and self.reaching(sock.key, _pos(node)) is sock
            ):
                continue
            attr = self.parent.get(node)
            call = self.parent.get(attr) if attr is not None else None
            if not (
                isinstance(attr, ast.Attribute)
                and attr.attr in _PLAIN_SOCKET_METHODS
                and isinstance(call, ast.Call)
                and call.func is attr
            ):
                return False
        nested = (
            node
            for node in ast.walk(self.scope)
            if node is not self.scope and isinstance(node, _SCOPE_NODES)
        )
        return not any(
            isinstance(n, ast.Name) and n.id == sock.key for node in nested for n in ast.walk(node)
        )

    def _dels(self, sock: _Def) -> list[_Close]:
        """`del s` of a dropped socket: the socket is closed there."""
        closes: list[_Close] = []
        for stmt in self.loc:
            if isinstance(stmt, ast.Delete):
                for target in stmt.targets:
                    if (
                        isinstance(target, ast.Name)
                        and target.id == sock.key
                        and self.reaching(sock.key, _pos(target)) is sock
                    ):
                        closes.append(_Close(sock, stmt, stmt.lineno, None))
        return closes

    def findings(self) -> Iterator[Finding]:
        sockets = [d for defs in self.defs.values() for d in defs if d.socket0_line is not None]
        if not sockets:
            return
        self._propagate()
        for sock in sockets:
            closes = self._closes(sock)
            if not closes and self._dropped(sock):
                closes = self._dels(sock)
                yield from self._check_dropped(sock)
            for close in closes:
                yield from self._check(sock, close)

    def _finding(self, node: ast.AST, sock: _Def, close: _Close | None, how: str) -> Finding:
        closed = (
            f"the socket is closed at line {close.line}"
            if close is not None
            else "nothing else holds the socket, so it is closed when the function returns"
        )
        return Finding(
            "G1",
            self.path,
            _pos(node)[0],
            f"the port of the socket bound to port 0 at line {sock.socket0_line} {how} "
            f"({closed}); take it from loom_platform.testing_ports or keep the socket open",
        )

    def _check_dropped(self, sock: _Def) -> Iterator[Finding]:
        """A socket closed when the function returns: its port must not be returned or
        stored where it outlives the function (yielding it while the socket lives is
        fine; after `del s`, `_check` sees the `del` as the close)."""
        for node in self._nodes():
            if isinstance(node, ast.Return) and sock in self.carries(node.value):
                yield self._finding(node, sock, None, "is returned")
        for store in self.stores:
            if self._local_container(store) is None and sock in self.carries(store.value):
                yield self._finding(
                    store.stmt, sock, None, "is stored where it outlives the function"
                )

    def _check(self, sock: _Def, close: _Close) -> Iterator[Finding]:
        after = self._after(close.stmt)
        after_nodes = set(_own_all(after))
        for node in after_nodes:
            if isinstance(node, ast.Name | ast.Attribute) and isinstance(node.ctx, ast.Load):
                key = _key(node)
                d = None if key is None else self.reaching(key, _pos(node))
                if d is not None and sock in d.taint:
                    yield self._finding(node, sock, close, "is used after the socket is closed")
        if close.region is not None:
            for node in _own_all(close.region):
                if isinstance(node, ast.Return) and sock in self.carries(node.value):
                    yield self._finding(
                        node, sock, close, "is returned from the block that closes the socket"
                    )
        for store in self.stores:
            if self._local_container(store) is not None or sock not in self.carries(store.value):
                continue
            in_region = close.region is not None and store.stmt in set(_own_all(close.region))
            closed_later = close.stmt in set(_own_all(self._after(store.stmt)))
            if in_region or closed_later or store.stmt in after_nodes:
                yield self._finding(
                    store.stmt,
                    sock,
                    close,
                    "is stored where it outlives the function while the socket gets closed",
                )


# ------------------------------------------------------------------ G2

_ADDRESS_SERVERS = frozenset(
    {"HTTPServer", "ThreadingHTTPServer", "TCPServer", "ThreadingTCPServer", "WSGIServer"}
)
_PORT_KEYWORD_CALLS = frozenset(
    {
        "start_server",
        "create_server",
        "start_http_server",
        "start_wsgi_server",
        "run",
        "Config",
        "make_server",
    }
)
_PORT_FLAG = re.compile(r"^--[\w-]*port$")
_PORT_FLAG_EQ = re.compile(r"^--[\w-]*port=(\d+)$")


def _in_block(value: int | None) -> bool:
    return value is not None and HELD_PORTS_FROM <= value < LINUX_EPHEMERAL_START


def _cli_port(node: ast.AST) -> int | None:
    """A flag's value: `27001`, `"27001"` or `str(27001)`."""
    literal = _int_literal(node)
    if literal is not None:
        return literal
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.isdigit():
        return int(node.value)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "str"
        and len(node.args) == 1
    ):
        return _int_literal(node.args[0])
    return None


def _held_block_literals(tree: ast.Module, path: str) -> Iterator[Finding]:
    def found(node: ast.AST, value: int, how: str) -> Finding:
        return Finding(
            "G2",
            path,
            _pos(node)[0],
            f"port {value} is in testing_ports' held block [{HELD_PORTS_FROM}, "
            f"{LINUX_EPHEMERAL_START}) and is {how}; take it from loom_platform.testing_ports",
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _call_name(node)
            candidates: list[ast.AST | None] = []
            if name == "bind" and node.args:
                candidates.append(_port_of_address(node.args[0]))
            if name in _ADDRESS_SERVERS and node.args:
                candidates.append(_port_of_address(node.args[0]))
            if name == "create_server" and node.args:
                if isinstance(node.args[0], ast.Tuple):  # socket.create_server((host, port))
                    candidates.append(_port_of_address(node.args[0]))
                elif len(node.args) >= 3:  # loop.create_server(factory, host, port)
                    candidates.append(node.args[2])
            if name == "start_server" and len(node.args) >= 3:
                candidates.append(node.args[2])
            if name in ("start_http_server", "start_wsgi_server") and node.args:
                candidates.append(node.args[0])
            if name in _PORT_KEYWORD_CALLS:
                candidates.extend(kw.value for kw in node.keywords if kw.arg == "port")
            for candidate in candidates:
                value = _int_literal(candidate)
                if candidate is not None and _in_block(value):
                    assert value is not None
                    yield found(candidate, value, f"bound by {name}()")
        elif isinstance(node, ast.List | ast.Tuple):
            elts = node.elts
            for i, elt in enumerate(elts):
                if not (isinstance(elt, ast.Constant) and isinstance(elt.value, str)):
                    continue
                m = _PORT_FLAG_EQ.match(elt.value)
                if m and _in_block(int(m.group(1))):
                    yield found(elt, int(m.group(1)), f"given as {elt.value!r}")
                elif _PORT_FLAG.match(elt.value) and i + 1 < len(elts):
                    value = _cli_port(elts[i + 1])
                    if _in_block(value):
                        assert value is not None
                        yield found(elts[i + 1], value, f"given to {elt.value}")


# ------------------------------------------------------------------ G3


def _banned_names(tree: ast.Module, path: str) -> Iterator[Finding]:
    def found(node: ast.AST, name: str, how: str) -> Finding:
        return Finding(
            "G3",
            path,
            _pos(node)[0],
            f"{how} {name!r}: the old pick-and-close helpers stay deleted; use "
            "loom_platform.testing_ports (reserved_port, refused_port, block_port)",
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            if node.name in BANNED_NAMES:
                yield found(node, node.name, "defines")
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            if node.id in BANNED_NAMES:
                yield found(node, node.id, "assigns")
        elif isinstance(node, ast.Import | ast.ImportFrom):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if bound in BANNED_NAMES or alias.name in BANNED_NAMES:
                    yield found(node, alias.asname or alias.name, "imports")
        elif isinstance(node, ast.Call) and _call_name(node) == "fixture":
            for kw in node.keywords:
                if (
                    kw.arg == "name"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value in BANNED_NAMES
                ):
                    yield found(node, str(kw.value.value), "names a fixture")


# ------------------------------------------------------------------ the tree


def test_no_code_picks_a_port_and_closes_it() -> None:
    files = python_files()
    rels = {p.relative_to(REPO).as_posix() for p in files}
    # The scan saw the tree (a wrong root would pass on nothing, a lost half of a root
    # on half). On this commit: services 360, bench 276, scripts 4.
    per_root = {root: sum(r.startswith(f"{root}/") for r in rels) for root in ROOTS}
    for root, floor in (("services", 330), ("bench", 250), ("scripts", 1)):
        assert per_root[root] >= floor, per_root
    for expected in (
        "services/platform_common/src/loom_platform/testing_ports.py",
        "services/platform_common/tests/test_platform_m3_held_port.py",
        "services/platform_common/tests/test_platform_port_guard.py",
        "services/poolmgr/src/loom_poolmgr/local.py",
        "bench/src/loom_bench/mock/__main__.py",
    ):
        assert expected in rels, expected
    assert any(r.startswith("scripts/") for r in rels), "no file under scripts/"
    findings = scan_files(files)
    assert not findings, "\n" + "\n".join(map(str, findings))


def test_a_file_that_cannot_be_parsed_fails_the_scan(tmp_path: Path) -> None:
    (tmp_path / "services").mkdir()
    (tmp_path / "services" / "broken.py").write_text("def f(:\n    pass\n")
    (tmp_path / "services" / "fine.py").write_text("x = 1\n")
    findings = scan_files(python_files(tmp_path, ["services"]), tmp_path)
    assert [(f.rule, f.path) for f in findings] == [("parse", "services/broken.py")]


# ------------------------------------------------------------------ G1 self-tests

G1_FLAGGED = {
    # The deleted helpers, as they were.
    "free_port_returned_from_with": """
        def pick() -> int:
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                return int(s.getsockname()[1])  # FLAG
    """,
    "local_backend_pick": """
        def _pick(bind: str) -> int:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind((bind, 0))
                return int(s.getsockname()[1])  # FLAG
    """,
    "dead_port_closed_then_returned": """
        def dead() -> int:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", 0))
            port: int = s.getsockname()[1]
            s.close()
            return port  # FLAG
    """,
    "inline_pick_used_after_the_with": """
        def test_cli(tmp_path):
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            cmd = [sys.executable, "-m", "loom_bench.mock", "--port", str(port)]  # FLAG
            subprocess.Popen(cmd)  # FLAG
    """,
    "inline_dead_port_in_a_url_after_the_with": """
        def test_unreachable(monkeypatch):
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                dead = s.getsockname()[1]
            monkeypatch.setenv("AWS_ENDPOINT_URL_S3", f"http://127.0.0.1:{dead}")  # FLAG
    """,
    "url_built_inside_used_after": """
        async def test_x():
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                url = f"http://127.0.0.1:{s.getsockname()[1]}/health"
            await fetch(url)  # FLAG
    """,
    "returned_through_a_finally_close": """
        def pick() -> int:
            s = socket.socket()
            try:
                s.bind(("", 0))
                return s.getsockname()[1]  # FLAG
            finally:
                s.close()
    """,
    "tuple_unpacked_port_after_close": """
        def pick():
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            _host, port = s.getsockname()
            s.close()
            return port  # FLAG
    """,
    "several_picks_collected_in_a_list": """
        def picks(n):
            ports = []
            for _ in range(n):
                with socket.socket() as s:
                    s.bind(("127.0.0.1", 0))
                    ports.append(s.getsockname()[1])
            return ports  # FLAG
    """,
    "stored_on_the_object_inside_the_with": """
        class Pod:
            def __init__(self):
                with socket.socket() as s:
                    s.bind(("127.0.0.1", 0))
                    self.port = s.getsockname()[1]  # FLAG
    """,
    "stored_in_the_environment_then_closed": """
        def setup():
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            os.environ["LOOM_PORT"] = str(s.getsockname()[1])  # FLAG
            s.close()
    """,
    "create_server_on_port_0": """
        def pick():
            with socket.create_server(("127.0.0.1", 0)) as srv:
                port = srv.getsockname()[1]
            return port  # FLAG
    """,
    "closed_with_closing": """
        def pick():
            s = socket.socket()
            with contextlib.closing(s):
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            return port  # FLAG
    """,
    "closed_by_with_on_the_socket": """
        def pick():
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            with s:
                return s.getsockname()[1]  # FLAG
    """,
    "async_with_and_an_augmented_offset": """
        async def pick():
            async with make_socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
                port += 0
            return port  # FLAG
    """,
    "closed_in_a_branch_then_used": """
        def pick(flag):
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            if flag:
                s.close()
            return port  # FLAG
    """,
    "module_level_pick": """
        _s = socket.socket()
        _s.bind(("127.0.0.1", 0))
        PORT = _s.getsockname()[1]
        _s.close()
        URL = f"http://127.0.0.1:{PORT}"  # FLAG
    """,
    # Never closed explicitly: only the local name holds the socket, so it is closed
    # when the function returns (or at `del`), and the number leaves without it.
    "never_closed_port_returned": """
        def pick():
            s = socket.socket()
            s.bind(("", 0))
            return s.getsockname()[1]  # FLAG
    """,
    "never_closed_port_stored_on_the_object": """
        class Pod:
            def __init__(self):
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.bind(("127.0.0.1", 0))
                self.port = s.getsockname()[1]  # FLAG
    """,
    "never_closed_port_in_a_fixture": """
        @pytest.fixture
        def port():
            s = socket.socket()
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            return port  # FLAG
    """,
    "never_closed_port_in_a_returned_process": """
        def start():
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            return subprocess.Popen(["srv", "--port", str(s.getsockname()[1])])  # FLAG
    """,
    "never_closed_create_server_port_returned": """
        def pick():
            srv = socket.create_server(("127.0.0.1", 0))
            return srv.getsockname()[1]  # FLAG
    """,
    "deleted_then_returned": """
        def pick():
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            del s
            return port  # FLAG
    """,
    "deleted_then_yielded": """
        def pick():
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            del s
            yield port  # FLAG
    """,
}

G1_NOT_FLAGGED = {
    # Read and checked while the socket is open (#99's rule tests are written this way).
    "port_checked_inside_the_with": """
        def test_r1(held, low):
            for _ in range(200):
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", 0))
                    port = probe.getsockname()[1]
                    assert port not in held and port >= low
    """,
    "used_before_close": """
        def test_connect():
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            s.listen()
            port = s.getsockname()[1]
            socket.create_connection(("127.0.0.1", port)).close()
            s.close()
    """,
    "a_hold_yielded_while_open": """
        @contextlib.contextmanager
        def refused():
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                yield int(s.getsockname()[1])
    """,
    "socket_kept_on_the_object": """
        class Holder:
            def __init__(self):
                self._sock = socket.socket()
                self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                self._sock.bind(("127.0.0.1", 0))
                self.port = self._sock.getsockname()[1]

            def close(self):
                self._sock.close()
    """,
    "sockets_kept_in_a_list": """
        def test_r6(holds):
            held = set()
            for _ in range(2000):
                s = socket.socket()
                holds.append(s)
                s.bind(("127.0.0.1", 0))
                held.add(s.getsockname()[1])
            return held
    """,
    "bound_socket_handed_to_the_server": """
        @contextlib.asynccontextmanager
        async def serve(app):
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app))
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                yield port
            finally:
                server.should_exit = True
                await task
                sock.close()
    """,
    "port_0_passed_to_a_server_that_reports_its_port": """
        async def serve():
            server = await asyncio.start_server(handle, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            server.close()
            await server.wait_closed()
            return port
    """,
    "the_socket_returned_with_its_port": """
        def reserve(bind):
            sock = socket.socket()
            try:
                sock.bind((bind, 0))
            except BaseException:
                sock.close()
                raise
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            return sock, sock.getsockname()[1]
    """,
    "only_the_host_used_after_close": """
        def host_of():
            with socket.socket() as s:
                s.bind(("", 0))
                host = s.getsockname()[0]
            return host
    """,
    "a_name_reassigned_after_the_close": """
        def test_x():
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
                assert port > 0
            port = reserved_port()
            return port
    """,
    "an_explicit_port_probed_and_closed": """
        def block_port(candidates):
            for port in candidates:
                with socket.socket() as s:
                    s.bind(("127.0.0.1", port))
                    got = s.getsockname()[1]
                return got
    """,
    "a_port_read_from_a_connection": """
        def local_port():
            with socket.create_connection(("127.0.0.1", 80)) as out:
                port = out.getsockname()[1]
            return port
    """,
    # Never closed explicitly, but held while the number is in use.
    "never_closed_port_yielded_while_the_generator_holds_it": """
        @pytest.fixture
        def refused():
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            yield s.getsockname()[1]
    """,
    "never_closed_socket_kept_by_a_bound_method": """
        def pick():
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            atexit.register(s.close)
            return s.getsockname()[1]
    """,
    "never_closed_socket_handed_to_a_thread": """
        def start():
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            s.listen()
            threading.Thread(target=serve, args=(s,), daemon=True).start()
            return s.getsockname()[1]
    """,
    "never_closed_socket_kept_by_a_closure": """
        def start():
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            def stop():
                s.close()
            return s.getsockname()[1], stop
    """,
    "never_closed_socket_from_an_unknown_factory": """
        def pick(pool):
            s = pool.socket_for("x")
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]
    """,
}


def _flag_lines(source: str) -> list[int]:
    return [i for i, line in enumerate(textwrap.dedent(source).splitlines(), 1) if "# FLAG" in line]


@pytest.mark.parametrize("name", sorted(G1_FLAGGED))
def test_g1_flags_a_pick_and_close(name: str) -> None:
    source = G1_FLAGGED[name]
    findings = scan_source(source)
    assert [f.rule for f in findings] == ["G1"] * len(findings), findings
    assert sorted({f.line for f in findings}) == _flag_lines(source), findings


@pytest.mark.parametrize("name", sorted(G1_NOT_FLAGGED))
def test_g1_passes_a_socket_open_while_its_port_is_used(name: str) -> None:
    assert scan_source(G1_NOT_FLAGGED[name]) == []


# ------------------------------------------------------------------ G2, G3 self-tests

G2_FLAGGED = {
    "bind": 's.bind(("127.0.0.1", 27001))  # FLAG',
    "create_server_address": 'socket.create_server(("127.0.0.1", 30000))  # FLAG',
    "http_server": 'http.server.ThreadingHTTPServer(("127.0.0.1", 31000), H)  # FLAG',
    "asyncio_start_server": 'asyncio.start_server(cb, "127.0.0.1", 28000)  # FLAG',
    "loop_create_server": 'loop.create_server(factory, "127.0.0.1", 28001)  # FLAG',
    "start_http_server": "start_http_server(32767)  # FLAG",
    "uvicorn_port_keyword": 'uvicorn.run(app, host="127.0.0.1", port=27000)  # FLAG',
    "cli_flag_string": 'argv = ["loom-podproxy", "--port", "29000"]  # FLAG',
    "cli_flag_str_call": 'argv = ["x", "--metrics-port", str(29001)]  # FLAG',
    "cli_flag_equals": 'argv = ("x", "--port=29002")  # FLAG',
}

G2_NOT_FLAGGED = {
    "below_the_block": 's.bind(("127.0.0.1", 26999)); uvicorn.run(app, port=8080)',
    "ephemeral_range": 's.bind(("127.0.0.1", 32768)); argv = ["--port", "40000"]',
    "a_remote_port_not_bound": "SshTarget(host='203.0.113.7', port=28813)",
    "a_mapping_not_a_bind": 'ports = {"22": 28813}; pod = tcp(8443, 30001)',
    "a_count_not_a_port": "itertools.count(30001); max_model_len = 32768",
    "a_variable_port": 'argv = ["--port", str(port)]; s.bind(("127.0.0.1", port))',
}

G3_FLAGGED = {
    "def": "def free_port() -> int:  # FLAG\n    return reserved_port()",
    "private_def": "async def _free_port():  # FLAG\n    pass",
    "assignment": "closed_port = refused_port  # FLAG",
    "import": "from billing_m3s_kit import closed_port  # FLAG",
    "import_as": "from loom_platform.testing_ports import block_port as free_port  # FLAG",
    "fixture_name": '@pytest.fixture(name="free_port")  # FLAG\ndef port():\n    pass',
}

G3_NOT_FLAGGED = {
    "the_shared_helpers": "from loom_platform.testing_ports import reserved_port, refused_port",
    "a_call_of_another_name": "port_free(5432); freeport = 1",
}


@pytest.mark.parametrize(
    ("rule", "source"),
    [("G2", s) for _, s in sorted(G2_FLAGGED.items())]
    + [("G3", s) for _, s in sorted(G3_FLAGGED.items())],
)
def test_g2_and_g3_flag(rule: str, source: str) -> None:
    findings = scan_source(source)
    assert [f.rule for f in findings] == [rule] * len(findings) and findings, findings
    assert sorted({f.line for f in findings}) == _flag_lines(source), findings


@pytest.mark.parametrize(
    "source", [s for _, s in sorted({**G2_NOT_FLAGGED, **G3_NOT_FLAGGED}.items())]
)
def test_g2_and_g3_pass(source: str) -> None:
    assert scan_source(source) == []
