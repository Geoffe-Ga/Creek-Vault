"""Which code in this repository can construct a language-model provider (#1749).

``tests/test_mcp_read_gate.py`` has to know which MCP tools put corpus text in
a prompt. It used to infer that from a tool's posture and signature, which
missed ``creek.classify`` twice over. This answers the question itself: walk
the calls a tool's registered handler can make and see whether they arrive at
a provider class.

The walk reads source, so nothing is imported or run. It is *rapid type
analysis* over syntax trees:

- a function reaches every function and class its code refers to;
- a method is reached only when code already reached both refers to its class
  and reads an attribute of its name, so holding a ``CreekConfig`` does not
  reach ``CreekConfig.model_router`` until something asks for it;
- inside the server module a function's parameter reaches whatever its callers
  pass, which is how a model factory gets to a handler.

A reference counts only where code would evaluate it. A symbol named in a
docstring, a string or an annotation reaches nothing.
"""

from __future__ import annotations

import ast
from collections import defaultdict, deque
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator, Mapping

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
"""The two node types that define a function."""


@dataclass
class _Node:
    """One definition: what its code refers to, calls, and reads by name."""

    references: set[str] = field(default_factory=set)
    calls: set[str] = field(default_factory=set)
    attributes: set[str] = field(default_factory=set)
    methods: dict[str, str] = field(default_factory=dict)


Scope = dict[str, str]
"""Names visible at one point in a module, each with the node it stands for."""


