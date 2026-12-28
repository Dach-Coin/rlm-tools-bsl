"""Опорный вызов каждого помощника и действие каждого параметра на эталоне."""

from __future__ import annotations

from typing import Any, Callable, NamedTuple

MOD = "CommonModules/{}/Ext/Module.bsl"
PRICES, CALLS, ORDERS, TRICKY, USES, COMMON = (
    MOD.format(x) for x in ("Цены", "Запуск", "РаботаСЗаказами", "Сложный", "Использование", "ОбщегоНазначения")
)
DOC, FORM = "Documents/ЗаказПокупателя.xml", "Documents/ЗаказПокупателя/Forms/ФормаДокумента/Ext/Form/Module.bsl"
DOC_MODULE = "Documents/ЗаказПокупателя/Ext/ObjectModule.bsl"
EXT = "../project/ext"  # от рабочей папки сервера: полный путь у каждого прогона свой, и ответы было бы не сравнить

CALLERS: dict[str, tuple[str, set[tuple[str, str, int]]]] = {  # метод: (его модуль, {(модуль, кто вызывает, строка)})
    "Пересчитать": (
        "Цены",
        {
            (CALLS, "Прямо", 2),
            (CALLS, "ДваРаза", 6),
            (CALLS, "ДваРаза", 7),
            (CALLS, "ЧерезПеременную", 12),
            (CALLS, "ДругимРегистром", 21),
            (USES, "ВФоне", 22),
        },
    ),
    "ОкруглитьСумму": (
        "ОбщегоНазначения",
        {
            (COMMON, "ПередатьДанные", 13),
            (ORDERS, "РассчитатьСумму", 4),
            ("../ext/CommonModules/др_Цены/Ext/Module.bsl", "др_Скидка", 3),
        },
    ),
    "ОбработатьЗаказ": (
        "РаботаСЗаказами",
        {(ORDERS, "ПередЗаписьюЗаказа", 26), (DOC_MODULE, "ОбработкаПроведения", 10)},
    ),
    "СформироватьПроводки": ("", {(DOC_MODULE, "ОбработкаПроведения", 16)}),
    "Курс": ("Цены", {(PRICES, "Пересчитать", 12)}),
    "НикемНеВызывается": ("Цены", set()),
}
# Эти методы встречаются только внутри дерева вызовов.
INNER_CALLERS = {
    "ПередатьДанные": ("ОбщегоНазначения", {(ORDERS, "ОтправитьВОбмен", 34)}),
    "РассчитатьСумму": ("РаботаСЗаказами", {(ORDERS, "ОбработатьЗаказ", 12)}),
}

# fmt: off
BASE: dict[str, dict[str, Any]] = {
    "find_module": {"name": "Цены"}, "find_by_type": {"meta_type": "Documents"}, "extract_procedures": {"path": PRICES}, "find_exports": {"path": PRICES}, "count_matches": {"pattern": "Цены"},
    "safe_grep": {"pattern": "ОкруглитьСумму"}, "git_search": {"pattern": "Пересчитать"}, "read_procedure": {"path": PRICES, "proc_name": "Курс"}, "find_callers": {"proc_name": "ОкруглитьСумму"},
    "find_callers_context": {"proc_name": "Пересчитать"}, "find_call_hierarchy": {"name": "ОкруглитьСумму"}, "find_path": {"from_name": "ОбработкаПроведения", "to_name": "ОкруглитьСумму"}, "find_unresolved_calls": {},
    "find_definition": {"name": "ОбработатьЗаказ"}, "get_module_outline": {"path": ORDERS}, "parse_object_xml": {"path": DOC}, "analyze_subsystem": {"name": "Продажи"}, "find_custom_modifications": {"object_name": "ОбщегоНазначения", "custom_prefixes": ["др_"]},
    "get_object_full_structure": {"name": "ЗаказПокупателя"}, "get_object_modules": {"name": "ЗаказПокупателя"}, "analyze_object": {"name": "Контрагенты"}, "get_object_profile": {"name": "Document.ЗаказПокупателя"},
    "find_event_subscriptions": {"object_name": "ЗаказПокупателя"}, "find_scheduled_jobs": {}, "find_http_services": {}, "find_web_services": {}, "find_xdto_packages": {}, "find_exchange_plan_content": {"name": "Филиалы"},
    "find_register_movements": {"document_name": "ЗаказПокупателя"}, "find_register_writers": {"register_name": "ТоварыНаСкладах"}, "analyze_document_flow": {"document_name": "ЗаказПокупателя"}, "find_based_on_documents": {"document_name": "ЗаказПокупателя"},
    "find_print_forms": {"object_name": "ЗаказПокупателя"}, "parse_form": {"object_name": "ЗаказПокупателя"}, "find_enum_values": {"enum_name": "ВидыЦен"}, "find_attributes": {"object_name": "ЗаказПокупателя"}, "find_predefined": {"object_name": "Контрагенты"},
    "find_functional_options": {"object_name": "Склады"}, "find_roles": {"object_name": "ЗаказПокупателя"}, "search_methods": {"query": "Пересчит"}, "search_objects": {"query": "заказ"}, "search_regions": {"query": "Событий"}, "search_module_headers": {"query": "Рассчитывает"},
    "search": {"query": "Цены"}, "extract_queries": {"path": ORDERS}, "code_metrics": {"path": TRICKY}, "detect_extensions": {}, "get_overrides": {}, "find_ext_overrides": {"extension_path": EXT}, "find_references_to_object": {"object_ref": "Catalog.Склады"},
    "find_data_path": {"from_object": "Document.ЗаказПокупателя", "to_object": "Enum.ВидыЦен"}, "find_code_usages": {"object_ref": "Catalog.Склады"}, "find_defined_types": {"name": "Владелец"}, "find_common_modules": {}, "find_templates": {}, "help": {"task": "граф вызовов"}, "get_index_info": {},
    "read_file": {"path": PRICES}, "read_files": {"paths": [PRICES, CALLS]}, "grep": {"pattern": "Пересчитать"}, "grep_summary": {"pattern": "Пересчитать"}, "grep_read": {"pattern": "Пересчитать"}, "glob_files": {"pattern": "**/ManagerModule.bsl"}, "tree": {"path": "Documents"}, "find_files": {"name": "Цены"},
}
# Живое чтение этих помощников заявлено справкой как недоступное.
INDEX_ONLY = {"search_methods", "search_objects", "search_regions", "search_module_headers", "search", "find_templates", "find_data_path", "get_index_info", "git_search", "find_unresolved_calls", "get_object_profile"}
# Без индекса поиск по одному имени пуст, и справка об этом говорит (docs/HELPERS.md): нужен object_name.
BY_OBJECT = {"find_attributes", "find_predefined"}
# fmt: on


