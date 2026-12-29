"""Ответы, известные из модели целиком: сверяется каждая строка и каждое её поле, а не наличие верной строки."""

from __future__ import annotations

from typing import Any, Callable

from . import model as m, names
from .effects import CALLS, COMMON, DOC_MODULE, EXT, ORDERS, PRICES, USES
from .lab import Lab
from .rows import FILES, METHODS, MODEL, REGIONS, TEXTS

MANAGER = "Documents/ЗаказПокупателя/Ext/ManagerModule.bsl"
DOC = {"document_name": "ЗаказПокупателя"}
ORDER, STOCK, BOOK = "Document.ЗаказПокупателя", "ТоварыНаСкладах", "Хозрасчетный"
MAIN = [p for p in METHODS if p in FILES]


def pick(rows: Any, *keys: str) -> list[tuple[Any, ...]]:
    return sorted((tuple(x.get(k) for k in keys) for x in rows), key=str)


def same(got: Any, want: Any) -> bool:
    """Новое поле в ответе не ошибка: у словаря сверяются только ожидаемые ключи."""
    if isinstance(want, dict):
        return isinstance(got, dict) and all(k in got and same(got[k], x) for k, x in want.items())
    if isinstance(want, (list, tuple)):
        return isinstance(got, (list, tuple)) and len(got) == len(want) and all(map(same, got, want))
    return got == want


def _nest(v: dict[str, Any]) -> list[Any]:
    return sorted((x["name"], pick(x["callers"], "caller_name", "line", "level", "call_kind")) for x in v["tree"])


def _form(v: Any) -> Any:
    f = v[0]
    events = pick(f["handlers"], "element", "element_type", "event", "handler", "data_path", "scope")
    return events, pick(f["commands"], "name", "action"), pick(f["attributes"], "name", "types", "main")


def _outer(v: dict[str, Any]) -> Any:
    keys = "object_name", "target_method", "target_method_line", "annotation", "extension_name", "extension_purpose"
    return pick(v["overrides"], *keys, "extension_method", "ext_line", "module_type", "extension_file")


def _sources(v: Any) -> Any:
    return pick(v, "name", "scope", "matched_via", "matched_types", "matched_sets")


def _profile(v: dict[str, Any]) -> Any:
    keys = {
        "structure": ("name",),
        "modules": ("path", "methods", "exports", "overrides", "is_extension"),
        "registers": ("register", "source"),
    }
    keys |= {
        "subscriptions": ("name", "event", "handler", "scope"),
        "roles": ("role_name", "rights", "right_names", "matched_objects", "rights_by_object", "granted_via"),
    }
    known = {k: s for k, s in v["sections"].items() if k in PROFILE}  # новый раздел не ошибка
    return {k: (s["status"], s["summary"], pick(s["items"], *keys.get(k, ("name",)))) for k, s in known.items()}


def _part(v: dict[str, Any], section: str, *keys: str) -> Any:
    return {"partial": False, **v["sections"][section]["summary"]}, pick(v["sections"][section]["items"], *keys)


