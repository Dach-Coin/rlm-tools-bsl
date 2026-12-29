"""Ответ с отбором или с пределом: каждая строка, которая обязана в нём быть, и ни одной лишней.

Строки посчитаны по файлам эталона под тем же отбором, что в вызове. Счётчики самого ответа здесь не помогают: вместе
с потерянной строкой они уменьшаются. Порядок сверяется не везде, где его обещает docs/HELPERS.md: полный список
помощников, у которых он сверяется, - в README. Без обещания он бывает таким, каким файлы отдал диск.
"""

from __future__ import annotations

import copy
import re
import xml.etree.ElementTree as ET
from collections import Counter
from typing import Any, Callable, Iterable, NamedTuple

from . import model as m, names, refs
from .effects import CALLERS, CALLS, INNER_CALLERS, USES
from .lab import Answer
from .rows import (
    EXT_FILES,
    FILES,
    FOLDERS,
    LISTS,
    METHODS,
    MODEL,
    PATHS,
    REGIONS,
    TEXTS,
    UNLISTED,
    UNSEEN,
    _numbered,
    _types,
    line_of,
    owner,
    unseen,
)
from .whole import OPTIONS, ORDER, OVERRIDE, PROFILE, _outer, _profile, same

MAIN = {p: t for p, t in TEXTS.items() if p in FILES}


class Need(NamedTuple):
    """Что показано и что должно быть показано."""

    got: Iterable[Any]
    want: Iterable[Any]
    cap: int | None = None  # больше строк ответ не показывает
    maybe: Iterable[Any] = ()  # известная ошибка со своей проверкой: такой строки может и не быть


def odd_rows(n: Need) -> list[str]:
    got, want = Counter(list(n.got)), Counter(list(n.want))
    lost = want - got - Counter(list(n.maybe))
    size, room = got.total(), want.total() if n.cap is None else n.cap
    out = [f"лишнее: {x}" for x in got - want]
    if size > room:
        out.append(f"строк {size}, а предел {room}")
    elif size < room and lost:
        out += [f"нет строки: {x}" for x in lost]
    return out


def _disorder(places: Iterable[Any]) -> list[str]:
    """places - место каждой строки по порядку ответа."""
    near = list(places)
    return [] if near == sorted(near) else ["строки идут не в том порядке, который обещан"]


# ─────────────────────────── поиск по тексту ─────────────────────────────


def _hits(a: Answer, files: Iterable[str], regex: bool = False, fold: bool = False) -> dict[str, list[int]]:
    """Строки, где есть искомое, по файлам."""
    word = a.args["pattern"] if a.args.get("regex", regex) else re.escape(a.args["pattern"])
    seek = re.compile(word, re.I if a.args.get("ignore_case", fold) else 0).search
    found = {p: [i for i, x in enumerate(TEXTS[p].split("\n"), 1) if seek(x)] for p in files}
    return {p: x for p, x in found.items() if x}


def _under(path: str, folder: str) -> bool:
    return folder in ("", ".") or path == folder or path.startswith(folder.rstrip("/") + "/")


def _pairs(found: dict[str, list[int]]) -> list[tuple[str, int, str]]:
    return [(p, i, line_of(p, i).strip()[:100]) for p, x in found.items() for i in x]


def _lines(rows: list[dict[str, Any]]) -> list[tuple[str, int, str]]:
    return [(x["file"], x["line"], x["text"].strip()[:100]) for x in rows]


def git_search(a: Answer) -> Need:
    kinds = tuple("." + x for x in a.args.get("file_types", "").split(",") if x)
    skip = [f"/{x}/" for x in a.args.get("exclude_path", "").split(",") if x]
    near = [p for p in MAIN if _under(p, a.args.get("path", "")) and p.endswith(kinds or "")]
    found = _hits(a, [p for p in near if not any(x in f"/{p}/" for x in skip)])
    want = list(found) if a.args.get("mode") == "files" else _pairs(found)
    got = [x["file"] for x in a.v["results"]] if a.args.get("mode") == "files" else _lines(a.v["results"])
    return Need(got, want, a.args.get("max_results"))


def _modules_of(a: Answer, hint: str, room: int) -> list[str]:
    """Модули просматриваются по порядку путей."""
    near = [p for p in METHODS if hint.lower() in owner(p)[1].lower()]
    return sorted(near, key=lambda p: _native(a, p).casefold())[:room]


