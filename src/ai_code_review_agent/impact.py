"""Diff -> AST -> call graph -> impacted context.

The reviewer already receives a diff, but a diff cannot show that a caller
three files away now passes the wrong thing. This module parses the hunk
headers to find changed line ranges, uses :mod:`ast` to find the functions
those lines belong to, and walks the project to find who calls them. The
result is a small, targeted context block instead of the whole repository.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path

SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "build",
    "dist",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    "site-packages",
}
HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
CONTEXT_BUDGET = 24_000
MAX_CALLERS = 40


@dataclass
class ChangedFunction:
    path: str
    name: str
    start: int
    end: int
    source: str
    added: bool = False

    @property
    def location(self) -> str:
        return f"{self.path}:{self.start}-{self.end}"


@dataclass
class CallSite:
    name: str
    line: int


@dataclass
class FunctionNode:
    path: str
    module: str
    name: str
    start: int
    end: int
    source: str
    calls: list[CallSite] = field(default_factory=list)


@dataclass
class ModuleInfo:
    path: str
    module: str
    imports: dict[str, str] = field(default_factory=dict)
    from_imports: dict[str, tuple[str, str]] = field(default_factory=dict)
    functions: list[FunctionNode] = field(default_factory=list)


@dataclass
class Caller:
    target: str
    path: str
    function: str
    line: int
    start: int
    end: int
    source: str

    @property
    def location(self) -> str:
        return f"{self.path}:{self.start}-{self.end}"


@dataclass
class Impact:
    changed: list[ChangedFunction] = field(default_factory=list)
    callers: list[Caller] = field(default_factory=list)
    truncated: bool = False

    @property
    def empty(self) -> bool:
        return not self.changed and not self.callers

    @property
    def files(self) -> list[str]:
        seen: list[str] = []
        for item in [*self.changed, *self.callers]:
            if item.path not in seen:
                seen.append(item.path)
        return seen


def estimate_tokens(text: str) -> int:
    """Cheap, provider-agnostic estimate used when the API reports no usage."""
    return max(1, round(len(text) / 4))


@dataclass
class FileChange:
    """New-side line ranges a file's hunks touch, and which lines were added."""

    ranges: list[tuple[int, int]] = field(default_factory=list)
    added: list[tuple[int, int]] = field(default_factory=list)


def _merge_range(ranges: list[tuple[int, int]], line: int) -> None:
    if ranges and ranges[-1][1] + 1 == line:
        ranges[-1] = (ranges[-1][0], line)
    else:
        ranges.append((line, line))


def parse_diff(diff: str) -> dict[str, FileChange]:
    """Map each touched file to hunk spans and added lines."""
    files: dict[str, FileChange] = {}
    current: FileChange | None = None
    new_line = 0
    in_hunk = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            current = None
            in_hunk = False
            continue
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target == "/dev/null":
                current = None
            else:
                if target.startswith("b/"):
                    target = target[2:]
                current = files.setdefault(target, FileChange())
            in_hunk = False
            continue
        if line.startswith("--- ") or line.startswith("index "):
            continue
        match = HUNK_RE.match(line)
        if match and current is not None:
            start = int(match.group(1))
            count = int(match.group(2)) if match.group(2) is not None else 1
            current.ranges.append((start, start + max(count - 1, 0)))
            new_line = start
            in_hunk = True
            continue
        if not in_hunk or current is None:
            continue
        if line.startswith("\\"):
            continue
        if line.startswith("+"):
            _merge_range(current.added, new_line)
            new_line += 1
        elif line.startswith("-"):
            continue
        else:
            new_line += 1
    return files


def parse_diff_ranges(diff: str) -> dict[str, list[tuple[int, int]]]:
    """Map each touched file to the new-side line ranges its hunks cover."""
    return {path: change.ranges for path, change in parse_diff(diff).items()}


def module_name(path: str) -> str:
    value = path.replace("\\", "/")
    if value.endswith(".py"):
        value = value[: -len(".py")]
    if value.endswith("/__init__"):
        value = value[: -len("/__init__")]
    return value.replace("/", ".")


