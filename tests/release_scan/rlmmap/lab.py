"""Вызовы помощников на стендах и запись результатов проверок."""

from __future__ import annotations

import contextlib
import fnmatch
import json
import re
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .names import WORD
from .server import Down, Server, crashed, traces
from .stands import Stand
from .units import READS

AREAS = {
    "tool": "Инструмент",
    "param": "Параметр",
    "answer": "Формирование ответа",
    "index": "Индекс",
    "format": "CF и EDT",
    "contract": "Протокол",
    "source": "Исходный код",
}
LIMITS = ("limit", "details_limit", "top", "max_files", "max_results", "offset", "posting_calls_offset")
TYPES = {"True": "boolean", "False": "boolean", "None": "любой"}
# Время, номера и пути: меняются от запуска к запуску.
VOLATILE = r'("(?:elapsed_ms|total_elapsed_ms|rank|built_at|created_at|updated_at|last_used_at|mtime|index_age_days|pid|git_head_commit)": )(?:"[^"]*"|[-\d.]+)'
HOME = re.compile(r"[/\\]+".join(re.escape(x.strip("/\\")) for x in Path.home().parts) + r"(?![\w.-])")
# Из этих слов программа составляет имена пометок: чего нет в ответе, что не прочитано, где он неточен, какой предел
# сработал. Пропавшая пометка - хороший знак. Имена взяты из исходников, это проверяет test_marks_are_named_by_the_program.
MARKS = "partial truncated unavailable unsupported unproven unresolved unreadable incomplete ignored skipped failed"
MARKS += " failures error errors warning warnings hint hints ambiguous budget cap not lost stale complete"
NOTES = "has_more precision slow_fallback runtime_filtered non_export_target extensions_included"  # имена целиком
MARK = re.compile(rf"(\w+_)?({MARKS.replace(' ', '|')})(_\w+)?|\w+_(reason|exact|available)|{NOTES.replace(' ', '|')}")
NOT_MARKS = {"target_hint", "from_hint", "to_hint", "hint_applied", "by_reason"}  # слово то же, а это данные


def hide(text: str) -> str:
    """Без путей этой машины: ответы попадают в карту и в тексты issue."""
    # в кавычках путь может быть с пробелами
    text = re.sub(r'(?<=")[^"\n]*[/\\]site-packages', "…/site-packages", text)
    text = re.sub(r"[^\s\"'<>]*[/\\]site-packages", "…/site-packages", text)
    return HOME.sub("~", re.sub(r"[^\s\"'<>]*rlm-map-\w+[/\\]+x\b", "~", text))


def norm(text: str) -> str:
    text = re.sub(r"[^\s\"'`(<>]*rlm-map-\w+(?:[/\\]+[\w-]+)*?[/\\]+project\b", "~", text)
    text = re.sub(r'("session_id": )"[^"]*"', r'\g<1>""', text)
    text = re.sub(r"([/\\](?:index|cache)[/\\]+)[0-9a-f]{12}\b", r"\g<1>…", text)  # хеш пути проекта
    return re.sub(VOLATILE, r"\g<1>0", hide(text))


def fields(o: Any, at: str = "", cut: bool = False) -> set[str]:
    """Пути полей JSON: rows[].path. Ключ, который сам данные (имя объекта или файла), записан как «*».

    Непустой список отмечен как rows[]: список, который опустел везде, - такая же пропажа, как пропавшее поле.
    cut: в вызове задан предел. Тогда truncated=true и has_more=true - данные: без них не видно, что ответ урезан."""
    if isinstance(o, list):
        return {p for v in o for p in fields(v, at + "[]", cut)} | ({at + "[]"} if o else set())
    out: set[str] = set()
    if isinstance(o, dict):
        for k, v in o.items():
            p = (at + "." if at else "") + (k if WORD.fullmatch(k) else "*")
            if v not in (None, ""):  # null и пустая строка ничего не сообщают
                out.add(p)
            if cut and v is True and re.fullmatch(r"(\w+_)?truncated|has_more", k):
                out.add(f"{p}=true")
            out |= fields(v, p, cut)
    return out


def marked(path: str) -> bool:
    """Поле - пометка или часть пометки. reason и reasons - пометки только в _meta: в строке это данные."""
    parts = path.replace("[]", "").split(".")
    near = [b for a, b in zip(["", *parts], parts) if a == "_meta" and b in ("reason", "reasons")]
    return bool(near) or any(MARK.fullmatch(x) and x not in NOT_MARKS for x in parts)


