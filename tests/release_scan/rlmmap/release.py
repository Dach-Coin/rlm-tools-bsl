"""Выпуски с PyPI: каждый ставится в своё окружение. Исходники для колонки «Код» - с GitHub."""

from __future__ import annotations

import http.client
import io
import json
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
import zlib
from pathlib import Path

from .server import program

REPO = "https://github.com/Dach-Coin/rlm-tools-bsl"
PYPI = "https://pypi.org/pypi/rlm-tools-bsl/json"


class Unavailable(Exception):
    """Выпуск не получить: сеть, PyPI или GitHub. Сама проверка при этом исправна."""


def fetch(url: str) -> bytes:
    """Скачать с тремя попытками: сеть раннера иногда подводит."""
    for attempt in range(3):
        try:
            ask = urllib.request.Request(url, headers={"User-Agent": "rlm-tools-bsl-map"})
            with urllib.request.urlopen(ask, timeout=60) as r:
                return r.read()
        except (OSError, http.client.HTTPException) as exc:
            if attempt == 2 or getattr(exc, "code", None) == 404:
                raise Unavailable(f"Не удалось скачать {url}: {exc}") from exc
            time.sleep(5)
    return b""


def vkey(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def published(below: str | None = None, same: bool = False) -> str:
    """Последний выпуск на PyPI; below - строго раньше этой версии.

    same: годится и сама эта версия. Номер в исходниках между выпусками совпадает с последним выпуском, с ним сборку
    и сравнивают. Задаче выпуска это не подходит: повторённая после публикации, она сравнила бы выпуск с самим собой."""
    try:
        files = json.loads(fetch(PYPI))["releases"].items()
        ready = [v for v, f in files if re.fullmatch(r"\d+\.\d+\.\d+", v) and any(not x.get("yanked") for x in f)]
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise Unavailable(f"PyPI ответил не тем, что ожидалось: {type(exc).__name__} {exc}") from exc
    ready = [v for v in ready if below is None or vkey(v) < vkey(below) or same and vkey(v) == vkey(below)]
    if not ready:
        raise Unavailable("На PyPI нет подходящего выпуска.")
    return max(ready, key=vkey)


def install(what: str, dest: Path) -> Path:
    """Отдельное окружение Python с пакетом: версия с PyPI или каталог исходников."""
    if not (dest / "ready").is_file():
        print(f"  ставлю {what}", flush=True)
        shutil.rmtree(dest, ignore_errors=True)
        pip = [program(dest, "python"), "-m", "pip", "install", "-q", "--disable-pip-version-check", what]
        for argv in ([sys.executable, "-m", "venv", str(dest)], pip):
            try:
                r = subprocess.run(
                    argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise Unavailable(f"Не удалось поставить {what}: {exc}") from exc
            if r.returncode:
                raise Unavailable(f"Не удалось поставить {what}:\n{(r.stderr or r.stdout)[-1500:]}")
        (dest / "ready").write_text(what, encoding="utf-8")
    return dest


def get(version: str, cache: Path) -> Path:
    return install(f"rlm-tools-bsl=={version}", cache / f"venv-{version}")


def version_of(venv: Path) -> str:
    code = "import importlib.metadata as m; print(m.version('rlm-tools-bsl'))"
    r = subprocess.run([program(venv, "python"), "-c", code], capture_output=True, text=True, timeout=60)
    return r.stdout.strip()


def source(version: str, cache: Path) -> Path | None:
    """Исходники выпуска. Нужны только карте, поэтому без них прогон продолжается."""
    dest = cache / f"source-{version}"
    if dest.is_dir():
        return dest
    part = dest.with_suffix(".part")
    shutil.rmtree(part, ignore_errors=True)
    try:
        data = fetch(f"https://codeload.github.com/Dach-Coin/rlm-tools-bsl/tar.gz/refs/tags/v{version}")
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for m in tar:
                rel = m.name.partition("/")[2]
                if m.isfile() and rel.startswith(("src/", "tests/", "docs/")) and ".." not in rel.split("/"):
                    p = part / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(tar.extractfile(m).read())  # type: ignore[union-attr]
        part.rename(dest)
    except (Unavailable, OSError, EOFError, tarfile.TarError, zlib.error) as exc:
        print(f"  исходники {version} не скачались, на карте не будет колонки «Код»: {exc}")
        return None
    return dest