OVERRIDE = [
    (
        "ОбщегоНазначения",
        "ОкруглитьСумму",
        2,
        "Вместо",
        "Доработки",
        "Customization",
        "др_ОкруглитьСумму",
        1,
        "Module",
        f"../ext/{COMMON}",
    )
]
RIGHTS = {"object": ORDER, "rights": ["Read"]}
QUERY = "ВЫБРАТЬ\n\tНоменклатура.Ссылка КАК Ссылка\nИЗ\n\tСправочник.Номенклатура КАК Номенклатура\nГДЕ\n\tНоменклатура.Наименование = &МаркерТекстаЗапроса"
EVENTS = (
    [
        ("", "", "OnCreateAtServer", "ПриСозданииНаСервере", "", "form"),
        ("", "", "OnOpen", "ПриОткрытии", "", "form"),
        ("Контрагент", "InputField", "OnChange", "КонтрагентПриИзменении", "Объект.Контрагент", "element"),
        ("Контрагент", "InputField", "StartChoice", "КонтрагентНачалоВыбора", "Объект.Контрагент", "element"),
        ("Товары", "Table", "OnEditEnd", "ТоварыПриОкончанииРедактирования", "Объект.Товары", "element"),
    ],
    [("Заполнить", "ЗаполнитьТовары")],
    [("Объект", ["cfg:DocumentObject.ЗаказПокупателя"], True), ("Подбор", ["v8:ValueTable"], False)],
)
MODULES = [
    (p, len(x), sum(i["export"] for i in x.values()), 0, False)
    for p, x in sorted(METHODS.items())
    if p.startswith("Documents/ЗаказПокупателя/")
]
PROFILE = {
    "structure": (
        "ok",
        {
            "posting": "Allow",
            "attributes": 4,
            "tabular_sections": 1,
            "dimensions": 0,
            "resources": 0,
            "predefined_items": 0,
            "forms": 2,
        },
        sorted((x[0],) for x in MODEL["Documents", "ЗаказПокупателя"].attrs),
    ),
    "modules": (
        "ok",
        {
            "modules": 4,
            "methods": sum(x[1] for x in MODULES),
            "exports": sum(x[2] for x in MODULES),
            "overrides": 0,
            "extension_modules": 0,
        },
        MODULES,
    ),
    "registers": (
        "ok",
        {"code_registers": 2, "erp_mechanisms": 0, "manager_tables": 0, "adapted_registers": 0},
        [(STOCK, "code"), (BOOK, "code")],
    ),
    "subscriptions": (
        "ok",
        {"subscriptions": 2, "exact": 1, "set": 1, "universal": 0},
        [
            ("ПередЗаписьюЗаказа", "BeforeWrite", "CommonModule.РаботаСЗаказами.ПередЗаписьюЗаказа", "exact"),
            ("ПриЗаписиВладельца", "BeforeDelete", "CommonModule.ОбщегоНазначения.ПриЗаписиСправочника", "set"),
        ],
    ),
    "roles": ("ok", {"roles": 1, "flag_covered": 0}, [("Менеджер", 1, ["Read"], [ORDER], [RIGHTS], "explicit")]),
    "functional_options": ("empty", {"functional_options": 0}, []),
}
# Разделы сводного ответа и помощники, которые отвечают на то же самое поодиночке.
PARTS = {
    "based_on": ("find_based_on_documents", DOC),
    "register_movements": ("find_register_movements", DOC),
    "print_forms": ("find_print_forms", {"object_name": "ЗаказПокупателя"}),
    "event_subscriptions": ("find_event_subscriptions", {"object_name": "ЗаказПокупателя"}),
}
ALIKE = [  # другая запись того же вопроса: помощник, параметр, другая запись, основной параметр и запись
    ("find_references_to_object", "object_ref", "Справочник.Склады", ("object_ref", "Catalog.Склады")),
    ("find_code_usages", "object_ref", "Перечисление.ВидыЦен", ("object_ref", "Enum.ВидыЦен")),
    ("get_object_profile", "name", "Справочник.Контрагенты", ("name", "Catalog.Контрагенты")),
    ("get_object_full_structure", "name", "ЗаказПокупателя", ("name", ORDER)),
    ("find_register_movements", "document_name", ORDER, ("document_name", "ЗаказПокупателя")),
    ("extract_procedures", "path", "Цены", ("path", PRICES)),
    ("get_module_outline", "path", "Цены", ("path", PRICES)),
    ("find_module", "name", "цены", ("name", "Цены")),
    ("find_by_type", "category", "Catalogs", ("meta_type", "Catalogs")),
]
OPTIONS = [("ВестиСклады", "Вести склады", "Constant.ОсновнойСклад", ("Catalog.Склады",))]
INFO = {
    "config_name": m.CONFIG["name"],
    "config_version": m.CONFIG["version"],
    "modules": len(MAIN),
    "extension_overrides": 1,
    "exchange_plan_content_count": 3,
    "regions_count": sum(len(REGIONS[p]) for p in MAIN),
    "defined_types_count": 1,
    "characteristic_types_count": 1,
    "templates_count": 4,
    "constants_count": 1,
    "common_module_props_count": sum(k == "CommonModules" for k, _ in MODEL),
    "declared_register_records_count": 3,
}
# Что держит определяемый тип: вид типа программа пока не называет.
HELD = {"CatalogRef.Контрагенты": "Catalog.Контрагенты", "CatalogObject.Контрагенты": "Catalog.Контрагенты"}
HELD |= {"DocumentObject.ЗаказПокупателя": ORDER, "xs:string": "String"}
HAS = "fts synonyms regions module_headers extension_overrides form_elements object_attributes predefined_items"
HAS += " metadata_references metadata_code_usages declared_register_records role_flags common_module_props constants"
INFO |= {f"has_{k}": True for k in [*HAS.split(), "templates"]}
# fmt: off
WHOLE: list[tuple[str, str, str, dict[str, Any], Callable[[Any], Any], Any]] = [
    ("jobs", "Регламентные задания", "find_scheduled_jobs", {}, lambda v: pick(v, "name", "handler_module", "handler_procedure", "use", "restart_on_failure"),
        [("ЗагрузкаКурсов", "ОбщегоНазначения", "ОкруглитьСумму", True, {"count": 3, "interval": 10}), ("ОчисткаВерсий", "Цены", "Пересчитать", False, {"count": 0, "interval": 0})]),
    ("http", "HTTP-сервис", "find_http_services", {}, lambda v: [(x["name"], x["root_url"], [(t["name"], t["template"], pick(t["methods"], "name", "http_method", "handler")) for t in x["templates"]]) for x in v],
        [("Обмен", "exchange", [("Заказы", "/orders/{id}", [("Записать", "POST", "ЗаказыЗаписать"), ("Любой", "Any", "ЗаказыЛюбой"), ("Получить", "GET", "ЗаказыПолучить")])])]),
    ("ws", "Веб-сервис", "find_web_services", {}, lambda v: [(x["name"], x["namespace"], x["operations"]) for x in v],
        [("ОбменWS", "http://example.org/ws", [{"name": "GetOrder", "return_type": "xs:string", "procedure_name": "ПолучитьЗаказ", "params": ["Номер"]}])]),
    ("xdto", "Пакет XDTO", "find_xdto_packages", {}, lambda v: pick(v, "name", "namespace"), [("ФорматОбмена", "http://example.org/exchange")]),
    ("based", "Ввод на основании: обе стороны", "find_based_on_documents", DOC, lambda v: (v["document"], pick(v["can_create_from_here"], "document", "category", "file", "line", "declared", "via"), pick([x for x in v["can_be_created_from"] if (x["via"], x.get("ref")) != ("metadata", "Catalog.Договоры")], "type", "file", "line", "declared", "via")),
        ("ЗаказПокупателя", [("Оплата", "Documents", MANAGER, 8, False, "direct")], [("СправочникСсылка.Договоры", DOC_MODULE, 4, True, "direct")])),
    ("moves", "Движения документа", "find_register_movements", DOC, lambda v: (v["document"], pick(v["code_registers"], "name", "source", "file"), v["modules_scanned"], sorted(v["declared_registers"]), sorted(v["declared_by_kind"].items())),
        ("ЗаказПокупателя", [(STOCK, "code", DOC_MODULE), (BOOK, "code", DOC_MODULE)], [DOC_MODULE], [f"AccountingRegister.{BOOK}", f"AccumulationRegister.{STOCK}"], [("AccountingRegister", 1), ("AccumulationRegister", 1)])),
    ("draft", "Движения непроводимого документа", "find_register_movements", {"document_name": "Черновик"}, lambda v: (v["document"], v["posting"], v["code_registers"], v["modules_scanned"], v["declared_registers"]), ("Черновик", "Deny", [], [], [f"AccumulationRegister.{STOCK}"])),
    ("flow.empty", "Документ, у которого ничего нет: все разделы пусты", "analyze_document_flow", {"document_name": "Оплата"},
        lambda v: (v["event_subscriptions"], v["related_scheduled_jobs"], v["print_forms"]["print_forms"], *(v["based_on"][k] for k in ("can_create_from_here", "can_be_created_from")), *(v["register_movements"][k] for k in ("code_registers", "declared_registers", "modules_scanned"))),
        ([], [], [], [], [], [], [], [])),
    ("writers", "Кто пишет регистр", "find_register_writers", {"register_name": STOCK}, lambda v: (v["register"], pick(v["writers"], "document", "source", "file"), sorted(v["declared_documents"])), (STOCK, [("ЗаказПокупателя", "code", DOC_MODULE)], ["ЗаказПокупателя", "Черновик"])),
    ("query", "Текст запроса", "extract_queries", {"path": ORDERS}, lambda v: pick(v, "procedure", "line", "tables", "text_preview"), [("ОбработатьЗаказ", 15, ["Справочник.Номенклатура"], QUERY)]),
    ("roles", "Права роли", "find_roles", {"object_name": "ЗаказПокупателя"}, lambda v: (v["object"], pick(v["roles"], "role_name", "object", "rights", "matched_objects", "rights_by_object", "granted_via", "excluded_rights")),
        ("ЗаказПокупателя", [("Менеджер", ORDER, ["Read"], [ORDER], [RIGHTS], "explicit", [])])),
    ("option", "Функциональная опция", "find_functional_options", {"object_name": "Склады"}, lambda v: (v["object"], v["total"], [(x["name"], x["synonym"], x["location"], tuple(x["content"])) for x in v["xml_options"]]), ("Склады", 1, OPTIONS)),
    ("option.code", "Чтение функциональной опции в коде", "find_functional_options", {"object_name": "Использование"}, lambda v: (v["object"], v["total"], pick(v["code_options"], "name", "option_name", "file", "line")), ("Использование", 1, [("ВестиСклады", "ВестиСклады", USES, 13)])),
    ("form", "Форма: обработчики, команды и реквизиты", "parse_form", {"object_name": "ЗаказПокупателя", "form_name": "ФормаДокумента"}, _form, EVENTS),
    ("overrides", "Перехват метода", "get_overrides", {}, lambda v: (_outer(v), *(list(v[k].items()) for k in ("by_annotation", "by_object_top", "by_extension_top"))), (OVERRIDE, [("Вместо", 1)], [("ОбщегоНазначения", 1)], [("Доработки", 1)])),
    ("ext.overrides", "Перехват метода в каталоге расширения", "find_ext_overrides", {"extension_path": EXT}, _outer, OVERRIDE),
    ("ext.outline", "Перехват в карте модуля", "extract_procedures", {"path": COMMON}, lambda v: [pick(x["overridden_by"], "annotation", "extension_name", "extension_method", "ext_line") for x in v if x.get("overridden_by")], [[("Вместо", "Доработки", "др_ОкруглитьСумму", 1)]]),
    ("ext.near", "Расширение рядом с конфигурацией", "detect_extensions", {}, lambda v: (v["config_role"], v["config_name"], pick(v["nearby_extensions"], "name", "purpose", "prefix", "overrides_count")), ("main", m.CONFIG["name"], [("Доработки", "Customization", "др_", 1)])),
    ("ext.changes", "Доработки по приставке", "find_custom_modifications", {"object_name": "ОбщегоНазначения", "custom_prefixes": ["др_"]},
        lambda v: (v["object_name"], v["prefixes_used"], [(x["path"], x["total_procedures"], pick(x["custom_procedures"], "name")) for x in v["modifications"]]), ("ОбщегоНазначения", ["др_"], [(f"../ext/{COMMON}", 1, [("др_ОкруглитьСумму",)])])),
    ("print", "Печатная форма", "find_print_forms", {"object_name": "ЗаказПокупателя"}, lambda v: (v["object"], pick(v["print_forms"], "name", "presentation", "presentation_source", "file")), ("ЗаказПокупателя", [("Счет", "Счёт на оплату", "literal", MANAGER)])),
    ("types", "Определяемый тип", "find_defined_types", {"name": "Владелец"}, lambda v: (v["name"], sorted({HELD.get(x.removeprefix("cfg:"), x) for x in v["types"]}), v["path"]), ("Владелец", ["Catalog.Контрагенты", ORDER, "String"], "DefinedTypes/Владелец.xml")),
    ("plan", "Состав плана обмена", "find_exchange_plan_content", {"name": "Филиалы"}, lambda v: pick(v, "ref", "auto_record"), [("Catalog.Контрагенты", True), ("Constant.ОсновнойСклад", False), (ORDER, False)]),
    ("subscriptions", "Подписки документа", "find_event_subscriptions", {"object_name": "ЗаказПокупателя"}, _sources, [("ПередЗаписьюЗаказа", "exact", "type", ["DocumentObject.ЗаказПокупателя"], []), ("ПриЗаписиВладельца", "set", "set", [], ["DefinedType.Владелец"])]),
    ("path", "Путь вызовов", "find_path", {"from_name": "ОбработкаПроведения", "to_name": "ОкруглитьСумму"}, lambda v: [(x["name"], x["module_path"], x["call_line"]) for x in v["path"]],
        [("ОбработкаПроведения", DOC_MODULE, 10), ("ОбработатьЗаказ", ORDERS, 12), ("РассчитатьСумму", ORDERS, 4), ("ОкруглитьСумму", COMMON, None)]),
    ("tree", "Дерево вызовов", "find_call_hierarchy", {"name": "ОкруглитьСумму"}, lambda v: (v["root"], v["depth"], _nest(v)), ("ОкруглитьСумму", 2, [
        ("ОкруглитьСумму", [("ПередатьДанные", 13, 1, "call"), ("РассчитатьСумму", 4, 1, "call"), ("др_Скидка", 3, 1, "call")]),
        ("ПередатьДанные", [("ОтправитьВОбмен", 34, 2, "call")]), ("РассчитатьСумму", [("ОбработатьЗаказ", 12, 2, "call")]), ("др_Скидка", [])])),
    ("data", "Путь по типам реквизитов", "find_data_path", {"from_object": ORDER, "to_object": "Enum.ВидыЦен"}, lambda v: [(x["used_in"], x["kind"], x["line"]) for x in v["path"]],
        [(f"{ORDER}.TabularSection.Товары.Attribute.Номенклатура.Type", "attribute_type", None), ("Catalog.Номенклатура.Attribute.ВидЦены.Type", "attribute_type", None)]),
    ("path.ambiguous", "Имя метода неоднозначно: названы все", "find_path", {"from_name": "ПриОткрытии", "to_name": "СообщитьМаркерФормы"}, lambda v: (v["found"], pick(v["candidates"], "category", "object_name", "module_type", "file", "line")),
        (False, [("CommonForms", "ФормаВопроса", "Module", "CommonForms/ФормаВопроса/Ext/Form/Module.bsl", 5), ("DataProcessors", "ЗагрузкаЦен", "Module", "DataProcessors/ЗагрузкаЦен/Forms/ФормаСобытий/Ext/Form/Module.bsl", 2), ("Documents", "ЗаказПокупателя", "Module", "Documents/ЗаказПокупателя/Forms/ФормаДокумента/Ext/Form/Module.bsl", 2)])),
    ("metrics", "Размер и вложенность методов", "code_metrics", {"path": COMMON}, lambda v: (v["procedures_count"], v["avg_proc_size"], v["max_nesting"]), (4, 4.5, 2)),
    ("kinds", "Виды характеристик и их типы", "find_predefined", {"object_name": "ВидыСубконто"}, lambda v: pick(v, "item_name", "item_code", "types"), [("Контрагенты", "00001", ["CatalogRef.Контрагенты"])]),
    ("unresolved", "Вызовы несуществующих методов", "find_unresolved_calls", {}, lambda v: pick(v["issues"], "file", "line", "caller", "target", "kind", "reason"),
        [(CALLS, 25, "МенеджерСправочника", "Catalog.Договоры.Подобрать", "manager", "method_missing"), (MANAGER, 8, "ДобавитьКомандыСозданияНаОсновании", "Document.Оплата.ДобавитьКомандуСоздатьНаОсновании", "manager", "method_missing")]),
    ("modules", "Общие модули", "find_common_modules", {}, lambda v: (v["total"], sorted(x["module_name"] for x in v["modules"])), (len(n := sorted(x for k, x in MODEL if k == "CommonModules")), n)),
    ("triggers", "Кто запускает обработчик подписки", "find_call_hierarchy", {"name": "ПриЗаписиСправочника", "include_triggers": True}, lambda v: pick(v["tree"][0]["triggers"], "edge_type", "source_kind", "source_name", "detail", "caller_name", "resolved"),
        [("subscription", "EventSubscription", n, e, "ПриЗаписиСправочника", True) for n, e in (("ПередЗаписьюЦен", "BeforeWrite"), ("ПриЗаписиВладельца", "BeforeDelete"), ("ПриЗаписиЛюбогоСправочника", "OnWrite"))]),
    ("sources", "Типы источников подписок", "find_event_subscriptions", {"object_name": "ЗаказПокупателя", "include_source_types": True}, lambda v: pick(v, "name", "source_types", "source_type_sets", "matched_types", "matched_sets"),
        [("ПередЗаписьюЗаказа", (D := ["DocumentObject.ЗаказПокупателя"]), [], D, []), ("ПриЗаписиВладельца", [], (S := ["DefinedType.Владелец"]), [], S)]),
    ("uses.object", "Обращения к объекту в коде", "find_references_to_object", {"object_ref": "Catalog.Склады", "include_code": True}, lambda v: pick(v["code_usages"], "path", "line", "kind", "member", "module_type"),
        [(USES, 31, "query", None, "Module"), (USES, 7, "metadata", "Имя", "Module")]),
    ("list.form", "Форма списка: таблица и текст запроса", "parse_form", {"object_name": "ЗаказПокупателя", "form_name": "ФормаСписка"}, lambda v: pick(v[0]["attributes"], "name", "main_table", "query_text"),
        [("Список", ORDER, "ВЫБРАТЬ Документ.Номер ИЗ Документ.ЗаказПокупателя КАК Документ")]),
    ("enum.fields", "Значения перечисления у реквизита", "get_object_full_structure", {"name": "Catalog.Номенклатура"}, lambda v: v["enum_values_for_typed_refs"],
        {"EnumRef.ВидыЦен": [{"name": "Оптовая", "synonym": "Оптовая цена"}, {"name": "Розничная", "synonym": "Розничная цена"}]}),
    ("callers", "Кто вызывает метод и как", "find_callers_context", {"proc_name": "Пересчитать", "module_hint": "Цены"}, lambda v: [x for x in pick(v["callers"], "caller_name", "line", "call_kind") if x[0] != "ОдноимённыйПараметр" and x[2] in ("call", "background")],  # о нём calls.*.лишние
        [("ВФоне", 22, "background"), ("ДваРаза", 6, "call"), ("ДваРаза", 7, "call"), ("ДругимРегистром", 21, "call"), ("Прямо", 2, "call"), ("ЧерезПеременную", 12, "call")]),
    ("path.triggers", "Кто запускает последний метод пути", "find_path", {"from_name": "ОбработатьЗаказ", "to_name": "ОкруглитьСумму", "include_triggers": True},
        lambda v: [(x["name"], pick(x["triggers"], "edge_type", "source_kind", "source_name", "detail", "caller_name", "resolved")) for x in v["path"]],
        [("ОбработатьЗаказ", []), ("РассчитатьСумму", []), ("ОкруглитьСумму", [("cfe_override", "Extension", "Доработки", "Вместо", "др_ОкруглитьСумму", True), ("scheduled_job", "ScheduledJob", "ЗагрузкаКурсов", "", "ОкруглитьСумму", True)])]),
    ("profile.flow", "Карточка документа: подписки и движения", "get_object_profile", {"name": ORDER, "include_flow": True}, lambda v: _part(v, "flow", "event", "handler"),
        ({"event_subscriptions": 2, "code_registers": 2, "related_scheduled_jobs": 0, "is_postable": None}, [("BeforeDelete", "CommonModule.ОбщегоНазначения.ПриЗаписиСправочника"), ("BeforeWrite", "CommonModule.РаботаСЗаказами.ПередЗаписьюЗаказа")])),
    ("profile.code", "Карточка документа: использование в коде", "get_object_profile", {"name": ORDER, "include_code_usages": True}, lambda v: _part(v, "code_usages", "path", "line", "kind"),
        ({"total": 1, "by_kind": {"manager": 1}, "partial": False}, [(USES, 3, "manager")])),
    ("total.objects", "Число найденных объектов", "search_objects", {"query": "заказ", "count_only": True}, lambda v: (v["total"], v["total_main"], v["total_extensions"]), (4, 3, 1)),
    ("total.regions", "Области по видам объектов", "search_regions", {"count_only": True, "group_by": "category"}, lambda v: (v["groups"], v["groups_total"], v["groups_returned"]), ([{"key": "CommonModules", "count": 3}, {"key": "Documents", "count": 2}], 2, 2)),
    ("total.modules", "Число модулей вида", "find_by_type", {"meta_type": "Catalogs", "count_only": True}, lambda v: (v["total"], v["unique_objects"], v["total_main"], v["total_extensions"]), (4, 2, 4, 0)),
    ("profile", "Карточка документа", "get_object_profile", {"name": ORDER}, _profile, PROFILE),
    ("header", "Описание модуля", "search_module_headers", {"query": "Рассчитывает"}, lambda v: [*pick(v, "module_path", "header_comment"), v[0].get("header_truncated", False)], [(ORDERS, "Рассчитывает сумму строки заказа покупателя."), False]),
    ("index", "Сводка индекса", "get_index_info", {}, lambda v: {k: v[k] for k in INFO}, INFO),
    ("counts", "Вхождения по видам объектов", "count_matches", {"pattern": "Цены"}, lambda v: pick(v["groups"], "key", "count"),
        sorted((k.folder, n) for k in m.KINDS.values() if (n := sum(t.lower().count("цены") for p, t in TEXTS.items() if p.endswith(".bsl") and p.startswith(k.folder + "/"))))),
]
# Под такой отбор на эталоне попадает всё, поэтому и ответ должен быть тем же: раздел из WHOLE, параметр, значение.
KEPT: list[tuple[str, str, Any]] = [
    ("http", "name", "Обмен"), ("ws", "name", "Обмен"), ("xdto", "name", "Формат"), ("modules", "flag", "server"),
    ("unresolved", "layer", "main"), ("unresolved", "reasons", ["method_missing"]), ("option.code", "include_code", True),
    ("overrides", "object_name", "ОбщегоНазначения"), ("ext.overrides", "object_name", "ОбщегоНазначения"),
    ("path", "max_depth", 4), ("data", "max_depth", 4), ("data", "kinds", ["attribute_type"]),
]
WHOLE += [(f"{x[0]}.{p}", f"{x[1]}, {p}={v!r}", x[2], {**x[3], p: v}, *x[4:]) for cid, p, v in KEPT for x in WHOLE if x[0] == cid]
# fmt: on