def _native(a: Answer, path: str) -> str:
    """Путь, по которому программа упорядочила ответ."""
    return path.replace("/Ext/", "/") if a.stand == "edt" else path


def safe_grep(a: Answer) -> list[str]:
    """max_files - сколько модулей просмотреть. Строки идут по файлу и номеру."""
    found = _hits(a, _modules_of(a, a.args.get("name_hint", ""), a.args.get("max_files", 20)), regex=True)
    rows = _lines(a.v["results"])
    return odd_rows(Need(rows, _pairs(found))) + _disorder((_native(a, p), n) for p, n, _ in rows)


def find_files(a: Answer) -> list[str]:
    """Точное имя, начало имени, часть имени, часть пути. Без индекса порядок задаёт диск; состав сверяет partial."""
    near = [(p.split("/")[-1].lower(), a.args["name"].lower()) for p in a.v]
    return [] if a.stand == "cf-live" else _disorder(_place(x, name) for x, name in near)


def _place(name: str, asked: str) -> int:
    return 0 if name == asked else 1 if name.startswith(asked) else 2 if asked in name else 3


def grep(a: Answer) -> Need:
    found = _hits(a, [p for p in MAIN if _under(p, a.args.get("path", ""))], regex=True)
    return Need(_lines(a.v), _pairs(found))


def grep_summary(a: Answer) -> list[str]:
    """Сводка: число строк и файлов, затем каждый файл с его строками."""
    found = _hits(a, [p for p in MAIN if _under(p, a.args.get("path", ""))], regex=True)
    head, *parts = a.v.split("\n\n")
    want = [
        f"  {p} ({len(x)} matches):" + "".join(f"\n    L{i}: {TEXTS[p].split(chr(10))[i - 1].strip()}" for i in x)
        for p, x in found.items()
    ]
    out = [] if head == f"{len(_pairs(found))} matches in {len(found)} files:" else [f"итог не тот: {head}"]
    return out + odd_rows(Need(parts, want))


def grep_read(a: Answer) -> list[str]:
    """Каких файлов показать не больше max_files, программа не обещает; показанный файл показан целиком."""
    found = _hits(a, [p for p in MAIN if _under(p, a.args.get("path", ""))], regex=True)
    shown, near = a.v["matches"], a.args.get("context_lines", 0)
    room = min(a.args.get("max_files", 10), len(found))
    rows = [x for p, y in shown.items() for x in _lines([{**x, "file": p} for x in y])]
    out = odd_rows(Need(rows, _pairs({p: x for p, x in found.items() if p in shown})))
    if len(shown) != room or set(shown) != set(a.v["files"]):
        out.append(f"файлов показано {len(shown)} и {len(a.v['files'])}, а должно быть {room}")
    for p, text in a.v["files"].items():
        lines = list(enumerate(TEXTS.get(p, "").rstrip("\n").split("\n"), 1))
        if near:
            want = [f"L{i}: {x}" for i, x in lines if any(abs(i - n) <= near for n in found.get(p, []))]
        if text.split("\n") != want if near else _numbered(text) != lines:
            out.append(f"текст не тот: {p}")
    rest = f" (showing {room}, {len(found) - room} more)" if room < len(found) else ""
    if a.v["summary"] != (want_ := f"{len(_pairs(found))} matches in {len(found)} files{rest}"):
        out.append(f"итог не тот: {a.v['summary']}, а должно быть {want_}")
    return out


def count_matches(a: Answer) -> list[str]:
    """Обе таблицы идут от большего числа к меньшему, при равном - по имени; top режет обе."""
    kinds = tuple("." + x for x in a.args.get("file_types", "bsl").split(","))
    near = [p for p in TEXTS if p.endswith(kinds) and _under(p, a.args.get("path", ""))]
    found = _hits(a, [p for p in near if p in FILES or a.v.get("extensions_included", True)], fold=True)
    size = {p: len(x) for p, x in found.items()}
    out = [] if a.v["files_matched"] == len(size) else [f"файлов {a.v['files_matched']}, в эталоне {len(size)}"]
    if a.v["occurrences"] != sum(size.values()):
        out.append(f"строк найдено {a.v['occurrences']}, в эталоне {sum(size.values())}")
    groups: Counter[str] = Counter()
    for p, n in size.items():
        groups[p if a.args.get("group_by") == "file" else owner(p)[0]] += n
    for rows, key, want in ((a.v["top"], "file", size), (a.v["groups"], "key", groups)):
        first = sorted(want.items(), key=lambda x: (-x[1], x[0]))[: a.args.get("top", 20)]
        out += odd_rows(Need([(x[key], x["count"]) for x in rows], first)) + _disorder(-x["count"] for x in rows)
    return out