class _Collector(ast.NodeVisitor):
    """Collect function spans and the calls made inside each function."""

    def __init__(self, source: str, path: str) -> None:
        self.source = source
        self.path = path
        self.module = module_name(path)
        self.scope: list[str] = []
        self.active: list[FunctionNode] = []
        self.functions: list[FunctionNode] = []

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        qualified = ".".join([*self.scope, node.name])
        end = getattr(node, "end_lineno", node.lineno) or node.lineno
        function = FunctionNode(
            path=self.path,
            module=self.module,
            name=qualified,
            start=node.lineno,
            end=end,
            source=ast.get_source_segment(self.source, node) or "",
        )
        self.functions.append(function)
        self.scope.append(node.name)
        self.active.append(function)
        self.generic_visit(node)
        self.active.pop()
        self.scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:  # noqa: N802 - ast API
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:  # noqa: N802 - ast API
        self._visit_function(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:  # noqa: N802 - ast API
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_Call(self, node: ast.Call) -> None:  # noqa: N802 - ast API
        if self.active:
            name = _call_name(node.func)
            if name:
                self.active[-1].calls.append(CallSite(name=name, line=node.lineno))
        self.generic_visit(node)


def _call_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        head = _call_name(node.value)
        return f"{head}.{node.attr}" if head else node.attr
    return None


def functions_in(source: str, path: str) -> list[FunctionNode]:
    """Parse source and return every function/method with its span."""
    tree = ast.parse(source)
    collector = _Collector(source, path)
    collector.visit(tree)
    return collector.functions


def _collect_imports(tree: ast.AST, package: str) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
    imports: dict[str, str] = {}
    from_imports: dict[str, tuple[str, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports[alias.asname or alias.name.split(".")[0]] = alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".") if package else []
                parts = parts[: max(0, len(parts) - (node.level - 1))]
                base = ".".join([*parts, node.module] if node.module else parts)
            else:
                base = node.module or ""
            for alias in node.names:
                if alias.name == "*":
                    continue
                from_imports[alias.asname or alias.name] = (base, alias.name)
    return imports, from_imports


def iter_python_files(root: str | Path) -> list[Path]:
    """Yield project Python files, skipping virtualenvs, caches and tests."""
    base = Path(root)
    found: list[Path] = []
    for path in base.rglob("*.py"):
        relative = path.relative_to(base)
        parts = relative.parts
        if any(part in SKIP_DIRS for part in parts[:-1]):
            continue
        if parts[0] in {"tests", "test", "examples"}:
            continue
        if parts[-1].startswith("test_") or parts[-1] == "conftest.py":
            continue
        found.append(path)
    return sorted(found)


def build_call_graph(root: str | Path) -> list[ModuleInfo]:
    """Parse every project file once: definitions, imports, and call sites."""
    base = Path(root)
    modules: list[ModuleInfo] = []
    for path in iter_python_files(base):
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source)
        except (OSError, SyntaxError, UnicodeError):
            continue
        relative = path.relative_to(base).as_posix()
        info = ModuleInfo(path=relative, module=module_name(relative))
        if relative.endswith("__init__.py"):
            package = info.module
        else:
            package = info.module.rsplit(".", 1)[0] if "." in info.module else ""
        info.imports, info.from_imports = _collect_imports(tree, package)
        try:
            info.functions = functions_in(source, relative)
        except SyntaxError:  # pragma: no cover - already parsed above
            continue
        modules.append(info)
    return modules


def _definitions(modules: list[ModuleInfo]) -> dict[str, FunctionNode]:
    return {f"{module.path}:{function.name}": function for module in modules for function in module.functions}


def _match_in(module: ModuleInfo | None, name: str) -> list[FunctionNode]:
    if module is None:
        return []
    return [function for function in module.functions if function.name.split(".")[-1] == name]


def resolve_call(call_name: str, module: ModuleInfo, modules: dict[str, ModuleInfo], index: dict[str, FunctionNode]) -> list[FunctionNode]:
    """Best-effort resolution of a call expression to function definitions.

    This deliberately stays syntactic: same module, explicit imports, and a
    bare-name fallback. Dynamic dispatch is out of scope, so callers may be
    missed; the context block says so.
    """
    parts = call_name.split(".")
    matches: list[FunctionNode] = []

    if len(parts) == 1:
        name = parts[0]
        matches.extend(f for f in module.functions if f.name.split(".")[-1] == name)
        if name in module.from_imports:
            base, attr = module.from_imports[name]
            matches.extend(_match_in(modules.get(base), attr))
            matches.extend(_match_in(modules.get(f"{base}.{attr}"), attr))
        if not matches:
            matches.extend(function for function in index.values() if function.name.split(".")[-1] == name)
    else:
        head, attr = parts[0], parts[-1]
        targets: list[str] = []
        if head in module.imports:
            targets.append(module.imports[head])
        if head in module.from_imports:
            base, imported = module.from_imports[head]
            targets.append(f"{base}.{imported}")
        for target in targets:
            matches.extend(_match_in(modules.get(target), attr))
        if not matches:
            for candidate in modules.values():
                if candidate.module.split(".")[-1] == head:
                    matches.extend(_match_in(candidate, attr))
        if not matches:
            matches.extend(function for function in index.values() if function.name.split(".")[-1] == attr)

    unique: dict[str, FunctionNode] = {}
    for function in matches:
        unique.setdefault(f"{function.path}:{function.name}", function)
    return list(unique.values())


def find_callers(
    modules: list[ModuleInfo],
    targets: set[tuple[str, str]],
    *,
    depth: int = 1,
    max_callers: int = MAX_CALLERS,
) -> tuple[list[Caller], bool]:
    """Find functions that call any target, up to ``depth`` hops."""
    by_module = {module.module: module for module in modules}
    index = _definitions(modules)
    callers: list[Caller] = []
    seen: set[tuple[str, str, str, str, int]] = set()
    frontier = set(targets)
    expanded = set(targets)

    for _ in range(max(depth, 1)):
        next_frontier: set[tuple[str, str]] = set()
        for module in modules:
            for function in module.functions:
                for site in function.calls:
                    for callee in resolve_call(site.name, module, by_module, index):
                        if (callee.path, callee.name) not in frontier:
                            continue
                        if (function.path, function.name) == (callee.path, callee.name):
                            continue  # recursion
                        key = (function.path, function.name, callee.path, callee.name, site.line)
                        if key in seen:
                            continue
                        seen.add(key)
                        callers.append(
                            Caller(
                                target=callee.name,
                                path=function.path,
                                function=function.name,
                                line=site.line,
                                start=function.start,
                                end=function.end,
                                source=function.source,
                            )
                        )
                        next_frontier.add((function.path, function.name))
        expanded |= frontier
        frontier = next_frontier - expanded
        if not frontier:
            break

    callers.sort(key=lambda c: (c.target, c.path, c.line))
    truncated = len(callers) > max_callers
    return callers[:max_callers], truncated


def _fully_added(start: int, end: int, added: list[tuple[int, int]]) -> bool:
    """True when every line of a span is a '+' line already shown in the diff."""
    line = start
    for first, last in added:
        if first > line:
            return False
        if first <= line <= last:
            line = last + 1
        if line > end:
            return True
    return line > end


def analyze_diff(diff: str, root: str | Path = ".", *, depth: int = 1, max_callers: int = MAX_CALLERS) -> Impact:
    """Locate changed functions for a diff and the project code that calls them."""
    base = Path(root)
    files = parse_diff(diff)
    changed: list[ChangedFunction] = []
    for path, change in files.items():
        if not path.endswith(".py"):
            continue
        target = base / path
        if not target.is_file():
            continue
        try:
            source = target.read_text(encoding="utf-8", errors="replace")
            functions = functions_in(source, path)
        except (OSError, SyntaxError, UnicodeError):
            continue
        for function in functions:
            if any(_overlaps(function.start, function.end, start, end) for start, end in change.ranges):
                changed.append(
                    ChangedFunction(
                        path=path,
                        name=function.name,
                        start=function.start,
                        end=function.end,
                        source=function.source,
                        added=_fully_added(function.start, function.end, change.added),
                    )
                )

    seen: set[tuple[str, str, int]] = set()
    unique_changed: list[ChangedFunction] = []
    for function in changed:
        key = (function.path, function.name, function.start)
        if key not in seen:
            seen.add(key)
            unique_changed.append(function)

    modules = build_call_graph(base)
    targets = {(function.path, function.name) for function in unique_changed}
    callers, truncated = find_callers(modules, targets, depth=depth, max_callers=max_callers)
    return Impact(changed=unique_changed, callers=callers, truncated=truncated)


def _overlaps(start_a: int, end_a: int, start_b: int, end_b: int) -> bool:
    return start_a <= end_b and start_b <= end_a


def impact_context(impact: Impact, *, budget: int = CONTEXT_BUDGET) -> str:
    """Render the changed functions and their callers for the model."""
    if impact.empty:
        return ""

    lines: list[str] = ["# Impact analysis (from AST + call graph)"]
    if impact.changed:
        lines.append("\n## Changed functions")
        for function in impact.changed:
            label = ", fully visible in the diff" if function.added else ""
            lines.append(f"- {function.name} ({function.path}:{function.start}-{function.end}{label})")

    if impact.callers:
        lines.append("\n## Callers of changed functions")
        for caller in impact.callers:
            lines.append(
                f"- {caller.function} ({caller.path}:{caller.start}-{caller.end}) "
                f"calls {caller.target} at line {caller.line}"
            )

    body: list[str] = []
    size = len("\n".join(lines))
    for function in impact.changed:
        if function.added:
            # The diff already contains every line; sending it again doubles
            # the prompt for no new information.
            continue
        block = f"\n### Changed: {function.path}::{function.name}\n```python\n{function.source}\n```"
        if size + len(block) > budget:
            break
        body.append(block)
        size += len(block)

    for caller in impact.callers:
        block = (
            f"\n### Caller: {caller.path}::{caller.function} (calls {caller.target})\n"
            f"```python\n{caller.source}\n```"
        )
        if size + len(block) > budget:
            break
        body.append(block)
        size += len(block)

    header = "\n".join(lines)
    note = ""
    expected = sum(1 for function in impact.changed if not function.added) + len(impact.callers)
    if impact.truncated:
        note = "\n\n(Caller list truncated; this is a subset of the impact.)"
    elif len(body) < expected:
        note = "\n\n(Some bodies omitted to stay within the context budget.)"
    return header + "\n" + "".join(body) + note
