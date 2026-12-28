"""Уже описанные ошибки в ответах, которые в остальном верны. У каждой своя проверка same.*.<имя>, а сам ответ
сверяется целиком, как будто её нет: известная ошибка не должна прятать новую, а её исправление - выглядеть поломкой."""

from __future__ import annotations

import copy
import re
from collections.abc import Iterator
from typing import Any, Callable, NamedTuple

from .rows import MODEL, PREDEFINED, TEXTS
from .whole import same

ORDER = [{"name": "Номер", "type": "xs:string"}, {"name": "Сумма", "type": "xs:decimal"}]
PACKAGE = [
    {"name": "ВидДокумента", "kind": "valueType", "properties": []},
    {"name": "Заказ", "kind": "objectType", "properties": ORDER},
]
# События, которые EDT хранит в extInfo элемента.
INNER = {"StartChoice", "Clearing", "Opening", "OnCurrentPageChange", "Click", "OnClick"}


def dicts(v: Any) -> Iterator[dict[str, Any]]:
    if isinstance(v, dict):
        yield v
    for x in v.values() if isinstance(v, dict) else v if isinstance(v, list) else ():
        yield from dicts(x)


def _codes(v: Any, _: Any) -> None:
    for x in dicts(v):
        name, key = x.get("item_name") or x.get("name"), "item_code" if "item_code" in x else "code"
        if x.get(key) == "" and "is_folder" in x and name in PREDEFINED:
            x[key] = PREDEFINED[name][0]


def _verbs(v: Any, _: Any) -> None:
    for x in dicts(v):
        if x.get("http_method") == "":
            x["http_method"] = "GET"


def _types(v: Any, twin: Any) -> None:
    right = [PACKAGE, *(x["types"] for x in twin or [] if same(x["types"], PACKAGE))]
    for x in v:
        if x["types"] == [] and x["name"] == "ФорматОбмена":
            x["types"] = right[-1]  # с полями, которых эталон ещё не знает


def _events(v: Any, twin: Any) -> None:
    right = {x["form_name"]: x["handlers"] for x in twin or []}
    for x in v:
        have = [(h["element"], h["event"]) for h in x["handlers"]]
        for h in right.get(x["form_name"], []):
            if h["element"] and h["event"] in INNER and (h["element"], h["event"]) not in have:
                x["handlers"].append(h)


def _templates(v: Any) -> list[dict[str, Any]]:
    """Макеты объекта, о котором ответ."""
    o = MODEL.get((v.get("category"), v.get("object_name") or v.get("name")))
    kind = lambda t: re.findall(r"<TemplateType>(\w+)<", TEXTS[f"{o.path}/Templates/{t}.xml"])[0]  # noqa: E731
    return [{"name": t, "synonym": t, "template_type": kind(t)} for t in (o.templates if o else ())]


def _cards(v: Any, twin: Any) -> None:
    near, other = v.get("metadata", v), (twin or {}).get("metadata", twin or {}).get("templates")
    if (right := _templates(v)) and not near.get("templates"):
        near["templates"] = other if same(other, right) else right  # с полями, которых эталон ещё не знает


def _names_only(v: Any) -> None:
    for x, y in zip(v.get("metadata", v).get("templates") or [], _templates(v)):
        if x["name"] == y["name"]:
            x.update({k: y[k] for k in y if x.get(k) is None})


class Flaw(NamedTuple):
    pair: str  # какой стенд сравнивается с выгрузкой Конфигуратора
    tool: str
    name: str
    title: str
    at: tuple[str, ...]  # где ответ неверен
    mend: Callable[[Any, Any], None]  # ответ и такой же ответ по выгрузке: ставит верное на место известного неверного
    fill: Callable[[Any], None] | None = None  # ставит то, чего отсюда не прочитать: null здесь верен


CF = ("cf", "cf-live")
FLAWS = [
    Flaw("edt", "find_predefined", "code", "код предопределённого элемента", ("edt",), _codes),
    Flaw("edt", "get_object_full_structure", "code", "код предопределённого элемента", ("edt",), _codes),
    Flaw("edt", "find_http_services", "method", "метод GET назван", ("edt",), _verbs),
    Flaw("edt", "parse_form", "events", "события из extInfo на месте", ("edt",), _events),
    Flaw("edt", "find_xdto_packages", "types", "состав пакета и в выгрузке", CF, _types),
    Flaw("edt", "analyze_object", "templates", "макеты и в выгрузке", CF, _cards, _names_only),
    Flaw(
        "cf-live", "get_object_full_structure", "templates", "макеты и без индекса", ("cf-live",), _cards, _names_only
    ),
]


def mend(stand: str, tool: str, v: Any, twin: Any = None) -> tuple[Any, set[str]]:
    """Ответ без известных ошибок и имена тех, что в нём были."""
    was, found = v, set()
    for f in FLAWS:
        if f.tool == tool and stand in f.at:
            now = copy.deepcopy(was)
            try:
                if f.fill:
                    f.fill(now)
                    was = copy.deepcopy(now)
                f.mend(now, twin)
            except (AttributeError, KeyError, TypeError):  # ответ другого вида: его увидит обычная сверка
                continue
            if now != was:
                was, found = now, found | {f.name}
    return was, found