# ─────────────────────────── вызовы ─────────────────────────────

GRAPH = {k: [(p, who, n) for p, who, n in want] for k, (_, want) in (CALLERS | INNER_CALLERS).items()}
SHADOWED = (CALLS, "ОдноимённыйПараметр", 29)  # имя модуля занято параметром: calls.*.лишние
STRING = (USES, "ВФоне", 22)  # имя метода в строке без индекса не найти: calls.cf-live.*


def _callers(a: Answer, name: str) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    """Кто вызывает метод, и какие из этих строк могут не найтись."""
    if name != "Пересчитать":
        return GRAPH.get(name, []), []
    return [*GRAPH[name], SHADOWED], [SHADOWED, *[STRING] * (a.stand == "cf-live")]


def _hinted(a: Answer, name: str) -> bool:
    """Подсказка названа так, как программа её понимает. Об остальных - calls.hint.*."""
    known, hint = CALLERS | INNER_CALLERS, a.args.get("module_hint", "")
    return not hint or name in known and hint.removeprefix("CommonModule.") == known[name][0]


def _bound(name: str) -> set[str]:
    """Где метод назначен обработчиком или перехвачен. Это не вызов: у такой строки ответа свой call_kind."""
    at = rf"<(?:Event|Action|Handler|MethodName)\b[^>]*>(?:\w+\.)*{name}<|^&\w+\(\"{name}\"\)"
    return {p for p, x in TEXTS.items() if re.search(at, x, re.M)}


def find_callers(a: Answer) -> list[str]:
    want, maybe = _callers(a, a.args["proc_name"])
    ties = {p for p in _bound(a.args["proc_name"]) if p.endswith(".xml")}
    got = [(x["file"], x["line"]) for x in a.v if x["file"] not in ties]
    if not _hinted(a, a.args["proc_name"]):  # каких вызовов не хватает, не сверить, но другого метода среди них нет
        near = [(p, n) for p, _, n in want]
        return odd_rows(Need(got, near, None, near))
    files = {p for p, _ in got}
    room = min(a.args.get("max_files", 20), len({x[0] for x in want}))
    out = odd_rows(Need(got, [(p, n) for p, _, n in want if p in files], None, [(p, n) for p, _, n in maybe]))
    return out + ([] if len(files) >= room else [f"файлов показано {len(files)}, а должно быть {room}"])


def find_callers_context(a: Answer) -> list[str] | Need:
    """С непонятной подсказкой список пуст или полон."""
    want, maybe = _callers(a, a.args["proc_name"])
    rows = [x for x in a.v["callers"] if x.get("call_kind", "call") in ("call", "background")]
    ties, cap = [x["file"] for x in a.v["callers"] if x not in rows], a.args.get("limit")
    if ties and (alien := set(ties) - _bound(a.args["proc_name"])):
        return [f"метод там не назначен: {x}" for x in sorted(alien)]
    if a.args.get("offset") or not _hinted(a, a.args["proc_name"]) and not a.v["callers"]:  # со смещением - beyond
        return []
    cap = cap and max(cap - len(ties), 0)
    return Need([(x["file"], x["caller_name"], x["line"]) for x in rows], want, cap, maybe)


def find_call_hierarchy(a: Answer) -> list[str] | Need:
    """Дерево целиком: сам метод, кто его вызывает, кто вызывает их, и так до depth."""
    if a.args.get("direction", "callers") != "callers" or not _hinted(a, a.args["name"]):
        return []
    want: list[Any] = [(a.args["name"], a.args.get("module_hint"))]
    level, depth, soft = [a.args["name"]], a.args.get("depth", 2), []
    for n in range(1, depth + 1):
        after: list[str] = []
        for name in level:
            rows, maybe = _callers(a, name)
            want += [(name, *x, n) for x in rows]
            soft += [(name, *x, n) for x in maybe]
            after += [(x[1], x[0]) for x in rows if (x[1], x[0]) not in (*want, *after)]
        level = [x for x, _ in after]
        want += after * (n < depth)
    got: list[Any] = [(x["name"], x["target_hint"]) for x in a.v["tree"]]
    got += [
        (x["name"], c["module_path"], c["caller_name"], c["line"], c["level"])
        for x in a.v["tree"]
        for c in x["callers"]
    ]
    return Need(got, want, None, soft)