def whole(lab: Lab) -> None:
    for cid, title, tool, args, take, want in WHOLE:
        if lab.has(tool):
            a = lab.call(tool, args)
            got = None
            if a.v is not None:  # отказ с пояснениями - тоже ответ
                try:
                    got = take(a.v)
                except (AttributeError, IndexError, KeyError, TypeError) as exc:
                    got = f"ответ не разобрать: {type(exc).__name__}: {exc}"
            lab.add(
                f"whole.{cid}",
                f"{title}: ответ верен целиком",
                same(got, want),
                tool=tool,
                param=next(iter(args), None),
                cause="whole-wrong",
                call=a,
                expected=str(want)[:900],
                actual=str(got)[:900],
            )
    for tool, param, other, main in ALIKE:
        if lab.has(tool, param):
            a, b = lab.call(tool, {param: other}), lab.call(tool, dict([main]))
            d = ["отказ: " + a.raw[:300]] if a.error else names.delta(names.value(b.v), names.value(a.v))
            lab.add(
                f"alike.{tool}.{param}",
                f"{tool}({param}={other!r}): тот же ответ, что и для {main[1]!r}",
                not d,
                tool=tool,
                param=param,
                cause="alike-differs",
                call=a,
                expected=b.raw[:500],
                actual="\n".join(d),
            )
    if not lab.has("analyze_document_flow"):
        return
    a = lab.call("analyze_document_flow", DOC)
    for part, (tool, args) in PARTS.items():
        b = lab.call(tool, args)
        if lab.has(tool) and not b.error:
            d = names.delta(names.value(b.v), names.value(a.v.get(part) if isinstance(a.v, dict) else a.v))
            lab.add(
                f"whole.flow.{part}",
                f"Сводка о документе: раздел {part} тот же, что у {tool}",
                not d,
                tool="analyze_document_flow",
                param="document_name",
                cause="whole-wrong",
                call=a,
                expected=b.raw[:500],
                actual="\n".join(d),
            )
