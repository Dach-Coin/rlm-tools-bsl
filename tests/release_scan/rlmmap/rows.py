"""Сверка каждой строки ответа с эталоном: поля строки говорят об одном и том же, списки полны, числа названы верно.

Остальные проверки ищут в ответе верную строку. Здесь наоборот: чужое имя, неверное поле, повтор или лишняя строка
не должны пройти рядом с ней. Проверяются только поля, смысл которых известен: новое поле в ответе - не ошибка.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from collections import Counter
from itertools import pairwise
from pathlib import PurePosixPath
from typing import Any, Callable

from . import bsltext, model as m, names
from .lab import Answer
from .stands import edt_files

FILES = m.dump_files()
EXT_FILES = {"../ext/" + p: t for p, t in m.extension_files().items()}
TEXTS = {p: t for p, t in (FILES | EXT_FILES).items() if isinstance(t, str)}
FOLDERS = {k.folder: k.en for k in m.KINDS.values()}
OBJECTS = {  # (каталог вида, имя)
    (a, b.removesuffix(".xml")) for path in FILES | EXT_FILES for a, b in pairwise(path.split("/")) if a in FOLDERS
}
MODEL = {(m.KINDS[o.kind].folder, o.name): o for o in m.OBJECTS}
_CF = {names.path(p): p for p in [*EXT_FILES, *FILES]}
EDT = {  # путь в ответах по проекту EDT → текст
    ("" if k.startswith("Demo/") else "../../ext/src/") + k.partition("/src/")[2]: v.decode("utf-8", "replace")
    for k, v in edt_files().items()
    if "/src/" in k
}


def line_of(path: Any, number: Any) -> str:
    """Строка эталона, на которую указывает ответ. Нет такой - пустая."""
    lines = TEXTS.get(path, "").split("\n")
    return lines[number - 1] if isinstance(number, int) and 0 < number <= len(lines) else ""


def owner(path: str) -> tuple[str, str, str | None]:
    """Вид, имя и форма, которым принадлежит файл."""
    p = path.removeprefix("../ext/").split("/")
    if p[0] == "Ext" or len(p) < 2:
        return "Configuration", "", None
    form = p[3] if p[2:3] == ["Forms"] else (p[1] if p[0] == "CommonForms" else None)
    return p[0], p[1].removesuffix(".xml"), form


def as_cf(v: Any, target: str = "") -> Any:
    """Ответ по проекту EDT, как если бы его дала выгрузка: пути её, а номера строк в описателях сверены здесь."""
    if isinstance(v, list):
        return [as_cf(x, target) for x in v]
    if isinstance(v, dict):
        out = {k: as_cf(x, target) for k, x in v.items()}
        path = next((x for x in v.values() if isinstance(x, str) and x.endswith((".mdo", ".form", ".rights"))), None)
        if path and isinstance(v.get("line"), int):
            line = [*EDT.get(path, "").split("\n"), ""][v["line"] - 1 : v["line"]]
            out["line"] = None if line and str(v.get("to") or target).split(".")[-1] in line[0] else "не та"
        if v.get("owner_ref") and str(v.get("file")).endswith(".mdo"):  # в EDT макет описан в файле объекта
            out["file"] = out["file"].removesuffix(".xml") + f"/Templates/{v.get('name')}.xml"
        return out
    if isinstance(v, str) and re.fullmatch(r"[^\s:*]+/[^\s:*]+\.(bsl|xml|mdo|form|rights|dcs)", v):
        return _CF.get(names.path(v), v) if v in EDT else "нет/" + v
    return v


# ─────────────────────────── что известно о каждом имени ─────────────────────────────


def _regions(text: str) -> dict[str, tuple[int, int]]:
    out, stack = {}, []
    for n, line in enumerate(bsltext.strip(text).split("\n"), 1):
        if g := re.match(r"[ \t]*#(?:Область|Region)[ \t]+(\w+)", line, re.I):
            stack.append((g[1], n))
        elif re.match(r"[ \t]*#(?:КонецОбласти|EndRegion)", line, re.I) and stack:
            name, start = stack.pop()
            out[name] = (start, n)
    return out


METHODS = {p: {x["name"]: x for x in bsltext.methods(t)} for p, t in TEXTS.items() if p.endswith(".bsl")}
KEYS = {f"{names.path(p)}::{x.lower()}" for p, y in METHODS.items() for x in y}  # так метод назван в графе вызовов


def _swallowed(methods: dict[str, Any]) -> dict[str, Any]:
    """Известная ошибка: метод, записанный в одну строку, тянется до конца следующего, а следующий пропал."""
    out: dict[str, Any] = {}
    for x in methods.values():
        last = next(reversed(out.values()), None)
        if last and last["line"] == last["last"]:
            out[last["name"]] = {**last, "last": x["last"]}
        else:
            out[x["name"]] = x
    return out


# Модуль, как его видит программа: верно или с этой ошибкой. Всё остальное в ответе сверяется в обоих случаях.
SEEN = {p: [x] if (y := _swallowed(x)) == x else [x, y] for p, x in METHODS.items()}
REGIONS = {p: _regions(TEXTS[p]) for p in METHODS}
SYNONYMS: dict[str, set[str]] = {}  # имя → синонимы всех, кого так зовут
TYPES: dict[str, set[tuple[str, ...]]] = {}
PREDEFINED: dict[str, tuple[str, str]] = {}  # имя → (код, это группа)
ITEM_TYPES: dict[str, tuple[str, ...]] = {}  # имя предопределённого → типы


def _types(v: Any) -> tuple[str, ...]:
    return tuple(sorted(map(names.value, v if isinstance(v, list) else [v])))


def _collect() -> None:
    tag = lambda e: e.tag.rpartition("}")[2]  # noqa: E731
    for path, text in TEXTS.items():
        if not path.endswith(".xml"):
            continue
        for e in ET.fromstring(text.encode("utf-8")).iter():
            kids = {tag(x): x for x in e}
            if tag(e) == "Item" and "Code" in kids and "Name" in kids:
                name = kids["Name"].text or ""
                SYNONYMS.setdefault(name, set()).add(kids["Description"].text or "")
                PREDEFINED[name] = (
                    kids["Code"].text or "",
                    kids["IsFolder"].text or "" if "IsFolder" in kids else "false",
                )
                kinds = kids["Type"].iter() if "Type" in kids else ()
                ITEM_TYPES[name] = _types([x.text for x in kinds if tag(x) in ("Type", "TypeSet") and x.text])
            if "Properties" not in kids:
                continue
            p = {tag(x): x for x in kids["Properties"]}
            name = p["Name"].text or ""
            found = [x.text or "" for x in p["Synonym"].iter() if tag(x) == "content"] if "Synonym" in p else []
            SYNONYMS.setdefault(name, set()).add(found[0] if found else "")
            if "Type" in p:
                types = [x.text for x in p["Type"].iter() if tag(x) in ("Type", "TypeSet") and x.text]
                TYPES.setdefault(name, set()).add(_types(types))


_collect()

# Элементы, которых программа пока не показывает: признаки учёта, графы журнала, измерения последовательности. Когда они
# появятся, их имя, тип и вид сверяются с эталоном. Как назовут новый вид, неизвестно, поэтому записано, чем он не может быть.
SPECIAL = {
    "AccountingFlag": r"dimension|resource|^ts_|^addressing|column",
    "ExtDimensionAccountingFlag": r"^dimension|resource|^ts_|^addressing|column",
    "Column": r"dimension|resource|^ts_|^addressing|flag",
    "Dimension": r"attribute|resource|flag|column",  # у регистров измерения описаны в dims, здесь - последовательность
}
PARTS = ("attributes", "dimensions", "resources", "tabular_sections", "addressing_attributes", "predefined_items")


def _special(kids: str) -> dict[str, tuple[str, str, set[tuple]]]:
    """Имя → в каком известном списке ему место, какие виды не подходят, какими могут быть типы."""
    out = {}
    for tag, name, body in re.findall(rf"<({'|'.join(SPECIAL)}) .*?<Name>(\w+)<(.*?)</\1>", kids):
        types = {_types(re.findall(r"<v8:Type>([^<]+)<", body))}
        if tag == "Column":  # своего типа у графы нет: есть ссылки на реквизиты документов
            links = re.findall(r">(\w+\.\w+\.\w+\.\w+)<", body)
            types |= {(None,), _types(links), *(t for x in links for t in TYPES[x.split(".")[-1]])}
        out[name] = ("dimensions" if tag == "Dimension" else "attributes", SPECIAL[tag], types)
    return out


UNSEEN = {k: x for k, o in MODEL.items() if (x := _special(o.kids))}


def unseen(v: Any) -> bool:
    """Верная строка find_attributes о таком элементе."""
    if not isinstance(v, dict) or v.get("ts_name") or not v.get("attr_kind"):
        return False
    _, wrong, types = UNSEEN.get((v.get("category"), v.get("object_name")), {}).get(v.get("attr_name"), ("", "", ()))
    return _types(v.get("attr_type")) in types and not re.search(wrong, v["attr_kind"])


def _trim(v: dict[str, Any]) -> dict[str, Any]:
    """Карточка объекта без таких элементов: каждый может быть один раз в своём списке или в новом разделе."""
    folder = v.get("category") or getattr(m.KINDS.get(str(v.get("object_type"))), "folder", None)
    near = UNSEEN.get((folder, v.get("object_name") or v.get("name")), {})
    out = dict(v)
    for k, rows in v.items() if near else ():
        left = {n: types for n, (at, _, types) in near.items() if k == at or k not in PARTS}
        if not isinstance(rows, list):
            continue
        out[k] = kept = []
        for x in rows:
            name, types = (x.get("name"), x.get("type", "")) if isinstance(x, dict) else (x, "")
            if isinstance(name, str) and name in left and (types == "" or _types(types) in left[name]):
                del left[name]
            else:
                kept.append(x)
    return out


INNER = {x for t in TEXTS.values() for y in re.findall(r"<ChildItems>.*?</ChildItems>", t, re.S) for x in re.findall(r"<Name>(\w+)<", y)}  # fmt: skip


def _ahead(v: Any) -> bool:
    """Строка, которой пока нет, об этом есть issue: такой элемент, вложенный предопределённый, реквизит или форма
    расширения, привязка вместо вызова. Она может появиться сначала в ответе по индексу, а без него позже."""
    if not isinstance(v, dict):
        return False
    new = "is_folder" in v and (v.get("item_name") or v.get("name")) in INNER
    new |= str(v.get("attr_name")).startswith("др_") or "handlers" in v and str(v["form_name"]).startswith("др_")
    new |= "file" in v and "text" in v and not str(v["file"]).endswith(".bsl")  # find_callers: подписка, задание, форма
    return new or unseen(v) or _ahead(v.get("detail"))


def familiar(v: Any) -> Any:
    """Ответ без таких строк. Неверная или лишняя остаётся, и её находит обычная сверка."""
    if isinstance(v, list):
        return [familiar(x) for x in v if not _ahead(x)]
    nested = ("children", "items") if isinstance(v, dict) and "is_folder" in v else ()
    return {k: familiar(x) for k, x in _trim(v).items() if k not in nested} if isinstance(v, dict) else v


# ─────────────────────────── имена, файлы и строки ─────────────────────────────

PATHS = ("file", "path", "module_path", "source_file", "source_path", "ext_module_path", "extension_file")
NAMED = ("name", "object_name", "attr_name", "caller_name", "used_in")


def strangers(v: Any, keys: tuple[str, ...] = PATHS) -> list[str]:
    """Что в ответе не из эталона: объект, файл, строка файла или объект рядом с чужим файлом.

    keys - где обязан стоять файл. Пустое или непонятное значение там - тоже ошибка, а не повод пропустить строку."""
    if isinstance(v, list):
        return [x for i in v for x in strangers(i, keys)]
    if not isinstance(v, dict):
        return []
    out = [x for i in v.values() for x in strangers(i, keys)]
    # Модуля нет у формы без кода и у последнего шага find_path, когда метод найден только по имени.
    bare = "call_line" in v and v["call_line"] is None or "form_name" in v and str(v.get("file")).endswith(".xml")
    out += [
        f"пусто в {k}: {str(v)[:120]}" for k in (*NAMED, *keys) if v.get(k) == "" and not (bare and k == "module_path")
    ]
    paths = [
        x
        for k, x in v.items()
        if isinstance(x, str) and x and (k in keys or re.fullmatch(r"[^\s:*]+/[^\s:*]+\.(bsl|xml|mdo)", x))
    ]
    out += [x for x in paths if x not in FILES and x not in EXT_FILES]
    folder, name = v.get("category"), v.get("object_name")
    used, source = str(v.get("used_in") or "").split("."), v.get("source_name")  # source_name - кто вызывает обработчик
    seen = v.get("kind") == "unknown"  # поиск по тексту: в object_name то, что искали, и вид обращения не определён
    if "category" in v and "object_name" in v and bool(folder) != bool(name) and not source and not seen:
        out.append(f"объект назван наполовину: {folder}, {name}")
    if folder and name and (folder, name) not in OBJECTS:
        out.append(f"{folder}, {name}")
    elif folder and name and not source:  # иначе файл не самого объекта, а подписки, задания или формы
        out += [f"{folder}, {name} в файле {x}" for x in paths[:1] if f"/{folder}/{name}" not in "/" + x]
    if used[0] and (len(used) < 2 or used[0] not in m.KINDS or (m.KINDS[used[0]].folder, used[1]) not in OBJECTS):
        out.append(".".join(used))
    if v.get("source_kind") in m.KINDS and (m.KINDS[v["source_kind"]].folder, source) not in OBJECTS:
        out.append(f"{v['source_kind']}.{source}")
    text = TEXTS.get(paths[0], "") if paths else ""
    if (attr := v.get("attr_name")) and text and f"<Name>{attr}</Name>" not in text:
        out.append(f"{paths[0]}, реквизит {attr}")
    line = v.get("line")
    if line is not None and (not isinstance(line, int) or text and not 0 < line <= text.count("\n") + 1):
        out.append(f"{paths[0] if paths else 'без файла'}, строка {line!r}")
    return out


# ─────────────────────────── поля строки ─────────────────────────────

# Записаны в файле объекта теми же словами.
WRITTEN = ("event", "method_name", "root_url", "namespace", "template", "location", "template_type")
WRITTEN += ("return_type", "handler", "http_method", "use", "predefined", "main_table")
FLAGS = {k: k.replace("_", "") for k in ("global", "server", "server_call", "privileged", "external_connection")}
FLAGS |= {"client_managed": "ClientManagedApplication", "client_ordinary": "ClientOrdinaryApplication"}
FLAGS |= {"return_values_reuse": "ReturnValuesReuse"}
WORDS = {"function": ("Функция", "Function"), "procedure": ("Процедура", "Procedure")}


NAMELESS = ("Configuration", "Bots", "IntegrationServices", "Sequences")  # у этих модулей вид и имя не названы


def _by_path(v: dict[str, Any], path: str) -> dict[str, bool]:
    """Владелец, вид, объект и форма выводятся из пути к файлу."""
    text, bad = TEXTS[path], {}
    folder, name, form = owner(path)
    if v.get("owner") is not None:
        bad["owner"] = v["owner"] != ("main" if path in FILES else "extension:Доработки")
    if "source_name" not in v and v.get("kind") != "unknown":
        want = {"category": folder, "object_name": name}
        if path.endswith(".bsl"):
            want |= {"module_type": PurePosixPath(path).stem}
            bad["form_name"] = v.get("form_name", form) != form
        bad |= {k: v[k] != x for k, x in want.items() if v.get(k) or k in v and folder not in NAMELESS}
        if "module_name" in v and folder == "CommonModules":
            bad["module_name"] = v["module_name"] != name
    if v.get("owner_ref"):
        bad["owner_ref"] = v["owner_ref"] != f"{FOLDERS.get(folder)}.{name}"
    if v.get("edge_type") in ("subscription", "scheduled_job", "form_event"):  # что запускает метод
        bad["source_name"] = v["source_name"] != (form or name)
        element, _, event = v["detail"].rpartition(".")
        near = f'"{event}">{v["caller_name"]}<' if v["edge_type"] == "form_event" else f">{event}<" * bool(event)
        bad["detail"] = near not in text or element not in text
    if path.endswith(".xml"):
        for k in WRITTEN:
            if isinstance(v.get(k), (str, bool)) and v[k] != "":
                bad[k] = f">{str(v[k]).lower()}<" not in text.lower()
        if form and "form_name" in v:
            bad["form_name"] = v["form_name"] != form
        if v.get("name") and "/Ext/" not in path:
            bad["name"] = v["name"] != PurePosixPath(path).stem
        if isinstance(v.get("source_count"), int):  # типы, названные прямо, без наборов
            bad["source_count"] = v["source_count"] != len(re.findall(r"<v8:Type>cfg:(?!DefinedType)", text))
        if "used_in" in v and isinstance(v.get("line"), int):  # все свойства объекта стоят на строке с его именем
            bad["line"] = f"<Name>{name}</Name>" not in line_of(path, v["line"]) and "/Ext/" not in path
        for k, tag in FLAGS.items():
            if k in v:
                bad[k] = f"<{tag}>{v[k]}</{tag}>".lower() not in text.lower()
    if "form_name" in v and path.endswith("Form.xml"):
        module = path.replace("Form.xml", "Form/Module.bsl")
        bad["module_path"] = v.get("module_path", "") != (module if module in TEXTS else "")
    return bad


def _by_name(v: dict[str, Any]) -> dict[str, bool]:
    """Синоним, тип и код известны по имени. null вместо них - такая же ошибка, как чужое значение."""
    bad, unread = {}, v.get("template_type", "") is None  # без индекса описание макета лежит в другом файле
    for a, b in (
        ("name", "synonym"),
        ("object_name", "synonym"),
        ("attr_name", "attr_synonym"),
        ("item_name", "item_synonym"),
    ):
        if v.get(a) in SYNONYMS and b in v and not (unread and v[b] is None):
            bad[b] = v[b] not in SYNONYMS[v[a]]
    for a, b, near in (("name", "type", "synonym"), ("attr_name", "attr_type", "attr_synonym")):
        if v.get(a) in TYPES and near in v and b in v and not unseen(v):
            bad[b] = _types(v[b]) not in TYPES[v[a]]
    for a, b in (("name", "code"), ("item_name", "item_code")):
        if v.get(a) in PREDEFINED and "is_folder" in v:
            bad[b] = (v[b], str(v["is_folder"]).lower()) != PREDEFINED[v[a]]
            if isinstance(v.get("types"), list):
                bad["types"] = _types(v["types"]) != ITEM_TYPES[v[a]]
    if "handler_procedure" in v and "handler" in v:
        full = f"CommonModule.{v['handler_module']}.{v['handler_procedure']}"
        bad["handler"] = v["handler"] != full
    if "handler_procedure" in v:
        module = f"CommonModules/{v['handler_module']}/Ext/Module.bsl"
        bad["handler_procedure"] = v["handler_procedure"] not in METHODS.get(module, {})
    return bad


def _nested(outline: list[dict[str, Any]]) -> list[str]:
    return [x for r in outline for x in (r["region"], *_nested(r.get("children") or []))]


def _in_module(v: dict[str, Any], path: str, own: bool, methods: dict[str, Any]) -> dict[str, bool]:
    """Методы, области и строки модуля."""
    bad, line = {}, v.get("line")
    if "end_line" in v and "type" in v:
        x = (
            methods.get(v["name"])
            if "name" in v
            else next((x for x in methods.values() if x["line"] + 1 == line), None)
        )
        size = x["last"] - x["line"] + 1 if x else 0
        want = (
            {"line": x["line"] + 1, "is_export": x["export"], "params": x["params"]}
            if x
            else {"name": None, "line": None}
        )
        want |= {"end_line": x["last"] + 1, "loc": size} if x else {}
        bad |= {k: v[k] != w for k, w in want.items() if k in v}
        bad["type"] = bool(x) and v["type"] not in WORDS[x["kind"]]
    elif "end_line" in v and (v.get("region") or v.get("name")):
        span = REGIONS[path].get(v.get("region") or v["name"])
        bad["region"] = span != (line, v["end_line"])
        if span and "totals" in v:
            inside = [x for x in methods.values() if span[0] <= x["line"] + 1 <= span[1]]
            size = {"methods": len(inside), "exports": sum(x["export"] for x in inside)}
            bad["totals"] = any(v["totals"][k] != n for k, n in size.items())
    if own and "call_kind" in v and "(" in (text := line_of(path, v.get("call_line", line))):
        # обработчик формы может быть назван по строке метода, а перехват - по аннотации: см. calls.form и calls.ext
        if not bsltext.DECL.match(text) and not text.startswith("&"):
            bad["call_kind"] = v["call_kind"] != ("background" if "ФоновыеЗадания." in text else "call")
    if isinstance(v.get("header_comment"), str):
        bad["header_comment"] = v["header_comment"].split("\n")[0].strip()[:60] not in TEXTS[path]
    if isinstance(v.get("lines"), list):  # строки, где документ пишет движения
        mark = f"Движения.{v['name']}." if "name" in v else "Движения."
        every = [n for n, t in enumerate(TEXTS[path].split("\n"), 1) if mark in t]
        bad["lines"] = not v["lines"] or not set(v["lines"]) <= set(every) or "name" in v and v["lines"] != every
    if own and isinstance(line, int) and v.get("source_kind") != "Extension":
        for k in ("text", "expression", "context"):
            if isinstance(v.get(k), str):
                bad[k] = v[k].strip()[:100] not in line_of(path, line) or not v[k].strip()
        name = v.get("caller_name") or v.get("caller") or v.get("procedure")
        if name:
            x = methods.get(name)
            above = bool(x) and line_of(path, x["line"]).startswith("&")  # перехват назван по строке аннотации
            bad["caller"] = not x or not x["line"] - above < line <= x["last"] + 1
            bad |= {k: v[k] != x["export"] for k in ("is_export", "caller_is_export") if x and k in v}
    if own:
        every, outer = list(methods), [n for n, x in methods.items() if x["export"]]
        if isinstance(v.get("totals"), dict):
            size = sum(x["last"] - x["line"] + 1 for x in methods.values())
            want = {"methods": len(every), "exports": len(outer), "regions": len(REGIONS[path]), "loc": size}
            bad["totals"] = any(v["totals"][k] != n for k, n in want.items())
        for k, want in (("procedures", every), ("exports", outer)):
            if isinstance(v.get(k), list):
                bad[k] = sorted(x["name"] for x in v[k]) != sorted(want)
        if isinstance(v.get("outline"), list):
            bad["outline"] = sorted(_nested(v["outline"])) != sorted(REGIONS[path])
        if "orphan_methods" in v:
            parts = [v, *v.get("outline", [])]
            got = [x["name"] for p in parts for k in ("orphan_methods", "methods") for x in p.get(k) or []]
            bad["orphan_methods"] = sorted(got) != sorted(every)
    return bad


def _of_object(v: dict[str, Any]) -> dict[str, bool]:
    """Состав объекта: реквизиты, табличные части, формы, макеты, команды, модули."""
    folder = v.get("category") or getattr(m.KINDS.get(str(v.get("object_type"))), "folder", None)
    name = v.get("object_name") or v.get("name")
    if (folder, name) not in MODEL:
        return {"object_type": "object_type" in v and (folder, name) not in OBJECTS}
    o, bad = MODEL[folder, name], {}
    label = lambda x: x["name"] if isinstance(x, dict) else x  # noqa: E731
    want = {
        "attributes": [x[0] for x in o.attrs],
        "dimensions": [x[0] for x in o.dims],
        "resources": [x[0] for x in o.res],
        "tabular_sections": [x[0] for x in o.tabs],
        "forms": [x for x in o.forms if x],
        "templates": o.templates,
        "commands": o.commands,
        "register_records": re.findall(r"RegisterRecords>.*?</RegisterRecords", o.props)
        and re.findall(r">(\w+\.\w+)<", re.findall(r"RegisterRecords>(.*?)</RegisterRecords", o.props)[0]),
    }
    if v.get("_meta", {}).get("index_used") is False and not v.get("templates"):
        del want["templates"]  # без индекса макетов нет, это видит сверка same.cf-live
    if "metadata" not in v and "form_name" not in v:
        for k, x in want.items():
            if isinstance(v.get(k), list):
                bad[k] = sorted(i for i in map(label, v[k]) if not i.startswith("др_")) != sorted(x)
    cols = {t: [c[0] for c in rows] for t, rows in o.tabs}
    for t in v.get("tabular_sections") or []:
        got = sorted(x["name"] for x in t.get("columns", t.get("attributes", [])))
        bad["tabular_sections"] = bad.get("tabular_sections", False) or got != sorted(cols.get(t["name"], []))
    if isinstance(v.get("enum_values_for_typed_refs"), dict):
        enums = re.findall(r"EnumRef\.(\w+)", str((o.attrs, o.dims, o.res, o.tabs, o.kids)))
        near = {f"EnumRef.{x}": MODEL["Enums", x].values for x in enums}
        got = v["enum_values_for_typed_refs"].items()
        got = {k.removeprefix("cfg:"): [(x.get("name"), x.get("synonym")) for x in y] for k, y in got}
        bad["enum_values_for_typed_refs"] = got != near
    if isinstance(v.get("predefined_items"), list):
        text = TEXTS.get(o.path + "/Ext/Predefined.xml", "")
        every, inner = (
            re.findall(r"<Name>(\w+)<", x)
            for x in (text, "".join(re.findall(r"<ChildItems>.*?</ChildItems>", text, re.S)))
        )
        got = [x["name"] for x in v["predefined_items"]]
        # вложенные в группу сверяет fact.predefined
        bad["predefined_items"] = not set(every) - set(inner) <= set(got) <= set(every)
    if v.get("posting"):
        bad["posting"] = f"<Posting>{v['posting']}</Posting>" not in TEXTS[o.path + ".xml"]
    if isinstance(v.get("modules"), list):
        mine = sorted(p for p in METHODS if p in FILES and owner(p)[:2] == (folder, name))
        bad["modules"] = sorted(x["path"] for x in v["modules"] if x["path"] in FILES) != mine
    if isinstance(v.get("addressing_attributes"), list):
        kids = re.findall(r"<AddressingAttribute .*?<Name>(\w+)<", o.kids)
        bad["addressing_attributes"] = sorted(map(label, v["addressing_attributes"])) != sorted(kids)
    refs = [r for r in v.get("references") or [] if "used_in_suffix" in r]
    if isinstance(v.get("references"), list):
        link = lambda t: re.findall(r"cfg:(\w+)Ref\.(\w+)", str(t))  # noqa: E731
        fields = [(f"Attribute.{x[0]}", x[2]) for x in o.attrs]
        fields += [(f"TabularSection.{t}.Attribute.{x[0]}", x[2]) for t, rows in o.tabs for x in rows]
        ends = {(f"{k}.{n}", f"{x}.Type", "attribute_type") for x, t in fields for k, n in link(t)}
        base = re.findall(r"<BasedOn>(.*?)</BasedOn>", o.props)
        ends |= {(x, "BasedOn", "based_on") for x in re.findall(r">(\w+\.\w+)<", "".join(base))}
        for x, form in re.findall(r"<Default(Object|List)Form>([^<]+)<", o.props):
            ends.add((form.partition(".Form.")[0], f"Default{x}Form={form}", f"default_{x.lower()}_form"))
        got = {(r["ref_object"], r["used_in_suffix"], r["ref_kind"]) for r in refs}
        known = {x[2] for x in ends} | {"attribute_type"}  # другой вид связи сверяют ref.*
        bad["references"] = {x for x in got if x[2] in known and ".Dimension" not in x[1]} != ends
    for r in refs:
        text, where = TEXTS[o.path + ".xml"], r["used_in_suffix"].split(".")
        if "ref_object" in r and (
            r["ref_object"].split(".")[-1] not in text or where[0] == "Attribute" and where[1] not in text
        ):
            bad["references"] = True
    return bad


# ─────────────────────────── списки и числа ─────────────────────────────

# Число в ответе → список рядом, длину которого оно называет.
COUNTS = {
    "returned": ("results", "issues", "overrides", "items", "subscriptions"),
    "total_writers": ("writers",),
    "declared_total": ("declared_registers",),
    "subsystems_found": ("subsystems",),
    "objects_returned": ("standard_objects",),
    "procedures_count": ("procedures",),
    "exports_count": ("exports",),
    "xml_total": ("xml_options",),
    "code_total": ("code_options", "code_usages"),
    "content_size": ("content",),
    "count": ("methods",),
}
LISTS = ("results", "issues", "overrides", "items", "subscriptions", "references", "usages", "definitions")
LISTS += ("templates", "modules")
UNIQUE = {"unique_objects": ("object_name",), "unique_methods": ("target_method",)}
UNIQUE |= {"unique_object_methods": ("object_name", "target_method"), "unique_extensions": ("extension_name",)}
GROUPS = {"by_kind": "kind", "by_owner": "owner", "by_reason": "reason", "by_target": "target"}
GROUPS |= {"by_annotation": "annotation", "code_by_kind": "kind"}
# Списки имён, файлов и номеров строк: каждое названо один раз. В новом списке равные значения - не ошибка.
ONCE = {"", "params", "forms", "commands", "types", "type", "attr_type", "tables", "content", "raw_content", "lines"}
ONCE |= {"rights", "right_names", "matched_objects", "matched_types", "matched_sets", "source_types", "candidates"}
ONCE |= {"source_type_sets", "modules_scanned", "register_records", "declared_registers", "declared_documents"}
# Тип «Владелец» содержит и ссылку на контрагента, и его объект: объект назван дважды по делу.
TWICE = (r'^"Catalog.Контрагенты"$', r"DefinedType\.Владелец\.")


def _numbers(v: dict[str, Any], cut_top: bool, key: str) -> dict[str, bool]:
    bad = {k: x > 0 for k, x in v.items() if k.startswith("failed_") and isinstance(x, int)}
    if isinstance(v.get("target_key"), str):
        file, _, method = v["target_key"].partition("::")
        bad["target_key"] = f"{names.path(file)}::{method}" not in KEYS or method != v.get("name", method).lower()
        if v.get("edge_type") == "cfe_override":  # назван модуль основной конфигурации и строка расширения
            near = next((p for p in METHODS if names.path(p) == names.path(file)), "")
            bad["file"] = v["file"] != near or not line_of("../ext/" + near, v["line"]).startswith("&")
    if key == "_meta":  # счётчики там о списке рядом, а не о списках внутри
        return bad
    for k, near in COUNTS.items():
        rows = next((v[x] for x in near if isinstance(v.get(x), list)), None)
        if rows is not None and isinstance(v.get(k), int):
            bad[k] = v[k] != len(rows)
    if "callers" in v and "exact_rows" in (v.get("meta") or {}):  # узел дерева вызовов
        bad["meta"] = v["meta"]["exact_rows"] + v["meta"]["fallback_rows"] != len(v["callers"])
    rows = next((v[k] for k in LISTS if isinstance(v.get(k), list)), None)
    if rows is not None and isinstance(v.get("total"), int):
        rest, offset = v["total"] - len(rows), v.get("offset") or 0
        bad["total"] = rest < 0
        for k, more in (("truncated", rest), ("has_more", rest - offset)):
            if k in v:
                bad[k] = v[k] != (more > 0)
        for g, field in GROUPS.items():
            near = v.get("code_usages") if g == "code_by_kind" else rows
            if isinstance(v.get(g), dict) and isinstance(near, list):
                same = v[g] == Counter(x.get(field) for x in near)
                bad[g] = not same and (sum(v[g].values()) != v["total"] or not rest)
    if "found" in v and "depth" in v:
        bad["found"], bad["depth"] = v["found"] != bool(v["path"]), not v["found"] and v["depth"] != 0
    if v.get("found") and isinstance(v.get("path"), list) and "depth" in v:
        bad["call_line"] = v["path"][-1].get("call_line") is not None  # дальше вызывать нечего
        bad["depth"] = v["depth"] != len(v["path"]) - ("call_line" in v["path"][-1])
        ends = [(x.get("from"), x.get("to")) for x in v["path"]]
        if "from" in v["path"][0]:
            chain = [v["from"], *(b for _, b in ends)]
            bad["path"] = chain != [*(a for a, _ in ends), v["to"]]
        else:
            bad["path"] = (v["path"][0]["name"], v["path"][-1]["name"]) != (v["from"], v["to"])
            bad["call_line"] |= any(
                b["name"] not in line_of(a["module_path"], a["call_line"]) for a, b in pairwise(v["path"])
            )
            for x in v["path"]:  # у последнего нет вызова, а может не быть и файла
                method, at = METHODS.get(x["module_path"], {}).get(x["name"]), x["call_line"]
                bad["call_kind"] = bad.get("call_kind", False) or (x["call_kind"] is None) != (at is None)
                if x["module_path"]:
                    here = method and (at is None or method["line"] < at <= method["last"] + 1)
                    bad["module_path"] = bad.get("module_path", False) or not here
    if isinstance(v.get("top"), list) and "occurrences" in v and not cut_top and len(v["top"]) < 20:  # 20 - без top
        bad["occurrences"] = v["occurrences"] != sum(x["count"] for x in v["top"])
        bad["files_matched"] = v["files_matched"] != len(v["top"])
        bad["groups"] = v["occurrences"] != sum(x["count"] for x in v["groups"])
    totals = v.get("totals")
    if isinstance(v.get("modules"), list) and isinstance(totals, dict) and "modules" in totals:
        parts = [x["totals"] for x in v["modules"]]
        want = [len(parts), *(sum(x[k] for x in parts) for k in ("methods", "exports"))]
        bad["totals"] = [totals[k] for k in ("modules", "methods", "exports")] != want
    if isinstance(v.get("detail"), dict) and isinstance(v.get("text"), str):
        near = ["name", "attr_name", "header_comment", "item_name", "item_synonym", "synonym"]
        near = [v["detail"].get(k) for k in near + ["object_name"] * (v.get("source_type") == "object")]
        bad["text"] = not any(x and (v["text"] == x or v["text"].startswith(f"{x} (")) for x in near)
    if isinstance(v.get("overrides"), list) and "unique_methods" in v and not v.get("truncated"):
        for k, keys in UNIQUE.items():
            bad[k] = v[k] != len({tuple(x[i] for i in keys) for x in v["overrides"]})
    if "code_lines" in v:
        bad["total_lines"] = v["total_lines"] != v["code_lines"] + v["comment_lines"] + v["empty_lines"]
    if isinstance(v.get("raw_content"), list) and "total_objects" in v:
        bad["total_objects"] = v["total_objects"] != len(v["raw_content"]) and not v.get("content_truncated")
        if not v.get("content_truncated"):
            listed = [f"{x['type']}.{x['name']}" for x in v["standard_objects"]]
            bad["standard_objects"] = sorted(listed) != sorted(v["raw_content"])
            bad["is_custom"] = any(x.get("is_custom") for x in v["standard_objects"])
    meta = v.get("_meta")
    if isinstance(v.get("callers"), list) and isinstance(meta, dict) and "total_callers" in meta:
        end = meta["offset"] + len(v["callers"])
        bad["_meta"] = (meta["returned"], meta["has_more"]) != (len(v["callers"]), meta["total_callers"] > end)
    return bad


def odd(v: Any, path: str = "", cut_top: bool = False) -> list[str]:
    """Что в ответе расходится с эталоном. path - файл, о котором спрашивали: в самих строках его может не быть."""
    return min((_odd(v, path, cut_top, "", known) for known in (0, -1)), key=len)


def _odd(v: Any, path: str, cut_top: bool, key: str, known: int) -> list[str]:
    """known: какой из SEEN сверять модули. Он один на весь ответ: карта, верная наполовину, неверна."""
    if isinstance(v, list):
        old = key in names.FIELDS or not names.WORD.fullmatch(key)  # в новом поле одинаковые записи могут быть верны
        many = Counter(
            json.dumps(x, ensure_ascii=False, sort_keys=True) for x in v if key in ONCE or old and isinstance(x, dict)
        )
        twice = [x for x, n in many.items() if n > 1 + any(re.search(t, x) for t in TWICE)]
        return [f"повтор: {x[:200]}" for x in twice] + [x for i in v for x in _odd(i, path, cut_top, key, known)]
    if not isinstance(v, dict):
        return []
    v = _trim(v)
    own = next((v[k] for k in ("module_path", *PATHS) if isinstance(v.get(k), str) and v[k] in TEXTS), "")
    path = own or path
    bad = _by_name(v) | _of_object(v) | _numbers(v, cut_top, key)
    if own and "annotation" not in v:  # у перехвата файлов несколько, его строку целиком сверяет whole.overrides
        bad |= _by_path(v, own)
    if path in METHODS and "annotation" not in v:
        bad |= _in_module(v, path, bool(own), SEEN[path][known])
    row = json.dumps(v, ensure_ascii=False)[:250]
    return [x for k, i in v.items() for x in _odd(i, path, cut_top, k, known)] + [
        f"{k}: {row}" for k, x in bad.items() if x
    ]


# ─────────────────────────── весь список ─────────────────────────────


def _glob(mask: str) -> str:
    return re.escape(mask).replace(r"\*\*/", "(.*/)?").replace(r"\*\*", ".*").replace(r"\*", "[^/]*")


FULL: dict[tuple[str, str], tuple[Callable[[Any], Any], Callable[[str], set[Any]]]] = {
    # (помощник, единственный параметр): что взять из строки ответа и какими должны быть все строки
    ("find_exports", "path"): (lambda x: x["name"], lambda p: {n for n, x in METHODS[p].items() if x["export"]}),
    ("glob_files", "pattern"): (str, lambda g: {p for p in FILES if re.fullmatch(_glob(g), p)}),
    ("find_files", "name"): (str, lambda n: {p for p in FILES if n in p}),
}


# Известная ошибка: этих видов поиск не знает. Каждому своя проверка kind.*.поиск.
UNLISTED = ("Bot", "CommandGroup", "CommonAttribute", "CommonPicture", "DocumentNumerator", "IntegrationService")
UNLISTED += ("FunctionalOptionsParameter", "Sequence", "SessionParameter", "WSReference")
UNLISTED += ("Language", "Configuration", "Style", "StyleItem")  # а этим искать и не положено
ECHO = ("document", "object", "register", "query", "root", "from", "to")  # о чём спрашивали


def _numbered(text: str) -> list[tuple[int, str]]:
    """Строки вида «12 | текст». Строка без номера - чужая."""
    found = [(re.fullmatch(r" *(\d+) \| ?(.*)", x), x) for x in text.split("\n")]
    return [(int(g[1]), g[2]) if g else (0, x) for g, x in found]


def _tree(text: str) -> list[str]:
    """Файлы из дерева каталогов. Строка без рисунка ветки - чужая."""
    top, *rest = text.split("\n")
    at, out = [] if top == "." else [top], []
    for x in rest:
        g = re.fullmatch(r"((?:│   |    )*)[├└]── (.+)", x)
        at = [*at[: len(g[1]) // 4 + (top != ".")], g[2]] if g else [*at, f"не ветка: {x}"]
        out.append("/".join(at))
    return [x for x, y in pairwise([*out, ""]) if not y.startswith(x + "/")]


def texts(a: Answer) -> list[str]:
    """Ответы текстом: тело метода, файл и дерево сверены построчно. Справку help так не проверить."""
    path, out = a.args.get("path", ""), []
    if a.tool in ("read_file", "read_files"):
        for p, t in {path: a.v}.items() if isinstance(a.v, str) else a.v.items():
            want = list(enumerate(TEXTS.get(p, "").rstrip("\n").split("\n"), 1))
            out += [] if _numbered(t) == want else [f"текст не тот: {p}"]
    if a.tool == "read_procedure" and path in METHODS:
        name = a.args["proc_name"]
        for n, t in {name: a.v}.items() if isinstance(a.v, str) else a.v.items():
            body, *more = t.split("\n\n// === Перехвачен")
            near = [x[n] for x in SEEN[path] if n in x]
            want = [list(enumerate(TEXTS[path].split("\n"), 1))[x["line"] : x["last"] + 1] for x in near]
            out += [] if _numbered(body) in want else [f"тело не то: {n}"]
            for rows, file in ((_numbered(t), "../ext/" + path) for t in more):
                notes = [x for i, x in rows if not i and names.path(file) not in names.path(x) and "Доработки" not in x]
                if notes or [x for x in rows if x[0]] != _override(file, n):
                    out.append(f"перехват не тот: {n}")
    if a.tool == "tree" and any(p.startswith(path) for p in FILES):
        near = {p for p in FILES if not path or p.startswith(path + "/")}
        depth = a.args.get("max_depth", 3) + (path.count("/") + 1 if path else 0)
        if sorted(_tree(a.v)) != sorted(p for p in near if p.count("/") < depth):
            out.append("файлы не те")
    return out


def _override(file: str, name: str) -> list[tuple[int, str]]:
    """Перехват метода в модуле расширения вместе с аннотацией."""
    lines = TEXTS.get(file, "").split("\n")
    at = next((i for i, x in enumerate(lines) if x.startswith("&") and f'"{name}"' in x), 0)
    last = next((x["last"] for x in METHODS.get(file, {}).values() if x["line"] > at), -1)
    return [(i, x) for i, x in enumerate(lines, 1) if at < i <= last + 1]


def _same_object(a: str, b: str) -> bool:
    """«Документ.X», «Document.X» и просто «X» - одно и то же, а «Catalog.X» и «Document.X» - нет."""
    known = {k.ru.lower(): k.en.lower() for k in m.KINDS.values()}
    (x, _, one), (y, _, two) = (s.lower().rpartition(".") for s in (a, b))
    return one == two and (not x or not y or known.get(x, x) == known.get(y, y))


def partial(a: Answer) -> list[str]:
    """Чего в списке не хватает и что в нём лишнее, когда весь список известен."""
    if isinstance(a.v, str) or a.tool in ("read_files", "read_procedure"):
        return texts(a)
    if a.tool == "extract_procedures" and (path := str(a.args.get("path"))) in SEEN:
        got = sorted(x["name"] for x in a.v)
        return [] if any(got == sorted(x) for x in SEEN[path]) else [f"методы не те: {', '.join(got)}"]
    if isinstance(a.v, dict):
        echo = (*ECHO, *(k for k in ("name", "object_name") if k in a.args))
        said = {k: a.v[k] for k in echo if a.v.get(k) and isinstance(a.v[k], str)}
        asked = [str(x) for x in a.args.values()]
        bad = [f"ответ о другом: {k}={x}" for k, x in said.items() if not any(_same_object(x, y) for y in asked)]
        if a.tool == "find_call_hierarchy":
            name, first = a.args.get("name"), a.v["tree"][0]["name"]
            want = [name, name, a.args.get("depth", 2), a.args.get("direction", "callers"), len(a.v["tree"])]
            got = [a.v["root"], first, a.v["depth"], a.v["direction"], a.v["visited"]]
            bad += [f"{x}, а должно быть {y}" for x, y in zip(got, want) if x != y]
        if "is_postable" in a.v:
            word = re.findall(r"<Posting>(\w+)<", TEXTS[f"Documents/{a.args['document_name']}.xml"])[0]
            if (a.v.get("posting", word), a.v["is_postable"]) != (word, word == "Allow"):
                bad.append(f"проведение не то: {a.v.get('posting')}, {a.v['is_postable']}")
        return bad
    key = (a.tool, next(iter(a.args), ""))
    if len(a.args) != 1 or key not in FULL or not isinstance(a.v, list):
        return []
    take, whole = FULL[key]
    try:
        want = whole(a.args[key[1]])
    except (KeyError, AttributeError):
        return []
    got = {take(x) for x in a.v}
    if len(a.v) >= 30:  # наименьший limit по умолчанию
        want &= got
    return [f"нет строки: {x}" for x in sorted(want - got, key=str)] + [
        f"лишнее: {x}" for x in sorted(got - want, key=str)
    ]
