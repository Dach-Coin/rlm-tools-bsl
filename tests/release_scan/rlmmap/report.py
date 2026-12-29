"""Сборка отчёта, сравнение с прошлой версией, HTML-карта и черновики issue."""

from __future__ import annotations

import ast
import datetime
import json
import platform
import re
from pathlib import Path
from typing import Any

from . import model
from .causes import cause
from .lab import AREAS, Lab, marked
from .release import Unavailable
from .stands import STANDS
from .units import GROUPS, SOURCES

HERE = Path(__file__).resolve().parent
SEV = {"crit": 0, "major": 1, "minor": 2}
SERVER = ("server.start", "server.alive")
QUIET = ("source",)  # на выпуск не влияют: зависят от текста исходников, а не от ответов


# Без ответа на эти вызовы целый раздел проверок молча пропадает или проходит впустую.
GATES = (
    "http.init",
    "http.health",
    "server.start.core",
    "server.start.all",
    "server.projects.add",
    "server.index.build",
)


def read(path: Path) -> dict[str, Any]:
    """Сохранённый отчёт. Негодный - причина отказаться от сравнения: с пустым сошёлся бы любой ответ."""
    try:
        rep = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise Unavailable(f"Отчёт {path} не читается: {exc}.") from None
    if why := unfit(rep):
        raise Unavailable(f"Отчёт {path} не годится для сравнения: {why}.")
    return rep


def unfit(rep: Any) -> str:
    """Чего не хватает в отчёте. Если программа не запустилась, ответов и схемы в нём нет по праву."""
    if not isinstance(rep, dict):
        return "это не отчёт сканера"
    parts = {"checks": list, "answers": dict, "schema": dict, "answered": list, "refused": dict, "used": dict}
    parts |= {"bare": dict, "static": dict, "version": str, "blank": dict, "took": dict, "fields": dict}
    if bad := [k for k, kind in parts.items() if not isinstance(rep.get(k), kind)]:
        return f"нет или не того вида {', '.join(bad)}"
    try:
        cut(rep), compare(rep, rep), [x["answer"][:1] for x in rep["answers"].values()]
    except (AttributeError, KeyError, TypeError) as exc:
        return f"записи не того вида, {type(exc).__name__}: {exc}"
    started = not any(c["id"] == "server.start" and c["status"] == "fail" for c in rep["checks"])
    need = ["version", "checks", *(["answers", "schema", "answered", "fields"] if started else [])]
    return f"пусто {', '.join(bad)}" if (bad := [k for k in need if not rep[k]]) else ""


def blocked(rep: dict[str, Any]) -> list[str]:
    """Разделы, которых не проверить: первый же вызов не прошёл."""
    fine = (rep.get("verdict") or {}).get("accepted") or {}  # намеренное изменение: в прошлой версии проверка проходила
    return [
        c["title"] + (f" ({c['tool']})" if c.get("tool") else "")
        for c in rep["checks"]
        if c["status"] == "fail"
        and c["id"] not in fine
        and (
            c["id"] in GATES
            or c["id"].startswith(("index.build.", "session."))
            or c["cause"] in ("answer-error", "tool-missing")
        )
    ]


def cut(rep: dict[str, Any]) -> list[str]:
    """Почему отчёту нельзя верить: упал сервер, сломалась проверка или не прошла самопроверка сканера."""
    return [
        c["title"]
        for c in rep["checks"]
        if c["status"] == "fail"
        and (c["id"] in SERVER or blind(c) or c["cause"] == "scanner-crash" and c["area"] not in QUIET)
    ]


def blind(c: dict[str, Any]) -> bool:
    """Самопроверка сканера. Её сбой значит, что проверено не всё, а в самой программе ничего не отвалилось."""
    return c["cause"] == "scanner"


