"""Что за что отвечает: группы помощников и источники данных, которые они читают."""

from __future__ import annotations

# fmt: off
GROUPS = {
    "Инструменты MCP": ["rlm_start", "rlm_execute", "rlm_end", "rlm_help", "rlm_projects", "rlm_index"],
    "Поиск модулей и методов": ["find_module", "find_by_type", "extract_procedures", "find_exports", "get_module_outline", "read_procedure", "find_definition", "code_metrics", "search_methods"],
    "Граф вызовов": ["find_callers", "find_callers_context", "find_call_hierarchy", "find_path", "find_unresolved_calls"],
    "Поиск по тексту": ["safe_grep", "git_search", "count_matches", "search", "search_regions", "search_module_headers", "extract_queries"],
    "Метаданные": ["search_objects", "parse_object_xml", "analyze_object", "get_object_full_structure", "get_object_modules", "get_object_profile", "parse_form", "find_attributes", "find_predefined", "find_enum_values", "find_defined_types", "find_templates", "find_common_modules"],
    "Связи объектов": ["find_references_to_object", "find_code_usages", "find_data_path", "analyze_subsystem", "find_roles", "find_functional_options", "find_event_subscriptions", "find_scheduled_jobs", "find_exchange_plan_content"],
    "Документы": ["analyze_document_flow", "find_register_movements", "find_register_writers", "find_based_on_documents", "find_print_forms"],
    "Интеграция": ["find_http_services", "find_web_services", "find_xdto_packages"],
    "Расширения": ["detect_extensions", "find_ext_overrides", "get_overrides", "find_custom_modifications"],
    "Файлы": ["read_file", "read_files", "grep", "grep_summary", "grep_read", "glob_files", "tree", "find_files"],
    "Справка и модель": ["help", "get_index_info", "llm_query", "llm_query_batched"],
}
SOURCES = {
    "Модули BSL": "Тексты модулей .bsl основной конфигурации", "Индекс: методы": "Таблицы modules, methods, regions, module_headers", "Индекс: вызовы": "Таблица calls: кто кого вызывает",
    "Индекс: метаданные": "Таблицы объектов, реквизитов, ссылок, подписок, ролей", "Описатели объектов": "Файлы .xml выгрузки и .mdo проекта EDT", "Формы": "Form.xml и Form.form", "Права": "Rights.xml и Rights.rights",
    "Расширения рядом": "Каталоги расширений возле основной конфигурации", "Git": "git grep по репозиторию исходников", "Каталог на диске": "Обход файлов без индекса", "Реестр и сессии": "projects.json, открытые сессии, песочница",
}
_M, _C, _I, _X, _E = "Индекс: методы", "Индекс: вызовы", "Индекс: метаданные", "Описатели объектов", "Расширения рядом"
READS: dict[str, list[str]] = {
    **{t: ["Реестр и сессии"] for t in GROUPS["Инструменты MCP"]}, "rlm_index": ["Реестр и сессии", _M, _C, _I],
    **{t: [_M, "Модули BSL", _E] for t in ("find_module", "find_by_type", "extract_procedures", "find_exports", "get_module_outline", "find_definition", "search_methods", "get_object_modules")}, "read_procedure": ["Модули BSL", _M, _E], "code_metrics": ["Модули BSL"],
    **{t: [_C, "Модули BSL", _E] for t in GROUPS["Граф вызовов"]}, "safe_grep": ["Модули BSL", _E], "git_search": ["Git"], "count_matches": ["Модули BSL", "Git"], "search": [_M, _I], "search_regions": [_M], "search_module_headers": [_M], "extract_queries": ["Модули BSL"],
    "search_objects": [_I, _E], "parse_object_xml": [_X], "analyze_object": [_X, "Модули BSL"], "get_object_full_structure": [_I, _X], "get_object_profile": [_I, _M, _X], "parse_form": ["Формы", _I],
    **{t: [_I, _X] for t in ("find_attributes", "find_predefined", "find_enum_values", "find_defined_types", "find_templates", "find_common_modules", "find_references_to_object", "find_data_path", "analyze_subsystem", "find_functional_options", "find_event_subscriptions", "find_scheduled_jobs", "find_http_services", "find_web_services", "find_xdto_packages")},
    "find_code_usages": [_I, "Модули BSL"], "find_roles": [_I, "Права"], "find_exchange_plan_content": [_X], "analyze_document_flow": [_X, "Модули BSL", _I], "find_register_movements": [_I, "Модули BSL", _E], "find_register_writers": [_I, "Модули BSL"], "find_based_on_documents": ["Модули BSL", _I], "find_print_forms": ["Модули BSL"],
    **{t: [_E, "Модули BSL"] for t in GROUPS["Расширения"]}, **{t: ["Каталог на диске"] for t in GROUPS["Файлы"]}, "glob_files": ["Каталог на диске", _I], "tree": ["Каталог на диске", _I], "find_files": ["Каталог на диске", _I], "get_index_info": [_M, _C, _I], "help": ["Реестр и сессии"],
}
# fmt: on
# Без настроенной модели эти помощники не регистрируются: сканер их не вызывает.
NEEDS_OTHER = {"llm_query": "нужен ключ LLM", "llm_query_batched": "нужен ключ LLM"}
