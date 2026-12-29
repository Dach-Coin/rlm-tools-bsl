"""Запуск своего rlm-tools-bsl по stdio и вызовы к нему. Настройки, реестр и индексы пользователя не затрагиваются."""

from __future__ import annotations

import contextlib
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import weakref
from pathlib import Path
from typing import Any

WIN = os.name == "nt"
# Настройки пользователя, которые меняют ответы. Прокси увёл бы запросы к своему же серверу HTTP с этого компьютера.
FOREIGN = ("RLM_", "OPENAI_", "ANTHROPIC_", "PYTHON", "GIT_", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
# Свои хуки и списки игнорируемых файлов тоже: из-за них эталон не закоммитить.
PLAIN_GIT = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
# Печатает результат как JSON; отказ помощника отличается от ответа первым символом.
PRELUDE = """import json
def _show(f):
    try:
        v = f(); t = json.dumps(v, ensure_ascii=False, default=str)
    except Exception as e:
        t = '!' + type(e).__name__ + ': ' + str(e)
    print(t)
"""


def bins(venv: Path) -> Path:
    return venv / ("Scripts" if WIN else "bin")


def program(venv: Path, name: str) -> str:
    return str(bins(venv) / (name + (".exe" if WIN else "")))


def clean_env(home: Path, more: dict[str, str] | None = None) -> dict[str, str]:
    """Окружение без настроек RLM_* и ключей LLM: ответы не зависят от машины, а свои индексы и реестр не трогаются."""
    home.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(FOREIGN)} | PLAIN_GIT
    env.update({k: str(home) for k in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA")})
    env.update(RLM_INDEX_DIR=str(home / "index"), RLM_CONFIG_FILE=str(home / "service.json"))
    env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    if not WIN:
        env["LC_ALL"] = "C.UTF-8"  # как в образе Docker проекта
    return {**env, **(more or {})}


def remove(path: Path) -> None:
    """Удалить временную папку. Windows отпускает файлы завершённого процесса не сразу, поэтому попыток несколько."""
    for wait in (0, 0, 0.5, 1, 3):
        time.sleep(wait)
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return
        for p in path.rglob("*") if WIN else ():  # объекты git доступны только для чтения, такие Windows не удаляет
            with contextlib.suppress(OSError):
                p.chmod(0o600)
    print(f"Временная папка не удалилась: {path}")


def crashed(code: Any) -> bool:
    """Код возврата упавшей программы: сигнал или исключение Windows. Обычный отказ - это 1 или 2."""
    return isinstance(code, int) and (code < 0 or code >= 0xC0000000)


class Down(RuntimeError):
    """Программа упала или зависла: это не сбой проверки, и повтором прогона он не снимается."""


def command(argv: list[str], env: dict[str, str], cwd: Path, timeout: float = 120) -> subprocess.CompletedProcess:
    """Команда с пределом времени. Дольше предела или с кодом падения - Down."""
    name = " ".join([Path(argv[0]).stem, *argv[1:3]])
    left = Server.until - time.monotonic()
    if left <= 0:
        raise Down(f"{name}: время прогона вышло, команда не запускалась")
    limit = min(timeout, max(left, 1))
    try:
        r = subprocess.run(
            argv,
            env=env,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=limit,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as exc:
        raise Down(f"{name}: команда не завершилась за {limit:.0f} с") from exc
    if crashed(r.returncode):
        raise Down(f"{name}: команда упала, код {r.returncode}: {(r.stderr or r.stdout)[-500:]}")
    return r


class Server:
    until = float("inf")  # когда кончается время прогона: дальше сервер считается зависшим
    cancelled = False
    running: weakref.WeakSet[Server] = weakref.WeakSet()

    @classmethod
    def cancel(cls) -> None:
        """Прогон отменён: на уборку остаются секунды, поэтому серверы завершаем, а новые не запускаем."""
        cls.cancelled, cls.until = True, 0
        for sv in list(cls.running):
            sv.p.kill()

    def __init__(self, argv: list[str], home: Path, more: dict[str, str] | None = None):
        if Server.cancelled:
            raise Down("прогон отменён")
        self.home, self.env, self.n, self.late = home, clean_env(home, more), 0, 0
        self.silent = 0  # сколько вызовов осталось без ответа
        self.junk: list[str] = []
        self.lines: queue.Queue[dict | None] = queue.Queue()
        self.err = open(home / "server.err", "ab")
        self.p = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.err, env=self.env, cwd=home
        )
        Server.running.add(self)
        threading.Thread(target=self._read, daemon=True).start()
        hello = {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "rlm-map", "version": "1"},
        }
        self.info = self.rpc("initialize", hello).get("result", {})
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read(self) -> None:
        with self.p.stdout as out:  # type: ignore[union-attr]
            for line in out:
                try:
                    m = json.loads(line)
                except ValueError:
                    m = None
                if isinstance(m, dict):
                    self.lines.put(m)
                else:
                    self.junk.append(line.decode("utf-8", "replace")[:300])
        self.lines.put(None)  # вывод закрыт: ответов больше не будет

    def send(self, message: dict[str, Any]) -> None:
        try:
            self.p.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode())  # type: ignore[union-attr]
            self.p.stdin.flush()  # type: ignore[union-attr]
        except (OSError, ValueError):
            pass  # процесс уже завершился: это покажет следующий вызов

    def halt(self, why: str) -> None:
        self.err.write(f"{why}, сканер его остановил\n".encode())
        self.err.flush()
        self.p.kill()

    def rpc(self, method: str, params: dict[str, Any] | None = None, timeout: float = 90) -> dict[str, Any]:
        """Ответ сервера; {"silent": …} - не дождались, {"dead": код} - процесс завершился."""
        slow = "время прогона вышло, сервер отвечает слишком долго"
        if time.monotonic() > Server.until and self.alive():  # отвечает, но так медленно, что прогон не закончить
            self.late += 1
            self.halt(slow)
            return {"silent": slow}
        self.n += 1
        n, start = self.n, time.monotonic()
        self.send({"jsonrpc": "2.0", "id": n, "method": method, "params": params or {}})
        end = start + min(timeout, max(Server.until - start, 1))
        while True:
            try:
                if time.monotonic() > end:  # уведомления идут, а ответа нет
                    raise queue.Empty
                m = self.lines.get(timeout=max(0.01, end - time.monotonic()))
            except queue.Empty:
                self.late, self.silent = self.late + 1, self.silent + 1
                over = time.monotonic() > Server.until
                if (self.late > 1 or over) and self.alive():  # завис: дальше каждый вызов ждал бы столько же
                    self.halt(slow if over else "сервер дважды подряд не ответил")
                return {"silent": f"нет ответа за {time.monotonic() - start:.0f} с"}
            if m is None:
                self.lines.put(None)
                try:
                    return {"dead": self.p.wait(5)}
                except subprocess.TimeoutExpired:  # вывод закрыт, ответов больше не будет, а процесс остался
                    self.p.kill()
                    return {"dead": self.p.wait()}
            if m.get("id") == n and ("result" in m or "error" in m):  # иначе это запрос сервера, а не ответ
                self.late = 0
                return m

    def tool(self, name: str, args: dict[str, Any], timeout: float = 90) -> tuple[bool, str]:
        """Ответ инструмента MCP: признак отказа и текст."""
        r = self.rpc("tools/call", {"name": name, "arguments": args}, timeout)
        if "result" in r:
            x = r["result"]
            return bool(x.get("isError")), "\n".join(c.get("text", "") for c in x.get("content", []))
        if "error" in r:
            return True, str(r["error"].get("message"))
        return True, r["silent"] if "silent" in r else f"сервер завершился, код {r['dead']}: {self.tail()}"

    def tail(self, limit: int = 600) -> str:
        """Почему сервер остановился: последние строки журнала."""
        return (self.home / "server.err").read_text(encoding="utf-8", errors="replace").strip()[-limit:]

    def alive(self) -> bool:
        return self.p.poll() is None

    def close(self) -> int | None:
        """Закрыть ввод и дождаться выхода. None - не вышел сам."""
        code: int | None
        try:
            self.p.stdin.close()  # type: ignore[union-attr]
        except OSError:
            pass
        try:
            code = self.p.wait(15)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait(10)
            code = None
        self.err.close()
        return code