class ReachabilityGraph:
    """The definitions of a set of modules and what each can reach."""

    def __init__(self, sources: Mapping[str, str], wired: Iterable[str] = ()) -> None:
        """Read every module in *sources*.

        Args:
            sources: Source text by dotted module name.
            wired: Modules whose functions' parameters are followed to what
                their callers pass.
        """
        self._nodes: defaultdict[str, _Node] = defaultdict(_Node)
        self._exports: dict[str, Scope] = {}
        self._wired = frozenset(wired)
        self.tools: dict[str, str] = {}
        trees = {name: ast.parse(text) for name, text in sources.items()}
        for name, tree in trees.items():
            self._exports[name] = self._declare(name, tree.body)
        for name, tree in trees.items():
            self._read_body(name, tree.body, self._exports[name])

    def reach(self, start: str) -> dict[str, str | None]:
        """Walk from *start*.

        Args:
            start: The node to begin at.

        Returns:
            Every node reached, each with the node that led to it.
        """
        came_from: dict[str, str | None] = {}
        readers: dict[str, str] = {}
        methods: defaultdict[str, set[str]] = defaultdict(set)
        queue: deque[tuple[str, str | None]] = deque([(start, None)])
        while queue:
            unresolved, parent = queue.popleft()
            name = self._resolve(unresolved)
            if name in came_from:
                continue
            came_from[name] = parent
            node = self._nodes.get(name, _Node())
            queue.extend((reference, name) for reference in sorted(node.references))
            for method, target in node.methods.items():
                methods[method].add(target)
                if _is_implicit(method) or method in readers:
                    queue.append((target, readers.get(method, name)))
            for attribute in sorted(node.attributes - readers.keys()):
                readers[attribute] = name
                queue.extend((target, name) for target in sorted(methods[attribute]))
        return came_from

    def callers_of(self, names: Collection[str]) -> frozenset[str]:
        """Return every definition whose own code calls one of *names*."""
        return frozenset(
            owner
            for owner, node in self._nodes.items()
            if any(self._resolve(callee) in names for callee in node.calls)
        )

    def _resolve(self, name: str) -> str:
        """Follow re-exports until *name* is a definition or leaves the sources."""
        for _ in range(len(self._exports)):
            module, _, symbol = name.rpartition(".")
            target = self._exports.get(module, {}).get(symbol, name)
            if target == name:
                break
            name = target
        return name

    def _declare(self, prefix: str, body: Iterable[ast.stmt]) -> Scope:
        """Return the names *body* itself binds, without reading what they do."""
        scope: Scope = {}
        for statement in _statements(body):
            if isinstance(statement, (*_FUNCTIONS, ast.ClassDef)):
                scope[statement.name] = f"{prefix}.{statement.name}"
            elif isinstance(statement, ast.Import):
                for alias in statement.names:
                    local = alias.asname or alias.name.partition(".")[0]
                    scope[local] = alias.name if alias.asname else local
            elif isinstance(statement, ast.ImportFrom):
                for alias in statement.names:
                    scope[alias.asname or alias.name] = (
                        f"{statement.module}.{alias.name}"
                    )
            else:
                for target in _assigned_names(statement):
                    scope[target] = f"{prefix}.{target}"
        return scope

    def _read_body(self, owner: str, body: Iterable[ast.stmt], scope: Scope) -> None:
        """Record what each statement of *body* refers to, against *owner*."""
        for statement in _statements(body):
            if isinstance(statement, _FUNCTIONS):
                self._read_function(statement, scope, f"{owner}.{statement.name}")
            elif isinstance(statement, ast.ClassDef):
                self._read_class(statement, scope, f"{owner}.{statement.name}")
            elif targets := _assigned_names(statement):
                for target in targets:
                    self._read(f"{owner}.{target}", _evaluated(statement), scope)
                if owner not in self._exports:
                    # A function runs its own assignments. A module's run on
                    # import, which reaches nothing until the name is used.
                    self._read(owner, _evaluated(statement), scope)
            elif not isinstance(statement, (ast.Import, ast.ImportFrom)):
                self._read(owner, _evaluated(statement), scope)

    def _read_function(
        self,
        function: ast.FunctionDef | ast.AsyncFunctionDef,
        outer: Scope,
        name: str,
    ) -> None:
        """Record one function, its nested definitions and its decorators."""
        parameters = [
            argument.arg
            for argument in (
                *function.args.posonlyargs,
                *function.args.args,
                *function.args.kwonlyargs,
            )
        ]
        local = {parameter: f"{name}.{parameter}" for parameter in parameters}
        scope = outer | local | self._declare(name, function.body)
        self._read(name, function.decorator_list, outer)
        self._read(name, [*function.args.defaults, *function.args.kw_defaults], outer)
        self._read_body(name, function.body, scope)
        for decorator in function.decorator_list:
            if (tool := _registered_tool(decorator)) is not None:
                self.tools[tool] = name

    def _read_class(self, node: ast.ClassDef, outer: Scope, name: str) -> None:
        """Record one class: its bases, its body, and its methods by name."""
        self._read(name, [*node.bases, *node.decorator_list], outer)
        for statement in node.body:
            if isinstance(statement, _FUNCTIONS):
                method = f"{name}.{statement.name}"
                self._nodes[name].methods[statement.name] = method
                self._read_function(statement, outer, method)
            else:
                # A class body's annotations are evaluated into fields: pydantic
                # builds the types they name.
                self._read(name, [statement], outer)

    def _read(self, owner: str, code: Iterable[ast.AST | None], scope: Scope) -> None:
        """Add to *owner* everything *code* refers to when it runs."""
        node = self._nodes[owner]
        for root in code:
            for found in _walk(root):
                if isinstance(found, ast.Name) and found.id in scope:
                    node.references.add(scope[found.id])
                elif isinstance(found, ast.Attribute):
                    node.attributes.add(found.attr)
                    dotted = _dotted(found, scope)
                    if dotted is not None:
                        node.references.add(dotted)
                elif isinstance(found, ast.Call):
                    self._read_call(node, found, scope)

    def _read_call(self, node: _Node, call: ast.Call, scope: Scope) -> None:
        """Record what *call* calls, and what it passes to a wired function."""
        if isinstance(call.func, ast.Attribute):
            callee = _dotted(call.func, scope)
        else:
            callee = scope.get(getattr(call.func, "id", ""))
        if callee is None:
            return
        node.calls.add(callee)
        if callee.rpartition(".")[0] not in self._wired:
            return
        for keyword in call.keywords:
            if keyword.arg is not None:
                self._read(f"{callee}.{keyword.arg}", [keyword.value], scope)


def _is_implicit(method: str) -> bool:
    """Return whether Python calls *method* itself, with no attribute read."""
    return method.startswith("__") and method.endswith("__")


def _registered_tool(decorator: ast.expr) -> str | None:
    """Return the MCP tool name ``@server.tool(name=...)`` registers, if it does."""
    if not isinstance(decorator, ast.Call):
        return None
    if not (
        isinstance(decorator.func, ast.Attribute) and decorator.func.attr == "tool"
    ):
        return None
    for keyword in decorator.keywords:
        if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
            return str(keyword.value.value)
    return None