class P(NamedTuple):
    tool: str
    param: str
    rest: dict[str, Any]
    value: Any
    test: Callable[[Any, Any], Any]  # ответ с параметром, ответ на rest: без параметра или с другим его значением
    want: str
    sev: str = "major"


def names(rows: Any, key: str = "name") -> list[Any]:
    return [r.get(key) for r in rows]


def spots(rows: Any) -> list[tuple]:
    """Строки без новых полей: номер строки на странице, например, со смещением и без него разный."""
    return [tuple(r.get(k) for k in ("file", "line", "caller_name", "caller", "call_kind", "target")) for r in rows]


CC = {"proc_name": "Пересчитать"}
callers = lambda a: names(a["callers"], "caller_name")  # noqa: E731
FC, FD, FO, OF = "find_callers_context", "find_definition", "find_functional_options", "get_object_full_structure"
# fmt: off
EFFECTS: list[P] = [
    P("find_module", "name", {}, "цены", lambda a, b: "Цены" in names(a, "object_name") and len(a) < len(b), "модули с «цены» в имени, без учёта регистра"),
    P("find_module", "module_type", {"name": "ЗаказПокупателя"}, "ObjectModule", lambda a, b: names(a, "module_type") == ["ObjectModule"], "только модуль объекта"),
    P("find_module", "category", {"name": "Цены"}, "CommonModules", lambda a, b: set(names(a, "category")) == {"CommonModules"} and len(a) < len(b), "только общие модули"),
    P("find_module", "limit", {}, 3, lambda a, b: len(a) == 3 < len(b), "три строки"),
    P("find_by_type", "meta_type", {}, "Catalogs", lambda a, b: {"Контрагенты", "Номенклатура"} == set(names(a, "object_name")), "модули справочников"),
    P("find_by_type", "category", {}, "Catalogs", lambda a, b: {"Контрагенты", "Номенклатура"} == set(names(a, "object_name")), "то же под вторым именем"),
    P("find_by_type", "name", {"meta_type": "Catalogs"}, "Номенклатура", lambda a, b: set(names(a, "object_name")) == {"Номенклатура"}, "только этот справочник"),
    P("find_by_type", "limit", {"meta_type": "Documents"}, 1, lambda a, b: len(a) == 1 < len(b), "одна строка"),
    P("find_by_type", "count_only", {"meta_type": "Catalogs"}, True, lambda a, b: a["unique_objects"] == 2, "два справочника с модулями"),
    P("extract_procedures", "path", {}, "Цены", lambda a, b: names(a) == ["Пересчитать", "Курс", "НикемНеВызывается"], "три метода по имени объекта"),
    P("find_exports", "path", {}, DOC_MODULE, lambda a, b: a == [], "экспортных методов нет"),
    P("count_matches", "pattern", {}, "Цены", lambda a, b: a["occurrences"] > 0 and a["top"][0]["file"] == CALLS, "первым идёт модуль «Запуск»"),
    P("count_matches", "file_types", {"pattern": "ЗаказПокупателя"}, "xml", lambda a, b: all(x["file"].endswith(".xml") for x in a["top"]) and a["top"], "только .xml"),
    P("count_matches", "path", {"pattern": "Цены"}, "CommonModules", lambda a, b: all(x["file"].startswith("CommonModules/") for x in a["top"]) and a["occurrences"] < b["occurrences"], "только общие модули"),
    P("count_matches", "regex", {"pattern": "Цен[ы]\\."}, True, lambda a, b: a["occurrences"] > 0 == b["occurrences"], "выражение, а не буквальный текст"),
    P("count_matches", "ignore_case", {"pattern": "Цены.Пересчитать"}, False, lambda a, b: a["occurrences"] == 7 < b["occurrences"], "с учётом регистра на одно совпадение меньше"),
    P("count_matches", "top", {"pattern": "Цены"}, 1, lambda a, b: len(a["top"]) == 1 < len(b["top"]), "один файл"),
    P("count_matches", "group_by", {"pattern": "Цены"}, "file", lambda a, b: any(str(x["key"]).endswith(".bsl") for x in a["groups"]), "группы по файлам"),
    P("safe_grep", "pattern", {"name_hint": "РаботаСЗаказами"}, "РассчитатьСумму", lambda a, b: a["returned"] == 2, "объявление и вызов"),
    P("safe_grep", "name_hint", {"pattern": "Пересчитать"}, "Запуск", lambda a, b: {x["file"] for x in a["results"]} == {CALLS}, "только модуль «Запуск»"),
    P("safe_grep", "max_files", {"pattern": "Процедура"}, 1, lambda a, b: a["scanned_files"] == 1 < b["scanned_files"], "просмотрен один файл"),
    P("git_search", "pattern", {}, "Счёт на оплату", lambda a, b: names(a["results"], "file") == ["Documents/ЗаказПокупателя/Ext/ManagerModule.bsl"], "модуль менеджера"),
    P("git_search", "path", {"pattern": "ЗаказПокупателя"}, "Subsystems", lambda a, b: a["returned"] == 1 < b["returned"], "только подсистемы"),
    P("git_search", "file_types", {"pattern": "ЗаказПокупателя"}, "bsl", lambda a, b: a["results"] and all(x["file"].endswith(".bsl") for x in a["results"]), "только .bsl"),
    P("git_search", "regex", {"pattern": "Цены[.]Пере.+[(]"}, True, lambda a, b: a["returned"] > 0 == b["returned"], "выражение"),
    P("git_search", "ignore_case", {"pattern": "цены.пересчитать()"}, True, lambda a, b: a["returned"] > b["returned"], "без учёта регистра"),
    P("git_search", "mode", {"pattern": "Пересчитать"}, "files", lambda a, b: all(x["file"] and not {"line", "text"} & set(x) for x in a["results"]) and a["results"], "только файлы"),
    P("git_search", "max_results", {"pattern": "Процедура"}, 2, lambda a, b: a["returned"] == 2 and a["truncated"], "две строки и признак обрезки"),
    P("git_search", "exclude_path", {"pattern": "Пересчитать"}, "CommonModules/Запуск", lambda a, b: a["results"] and CALLS not in names(a["results"], "file"), "без модуля «Запуск»"),
    P("read_procedure", "path", {"proc_name": "Прямо"}, CALLS, lambda a, b: "Цены.Пересчитать();" in a, "тело метода"),
    P("read_procedure", "proc_name", {"path": PRICES}, ["Курс", "Пересчитать"], lambda a, b: set(a) == {"Курс", "Пересчитать"} and "Возврат 1" in a["Курс"], "словарь из двух тел"),
    P("read_procedure", "include_overrides", {"path": COMMON, "proc_name": "ОкруглитьСумму"}, True, lambda a, b: "МаркерРасширения" in str(a) and "МаркерРасширения" not in str(b), "тело перехвата из расширения"),
    P("find_callers", "proc_name", {}, "РассчитатьСумму", lambda a, b: names(a, "line") == [12], "одна строка"),
    P("find_callers", "module_hint", {"proc_name": "ОкруглитьСумму", "module_hint": "НетТакогоМодуля"}, "ОбщегоНазначения", lambda a, b: {3, 4, 13} <= set(names(a, "line")) and a != b, "три вызова метода этого модуля, а у незнакомого модуля их нет"),
    P("find_callers", "max_files", {"proc_name": "ОкруглитьСумму"}, 1, lambda a, b: len({x["file"] for x in a}) == 1 < len({x["file"] for x in b}), "один файл"),
    P(FC, "proc_name", {}, "РассчитатьСумму", lambda a, b: callers(a) == ["ОбработатьЗаказ"], "один вызывающий"),
    P(FC, "module_hint", {"proc_name": "ПриОткрытии"}, "ФормаВопроса", lambda a, b: "ФормаВопроса" in a["_meta"]["target_key"] and not {x["call_kind"] for x in a["callers"]} & {"call", "background"}, "найден метод этой формы, вызовов из кода нет"),
    P(FC, "offset", CC, 2, lambda a, b: spots(a["callers"]) == spots(b["callers"][2:]), "с третьей строки"),
    P(FC, "limit", CC, 2, lambda a, b: len(a["callers"]) == 2 and a["_meta"]["has_more"], "две строки и has_more"),
    P("find_call_hierarchy", "name", {}, "Курс", lambda a, b: names(a["tree"][0]["callers"], "caller_name") == ["Пересчитать"], "вызывающий - «Пересчитать»"),
    P("find_call_hierarchy", "direction", {"name": "Курс"}, "callers", lambda a, b: a["direction"] == "callers", "вызывающие"),
    P("find_call_hierarchy", "depth", {"name": "ОкруглитьСумму"}, 3, lambda a, b: "ОбработкаПроведения" in str(a["tree"]) and "ОбработкаПроведения" not in str(b["tree"]), "третий уровень - проведение документа"),
    P("find_call_hierarchy", "module_hint", {"name": "ОкруглитьСумму"}, "ОбщегоНазначения", lambda a, b: a["tree"][0]["target_hint"], "точка отсчёта привязана к модулю"),
    P("find_call_hierarchy", "include_triggers", {"name": "ПриЗаписиСправочника"}, True, lambda a, b: "ПриЗаписиЛюбогоСправочника" in str(a) and "ПриЗаписиЛюбогоСправочника" not in str(b), "подписка на событие"),
    P("find_path", "from_name", {"to_name": "Курс"}, "Прямо", lambda a, b: a["found"] and names(a["path"]) == ["Прямо", "Пересчитать", "Курс"], "путь из трёх методов"),
    P("find_path", "to_name", {"from_name": "Прямо"}, "ОкруглитьСумму", lambda a, b: a["found"] is False, "пути нет"),
    P("find_path", "max_depth", {"from_name": "ОбработкаПроведения", "to_name": "ОкруглитьСумму", "max_depth": 4}, 1, lambda a, b: a["found"] is False and b["found"], "за один шаг пути нет"),
    P("find_path", "from_hint", {"from_name": "ПриОткрытии", "to_name": "СообщитьМаркерФормы"}, "ЗаказПокупателя", lambda a, b: a["found"] is True, "путь внутри формы документа"),
    P("find_path", "to_hint", {"from_name": "Прямо", "to_name": "Пересчитать", "to_hint": "ОбщегоНазначения"}, "Цены", lambda a, b: a["found"] is True and "Цены" in a["_meta"]["to_key"] and a != b, "цель привязана к модулю, в другом модуле её нет"),
    P("find_path", "include_triggers", {"from_name": "ОбработатьЗаказ", "to_name": "ОкруглитьСумму"}, True, lambda a, b: "triggers" in a["path"][0] and "triggers" not in b["path"][0], "внешние запуски шагов"),
    P("find_unresolved_calls", "layer", {"layer": "main"}, "extensions", lambda a, b: a["total"] == 0 < b["total"], "в расширении таких нет"),
    P("find_unresolved_calls", "reasons", {"reasons": ["method_missing"]}, ["module_missing"], lambda a, b: a["total"] == 0 < b["total"], "модули все на месте"),
    P("find_unresolved_calls", "path", {}, "Documents", lambda a, b: a["total"] == 1 < b["total"], "только документы"),
    P("find_unresolved_calls", "limit", {}, 1, lambda a, b: len(a["issues"]) == 1 and a["has_more"], "одна строка и has_more"),
    P("find_unresolved_calls", "offset", {}, 1, lambda a, b: spots(a["issues"]) == spots(b["issues"][1:]), "со второй строки"),
    P(FD, "name", {}, "курс", lambda a, b: names(a["definitions"], "line") == [16], "строка 16, регистр не важен"),
    P(FD, "module_hint", {"name": "ПриОткрытии"}, "ФормаВопроса", lambda a, b: names(a["definitions"], "object_name") == ["ФормаВопроса"] and len(b["definitions"]) == 3, "одна форма из трёх"),
    P(FD, "limit", {"name": "ПриОткрытии"}, 1, lambda a, b: len(a["definitions"]) == 1 and a["truncated"], "одна строка и признак обрезки"),
    P("get_module_outline", "path", {}, "Цены", lambda a, b: a["totals"]["methods"] == 3, "структура по имени объекта"),
    P("get_module_outline", "include_methods", {"path": PRICES}, False, lambda a, b: "Курс" not in str(a) and "Курс" in str(b), "только области"),
    P("get_module_outline", "no_live", {"path": PRICES}, True, lambda a, b: a["totals"] == b["totals"], "с индексом ответ тот же", "minor"),
    P("parse_object_xml", "path", {}, "Catalogs/Номенклатура.xml", lambda a, b: names(a["attributes"]) == ["ВидЦены", "Артикул"], "реквизиты справочника"),
    P("analyze_subsystem", "name", {}, "Касса", lambda a, b: a["subsystems"][0]["raw_content"] == ["Document.Оплата"], "вложенная подсистема третьего уровня"),
    P("analyze_subsystem", "limit", {"name": "Продажи"}, 1, lambda a, b: a["subsystems"][0]["objects_returned"] == 1 and a["subsystems"][0]["content_truncated"], "один объект и признак обрезки"),
    P("find_custom_modifications", "object_name", {"custom_prefixes": ["Пересч"]}, "Цены", lambda a, b: "Пересчитать" in str(a), "метод с этим префиксом"),
    P("find_custom_modifications", "custom_prefixes", {"object_name": "Цены"}, ["Нике"], lambda a, b: "НикемНеВызывается" in str(a), "метод с этим префиксом"),
    P(OF, "name", {}, "Document.Оплата", lambda a, b: a["object_name"] == "Оплата" and names(a["attributes"]) == ["Сумма"], "реквизиты документа"),
    P(OF, "category_hint", {"name": "Хозрасчетный"}, "ChartsOfAccounts", lambda a, b: a["synonym"] == "План счетов", "план счетов, а не регистр"),
    P("get_object_modules", "name", {}, "Контрагенты", lambda a, b: a["totals"]["modules"] == 3, "три модуля"),
    P("get_object_modules", "include_methods", {"name": "Контрагенты"}, True, lambda a, b: "Маркер" in str(a) and "Маркер" not in str(b), "с методами"),
    P("get_object_modules", "no_live", {"name": "Контрагенты"}, True, lambda a, b: a["totals"] == b["totals"], "с индексом ответ тот же", "minor"),
    P("analyze_object", "name", {}, "Номенклатура", lambda a, b: len(a["modules"]) == 1 and len(a["metadata"]["attributes"]) == 2, "один модуль и два реквизита"),
    P("get_object_profile", "name", {}, "Справочник.Контрагенты", lambda a, b: a["category"] == "Catalogs", "русское имя вида"),
    P("get_object_profile", "sections", {"name": "Document.ЗаказПокупателя"}, ["роли"], lambda a, b: "roles" in a["sections"] and "structure" not in a["sections"] and "structure" in b["sections"], "один раздел"),
    P("get_object_profile", "include_flow", {"name": "Document.ЗаказПокупателя"}, True, lambda a, b: set(a["sections"]) > set(b["sections"]), "раздел о движении документа"),
    P("get_object_profile", "include_code_usages", {"name": "Document.ЗаказПокупателя"}, True, lambda a, b: "code_usages" in a["sections"] and "code_usages" not in b["sections"], "раздел об использовании в коде"),
    P("get_object_profile", "limit", {"name": "Document.ЗаказПокупателя"}, 1, lambda a, b: len(a["sections"]["structure"]["items"]) == 1 and a["sections"]["structure"]["has_more"], "по одной строке в разделе"),
    P("find_event_subscriptions", "object_name", {}, "Контрагенты", lambda a, b: set(names(a)) == {"ПриЗаписиЛюбогоСправочника", "ПриЗаписиВладельца"}, "две подписки, обе через набор типов"),
    P("find_event_subscriptions", "event_filter", {}, "OnWrite", lambda a, b: names(a) == ["ПриЗаписиЛюбогоСправочника"], "одно событие"),
    P("find_event_subscriptions", "limit", {}, 1, lambda a, b: len(a["subscriptions"]) == 1 and a["total"] == 4, "одна строка и полное число"),
    P("find_event_subscriptions", "include_source_types", {"object_name": "ЗаказПокупателя"}, True, lambda a, b: "source_types" in str(a) and "source_types" not in str(b), "типы источника"),
    P("find_scheduled_jobs", "name", {"name": "Загрузка"}, "Нет", lambda a, b: a == [] and names(b) == ["ЗагрузкаКурсов"], "пусто, а по части имени одно задание"),
    P("find_http_services", "name", {"name": "Обмен"}, "Нет", lambda a, b: a == [] != b, "пусто, а по имени сервис есть"), P("find_web_services", "name", {"name": "Обмен"}, "Нет", lambda a, b: a == [] != b, "пусто, а по имени сервис есть"),
    P("find_xdto_packages", "name", {"name": "Формат"}, "Нет", lambda a, b: a == [] != b, "пусто, а по имени пакет есть"), P("find_exchange_plan_content", "name", {}, "Филиалы", lambda a, b: {x["ref"]: x["auto_record"] for x in a} == {"Catalog.Контрагенты": True, "Document.ЗаказПокупателя": False, "Constant.ОсновнойСклад": False}, "три объекта, авторегистрация у одного"),
    P("find_register_movements", "document_name", {}, "Document.ЗаказПокупателя", lambda a, b: set(names(a["code_registers"])) == {"ТоварыНаСкладах", "Хозрасчетный"}, "два регистра"),
    P("find_register_writers", "register_name", {}, "Хозрасчетный", lambda a, b: names(a["writers"], "document") == ["ЗаказПокупателя"], "один документ"),
    P("analyze_document_flow", "document_name", {}, "Оплата", lambda a, b: a["document"] == "Оплата" and "register_movements" in a, "ответ о документе «Оплата»"),
    P("find_based_on_documents", "document_name", {}, "ЗаказПокупателя", lambda a, b: a["can_create_from_here"][0]["document"] == "Оплата" and "Договоры" in a["can_be_created_from"][0]["type"], "в обе стороны"),
    P("find_print_forms", "object_name", {}, "ЗаказПокупателя", lambda a, b: a["print_forms"][0]["presentation"] == "Счёт на оплату", "одна печатная форма"),
    P("parse_form", "object_name", {}, "ФормаВопроса", lambda a, b: a[0]["handlers"][0]["handler"] == "ПриОткрытии", "общая форма"),
    P("parse_form", "form_name", {"object_name": "ЗаказПокупателя"}, "ФормаСписка", lambda a, b: names(a, "form_name") == ["ФормаСписка"], "одна форма"),
    P("parse_form", "handler", {"object_name": "ЗаказПокупателя"}, "КонтрагентПриИзменении", lambda a, b: len(a) == 1 and names(a[0]["handlers"], "handler") == ["КонтрагентПриИзменении"], "один обработчик"),
    P("find_enum_values", "enum_name", {}, ["ВидыЦен"], lambda a, b: names(a["ВидыЦен"]["values"]) == ["Оптовая", "Розничная"], "словарь по именам"),
    P("find_attributes", "name", {}, "ИНН", lambda a, b: names(a, "object_name") == ["Контрагенты"], "один реквизит"),
    P("find_attributes", "object_name", {}, "Договоры", lambda a, b: names(a, "attr_name") == ["Сумма"], "реквизит справочника"),
    P("find_attributes", "category", {"name": "Комментарий"}, "ChartsOfAccounts", lambda a, b: names(a, "object_name") == ["Хозрасчетный"] and len(b) == 2, "только план счетов"),
    P("find_attributes", "kind", {"object_name": "ЦеныНоменклатуры"}, "resource", lambda a, b: names(a, "attr_name") == ["Цена"], "только ресурс"),
    P("find_attributes", "limit", {}, 2, lambda a, b: len([x for x in a if x.get("attr_name")]) == 2 < len(b), "две строки"),
    P("find_predefined", "name", {}, "Касса", lambda a, b: names(a, "item_code") == ["50"], "счёт 50"),
    P("find_predefined", "object_name", {}, "Хозрасчетный", lambda a, b: sorted(names(a, "item_name")) == ["Касса", "Товары"], "два счёта"),
    P("find_predefined", "limit", {}, 1, lambda a, b: len([x for x in a if x.get("item_name")]) == 1 < len(b), "одна строка"),
    P(FO, "object_name", {}, "Склады", lambda a, b: names(a["xml_options"]) == ["ВестиСклады"], "опция «ВестиСклады»"),
    P(FO, "include_code", {"object_name": "Использование", "include_code": True}, False, lambda a, b: a["code_total"] == 0 < b["code_total"], "без поиска в коде"),
    P(FO, "include_content", {"object_name": "Склады"}, False, lambda a, b: not a["xml_options"][0].get("content") and b["xml_options"][0]["content"], "без состава"),
    P("find_roles", "object_name", {}, "ЗаказПокупателя", lambda a, b: a["roles"][0]["rights"] == ["Read"], "право Read"),
    P("find_roles", "details_limit", {"object_name": "ЗаказПокупателя"}, 0, lambda a, b: not a["roles"][0]["rights_by_object"], "без подробностей", "minor"),
    P("search_methods", "query", {}, "ОБРАБОТАТЬ", lambda a, b: "ОбработатьЗаказ" in names(a), "без учёта регистра"),
    P("search_methods", "limit", {"query": "Маркер"}, 2, lambda a, b: len(a) == 2 < len(b), "две строки"),
    P("search_objects", "query", {}, "заказ", lambda a, b: "ЗаказПокупателя" in names(a, "object_name") and "Склады" not in names(a, "object_name"), "по части имени", "minor"),
    P("search_objects", "limit", {}, 2, lambda a, b: len([x for x in a if x.get("object_name")]) == 2 < len(b), "две строки"),
    P("search_objects", "count_only", {"query": "заказ"}, True, lambda a, b: a["total"] == 4, "четыре объекта"),
    P("search_regions", "query", {}, "служебные", lambda a, b: names(a) == ["СлужебныеПроцедуры"], "одна область, регистр не важен"),
    P("search_regions", "limit", {}, 1, lambda a, b: len([x for x in a if x.get("name")]) == 1 < len(b), "одна строка"),
    P("search_regions", "count_only", {}, True, lambda a, b: a["total"] == 5, "пять областей"),
    P("search_regions", "group_by", {"count_only": True}, "category", lambda a, b: "CommonModules" in str(a) and "CommonModules" not in str(b), "разбивка по видам"),
    P("search_module_headers", "query", {}, "Рассчитывает", lambda a, b: names(a, "object_name") == ["РаботаСЗаказами"], "один модуль"),
    P("search_module_headers", "limit", {}, 2, lambda a, b: len([x for x in a if x.get("object_name")]) == 2 < len(b), "две строки"),
    P("search_module_headers", "count_only", {"query": "Рассчитывает"}, True, lambda a, b: a["total"] == 1, "один"),
    P("search", "query", {}, "ИНН", lambda a, b: any(x["text"].startswith("ИНН") for x in a), "нашёлся реквизит"),
    P("search", "scope", {"query": "Цены"}, "objects", lambda a, b: set(names(a, "source_type")) == {"object"} and len(set(names(b, "source_type"))) > 1, "только объекты"),
    P("search", "limit", {"query": "Цены"}, 2, lambda a, b: len(a) == 2 < len(b), "две строки"),
    P("extract_queries", "path", {}, USES, lambda a, b: a[0]["tables"] == ["РегистрНакопления.ТоварыНаСкладах", "Справочник.Склады"], "две таблицы запроса"),
    P("code_metrics", "path", {}, PRICES, lambda a, b: a["procedures_count"] == 3 and a["comment_lines"] == 9, "три метода и девять строк комментария"),
    P("get_overrides", "object_name", {"object_name": "ОбщегоНазначения"}, "Цены", lambda a, b: a["total"] == 0 < b["total"], "у этого модуля перехватов нет"),
    P("get_overrides", "method_name", {"method_name": "Пересчитать"}, "ОкруглитьСумму", lambda a, b: a["total"] == 1 and b["total"] == 0, "один перехват, а у другого метода их нет"),
    P("get_overrides", "offset", {}, 1, lambda a, b: a["returned"] == 0 < b["returned"], "за последней строкой пусто"),
    P("find_ext_overrides", "extension_path", {}, EXT, lambda a, b: [(x["target_method"], x["extension_method"]) for x in a["overrides"]] == [("ОкруглитьСумму", "др_ОкруглитьСумму")], "один перехват"),
    P("find_ext_overrides", "object_name", {"extension_path": EXT, "object_name": "ОбщегоНазначения"}, "Цены", lambda a, b: a["total"] == 0 < b["total"], "у этого модуля перехватов нет"),
    P("find_references_to_object", "object_ref", {}, "Справочник.Склады", lambda a, b: "Constant.ОсновнойСклад.Type" in names(a["references"], "used_in"), "русское имя вида"),
    P("find_references_to_object", "kinds", {"object_ref": "Catalog.Склады"}, ["subsystem_content"], lambda a, b: {x["kind"] for x in a["references"]} == {"subsystem_content"} and len(b["references"]) > 2, "только состав подсистем"),
    P("find_references_to_object", "limit", {"object_ref": "Catalog.Склады"}, 1, lambda a, b: len(a["references"]) == 1 and a["truncated"], "одна строка и признак обрезки"),
    P("find_references_to_object", "include_code", {"object_ref": "Catalog.Склады"}, True, lambda a, b: "Использование" in str(a) and "Использование" not in str(b), "вместе с кодом"),
    P("find_data_path", "from_object", {"to_object": "Enum.ВидыЦен"}, "Catalog.Номенклатура", lambda a, b: a["found"] and a["depth"] == 1, "один шаг"),
    P("find_data_path", "to_object", {"from_object": "Document.ЗаказПокупателя"}, "Catalog.Договоры", lambda a, b: a["found"], "путь есть"),
    P("find_data_path", "max_depth", {"from_object": "Document.ЗаказПокупателя", "to_object": "Enum.ВидыЦен", "max_depth": 4}, 1, lambda a, b: not a["found"] and b["found"], "за один шаг пути нет"),
    P("find_data_path", "kinds", {"from_object": "Document.ЗаказПокупателя", "to_object": "Enum.ВидыЦен", "kinds": ["attribute_type"]}, ["based_on"], lambda a, b: not a["found"] and b["found"], "по вводу на основании пути нет"),
    P("find_code_usages", "object_ref", {}, "Перечисление.ВидыЦен", lambda a, b: a["total"] == 1 and a["usages"][0]["member"] == "Оптовая", "одно использование"),
    P("find_code_usages", "kind", {"object_ref": "Catalog.Склады"}, "query", lambda a, b: {x["kind"] for x in a["usages"]} == {"query"} and b["total"] == 2, "только запросы"),
    P("find_code_usages", "limit", {"object_ref": "Catalog.Склады"}, 1, lambda a, b: len(a["usages"]) == 1 and a["truncated"], "одна строка и признак обрезки"),
    P("find_defined_types", "name", {}, "Владелец", lambda a, b: all(x in str(a["types"]).lower() for x in ("контрагенты", "заказпокупателя", "string")), "состав типа"),
    P("find_common_modules", "name", {}, "Цены", lambda a, b: names(a["modules"], "module_name") == ["Цены"], "один модуль"),
    P("find_common_modules", "flag", {"flag": "server"}, "global", lambda a, b: a["total"] == 0 < b["total"], "глобальных модулей нет"),
    P("find_common_modules", "limit", {}, 2, lambda a, b: len(a["modules"]) == 2 and a["truncated"] and a["total"] == b["total"], "две строки, полное число и признак обрезки"),
    P("find_templates", "owner", {}, "Report.АнализПродаж", lambda a, b: names(a["templates"]) == ["ОсновнаяСхема"], "макет отчёта"),
    P("find_templates", "name", {}, "Макет", lambda a, b: names(a["templates"]) == ["МакетПечати"], "по части имени"),
    P("find_templates", "template_type", {}, "TextDocument", lambda a, b: names(a["templates"]) == ["ТекстПисьма"], "текстовый макет"),
    P("find_templates", "limit", {}, 1, lambda a, b: len(a["templates"]) == 1 and a["truncated"] and a["total"] == 4, "одна строка и полное число"),
    P("help", "task", {}, "граф вызовов", lambda a, b: "find_callers" in a and a != b, "рецепт о вызовах, а не список рецептов"),
    P("read_file", "path", {}, PRICES, lambda a, b: "Функция Пересчитать" in a, "текст модуля"), P("read_files", "paths", {}, [PRICES, CALLS], lambda a, b: "Функция Пересчитать" in str(a) and "Процедура Прямо" in str(a), "оба модуля"),
    P("grep", "pattern", {}, "НикемНеВызывается", lambda a, b: len(a) == 1 and a[0]["file"] == PRICES, "одна строка"), P("grep", "path", {"pattern": "Пересчитать"}, "CommonModules/Цены", lambda a, b: a and {x["file"] for x in a} == {PRICES}, "только этот каталог"),
    P("grep_summary", "path", {"pattern": "Пересчитать"}, "CommonModules/Цены", lambda a, b: "Цены/" in a and "Запуск/" not in a and "Запуск/" in b, "только этот каталог"),
    P("grep_summary", "pattern", {}, "Пересчитать", lambda a, b: "Запуск" in str(a), "сводка по файлам"), P("grep_read", "pattern", {}, "Пересчитать", lambda a, b: CALLS in a["matches"], "совпадения и текст"),
    P("grep_read", "path", {"pattern": "Пересчитать"}, "CommonModules/Цены", lambda a, b: set(a["matches"]) == {PRICES}, "только этот каталог"), P("grep_read", "max_files", {"pattern": "Пересчитать"}, 1, lambda a, b: len(a["files"]) == 1 < len(b["files"]), "один файл"),
    P("grep_read", "context_lines", {"pattern": "НикемНеВызывается"}, 1, lambda a, b: len(str(a["files"])) < len(str(b["files"])), "меньше текста вокруг", "minor"),
    P("glob_files", "pattern", {}, "Documents/**/*.bsl", lambda a, b: len(a) == 4 and all(x.startswith("Documents/") for x in a), "четыре модуля документа"),
    P("tree", "path", {}, "Documents/ЗаказПокупателя", lambda a, b: "ФормаДокумента" in str(a), "каталог документа"), P("tree", "max_depth", {"path": "Documents"}, 1, lambda a, b: all(f"{x}.xml" in a for x in ("ЗаказПокупателя", "Оплата", "Черновик")) and "ФормаДокумента" in b and "ФормаДокумента" not in a, "первый уровень есть, вложенного нет"),
    P("find_files", "name", {}, "ObjectModule", lambda a, b: a and all("ObjectModule" in str(x) for x in a), "модули объектов"),
]
# fmt: on