# ─────────────────────────── имена и метаданные ─────────────────────────────


def _asks(a: Answer, **near: Any) -> bool:
    """Строка подходит под отбор: параметр → то, в чём он ищется."""
    return all(str(a.args.get(k, "")).lower() in str(x).lower() for k, x in near.items())


def _header(path: str) -> str:
    """Комментарий в начале модуля."""
    return re.match(r"(?:[ \t]*//.*\n?)*", TEXTS[path])[0]


def _attributes(a: Answer) -> list[Any]:
    """Вид, объект, табличная часть, реквизит, что это, типы."""
    out: list[Any] = []
    for (folder, name), o in MODEL.items():
        parts = [("attribute", None, o.attrs), ("dimension", None, o.dims), ("resource", None, o.res)]
        for kind, tab, rows in [*parts, *(("ts_attribute", t, x) for t, x in o.tabs)]:
            out += [(folder, name, tab, x[0], kind, _types(x[2])) for x in rows]
        for x, kind in re.findall(r"<AddressingAttribute .*?<Name>(\w+)<.*?<v8:Type>([^<]+)<", o.kids):
            out.append((folder, name, None, x, "addressing_attribute", _types(kind)))
    return [x for x in out if _asks(a, category=x[0], object_name=x[1], name=x[3], kind=x[4])]


def _unseen(a: Answer) -> list[Any]:
    """Элементы, которых программа пока не показывает, если они подходят под отбор."""
    near = [(folder, name, None, x, wrong) for (folder, name), y in UNSEEN.items() for x, (_, wrong, _) in y.items()]
    near = [x for x in near if _asks(a, category=x[0], object_name=x[1], name=x[3])]
    return [x[:4] for x in near if not a.args.get("kind") or not re.search(x[4], a.args["kind"])]


def _predefined(a: Answer, inner: bool = False) -> list[Any]:
    """Вид, объект, элемент. inner - только вложенные в группу: их программа не видит, об этом fact.predefined."""
    out = []
    for p, t in MAIN.items():
        if p.endswith("/Predefined.xml") and _asks(a, object_name=owner(p)[1]):
            deep = "".join(re.findall(r"<ChildItems>.*?</ChildItems>", t, re.S))
            near = [x for x in re.findall(r"<Name>(\w+)<", t) if _asks(a, name=x)]
            out += [(*owner(p)[:2], x) for x in near if not inner or f"<Name>{x}<" in deep]
    return out


def _modules(a: Answer) -> list[Any]:
    kind = a.args.get("meta_type", "")
    near = [(p, *owner(p)[:2]) for p in METHODS if p in FILES or a.tool == "find_module"]
    return [p for p, k, n in near if kind in ("", k) and _asks(a, name=n, category=k, module_type=p.split("/")[-1])]


def _objects(a: Answer) -> list[Any]:
    """Вид, имя, синоним, файл. Искомое - в имени, синониме или виде по-русски. Объект расширения назван и там."""
    near = [(*k, o.syn, o.path + ".xml") for k, o in MODEL.items()]
    for p, t in EXT_FILES.items():
        if re.fullmatch(r"\.\./ext/\w+/\w+\.xml", p):
            near.append((*owner(p)[:2], "".join(re.findall(r"<Synonym>.*?content>([^<]+)<", str(t))[:1]), p))
    return [x for x in near if _asks(a, query=f"{x[1]}\n{x[2]}\n{m.KINDS[FOLDERS[x[0]]].ru}")]


def _unlisted(a: Answer) -> list[Any]:
    kinds = {m.KINDS[x].folder for x in UNLISTED if x in m.KINDS}
    return [x for x in _objects(a) if x[0] in kinds]


def _subscriptions(a: Answer) -> list[Any]:
    """Подписка, её событие и типы источника, из-за которых она касается объекта."""
    out, who = [], a.args.get("object_name")
    fits = {f"{k.en}Object" for k in m.KINDS.values() if (k.folder, who) in MODEL}  # сам объект или весь его вид
    fits |= {f"{x}.{who}" for x in fits}
    how = {True: ("exact", "type"), False: ("set", "set")}  # объект назван сам или вместе с другими
    for (folder, name), o in MODEL.items():
        if folder == "EventSubscriptions" and _asks(
            a, event_filter=(event := re.findall(r"<Event>(\w+)<", o.props)[0])
        ):
            types = re.findall(r"cfg:([\w.]+)<", o.props)
            inner = {x: MODEL["DefinedTypes", x[12:]].types for x in types if x.startswith("DefinedType.")}
            near = [x for x in types if fits & {x, *(y.removeprefix("cfg:") for y in inner.get(x, []))}]
            if near or not who:
                out.append((name, event, *near, *(how[any("." + who in x for x in near)] if who else (None, None))))
    return out