def build(
    lab: Lab, static: dict[str, Any], version: str, version_line: str, python: str, seconds: float
) -> dict[str, Any]:
    # Верный отказ принимает своя проверка: она проходит. Остальные отказы сравниваются с ответами прошлой версии.
    right = {f"{c['stand']} {c['call']['code']}" for c in lab.checks if c["status"] == "pass" and "stand" in c}
    refused = {k: a.raw.lstrip("!").split("\n")[0][:200] for k, a in lab.calls.items() if a.error and k not in right}
    empty = {f"{c['stand']} {c['call']['code']}" for c in lab.checks if c["status"] == "pass" and c.get("blank")}
    seen: dict[str, int] = {}
    for c in lab.checks:
        n = seen[c["id"]] = seen.get(c["id"], 0) + 1
        if n > 1:
            c["id"] += f"#{n}"
        c["at"] = c.get("at") or default_at(c, static)
        if not c["at"]:
            del c["at"]
    return {
        "format": 1,
        "version": version,
        "version_line": version_line,
        "python": python,
        "platform": f"{platform.system()} {platform.machine()}",
        "date": datetime.datetime.now().astimezone().isoformat(timespec="minutes"),
        "seconds": round(seconds, 1),
        "calls": lab.count,
        "schema": {
            n: {
                "description": t["description"],
                "params": {
                    p: {"type": kind(s), "description": s.get("description") or "", "enum": enum(s)}
                    for p, s in t["params"].items()
                },
                "required": t["required"],
                "write": t["write"],
            }
            for n, t in sorted(lab.schema.items())
        },
        "static": static,
        "used": {n: sorted(p for t, p in lab.used if t == n) for n in sorted({t for t, _ in lab.used})},
        "bare": {n: sorted(p for t, p in lab.bare if t == n) for n in sorted({t for t, _ in lab.bare})},
        "took": {k: sorted(x) for k, x in sorted(lab.took.items())},
        "checks": sorted(lab.checks, key=lambda c: c["id"]),
        "answers": lab.snap,
        "fields": {t: {k: sorted(f) for k, f in sorted(x.items())} for t, x in sorted(lab.fields.items())},
        "answered": sorted(k for k, a in lab.calls.items() if not a.error and a.v not in ([], {}, "", None)),
        "refused": refused,
        "blank": {k: a.raw[:40] for k, a in sorted(lab.calls.items()) if a.blank and k not in empty},
    }


def default_at(c: dict[str, Any], static: dict[str, Any]) -> str | None:
    t = static.get("tools", {}).get(c.get("tool") or "")
    return (
        ((t["params"].get(c.get("param") or "") or {}).get("at") or f"{t['handler']['file']}:{t['handler']['line']}")
        if t
        else None
    )


JSON = {str: "string", bool: "boolean", int: "integer", float: "number", type(None): "null"}


def kind(s: dict[str, Any]) -> str:
    """Что принимает параметр. Несколько типов - через черту: array<string>|string."""
    t = s.get("type") or [JSON.get(type(v), "любой") for v in s.get("enum") or ([s["const"]] if "const" in s else [])]
    t = [t] if isinstance(t, str) else t
    t = t or [x for some in s.get("anyOf") or s.get("oneOf") or [] for x in split(kind(some))]
    every = {f"array<{kind(s.get('items') or {})}>" if x == "array" else x for x in t}
    return "|".join(sorted(every - {"null"} or every)) or "любой"


def split(types: str) -> list[str]:
    return re.split(r"\|(?![^<]*>)", types)


def accepts(new: str, old: str) -> bool:
    """Новый тип принимает всё, что принимал старый."""

    def covers(n: str, o: str) -> bool:
        inner = n.startswith("array<") and o.startswith("array<") and accepts(n[6:-1], o[6:-1])
        return inner or n in (o, "любой") or (n, o) == ("number", "integer")

    return all(any(covers(n, o) for n in split(new)) for o in split(old))


LIKE = "по образцу "


