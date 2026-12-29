"""Стенды: одна и та же конфигурация в разных условиях."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from . import model
from .server import PLAIN_GIT, Down, Server, Session, command, program, serve

if TYPE_CHECKING:
    from .lab import Lab

HERE = Path(__file__).resolve().parent
STANDS = {
    "cf": "Выгрузка Конфигуратора, индекс построен",
    "cf-live": "Выгрузка Конфигуратора без индекса",
    "edt": "Проект 1C:EDT, индекс построен",
    "edt-live": "Проект 1C:EDT без индекса",
    "ext": "Сессия в каталоге расширения",
}


def edt_files() -> dict[str, bytes]:
    """Проекты Demo и DemoExt: их сделала сама 1C:EDT импортом той же эталонной выгрузки."""
    files = json.loads((HERE / "edt.json").read_text(encoding="utf-8"))
    return {k: base64.b64decode(v["base64"]) if isinstance(v, dict) else v.encode("utf-8") for k, v in files.items()}


def write(root: Path, files: dict[str, str | bytes]) -> None:
    for rel, body in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body if isinstance(body, bytes) else body.encode("utf-8"))


def lay(where: Path, edt: bool) -> tuple[Path, Path]:
    """Основная конфигурация и расширение рядом."""
    if edt:
        for k, v in edt_files().items():
            head, _, rest = k.partition("/")
            write(where / ("main" if head == "Demo" else "ext"), {rest: v})
        return where / "main", where / "ext"
    write(where / "main", model.dump_files())
    write(where / "ext", model.extension_files())
    return where / "main", where / "ext"


def git(where: Path, *args: str) -> None:
    who = ["-c", "user.name=map", "-c", "user.email=map@localhost", "-c", "commit.gpgsign=false"]
    files = ["-c", "core.autocrlf=false", "-c", "core.quotepath=off"]
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")} | PLAIN_GIT
    subprocess.run(["git", *who, *files, *args], cwd=where, env=env, check=True, capture_output=True, timeout=300)


def commit(where: Path) -> None:
    git(where, "init", "-q")
    # attributes и ignore из $XDG_CONFIG_HOME/git git читает и при пустых настройках
    for name in ("core.attributesFile", "core.excludesFile"):
        git(where, "config", name, "")
    git(where, "add", "-A")
    git(where, "commit", "-qm", "эталон")


class Stand:
    """Проект на диске, сервер над ним и открытая сессия."""

    def __init__(self, name: str, venv: Path, box: Path, damage: dict[str, tuple[str, str]] | None = None):
        self.name, self.box = name, box / name
        self.main, self.ext = lay(self.box / "project", name.startswith("edt"))
        for path, (old, new) in (damage or {}).items():
            text = (self.main / path).read_text(encoding="utf-8")
            assert old in text, path
            write(self.main, {path: text.replace(old, new)})
        self.root = self.ext if name == "ext" else self.main
        self.server = Server(serve(venv), self.box / "home")
        self.built: subprocess.CompletedProcess | None = None
        self.session: Session

    def open(self, venv: Path) -> None:
        if not self.name.endswith("-live"):
            if shutil.which("git"):
                commit(self.box / "project")
            argv = [program(venv, "rlm-bsl-index"), "index", "build", str(self.root)]
            self.built = command(argv, self.server.env, self.server.home)
        self.session = Session(self.server, self.root)


def build(lab: Lab, venv: Path, box: Path) -> None:
    """Все стенды. Без основного проверять нечего, без любого другого пропадёт только его раздел."""
    for name, title in STANDS.items():
        s = Stand(name, venv, box)
        lab.servers.append(s.server)
        try:
            s.open(venv)
        except Down as exc:
            if name == "cf":
                raise
            lab.fallen.append(f"{title}: {exc}")
            continue
        if s.built is not None:
            lab.add(
                f"index.build.{name}",
                f"Индекс построен: {title}",
                s.built.returncode == 0,
                tool="rlm_index",
                param="action",
                area="index",
                sev="crit",
                cause="update-failed",
                expected="код возврата 0",
                actual=(s.built.stderr or s.built.stdout)[-700:],
            )
        opened = bool(s.session.id)
        lab.add(
            f"session.{name}",
            f"Сессия открылась: {title}",
            opened,
            tool="rlm_start",
            param="path",
            sev="crit",
            cause="server-wrong",
            expected="session_id",
            actual=json.dumps(s.session.start, ensure_ascii=False)[:900],
        )
        if opened:
            lab.stands[name] = s
        elif name == "cf":
            raise Down(f"сессия не открылась: {s.session.start}")