def _objects_in_order(a: Answer, rows: list[dict[str, Any]]) -> list[str]:
    """Точное имя, начало имени, синоним, вид."""
    asked = a.args.get("query", "").strip().lower()
    place = lambda x: min(_place(x["object_name"].lower(), asked), 2 if asked in x["synonym"].lower() else 3)  # noqa: E731
    return _disorder(place(x) for x in rows) if asked else []


def _modules_in_order(a: Answer, rows: list[dict[str, Any]]) -> list[str]:
    """Сначала объект с точным именем, у него - модуль объекта, модуль менеджера, затем остальные."""
    asked, by_kind = a.args.get("name", "").lower(), {}
    for x in rows:
        folder, name, _ = owner(x["path"])
        if name.lower() == asked:
            file = x["path"].split("/")[-1]
            near = by_kind.setdefault((folder, x["path"] in FILES), [])
            near.append(("ObjectModule.bsl", "ManagerModule.bsl", file).index(file))
    first = _disorder(owner(x["path"])[1].lower() != asked for x in rows) if asked else []
    rest = _paths_in_order(a, [x for x in rows if owner(x["path"])[1].lower() != asked])
    return first + rest + [x for y in by_kind.values() for x in _disorder(y)]


def _paths_in_order(a: Answer, rows: list[dict[str, Any]]) -> list[str]:
    """По пути, расширение после основной конфигурации. Без индекса и внутри расширения порядок задаёт диск."""
    near = ((0, _native(a, x["path"])) if x["path"] in FILES else (1, "") for x in rows)
    return [] if a.stand == "cf-live" else _disorder(near)


class Table(NamedTuple):
    """Помощник, у которого каждая строка - одна запись эталона."""

    take: Callable[[dict[str, Any]], Any]  # что взять из строки ответа
    want: Callable[[Answer], list[Any]]  # все строки под отбором
    maybe: Callable[[Answer], list[Any]] = lambda a: []  # чего может и не быть
    order: Callable[[Answer, list[dict[str, Any]]], list[str]] = lambda a, rows: []  # когда порядок обещан


TABLES = {
    "find_attributes": Table(
        lambda x: (
            *(x[k] for k in ("category", "object_name", "ts_name", "attr_name")),
            *(() if unseen(x) else (x["attr_kind"], _types(x["attr_type"]))),
        ),
        lambda a: _attributes(a) + _unseen(a),
        _unseen,
    ),
    "find_predefined": Table(
        lambda x: (x["category"], x["object_name"], x["item_name"]), _predefined, lambda a: _predefined(a, True)
    ),
    "find_module": Table(lambda x: x["path"], _modules, order=_modules_in_order),
    "find_by_type": Table(lambda x: x["path"], _modules, order=_paths_in_order),
    "search_objects": Table(
        lambda x: (x["category"], x["object_name"], x["synonym"], x["file"]),
        _objects,
        _unlisted,
        _objects_in_order,
    ),
    "search_regions": Table(
        lambda x: (x["module_path"], x["name"]),
        lambda a: [(p, x) for p, y in REGIONS.items() for x in y if _asks(a, query=x)],
    ),
    "search_module_headers": Table(
        lambda x: x["module_path"], lambda a: [p for p in METHODS if (x := _header(p)) and _asks(a, query=x)]
    ),
    "search_methods": Table(
        lambda x: (x["module_path"], x["name"]),
        lambda a: [(p, x) for p, y in METHODS.items() for x in y if _asks(a, query=f"{x}\n{owner(p)[1]}")],
        lambda a: [(p, x) for p, y in METHODS.items() for x in y if p in EXT_FILES],
    ),
    "find_event_subscriptions": Table(
        lambda x: (
            *(x["name"], x["event"], *(x.get("matched_types") or []), *(x.get("matched_sets") or [])),
            *(x.get("scope"), x.get("matched_via")),
        ),
        _subscriptions,
    ),
}
SOURCES = {  # откуда строка общего поиска: помощник, который ищет там же, и его параметр
    "method": ("search_methods", "query"),
    "object": ("search_objects", "query"),
    "region": ("search_regions", "query"),
    "header": ("search_module_headers", "query"),
    "attribute": ("find_attributes", "name"),
    "predefined": ("find_predefined", "name"),
}