def listed(s: Any) -> list[Any] | None:
    """Какие строки принимает схема: значения и образцы. None - любую, пустой список - никакую."""
    if not isinstance(s, dict):
        return None
    if "enum" in s or "const" in s:
        return [v for v in s.get("enum", [s.get("const")]) if v is not None]
    t = [s["type"]] if isinstance(s.get("type"), str) else s.get("type") or []
    if t and not {"string", "array"} & {*t}:
        return []
    if some := s.get("anyOf") or s.get("oneOf"):
        got = [listed(x) for x in some]
        return None if None in got else list(dict.fromkeys(v for x in got for v in x or ()))
    if "string" not in t and "array" in t:
        return listed(s.get("items") or {})
    return [LIKE + s["pattern"]] if "pattern" in s and "array" not in t else None


def enum(s: dict[str, Any]) -> list[Any]:
    """Список значений, в том числе из ветвей anyOf. Пусто - списка нет или годится и любая другая строка."""
    got = listed(s) or []
    return got if any(not str(v).startswith(LIKE) for v in got) else []


def fits(v: Any, among: list[Any]) -> bool:
    """Значение есть в списке или подходит под образец из него."""
    likes = [x.removeprefix(LIKE) for x in among if str(x).startswith(LIKE)]
    try:
        return v in among or isinstance(v, str) and any(re.search(x, v) for x in likes)
    except re.error:  # образец записан не так, как принято в Python: судить не берёмся
        return True


# ─────────────────────────── сравнение версий ───────────────────────────────


def confirm(rep: dict[str, Any], again: dict[str, Any], base: dict[str, Any] | None = None) -> None:
    """Сбоем считается то, что не прошло оба раза, и падение отдельного процесса в любом из них. Остальное помечается как
    нестабильное. «Прошло» из прогона, где не прошла самопроверка сканера, ничего не снимает.

    С base так же перепроверяются схема и поля ответов: то, что пропало только в одном прогоне, попадает в rep["unstable"].
    """
    mine, other = {c["id"] for c in rep["checks"]}, {c["id"]: c for c in again["checks"]}
    step = lambda c: ".".join(c["id"].split(".")[:3])  # noqa: E731 - дальше в id место в коде, а сломаться проверка могла в разных местах
    broken = [step(c) for c in again["checks"] if c["cause"] == "scanner-crash"]
    reached = not set(blocked(again)) - set(blocked(rep))  # иначе повтор мог и не дойти до сломанной проверки
    sure = [not any(blind(c) and c["status"] == "fail" for c in r["checks"]) for r in (rep, again)]
    once = {"flaky": True, "note": "Из двух прогонов прошла в одном."}
    for c in rep["checks"]:
        twin = other.get(c["id"])
        if c["cause"] == "scanner-crash" and step(c) in broken:
            continue
        if twin and (c.get("crash") and twin["status"] != "fail" or twin.get("crash") and c["status"] != "fail"):
            c.update({} if c.get("crash") else twin, note="Случилось в одном из двух прогонов.")
            continue
        if c["status"] == "fail" and (
            twin["status"] == "pass" and sure[1] if twin else c["cause"] == "scanner-crash" and reached
        ):
            c.update(status="pass", **once)
        elif twin and c["status"] == "skip" and twin["status"] != "skip":  # не прошла ни разу или прошла в одном
            c.update(twin, **(once if twin["status"] == "pass" else {}))
        elif c["status"] == "pass" and (not twin or twin["status"] != "pass"):
            c.update(once if sure[0] or not twin or twin["status"] == "skip" else twin)
    # Если проверка сломалась один раз, следующие за ней в первом прогоне не выполнились: берём их из второго.
    rest = [c for i, c in other.items() if i not in mine and c["cause"] != "scanner-crash"]
    rep["checks"] = sorted(
        rep["checks"] + [{**c, **once} if c["status"] == "pass" else c for c in rest], key=lambda c: c["id"]
    )
    was = [gone(r, base) for r in (rep, again)] if base else []
    if base:
        same_schema(rep["schema"], again["schema"], base["schema"])
    rep["schema"] = {**again["schema"], **rep["schema"]}  # tools/list мог не ответить один раз
    rep["answers"] = {**again["answers"], **rep["answers"]}
    rep["answered"] = sorted({*rep.get("answered", ()), *again.get("answered", ())})
    rep["refused"] = {k: x for k, x in rep.get("refused", {}).items() if k in again.get("refused", ())}
    rep["blank"] = {k: x for k, x in rep.get("blank", {}).items() if k in again.get("blank", ())}
    for k in ("used", "bare", "took"):
        x, y = rep.get(k, {}), again.get(k, {})
        rep[k] = {t: sorted({*x.get(t, ()), *y.get(t, ())}) for t in sorted({*x, *y})}
    for t, calls in again["fields"].items():
        here = rep["fields"].setdefault(t, {})
        here.update({k: sorted({*f, *here.get(k, ())}) for k, f in calls.items()})
    if base:
        left = gone(rep, base)
        rep["unstable"] = [{"id": i, "what": x} for i, x in sorted({**was[1], **was[0]}.items()) if i not in left]