class Answer:
    """Ответ помощника: значение или отказ."""

    def __init__(self, tool: str, args: dict[str, Any], stand: str, raw: str):
        self.tool, self.args, self.stand, self.raw = tool, args, stand, norm(raw)
        self.error = raw.startswith("!") or not raw
        self.late = raw.startswith(("!нет ответа за", "!время прогона вышло"))
        self.v: Any = None
        try:
            self.v = None if self.error else json.loads(self.raw)
        except ValueError:
            self.error = True
        if isinstance(self.v, dict) and self.v.get("error"):
            self.error = True

    @property
    def text(self) -> str:
        return self.raw if not isinstance(self.v, str) else self.v

    @property
    def blank(self) -> bool:
        """Удачный ответ без данных: пустое значение или словарь, где пуст каждый список. Если в словаре есть число
        найденного, found или тексты по файлам, ответ не пуст, даже когда рядом появился новый пустой список."""
        if self.error or not self.v or not isinstance(self.v, dict):
            return not self.error and self.v in (None, "", [], {})
        if "found" in self.v or self.v.get("total") or self.v.get("total_lines"):
            return False
        kept = {k: x for k, x in self.v.items() if k != "_meta" and not marked(k)}
        lists = [x for x in kept.values() if isinstance(x, (list, dict))]
        return bool(lists) and not any(lists) and all(WORD.fullmatch(k) for k in kept)


def shape(v: Any, cut: bool = False) -> list[str]:
    """Из чего состоит удачный ответ."""
    if isinstance(v, str):  # текст: отчёт или тело метода
        return ["текст"] if v.strip() else []
    return sorted(fields(v, cut=cut))


def code(tool: str, args: dict[str, Any]) -> str:
    return f"{tool}(" + ", ".join(f"{k}={v!r}" for k, v in args.items()) + ")"


def plain(s: Any, defs: dict[str, Any], deep: int = 6) -> Any:
    """Описание параметра без ссылок: на месте $ref стоит само определение."""
    if not isinstance(s, dict) or not deep:
        return s
    if "$ref" in s:
        return plain(
            {**defs.get(s["$ref"].rsplit("/", 1)[-1], {}), **{k: v for k, v in s.items() if k != "$ref"}},
            defs,
            deep - 1,
        )
    if len(s.get("allOf") or ()) == 1:  # так ссылку с описанием рядом записывает старый pydantic
        return plain({**s["allOf"][0], **{k: v for k, v in s.items() if k != "allOf"}}, defs, deep - 1)
    some = {k: [plain(x, defs, deep - 1) for x in s[k]] for k in ("anyOf", "oneOf") if k in s}
    return {**s, **some, **({"items": plain(s["items"], defs, deep - 1)} if "items" in s else {})}


SIGNATURE, PARAM = r"(\w+)\((.*?)\)\s*(?:->|#|$)", r"(\w[\w|]*)(?:=((?:'[^']*'|[^,])+))?(?:,\s*|$)"


def unread(line: str) -> str:
    """Что в подписи не разобрано. Пропустить это молча нельзя: помощник или параметр выпал бы из проверок."""
    m = re.match(SIGNATURE, line)
    return re.sub(PARAM, "", m[2]).strip() if m else line


def parse_signature(line: str) -> tuple[str, str, dict[str, Any]]:
    """Подпись из available_functions: имя, описание, параметры."""
    m = re.match(SIGNATURE, line)
    if not m:
        return "", line, {}
    params: dict[str, Any] = {}
    for part in re.findall(PARAM, m[2]):
        for name in part[0].split("|"):
            d = part[1].strip()
            kind = TYPES.get(d) or ("integer" if re.fullmatch(r"-?\d+", d) else "string")
            params[name] = {"type": kind, "description": f"по умолчанию {d}" if d else "", "default": d}
    return m[1], line[m.end(2) + 1 :].strip(" ->"), params


INNER = (
    r"!(AttributeError|KeyError|IndexError|TypeError|UnboundLocalError|OperationalError|RecursionError"
    r"|AssertionError|UnicodeDecodeError)"
)