def _table(a: Answer, tool: str, rows: list[dict[str, Any]]) -> Need:
    """Строка расширения, которой никто не ждал, - не ошибка: сейчас программа видит в нём не всё."""
    take, need, maybe = TABLES[tool].take, TABLES[tool].want(a), TABLES[tool].maybe
    got = [(take(x), str(x.get("source_file", x.get("module_path", "")))) for x in rows]
    mine = [x for x, p in got if x in need or not p.startswith("../ext/")]
    cap = a.args.get("limit")
    return Need(mine, need, cap and cap - len(got) + len(mine), maybe(a))


def _head(x: dict[str, Any]) -> dict[str, Any]:
    """Строка общего поиска называет тот же объект, что и найденная запись."""
    path = next(x["detail"][k] for k in PATHS if k in x["detail"])
    near = {"path": path, "path_kind": "bsl" if path.endswith(".bsl") else "metadata"}
    return near | {k: x["detail"][k] for k in ("object_name", "owner") if k in x["detail"]}


def search(a: Answer) -> list[str]:
    """Общий поиск: в каждом источнике найдено то же, что находит его помощник."""
    out = [f"{k}: {x[k]}, а в записи {y}" for x in a.v for k, y in _head(x).items() if x[k] != y]
    for kind, (tool, param) in SOURCES.items():
        rows = [x["detail"] for x in a.v if x["source_type"] == kind]
        if a.args.get("scope", "all") in ("all", f"{kind}s"):
            b = copy.copy(a)
            b.tool, b.args = tool, {param: a.args.get("query", "")}
            n = _table(b, tool, rows)
            # предел один на все источники: чьи строки он вытеснил, программа не обещает
            full = len(a.v) >= a.args.get("limit", 30)
            out += [f"{kind}: {x}" for x in odd_rows(n._replace(cap=len(rows) if full else None))]
        elif rows:
            out.append(f"лишнее: {kind}")
    return out


def find_unresolved_calls(a: Answer) -> list[str]:
    """Сначала основная конфигурация, в ней по файлу, строке и имени. Состав сверен в rows и checks."""
    near = [(x.get("owner", "main"), x) for x in a.v["issues"]]
    return _disorder((o != "main", o, _native(a, x["file"]), x["line"], x["target"]) for o, x in near)


def find_exports(a: Answer) -> list[str]:
    return _disorder(x["line"] for x in a.v)


def get_module_outline(a: Answer) -> list[str]:
    """Области и методы идут так, как стоят в модуле."""
    out, near = [], [{"children": a.v["outline"], "methods": a.v.get("orphan_methods")}]
    for x in near:
        near += (inner := x.get("children") or [])
        out += _disorder(y["line"] for y in inner) + _disorder(y["line"] for y in x.get("methods") or [])
    return out


# ─────────────────────────── объект и то, что с ним связано ─────────────────────────────


def analyze_subsystem(a: Answer) -> Need:
    """Подсистемы с таким именем. Состав каждой сверен в rows."""
    near = [p for p in MAIN if re.search(r"(^|/)Subsystems/\w+\.xml$", p)]
    return Need(
        [x["file"] for x in a.v["subsystems"]],
        [p for p in near if _asks(a, name=p.split("/")[-1].removesuffix(".xml"))],
    )


def extract_queries(a: Answer) -> Need:
    """Методы модуля, в тексте которых есть запрос, - столько раз, сколько в них запросов."""
    path, lines = a.args["path"], TEXTS[a.args["path"]].split("\n")
    found = {x: "\n".join(lines[y["line"] - 1 : y["last"] + 1]).count('"ВЫБРАТЬ') for x, y in METHODS[path].items()}
    return Need([x["procedure"] for x in a.v], [x for x, n in found.items() for _ in range(n)])


def find_functional_options(a: Answer) -> Need:
    want = [x[0] for x in OPTIONS if any(y.endswith("." + a.args["object_name"]) for y in x[3])]
    return Need([x["name"] for x in a.v["xml_options"]], want, a.args.get("limit"))