def gone(rep: dict[str, Any], base: dict[str, Any]) -> dict[str, str]:
    """Чего из прошлой версии нет в этом прогоне: {id: что не так} по схеме и полям ответов."""
    schema = {s["id"]: s["what"] for s in schema_changes(base, rep) if s["bad"]}
    return schema | {f["id"]: "поля нет или оно пусто во всех ответах" for f in lost_fields(base, rep)}


def same_schema(mine: dict[str, Any], other: dict[str, Any], base: dict[str, Any]) -> None:
    """Схема двух прогонов: несовместимым остаётся только то, что несовместимо с прошлой версией в обоих."""
    for tool in mine.keys() & other.keys():
        x, y, old = mine[tool], other[tool], base.get(tool, {"params": {}, "required": []})
        need = [*x["required"], *y["required"], *old["required"]]
        for p, theirs in y["params"].items():
            ours = x["params"].setdefault(p, theirs)
            if theirs["type"] == old["params"].get(p, ours)["type"]:
                ours["type"] = theirs["type"]
            both = ours["enum"] and theirs["enum"]  # пустой список значит, что годится любое значение
            ours["enum"] = list(dict.fromkeys([*ours["enum"], *theirs["enum"]])) if both else []
        # как в двух из трёх: первый прогон, второй и прошлая версия
        x["required"] = [p for p in x["params"] if need.count(p) > 1]


def crashed(rep: dict[str, Any], again: dict[str, Any]) -> None:
    """Падение сервера повтором не снимается: переносим его в rep из другого прогона."""
    mine = {c["id"] for c in rep["checks"] if c["status"] == "fail"}
    bad = {
        c["id"]: {**c, "note": "Случилось в одном из двух прогонов."}
        for c in again["checks"]
        if c["id"] in SERVER and c["status"] == "fail" and c["id"] not in mine
    }
    rep["checks"] = sorted([c for c in rep["checks"] if c["id"] not in bad] + list(bad.values()), key=lambda c: c["id"])


def tool_of(key: str) -> str:
    """Помощник из записи вызова: «cf find_path(…)»."""
    return key.split(" ")[1].partition("(")[0]


def lost_fields(old: dict[str, Any], new: dict[str, Any]) -> list[dict[str, str]]:
    """Поля, которых больше нет ни в одном ответе инструмента или которые везде опустели. Прежние берутся из вызовов, удачных
    в обеих версиях. Пометки не в счёт: если пропала пометка о неполноте, ответ стал полнее."""
    out = []
    for tool, calls in sorted(new["fields"].items()):
        was = {f for k, x in old["fields"].get(tool, {}).items() if k in calls for f in x}
        lost = {f for f in was.difference(*calls.values()) if not marked(f)}
        # вместе с полем пропадает и всё вложенное: называем только верхнее
        out += [
            {"id": f"field.{tool}.{f}", "tool": tool, "field": f}
            for f in sorted(lost)
            if not any(f.startswith((p + ".", p + "[]")) for p in lost)
        ]
    return out


