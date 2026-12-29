"""Где в исходниках пакета живёт каждый помощник и инструмент и что он вызывает."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

from .units import READS


# методы встроенных типов: append у списка - не append из кода проекта
COMMON = {m for k in (list, dict, set, str, bytes) for m in dir(k)}


def run(root: Path, tools: dict[str, dict]) -> dict[str, Any]:
    src = next(
        (p for p in (root / "src/rlm_tools_bsl", root / "rlm_tools_bsl", root) if (p / "server.py").is_file()), None
    )
    if src is None:
        return {"tools": {}}
    where: dict[str, tuple[str, ast.AST]] = {}
    for p in sorted(src.glob("*.py")):
        try:
            tree = ast.parse(p.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                old = where.get(n.name)
                if old is None or p.name == "bsl_helpers.py" and old[0] != "bsl_helpers.py" and n.name in READS:
                    where[n.name] = (p.name, n)
    texts = (
        {p.stem: p.read_text(encoding="utf-8", errors="replace") for p in (root / "tests").glob("test_*.py")}
        if (root / "tests").is_dir()
        else {}
    )
    docs = (
        {p.name: p.read_text(encoding="utf-8", errors="replace") for p in (root / "docs").glob("*.md")}
        if (root / "docs").is_dir()
        else {}
    )
    out: dict[str, Any] = {}
    for name in tools:
        if name not in where:
            continue
        file, node = where[name]
        rel = lambda f, line: {"file": f"src/rlm_tools_bsl/{f}", "line": line}  # noqa: E731
        chain = [{**rel(file, node.lineno), "name": name, "depth": 0, "end": node.end_lineno}]
        seen, level = {name}, [(node, 1)]
        while level and len(chain) < 14:
            n, depth = level.pop(0)
            called = dict.fromkeys(
                c.func.id if isinstance(c.func, ast.Name) else c.func.attr
                for c in ast.walk(n)
                if isinstance(c, ast.Call)
                and (isinstance(c.func, ast.Name) or isinstance(c.func, ast.Attribute) and c.func.attr not in COMMON)
            )
            for c in called:
                if (
                    c in where
                    and c not in seen
                    and not c.startswith("__")
                    and where[c][0] != "test"
                    and len(chain) < 14
                    and (depth == 1 or where[c][0] != file)
                ):
                    seen.add(c)
                    f, x = where[c]
                    chain.append({**rel(f, x.lineno), "name": c, "depth": depth, "end": x.end_lineno})
                    if depth < 2:
                        level.append((x, depth + 1))
        args = {a.arg: a.lineno for a in [*node.args.args, *node.args.kwonlyargs]}  # type: ignore[attr-defined]
        rx = re.compile(rf"\b{name}\b")
        out[name] = {
            "description": tools[name]["description"],
            "handler": {**rel(file, node.lineno), "name": name},
            "chain": chain,
            "tables": {t: {"at": f"src/rlm_tools_bsl/{file}:{node.lineno}"} for t in READS.get(name, [])},
            "params": {
                p: {"at": f"src/rlm_tools_bsl/{file}:{args[p]}", "read": True}
                for p in tools[name]["params"]
                if p in args
            },
            "tests": sum(bool(rx.search(t)) for t in texts.values()),
            "docs": [d for d, t in docs.items() if rx.search(t)],
        }
    return {"tools": out}