def find_register_writers(a: Answer) -> list[str]:
    """Документы, которые пишут регистр в коде, и те, у которых он назван в движениях. Вторые идут по имени."""
    name = a.args["register_name"]
    code = ["ЗаказПокупателя"] * ((name, "code") in PROFILE["registers"][2])
    said = [x for (k, x), o in MODEL.items() if k == "Documents" and f"Register.{name}<" in o.props]
    out = odd_rows(Need([x["document"] for x in a.v["writers"]], code)) + _disorder(a.v["declared_documents"])
    return out + odd_rows(Need(a.v["declared_documents"], said))


# ─────────────────────────── ссылки ─────────────────────────────


def find_references_to_object(a: Answer) -> list[str]:
    """Все ссылки на объект. Может появиться и такая, какой программа пока не собирает: о ней - ref.*."""
    name, kinds = refs.target(a.args["object_ref"]), a.args.get("kinds")
    rows = [refs.Link(x["used_in"], x["path"], x["kind"], x["line"]) for x in a.v["references"]]
    new = [x for x in rows if (".".join(x.used_in.split(".")[:2]), x.path) in refs.UNSEEN_IN.get(name, ())]
    want = [x for x in refs.LINKS.get(name, []) if not kinds or x.kind in kinds]
    if a.stand == "edt":  # состав и предопределённые записаны там в файле самого объекта
        want = [x._replace(line=None, path=re.sub(r"/Ext/(Content|Predefined)\.xml$", ".xml", x.path)) for x in want]
    maybe = [x for x in want if a.stand == "cf-live" and x.kind in refs.INDEXED] + refs.AS_OBJECT.get(name, [])
    room = a.args.get("limit")
    out = odd_rows(Need([x for x in rows if x not in new], want, room and room - len(new), maybe))
    return out + (odd_rows(_uses(a, name, a.v["code_usages"])) if a.args.get("include_code") else [])


def find_code_usages(a: Answer) -> Need:
    return _uses(a, refs.target(a.args["object_ref"]), a.v["usages"], a.args.get("kind"))


def _uses(a: Answer, name: str, rows: list[dict[str, Any]], kind: str | None = None) -> Need:
    """Без индекса это поиск имени по тексту первых модулей: вид обращения не назван, и отбор по виду не действует."""
    want = [x for x in refs.USED.get(name, []) if kind in (None, x.kind)]
    if a.stand == "cf-live":
        b = copy.copy(a)
        b.args = {"pattern": name.split(".")[1]}
        want = [refs.Use(p, n, "unknown", None) for p, x in _hits(b, _modules_of(a, "", 40)).items() for n in x]
    return Need([refs.Use(x["path"], x["line"], x["kind"], x["member"]) for x in rows], want, a.args.get("limit"))


# ─────────────────────────── формы, доработки и карточка ─────────────────────────────

INNER = {"StartChoice", "Clearing", "Opening", "OnCurrentPageChange", "Click", "OnClick"}  # в EDT: calls.form.edt


def _form(root: ET.Element, handler: str) -> list[Any]:
    """Обработчики, команды и реквизиты формы."""
    tag = lambda e: e.tag.rpartition("}")[2]  # noqa: E731
    find = lambda e, *names: [x for x in e if tag(x) in names]  # noqa: E731
    out: list[Any] = []
    for e in root.iter():
        whose = (names.value(tag(e)), "".join(x.text or "" for x in find(e, "DataPath")), "element")
        for x in (y for z in find(e, "Events") for y in z):
            if handler in ("", x.text):
                if e is root:
                    out.append(("handler", "", x.get("name"), x.text, "", "", "form"))
                else:
                    out.append(("handler", e.get("name"), x.get("name"), x.text, *whose))
    for x in (y for z in find(root, "Commands") for y in z):
        out.append(("command", x.get("name"), "".join(y.text or "" for y in find(x, "Action"))))
    for x in (y for z in find(root, "Attributes") for y in z):
        kinds = [y.text for z in find(x, "Type") for y in z.iter() if tag(y) in ("Type", "TypeSet") and len(y) == 0]
        near = ["".join(y.text or "" for y in x.iter() if tag(y) == k) for k in ("MainTable", "QueryText")]
        out.append(("attribute", x.get("name"), _types(kinds), bool(find(x, "MainAttribute")), *near))
    return out