class Lab:
    def __init__(self, known: list[dict[str, Any]]):
        self.known = known
        self.stands: dict[str, Stand] = {}
        self.servers: list[Server] = []  # серверы стендов
        self.schema: dict[str, dict] = {}
        self.checks: list[dict[str, Any]] = []
        self.calls: dict[str, Answer] = {}
        self.count = 0
        self.snap: dict[str, dict[str, Any]] = {}
        self.fields: dict[str, dict[str, set[str]]] = {}  # инструмент → удачный вызов → поля ответа
        self.used: dict[tuple[str, str], int] = {}  # параметр передан в удачном вызове
        self.bare: set[tuple[str, str]] = set()  # удачный вызов обошёлся без него
        self.took: dict[str, set[str]] = {}  # инструмент.параметр → строки, принятые в удачных вызовах
        self.crashes: list[Answer] = []
        self.lock = threading.Lock()
        self.fallen: list[str] = []  # процессы, которые упали или зависли
        self.exits: list[str] = []  # серверы, которые не вышли сами или вышли с ошибкой
        self.fell_at_exit = False  # хотя бы один упал при выходе: повтором такое не снимается
        self.traces: dict[str, list[str]] = {}
        self.junk: dict[str, list[str]] = {}

    def learn(self) -> None:
        """Схема: инструменты из tools/list и помощники из ответа rlm_start."""
        main = self.stands["cf"]
        for x in main.server.rpc("tools/list").get("result", {}).get("tools", []):
            s = x.get("inputSchema", {})
            self.schema[x["name"]] = {
                "description": x.get("description") or "",
                "params": {p: plain(x, s.get("$defs", {})) for p, x in s.get("properties", {}).items()},
                "required": s.get("required", []),
                "write": x["name"] in ("rlm_index", "rlm_projects"),
            }
        lines = main.session.start.get("available_functions", [])
        odd = [line for line in lines if unread(line)]
        self.add(
            "start.signatures",
            "Подписи помощников в available_functions понятны целиком",
            bool(lines) and not odd,
            tool="rlm_start",
            area="contract",
            cause="signature-odd",
            expected="имя(параметр, параметр=значение)",
            actual="\n".join(line[:200] for line in odd) or "" if lines else "список пуст",
        )
        for line in lines:
            name, about, params = parse_signature(line)
            if name:
                need = [k for k, v in params.items() if not v["default"]]
                self.schema[name] = {"description": about, "params": params, "required": need, "write": False}

    @contextlib.contextmanager
    def server(self, argv: list[str], home: Path, more: dict[str, str] | None = None) -> Iterator[Server]:
        """Сервер на время одной проверки. Если он упадёт или не ответит на последний вызов, это увидит server.alive."""
        s = Server(argv, home, more)
        try:
            yield s
        finally:
            self.finish(s)

    def finish(self, s: Server) -> None:
        name = f"{s.home.parent.name}/{s.home.name}"
        dead = s.late or not s.alive()
        if dead:
            self.fallen.append(f"{name}: {'нет ответа на последний вызов. ' if s.late else ''}{s.tail()}")
        exit_code = s.close()
        if exit_code != 0 and not dead:
            self.fell_at_exit |= crashed(exit_code)
            self.exits.append(
                f"{name}: {'не вышел за 15 с' if exit_code is None else f'код {exit_code}'}. {s.tail(300)}"
            )
        if found := traces(s.tail(200000)):
            self.traces[name] = found
        if s.junk:
            self.junk[name] = s.junk[:3]

    def close(self) -> None:
        while self.servers:
            self.finish(self.servers.pop())

    def has(self, tool: str, param: str | None = None) -> bool:
        return tool in self.schema and (param is None or param in self.schema[tool]["params"])

    def call(
        self,
        tool: str,
        args: dict[str, Any] | None = None,
        stand: str = "cf",
        keep: bool = False,
        again: bool = False,
    ) -> Answer:
        """Вызов помощника. Одинаковые вызовы не повторяются, если не просить again."""
        args = args or {}
        key = f"{stand} {code(tool, args)}"
        a = self.calls.get(key)
        if a is None or again:
            a = Answer(tool, args, stand, self.stands[stand].session.show(code(tool, args)))
            self.calls[key] = a
            self.count += 1
            if not a.error:
                self.remember(tool, key, a.v, not args.keys().isdisjoint(LIMITS))
                for p in args:
                    self.used[tool, p] = self.used.get((tool, p), 0) + 1
                self.bare |= {(tool, p) for p in self.schema.get(tool, {}).get("params", ()) if p not in args}
            elif re.match(INNER, a.raw):
                self.crashes.append(a)
        if keep and key not in self.snap:
            self.save(key, tool, args, stand, a.raw)
        return a

    def remember(self, tool: str, key: str, v: Any, cut: bool = False) -> None:
        """Поля удачного ответа. С прошлой версией они сравниваются у каждого вызова, а не только у тех, чей текст сохранён."""
        with self.lock:
            self.fields.setdefault(tool, {}).setdefault(key, set()).update(shape(v, cut))

    def save(self, key: str, tool: str, args: dict, stand: str, answer: str) -> None:
        """Запомнить текст ответа, чтобы показать на карте, чем он отличается от прежнего."""
        self.snap[key] = {"tool": tool, "args": args, "stand": stand, "answer": answer[:6000]}

    def add(
        self,
        cid: str,
        title: str,
        ok: bool | None,
        *,
        tool: str | None = None,
        param: str | None = None,
        area: str = "answer",
        sev: str = "major",
        cause: str = "",
        call: Any = None,
        expected: str = "",
        actual: str = "",
        note: str = "",
        table: str | None = None,
        at: str | None = None,
        crash: bool = False,
        blank: bool = False,
    ) -> bool | None:
        """crash: упал отдельный процесс. Повтором прогона такой сбой не снимается. blank: и пустой ответ здесь верен."""
        rec: dict[str, Any] = {
            "id": cid,
            "title": title,
            "status": "skip" if ok is None else "pass" if ok else "fail",
            "tool": tool,
            "param": param,
            "area": area,
            "sev": sev,
            "cause": cause or cid,
        }
        reads = READS.get(tool or "") or [None]
        live = isinstance(call, Answer) and call.stand.endswith("-live")  # без индекса читаются сами файлы
        table = table or next((x for x in reads if live and x and not x.startswith("Индекс")), reads[0])
        for k, v in (("table", table), ("at", at), ("note", note), ("crash", crash), ("blank", blank)):
            if v:
                rec[k] = v
        if isinstance(call, Answer):
            rec["call"] = {"tool": call.tool, "args": call.args, "code": code(call.tool, call.args)}
            rec["stand"] = call.stand
            actual = actual or short(call)
        elif call:
            rec["call"] = call
        if ok is not True:
            rec["expected"], rec["actual"] = expected, norm(hide(actual))[:1800]
            for k in self.known:
                fits = any(fnmatch.fnmatchcase(cid, p) for p in k.get("checks", ())) or rec["cause"] in k.get(
                    "causes", ()
                )
                if fits and re.search(k.get("actual", ""), actual, re.S):
                    rec["known"] = {"url": k["url"], "title": k["title"]}
                    break
        elif expected:
            rec["expected"] = expected
        with self.lock:
            self.checks.append(rec)
        return ok

    def try_(self, cid: str, title: str, test: Any, a: Answer, **kw: Any) -> bool:
        """Проверка с защитой: неожиданный вид ответа - это сбой, а не остановка сканера."""
        try:
            ok, note = bool(test(a)), ""
        except Exception as e:
            ok, note = False, f"Ответ не того вида, что раньше: {type(e).__name__} {e}"
        return bool(self.add(cid, title, ok, call=a, note=note, **kw))

    @contextlib.contextmanager
    def part(self, cid: str, a: Answer, **kw: Any) -> Iterator[None]:
        """Проверки одного ответа. Ответ не той формы - сбой проверки cid, а раздел выполняется дальше."""
        try:
            yield
        except Down:
            raise
        except Exception as e:
            kw = {"tool": a.tool, "param": next(iter(a.args), None), "cause": "answer-shape", **kw}
            what = f"{code(a.tool, a.args)}: {type(e).__name__} {e}. Ответ: {short(a)}"
            self.add(cid, f"{a.tool}: форма ответа прежняя", False, call=a, expected="те же поля", actual=what, **kw)


def short(a: Answer, limit: int = 1500) -> str:
    t = a.raw[1:] if a.raw.startswith("!") else a.raw
    t = ("[отказ] " if a.error else "") + (t or "пустой ответ")
    return t if len(t) <= limit else t[:limit] + f" … (всего {len(t)} знаков)"
