"""Кто ссылается на объект: каждая ссылка из файлов выгрузки и каждое обращение из кода эталона.

Посчитано по самим файлам, а не выписано: новая ссылка в эталоне попадает сюда сама.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from typing import NamedTuple

from . import bsltext, model as m
from .rows import FILES, FOLDERS, METHODS, MODEL, owner


class Link(NamedTuple):
    used_in: str
    path: str
    kind: str
    line: int | None  # строка файла; называется не у всех видов


# Свойство объекта → вид ссылки; у типа и состава вид зависит от того, чьи они.
KINDS = {
    **{"Owners": "owner", "BasedOn": "based_on", "CommandParameterType": "command_parameter_type"},
    **{"DefaultObjectForm": "default_object_form", "DefaultListForm": "default_list_form"},
    **{"RegisteredDocuments": "document_journal_content", "Source": "event_subscription_source"},
    **dict.fromkeys(("ChartOfAccounts", "ChartOfCalculationTypes", "ExtDimensionTypes", "Task"), "linked_object"),
    **{"Type": "attribute_type", "DefinedType.Type": "defined_type_content"},
    **{"ChartOfCharacteristicTypes.Type": "characteristic_type", "FilterCriterion.Type": "filter_criterion_type"},
    **{"Subsystem.Content": "subsystem_content", "CommonAttribute.Content": "common_attribute_content"},
    **{
        "FunctionalOption.Content": "functional_option_content",
        "FunctionalOption.Location": "functional_option_content",
    },
    **{"FilterCriterion.Content": "filter_criterion_content"},
}
UNSEEN = ("SessionParameter", "Sequence")  # их типов программа не собирает: ref.*
LINED = ("owner", "based_on", "default_object_form", "default_list_form")
# Без индекса этих видов в ответе нет.
INDEXED = {
    "command_parameter_type",
    "event_subscription_source",
    "form_attribute_type",
    "form_main_table",
    "form_query",
}
INDEXED |= {"functional_option_content", "predefined_characteristic_type", "role_rights", "template_query"}

_NAME = re.compile(rf"\b({'|'.join(sorted(m.KINDS, key=len, reverse=True))})(?:Ref|Object|RecordSet)?\.(\w+)")
_RU = {k.ru: k.en for k in m.KINDS.values()}
_IN_QUERY = re.compile(rf"(?<![\w.])({'|'.join(sorted(_RU, key=len, reverse=True))})\.(\w+)(?:\.(\w+))?")


def _tag(e: ET.Element) -> str:
    return e.tag.rpartition("}")[2]


def _named(text: str) -> list[str]:
    """Объекты, названные в значении свойства."""
    return [f"{k}.{n}" for k, n in _NAME.findall(text) if (m.KINDS[k].folder, n) in MODEL]


def _in_query(text: str) -> list[str]:
    found = dict.fromkeys(f"{_RU[k]}.{n}" for k, n, _ in _IN_QUERY.findall(text))
    return [x for x in found if (m.KINDS[x.split(".")[0]].folder, x.split(".")[1]) in MODEL]


def _source(text: str) -> tuple[str, list[str]]:
    """Источник подписки: сам объект, определяемый тип или все объекты вида сразу."""
    kind, _, name = text.removeprefix("cfg:").partition(".")
    if kind == "DefinedType":
        types = " ".join(MODEL["DefinedTypes", name].types)
        return "SourceTypeSet", list(dict.fromkeys(_named(types)))
    if not name:
        kind = kind.removesuffix("Object")
        return "SourceTypeSet", [f"{kind}.{n}" for folder, n in MODEL if FOLDERS.get(folder) == kind]
    return "Source", _named(text)


def _descriptor(e: ET.Element, name: str) -> Iterator[tuple[str, str, str]]:
    """Объект, где назван, вид. Вид пуст - программа такой ссылки не собирает."""
    root = name.split(".")[0]
    for part in e:
        if _tag(part) == "ChildObjects":
            for x in part:
                if len(x):
                    own = next(y.text for y in x.iter() if _tag(y) == "Name")
                    yield from _descriptor(x, f"{name}.{_tag(x)}.{own}")
        for x in part if _tag(part) == "Properties" else ():
            prop = _tag(x)
            kind = KINDS.get(f"{root}.{prop}", KINDS.get(prop, ""))
            for text in (y.text.strip() for y in x.iter() if y.text and y.text.strip()):
                suffix, targets = _source(text) if kind == "event_subscription_source" else (prop, _named(text))
                if prop.startswith("Default"):
                    suffix = f"{prop}={text}"
                for target in targets:
                    yield target, f"{name}.{suffix}", "" if prop == "Type" and root in UNSEEN else kind


def _inside(path: str, root: ET.Element) -> Iterator[tuple[str, str, str]]:
    """То же для файлов внутри объекта: формы, макеты, права, состав и предопределённые."""
    folder, name, form = owner(path)
    own, part = f"{FOLDERS[folder]}.{name}", path.split("/")[-1]
    find = lambda e, name: [x for x in e.iter() if _tag(x) == name]  # noqa: E731
    if part == "Content.xml":
        yield from (
            (x, own + ".Content", "exchange_plan_content") for y in find(root, "Metadata") for x in _named(y.text)
        )
    elif part == "Rights.xml":
        yield from ((x, own + ".Rights", "role_rights") for y in find(root, "name") for x in _named(y.text))
    elif part == "Predefined.xml":
        for item in find(root, "Item"):
            for x in (z for y in item if _tag(y) == "Type" for t in y.iter() if t.text for z in _named(t.text)):
                yield x, f"{own}.PredefinedItem.{find(item, 'Name')[0].text}.Type", "predefined_characteristic_type"
    elif part == "Form.xml":
        own += f".Form.{form}" * (folder != "CommonForms")
        for x in (x for y in root if _tag(y) == "Attributes" for x in y):
            at = f"{own}.Attribute.{x.get('name')}"
            for y in x.iter():
                if _tag(y) == "Type" and len(y) == 0 and y.text:
                    yield from ((z, at + ".Type", "form_attribute_type") for z in _named(y.text))
                elif _tag(y) == "MainTable":
                    yield from ((z, at + ".MainTable", "form_main_table") for z in _named(y.text or ""))
                elif _tag(y) == "QueryText":
                    yield from ((z, at + ".QueryText", "form_query") for z in _in_query(y.text or ""))
    elif part == "Template.xml":
        at = f"{own}.Template.{path.split('/')[3]}.Query"
        yield from ((x, at, "template_query") for y in find(root, "query") for x in _in_query(y.text or ""))


LINKS: dict[str, list[Link]] = {}
UNSEEN_IN: dict[str, set[tuple[str, str]]] = {}  # объект → кто его называет в свойстве, которого программа не собирает
AS_OBJECT: dict[str, list[Link]] = {}  # определяемый тип держит сам объект: такую ссылку можно и не считать


def _collect() -> None:
    for path, text in FILES.items():
        if not path.endswith(".xml") or path.count("/") == 0 or path.startswith("Ext/"):
            continue
        root = ET.fromstring(text.encode("utf-8"))
        if "/Ext/" in path:
            found = _inside(path, root)
        else:
            e = root[0]
            found = _descriptor(e, f"{_tag(e)}.{next(x.text for x in e.iter() if _tag(x) == 'Name')}")
        for target, used_in, kind in found:
            if not kind:
                UNSEEN_IN.setdefault(target, set()).add((".".join(used_in.split(".")[:2]), path))
                continue
            at = text.find(f"<{used_in.partition('=')[0].split('.')[-1]}>")
            line = text.count("\n", 0, at) + 1 if kind in LINED else None
            LINKS.setdefault(target, []).append(Link(used_in, path, kind, line))
    for target, near in UNSEEN_IN.items():
        near -= {(x, path) for x, path in near if path in {y.path for y in LINKS.get(target, [])}}
    for (folder, name), o in MODEL.items():
        for target in _named(" ".join(x for x in o.types if "Object." in x)) if folder == "DefinedTypes" else ():
            near = [x for x in LINKS[target] if x.used_in == f"DefinedType.{name}.Type"]
            AS_OBJECT.setdefault(target, []).append(near[0])


_collect()


class Use(NamedTuple):
    path: str
    line: int
    kind: str
    member: str | None  # что взято у объекта


_MANY = {k.many: k.en for k in m.KINDS.values()}
_IN_CODE = re.compile(rf"(?<![\w.])(Метаданные\.)?({'|'.join(_MANY)})\.(\w+)(?:\.(\w+))?")
_AS_TYPE = re.compile(rf"\"({'|'.join(_RU)})(?:Ссылка|Объект)\.(\w+)\"")
USED: dict[str, list[Use]] = {}


def _code() -> None:
    """Обращения из кода. Комментарий обращением не считается, текст запроса - считается."""
    for path in METHODS:
        if path not in FILES:
            continue
        text = FILES[path]
        bare = bsltext.strip(text)
        found = [
            (x.start(), _MANY[x[2]], x[3], "metadata" if x[1] else "manager", x[4]) for x in _IN_CODE.finditer(bare)
        ]
        inside = lambda x: bare[: x.start() + 1].count('"') % 2  # noqa: E731
        found += [(x.start(), _RU[x[1]], x[2], "ref_type", None) for x in _AS_TYPE.finditer(text) if inside(x)]
        found += [(x.start(), _RU[x[1]], x[2], "query", x[3]) for x in _IN_QUERY.finditer(text) if inside(x)]
        for at, kind, name, how, member in found:
            if (m.KINDS[kind].folder, name) in MODEL:
                USED.setdefault(f"{kind}.{name}", []).append(Use(path, text.count("\n", 0, at) + 1, how, member))


_code()


def target(ref: str) -> str:
    """Имя объекта, как его ни назови: «Справочник.Склады» и «Catalog.Склады» - одно и то же."""
    kind, _, name = ref.partition(".")
    return f"{_RU.get(kind, kind)}.{name}"