def parse_form(a: Answer) -> list[str]:
    """Каждая форма объекта с её обработчиками, командами и реквизитами; handler оставляет один обработчик."""
    want: dict[str, list[Any]] = {}
    for p, t in MAIN.items():
        _, name, form = owner(p)
        if (
            p.endswith("/Ext/Form.xml")
            and name == a.args["object_name"]
            and a.args.get("form_name") in (None, "", form)
        ):
            rows = _form(ET.fromstring(t.encode("utf-8")), a.args.get("handler", ""))
            if not a.args.get("handler") or rows[0][0] == "handler":
                want[p] = rows
    mine = [f for f in a.v if not f["file"].startswith("../ext/")]
    out = odd_rows(Need([f["file"] for f in mine], want))
    for f in mine:
        got = [("handler", *(h[k] for k in ("element", "event", "handler"))) for h in f["handlers"]]
        whose = [(names.value(h["element_type"]), h["data_path"], h["scope"]) for h in f["handlers"]]
        got = [(*x, *y) for x, y in zip(got, whose)]
        got += [("command", c["name"], c["action"]) for c in f["commands"]]
        got += [
            ("attribute", x["name"], _types(x["types"]), x["main"], x.get("main_table", ""), x.get("query_text", ""))
            for x in f["attributes"]
        ]
        rows = want.get(f["file"], [])
        soft = [x for x in rows if x[0] == "handler" and x[1] and x[2] in INNER and a.stand == "edt"]
        out += odd_rows(Need(got, rows, None, soft))
    return out


def find_custom_modifications(a: Answer) -> list[str]:
    """Методы объекта с одной из названных приставок."""
    asked = a.args.get("custom_prefixes")
    if not asked:
        return []
    near = [(p, x) for p, y in METHODS.items() if owner(p)[1] == a.args["object_name"] for x in y]
    want = [(p, x) for p, x in near if x.lower().startswith(tuple(i.lower() for i in asked))]
    got = [(x["path"], y["name"]) for x in a.v["modifications"] for y in x["custom_procedures"]]
    return odd_rows(Need(got, want)) + odd_rows(Need(a.v["prefixes_used"], asked))


def get_overrides(a: Answer) -> list[str] | Need:
    """Перехват в эталоне один. Со смещением - beyond."""
    want = [x for x in OVERRIDE if _asks(a, object_name=x[0], method_name=x[1])]
    return [] if a.args.get("offset") else Need(_outer(a.v), want, a.args.get("limit"))


def get_object_profile(a: Answer) -> list[str]:
    """Карточка документа-образца: при любых параметрах каждый раздел тот же, limit режет только его строки."""
    if a.args["name"] != ORDER:
        return []
    asked = [{"роли": "roles"}.get(x, x) for x in a.args.get("sections") or PROFILE]
    got, out = _profile(a.v), []
    for k in PROFILE:
        if k not in asked or k not in got:
            out += [f"раздел {k} {'потерян' if k in asked else 'лишний'}"] * ((k in asked) != (k in got))
            continue
        out += [] if same(got[k][:2], PROFILE[k][:2]) else [f"{k}: {got[k][:2]}, а должно быть {PROFILE[k][:2]}"]
        want = PROFILE[k][2]  # строка с новым полем где-нибудь внутри - та же строка
        rows = [next((w for w in want if same(x, w)), x) for x in got[k][2]]
        out += [f"{k}: {x}" for x in odd_rows(Need(map(repr, rows), map(repr, want), a.args.get("limit")))]
    return out


RULES: dict[str, Callable[[Answer], Need | list[str]]] = {
    x.__name__: x
    for x in (
        *(git_search, safe_grep, find_files, grep, grep_summary, grep_read, count_matches),
        *(find_callers, find_callers_context, find_call_hierarchy, find_references_to_object, find_code_usages),
        *(search, parse_form, find_custom_modifications, get_overrides, get_object_profile),
        *(find_unresolved_calls, find_exports, get_module_outline, analyze_subsystem, extract_queries),
        *(find_functional_options, find_register_writers),
    )
}
RULES["find_ext_overrides"] = get_overrides


def narrow(a: Answer, defaults: dict[str, int]) -> list[str]:
    """Каких строк в ответе не хватает и какие в нём лишние. defaults - пределы, которые действуют и без параметра."""
    if a.error or a.args.get("count_only") or a.tool not in RULES and a.tool not in TABLES:
        return []
    a = copy.copy(a)
    a.args = defaults | a.args
    if a.tool in RULES:
        n = RULES[a.tool](a)
        return odd_rows(n) if isinstance(n, Need) else n
    rows = a.v if isinstance(a.v, list) else next(a.v[k] for k in LISTS if k in a.v)
    return odd_rows(_table(a, a.tool, rows)) + TABLES[a.tool].order(a, rows)
