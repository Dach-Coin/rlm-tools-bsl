"""Обнаружение BSL не заходит в каталоги сборочного мусора (node_modules, .git, .pnpm-store)."""

from __future__ import annotations

from pathlib import Path

from rlm_tools_bsl._fastwalk import bsl_files, skip_dir

VENDOR_DIRS = (".git", "node_modules", ".pnpm-store", ".venv", "__pycache__", ".opencode", "dist.egg-info")


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")


def test_skips_vendor_directories(tmp_path: Path) -> None:
    _touch(tmp_path / "Documents" / "Заказ" / "Ext" / "ObjectModule.bsl")
    _touch(tmp_path / "CommonModules" / "Общий" / "Ext" / "Module.bsl")
    for vendor in VENDOR_DIRS:
        _touch(tmp_path / vendor / "pkg" / "Ignored.bsl")

    found = bsl_files(tmp_path)

    assert [path.relative_to(tmp_path).as_posix() for path in found] == [
        "CommonModules/Общий/Ext/Module.bsl",
        "Documents/Заказ/Ext/ObjectModule.bsl",
    ]


def test_same_list_and_order_as_rglob_without_vendor_dirs(tmp_path: Path) -> None:
    for name in ("Б.bsl", "a.bsl", "Documents/Заказ/Ext/ObjectModule.bsl"):
        _touch(tmp_path / name)

    assert bsl_files(tmp_path) == sorted(tmp_path.rglob("*.bsl"))


def test_nested_vendor_chain_is_pruned_at_the_first_level(tmp_path: Path) -> None:
    """pnpm раскладывает зависимости цепочкой node_modules/node_modules — обход не идёт вглубь."""
    deep = tmp_path
    for _ in range(40):
        deep = deep / "node_modules" / "pkg"
    _touch(deep / "Ignored.bsl")
    _touch(tmp_path / "Documents" / "Заказ" / "Ext" / "ObjectModule.bsl")

    found = bsl_files(tmp_path)

    assert len(found) == 1
    assert found[0].name == "ObjectModule.bsl"


def test_find_files_honours_suffix_and_skip_dir() -> None:
    assert skip_dir("node_modules")
    assert skip_dir(".PNPM-STORE")
    assert skip_dir("some.egg-info")
    assert not skip_dir("Documents")
