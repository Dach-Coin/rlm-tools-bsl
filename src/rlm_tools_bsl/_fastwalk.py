"""Discovery of ``.bsl`` files that never descends into vendor directories.

``Path.rglob("*.bsl")`` walks every directory under the configuration root, including the ones that
never hold configuration sources: ``.git``, ``node_modules``, ``.venv`` and the ``.pnpm-store``
layout where pnpm keeps chained nested ``node_modules``. On a working directory with a package
store this is hundreds of thousands of entries instead of thousands of modules, and entries whose
path exceeds the Windows limit answer ``OSError`` for each of them: a check that normally takes
seconds runs for hours while the progress is zero.

The walker below returns the same files in the same order as ``sorted(Path(root).rglob("*.bsl"))``
minus that vendor noise, and treats an unreadable entry (long path, permissions, broken directory)
as absent instead of failing the whole scan.
"""

from __future__ import annotations

import os
from pathlib import Path

# Directories that never contain configuration sources. Inside them the entry count makes the walk
# dominate the operation, so they are pruned before their contents are read.
SKIP_DIRS = frozenset(
    {
        ".cache",
        ".claude",
        ".dsh",
        ".dsh_better_edit",
        ".git",
        ".hg",
        ".hermes",
        ".idea",
        ".mypy_cache",
        ".npm-cache",
        ".opencode",
        ".pnpm",
        ".pnpm-store",
        ".pytest_cache",
        ".ruff_cache",
        ".svn",
        ".tmp",
        ".tox",
        ".venv",
        ".vscode",
        ".yarn",
        "__pycache__",
        "bower_components",
        "node_modules",
        "venv",
    }
)

SKIP_SUFFIXES = frozenset({".egg-info"})


def skip_dir(name: str) -> bool:
    """True for directory names that hold vendor/build output rather than configuration sources."""
    folded = name.casefold()
    return folded in SKIP_DIRS or any(folded.endswith(suffix) for suffix in SKIP_SUFFIXES)


def find_files(base_path: str | Path, suffix: str) -> list[str]:
    """Paths of files ending with *suffix*; vendor directories are pruned, unreadable entries skipped."""
    root = os.fspath(Path(base_path))
    suffix = suffix.casefold()
    found: list[str] = []
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if not skip_dir(entry.name):
                                stack.append(entry.path)
                        elif entry.name.casefold().endswith(suffix):
                            found.append(entry.path)
                    except OSError:
                        # Windows refuses paths over the limit (WinError 1921) and offline entries:
                        # such an entry cannot be indexed either, so it is skipped rather than raised.
                        continue
        except OSError:
            continue
    return found


def bsl_files(base_path: str | Path) -> list[Path]:
    """Same list and order as ``sorted(Path(base_path).rglob("*.bsl"))``, without vendor directories."""
    return sorted(Path(path) for path in find_files(base_path, ".bsl"))