def schema_changes(a: dict[str, Any], b: dict[str, Any]) -> list[dict[str, Any]]:
    """Чем отличаются инструменты и параметры. bad - вызов, который работал раньше, может перестать работать.

    Подпись помощника - текст, и исправленная подпись ничего не ломает. Поэтому для помощников важно, что подтвердили
    вызовы: параметр перестали принимать, если с ним (used) или без него (bare) раньше получалось, а теперь ни разу."""
    old, new, schema = a["schema"], b["schema"], []
    for t in sorted(set(old) | set(new)):
        x, y = old.get(t), new.get(t)
        worked = None if t.startswith("rlm_") else a.get("used", {}).get(t)
        hurt = lambda key, p, t=t, w=worked: (  # noqa: E731
            w is None or p in a.get(key, {}).get(t, ()) and p not in b.get(key, {}).get(t, ())
        )
        if not x or not y:
            schema.append({"tool": t, "what": "новый инструмент" if y else "инструмент убран", "bad": not y})
            continue
        for p in sorted(set(x["params"]) | set(y["params"])):
            m, n = x["params"].get(p), y["params"].get(p)
            if not m or not n:
                schema.append(
                    {
                        "tool": t,
                        "param": p,
                        "what": "новый параметр" if n else "параметр убран",
                        "bad": (worked is None or p in worked)
                        if not n
                        else p in y["required"] and p not in {*(worked or ()), *b.get("bare", {}).get(t, ())},
                        "need": bool(n),
                    }
                )
            else:
                for key, title in (("type", "тип"), ("enum", "список значений"), ("description", "описание")):
                    if m[key] != n[key]:
                        # Не было списка - ещё не значит, что годилось любое значение: чужое могли отклонять и раньше.
                        # Поэтому к прежнему списку добавлено то, что прошлая версия приняла.
                        had = [v for v in m["enum"] if not str(v).startswith(LIKE)]
                        had += a.get("took", {}).get(f"{t}.{p}", [])
                        lost = [v for v in had if not fits(v, n["enum"])] if key == "enum" and n["enum"] else []
                        what = f"изменилось: {title}"
                        if lost:
                            what = "больше не принимает: " + ", ".join(dict.fromkeys(map(str, lost)))
                        elif key == "enum" and not m["enum"]:
                            what = "появился список значений: " + ", ".join(map(str, n["enum"]))
                        schema.append(
                            {
                                "tool": t,
                                "param": p,
                                "what": what,
                                "bad": key == "type"
                                and (worked is not None or not accepts(n[key], m[key]))
                                and hurt("used", p)
                                or bool(lost),
                                "old": m[key],
                                "new": n[key],
                            }
                        )
        for p in sorted(set(x["required"]) ^ set(y["required"])):
            if p in x["params"] and p in y["params"]:
                schema.append(
                    {
                        "tool": t,
                        "param": p,
                        "what": "стал обязательным" if p in y["required"] else "больше не обязателен",
                        "bad": p in y["required"] and hurt("bare", p),
                        "need": True,
                    }
                )
        if x["description"] != y["description"]:
            schema.append(
                {
                    "tool": t,
                    "what": "изменилось описание инструмента",
                    "bad": False,
                    "old": x["description"],
                    "new": y["description"],
                }
            )
    for s in schema:
        s["id"] = ".".join(["schema", s["tool"], *([s["param"]] if s.get("param") else [])])
    return schema