def _statements(body: Iterable[ast.stmt]) -> Iterator[ast.stmt]:
    """Yield *body*'s statements and those nested in its blocks, not its scopes."""
    for statement in body:
        yield statement
        if isinstance(statement, (*_FUNCTIONS, ast.ClassDef)):
            continue
        for block in ("body", "orelse", "finalbody"):
            yield from _statements(getattr(statement, block, []))
        for handler in getattr(statement, "handlers", []):
            yield from _statements(handler.body)
        for case in getattr(statement, "cases", []):
            yield from _statements(case.body)


def _assigned_names(statement: ast.stmt) -> list[str]:
    """Return the plain names *statement* assigns."""
    if isinstance(statement, ast.Assign):
        targets: list[ast.expr] = statement.targets
    elif isinstance(statement, (ast.AnnAssign, ast.AugAssign)):
        targets = [statement.target]
    else:
        return []
    return [
        name.id
        for target in targets
        for name in ast.walk(target)
        if isinstance(name, ast.Name)
    ]


def _evaluated(statement: ast.stmt) -> list[ast.AST | None]:
    """Return the parts of *statement* that run and are not themselves statements."""
    if isinstance(statement, ast.AnnAssign):
        return [statement.value]
    return [
        child
        for child in ast.iter_child_nodes(statement)
        if not isinstance(child, (ast.stmt, ast.excepthandler, ast.match_case))
    ]


def _walk(root: ast.AST | None) -> Iterator[ast.AST]:
    """Yield *root* and what is under it."""
    if root is not None:
        yield from ast.walk(root)


def _dotted(attribute: ast.Attribute, scope: Scope) -> str | None:
    """Return the dotted path ``module.symbol`` names, or ``None``."""
    parts = [attribute.attr]
    value = attribute.value
    while isinstance(value, ast.Attribute):
        parts.append(value.attr)
        value = value.value
    if not isinstance(value, ast.Name) or value.id not in scope:
        return None
    return ".".join([scope[value.id], *reversed(parts)])


def read_packages(root: Path, packages: Iterable[str]) -> dict[str, str]:
    """Return the source of every module in *packages*, by dotted name."""
    sources: dict[str, str] = {}
    for package in packages:
        for path in sorted((root / package).rglob("*.py")):
            parts = path.relative_to(root).with_suffix("").parts
            if parts[-1] == "__init__":
                parts = parts[:-1]
            text = path.read_text(encoding="utf-8")
            # A package that imports its members lazily declares them in a stub.
            stub = path.with_suffix(".pyi")
            if stub.is_file():
                text = f"{text}\n{stub.read_text(encoding='utf-8')}"
            sources[".".join(parts)] = text
    return sources


PROMPT_PROVIDERS = frozenset(
    {
        "creek.classify.llm.providers.build_provider",
        "creek_mcp.model_pin.build_request_scoped_provider",
    }
)
"""The functions that build a provider somebody can hand a prompt to.

``tests/test_prompt_channel_manifest.py`` checks that no other code constructs
a provider class, so a third one cannot appear unlisted.
"""


@lru_cache(maxsize=1)
def creek_graph() -> ReachabilityGraph:
    """Return the graph of the shipped packages, with the MCP server wired."""
    root = Path(__file__).resolve().parents[1]
    return ReachabilityGraph(
        read_packages(root, ("creek", "creek_mcp")), wired=("creek_mcp.server",)
    )


@lru_cache(maxsize=1)
def prompt_channel_routes() -> dict[str, tuple[str, ...]]:
    """Return each MCP tool that can reach a prompt provider, with one way there."""
    graph = creek_graph()
    routes: dict[str, tuple[str, ...]] = {}
    for tool, handler in graph.tools.items():
        came_from = graph.reach(handler)
        built = sorted(PROMPT_PROVIDERS & came_from.keys())
        if built:
            routes[tool] = tuple(_route(came_from, built[0]))
    return routes


def _route(came_from: Mapping[str, str | None], goal: str) -> list[str]:
    """Return the nodes from where a walk started to *goal*."""
    route: list[str] = []
    step: str | None = goal
    while step is not None:
        route.append(step)
        step = came_from[step]
    return route[::-1]