def serve(venv: Path, *args: str) -> list[str]:
    return [program(venv, "python"), "-m", "rlm_tools_bsl", *args]


class Session:
    """Открытая сессия rlm_start: помощники вызываются обычным кодом через rlm_execute."""

    def __init__(self, server: Server, root: Path, **more: Any):
        self.s, self.root = server, root
        limits = {"max_execute_calls": 100000, "max_output_chars": 100000, "execution_timeout_seconds": 60}
        args = {"path": str(root), "query": "обзор", "domains": "весь каталог", **limits, **more}
        self.bad, text = server.tool("rlm_start", args)
        self.start: dict[str, Any] = answer(text)
        self.id = self.start.get("session_id", "")
        if self.id:
            self.run(PRELUDE)

    def run(self, code: str, timeout: float = 90) -> dict[str, Any]:
        bad, text = self.s.tool("rlm_execute", {"session_id": self.id, "code": code}, timeout)
        v = answer(text)
        return {**v, "error": "isError: true, а ошибки в ответе нет"} if bad and not v.get("error") else v

    def show(self, expr: str, timeout: float = 90) -> str:
        r = self.run(f"_show(lambda: {expr})", timeout)
        return "!" + str(r["error"]) if r.get("error") else (r.get("stdout") or "").rstrip("\n")


def answer(text: str) -> dict[str, Any]:
    try:
        v = json.loads(text)
    except ValueError:
        v = None
    return v if isinstance(v, dict) else {"error": text or "пустой ответ"}


def traces(text: str) -> list[str]:
    """Последние строки трассировок из журнала: внутренний сбой, после которого процесс мог и остаться."""
    return re.findall(r"(?m)^Traceback \(most recent call last\):\n(?:[ \t].*\n|\n)*(\S.*)", text)[:3]