def compare(new: dict[str, Any], old: dict[str, Any]) -> dict[str, Any]:
    a, b = {c["id"]: c for c in old["checks"]}, {c["id"]: c for c in new["checks"]}
    failed = lambda c: c["status"] == "fail" and not blind(c)  # noqa: E731
    out: dict[str, Any] = {
        "old": old["version"],
        "new": new["version"],
        "regressed": [i for i, c in b.items() if failed(c) and i in a and a[i]["status"] == "pass"],
        "appeared": [i for i, c in b.items() if failed(c) and i not in a],
        "fixed": [
            i for i, c in a.items() if failed(c) and i in b and b[i]["status"] == "pass" and not b[i].get("flaky")
        ],
    }
    schema = schema_changes(old, new)
    # Без инструмента или параметра, а также с новым обязательным параметром часть проверок не выполнить.
    # Причина уже названа в schema, поэтому сами проверки отдельно не перечисляем.
    whole = {
        s["tool"]
        for s in schema
        if s["bad"]
        and ("param" not in s or s["param"] in new["schema"][s["tool"]]["required"])
        and not isinstance(s.get("new"), list)  # пропало значение, а с другими инструмент работает
    }
    changed = {(s["tool"], s["param"]) for s in schema if s["bad"] and "param" in s}
    eased = {
        f"{t}.{p}.required"
        for t, x in old["schema"].items()
        if t in new["schema"]
        for p in x["required"]
        if p not in new["schema"][t]["required"]
    }
    vanished = [
        {k: c.get(k) for k in ("id", "title", "tool", "table")}
        for i, c in a.items()
        if c["status"] == "pass"
        and c["area"] not in QUIET
        and c["cause"] != "scanner-crash"  # сбой самой проверки, который не повторился: такой строки обычно и нет
        and (i not in b or b[i]["status"] == "skip")
        and i not in eased
        and c.get("tool") not in whole
        and (c.get("tool"), c.get("param")) not in changed
    ]
    seen = {f"{c['stand']} {c['call']['code']}" for c in (b[i] for i in out["regressed"]) if "stand" in c}

    def due(k: str) -> bool:
        """Отказ вызван самой правкой схемы: инструмента нет, передан убранный параметр, не передан новый обязательный."""
        call: Any = ast.parse(k.partition(" ")[2], mode="eval").body
        near = [s for s in schema if s["bad"] and s["tool"] == call.func.id]
        given = {x.arg for x in call.keywords}
        return any("param" not in s or (s["param"] in given) != s.get("need", False) for s in near)

    def emptied(k: str, x: str) -> bool:
        """Опустело то, что раньше было заполнено. Новый пустой список в ответе без списков - просто новое поле."""
        near = old["fields"].get(tool_of(k), {}).get(k, ())
        full = {f.split(".")[0] for f in near if re.match(r"\w*(\[\]|\.)", f)}
        return x in ("null", '""', "[]", "{}") or any(f != "_meta" and not marked(f) for f in full)

    # Раньше не нашлось ничего, а теперь отказ: верно, если он называет то, о чём спросили.
    named = lambda k, x: any(v in x for v in re.findall(r"'([^']+)'", k))  # noqa: E731
    was = {k for k, x in old.get("blank", {}).items() if x != "null"}
    gone = {
        k: f"отказ: {x}" for k, x in new.get("refused", {}).items() if (k not in was or not named(k, x)) and not due(k)
    }
    gone |= {
        k: "ответ пуст" for k, x in new.get("blank", {}).items() if k not in old.get("blank", {}) and emptied(k, x)
    }
    refused = [
        {"id": f"call.{k}", "tool": tool_of(k), "what": x}
        for k, x in gone.items()
        if (k in old.get("answered", ()) or k in was) and k not in seen
    ]
    answers = []
    for key in sorted(set(old["answers"]) & set(new["answers"])):
        x, y = old["answers"][key], new["answers"][key]
        if x["answer"] == y["answer"]:
            continue
        answers.append(
            {
                "tool": y["tool"],
                "args": y["args"],
                "old": x["answer"][:2500],
                "new": y["answer"][:2500],
                "stand": y["stand"],
                "delta": delta(x["answer"], y["answer"]),
            }
        )
    out.update(schema=schema, vanished=vanished, refused=refused, fields=lost_fields(old, new), answers=answers)
    return out


def delta(old: str, new: str) -> list[str]:
    x, y = old.split("\n"), new.split("\n")
    return [f"− {i}"[:220] for i in x if i.strip() and i not in set(y)][:8] + [
        f"+ {i}"[:220] for i in y if i.strip() and i not in set(x)
    ][:8]


# ─────────────────────────── группы по причинам ─────────────────────────────


def groups(rep: dict[str, Any], diff: dict[str, Any] | None) -> list[dict[str, Any]]:
    reg = set(diff["regressed"]) if diff else set()
    out: dict[str, dict[str, Any]] = {}
    for c in rep["checks"]:
        if c["status"] != "fail":
            continue
        g = out.setdefault(
            c["cause"],
            {"cause": c["cause"], **cause(c["cause"]), "checks": [], "sev": "minor", "regressed": 0, "new": 0},
        )
        if g["title"] == c["cause"]:
            g["title"] = c["title"]
        g["checks"].append(c["id"])
        g["sev"] = min(g["sev"], c["sev"], key=SEV.get)
        g["regressed"] += c["id"] in reg
        g["new"] += not c.get("known")
    return sorted(out.values(), key=lambda g: (-g["regressed"], g["kind"] != "bug", SEV[g["sev"]], -len(g["checks"])))


def summary(rep: dict[str, Any], diff: dict[str, Any] | None) -> str:
    n = {s: sum(c["status"] == s for c in rep["checks"]) for s in ("pass", "fail", "skip")}
    lines = [
        f"Версия {rep['version']}: проверок {len(rep['checks'])}, порядок {n['pass']}, сбои {n['fail']}, без проверки {n['skip']}. Вызовов {rep['calls']}, {rep['seconds']} с."
    ]
    by = {c["id"]: c for c in rep["checks"]}
    verdict = rep.get("verdict") or {"down": [], "stops": {}, "accepted": {}}
    if diff:
        lines.append(
            f"По сравнению с {diff['old']}: отвалилось {len(diff['regressed'])}, новые сбои {len(diff['appeared'])}, исправлено {len(diff['fixed'])}, "
            f"изменений в схеме {len(diff['schema'])}, изменившихся ответов {len(diff['answers'])}."
        )
        tools: dict[str, int] = {}
        for i in (i for i in diff["regressed"] if i not in SERVER):
            k = by[i].get("tool") or by[i].get("table") or by[i]["title"]
            k += " (выпуск не останавливает)" if by[i]["area"] in QUIET else ""
            tools[k] = tools.get(k, 0) + 1
        for k, v in sorted(tools.items(), key=lambda x: -x[1]):
            lines.append(f"  отвалилось  {k}: {v}")
        fresh = [s for s in diff["schema"] if s["what"].startswith("появился список")]
        lines += [f"  в схеме     {s['id'].removeprefix('schema.')}: {s['what']}" for s in fresh]
    said = lambda i: next((x.strip()[:200] for x in by.get(i, {}).get("actual", "").splitlines() if x.strip()), "")  # noqa: E731
    for i in verdict["down"]:
        lines.append(f"  сервер упал  {i}: {said(i) or 'причина не названа'}. {by[i].get('note', '')}".rstrip())
        lines += [f"    {x}" for x in by[i].get("actual", "")[-600:].splitlines()[-8:]]
    if verdict["stops"]:
        lines.append(
            f"Выпуск останавливают: {len(verdict['stops'])}. Если изменение намеренное, впишите id в accepted_changes.json."
        )
        lines += [
            f"  {i}: {why}" + (f". Получено: {said(i)}" if said(i) and said(i) not in why else "")
            for i, why in verdict["stops"].items()
        ]
    lines += [f"Принято намеренно  {i}: {why}" for i, why in verdict["accepted"].items()]
    flaky = [c["id"] for c in rep["checks"] if c.get("flaky")]
    if flaky:
        lines.append(
            f"Нестабильно, прошли только в одном прогоне из двух: {len(flaky)}. {', '.join(flaky[:10])}"
            + (" …" if len(flaky) > 10 else "")
        )
    lines += [f"Нестабильно, в одном прогоне из двух  {s['id']}: {s['what']}" for s in rep.get("unstable", [])]
    lines += [f"Проверено не всё: {x}" for x in verdict.get("gaps", [])]
    lines.append("")
    for g in groups(rep, diff):
        mark = (
            "отвалилось"
            if g["regressed"]
            else {"crit": "ошибка!", "major": "ошибка", "minor": "мелочь"}[g["sev"]]
            if g["kind"] == "bug"
            else "улучшение"
        )
        lines.append(
            f"  {mark:<11} {g['regressed'] or len(g['checks']):>3}  {g['title']}"
            + ("" if g["new"] else "  (уже описано)")
        )
    return "\n".join(lines)


# ─────────────────────────── черновики issue ────────────────────────────────


def drafts(rep: dict[str, Any], diff: dict[str, Any] | None, out: Path) -> list[Path]:
    """По файлу на причину, которой нет в known_issues.json. Готово к отправке как есть."""
    by = {c["id"]: c for c in rep["checks"]}
    reg = set(diff["regressed"]) if diff else set()
    files = []
    if out.is_dir():
        for p in out.glob("*.md"):
            p.unlink()
    for g in groups(rep, diff):
        fresh = [by[i] for i in g["checks"] if not by[i].get("known")]
        if not fresh or g["cause"].startswith(("scanner", "no-check")):
            continue
        fresh.sort(key=lambda c: (c["id"] not in reg, SEV[c["sev"]]))
        body = [f"# {g['title']}", "", "### Описание проблемы", "", g["why"], ""]
        if any(c["id"] in reg for c in fresh):
            body += [f"В {diff['old']} эти же вызовы работали верно.", ""]
        for c in fresh[:6]:
            body += [f"**{c['title']}**" + (f" (`{c['tool']}`)" if c.get("tool") else ""), ""]
            call = c.get("call") or {}
            if c.get("stand"):
                body += [f"Стенд: {STANDS[c['stand']]}.", ""]
            if call.get("code"):
                body += ["```python", call["code"], "```", ""]
            body += [f"Ожидается: {c['expected']}", "", "Сейчас:", "", "````", c["actual"][:700], "````", ""]
            if c.get("at"):
                body += [f"Код: `{c['at']}`", ""]
        rest = fresh[6:]
        if rest:
            body += [
                "То же самое:",
                "",
                *[
                    f"- `{c.get('tool') or c.get('table') or c.get('lang') or c['title']}`"
                    + (f", `{c['param']}`" if c.get("param") else "")
                    for c in rest
                ],
                "",
            ]
        body += ["### Версия rlm-tools-bsl", "", rep["version"], "", "### Версия Python", "", rep["python"], ""]
        out.mkdir(parents=True, exist_ok=True)
        p = out / (re.sub(r"[^a-zA-Z0-9_.-]", "_", g["cause"]) + ".md")
        p.write_text("\n".join(body), encoding="utf-8")
        files.append(p)
    return files


# ─────────────────────────── HTML ───────────────────────────────────────────


def html(rep: dict[str, Any], diff: dict[str, Any] | None, out: Path) -> None:
    data = {k: rep[k] for k in ("version", "version_line", "platform", "date", "seconds", "calls", "schema", "checks")}
    data["static"], data["stands"] = rep["static"], STANDS
    data["sources"], data["groups_of"], data["kinds"] = SOURCES, GROUPS, [[k.en, k.ru] for k in model.KINDS.values()]
    data["areas"], data["groups"], data["diff"], data["verdict"] = AREAS, groups(rep, diff), diff, rep.get("verdict")
    data["unstable"] = rep.get("unstable", [])
    text = (
        json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        .replace("</", "<\\/")
        .replace("<!--", "<\\!--")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    page = (HERE / "template.html").read_text(encoding="utf-8")
    out.write_text(page.replace("/*DATA*/null", text), encoding="utf-8")
