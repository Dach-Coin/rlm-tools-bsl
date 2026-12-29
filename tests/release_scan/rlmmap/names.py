"""Один вид ответов для CF и EDT, для индекса и живого чтения: различаются только пути и запись типов, служебные поля не в счёт."""

from __future__ import annotations

import json
import re
from typing import Any

TYPES = {
    "xs:string": "String",
    "xs:decimal": "Number",
    "xs:boolean": "Boolean",
    "xs:dateTime": "Date",
    "DateTime": "Date",
    "LabelDecoration": "Label",  # у декораций формы EDT пишет в виде элемента только это
    "PictureDecoration": "Picture",
}
# Поля, одинаковые для CF и EDT, с индексом и без. Остальные не сверяются: новое поле бывает только с индексом или только
# в одном из форматов, и это не ошибка. Нет здесь и служебных: откуда взят ответ, за сколько, с какой подсказкой.
FIELDS = set(
    """
action adapted_registers addressing_attributes annotation attr_kind attr_name attr_synonym attr_type attribute_type
attributes auto_record avg_proc_size based_on by_annotation by_extension_top by_kind by_object_top by_owner by_reason
by_target call_kind call_line caller caller_is_export caller_name callers can_be_created_from can_create_from_here
candidates_total catalog_complete catalog_errors category characteristic_type checked children client_managed
client_ordinary code code_by_kind code_lines code_meta code_options code_partial code_registers code_total
code_truncated code_usages columns command_parameter_type commands comment_lines common_attribute_content
config_level_overrides content content_size content_truncated count custom_attributes custom_objects custom_procedures
custom_regions data_path declared_by_kind declared_documents declared_registers declared_total declared_truncated
default_list_form default_object_form defined_type_content definitions delegate depth detail details_truncated
dimensions direction document document_journal_content dynamic_name edge_type element element_type empty_lines
end_line enum_values_for_typed_refs erp_mechanisms error event event_subscription_source event_subscriptions exact
exchange_plan_content excluded_rights exports exports_count expression ext_line ext_module_path extension_file
extension_method extension_modules extension_name extension_purpose extension_roots_accounted extension_roots_total
extensions_included external_connection failed_extension_files failed_extension_roots failed_files file files files_matched
filter_criterion_content filter_criterion_type flag_covered flags_available flow form_attribute_type form_event
form_item form_main_table form_name form_query forms found from functional_option_content functional_options global
granted_via group_by groups groups_returned groups_total handler handler_module handler_procedure handlers has_more
header_comment header_truncated http_method interval is_custom is_export is_extension is_folder is_postable issues
item_code item_name item_synonym items key kind kind_filter_applied kinds_unavailable launches level line
linked_object loc location main main_table manager manager_calls manager_tables match matched_objects matched_refs
matched_sets matched_types matched_via matches max_nesting member meta metadata method_missing method_name methods
modifications module_calls module_name module_path module_type modules modules_analyzed modules_scanned name namespace
not_checked object object_name object_type objects_returned occurrences offset operations orphan_methods outline overrides
owner
owner_ref params path posting predefined predefined_characteristic_type predefined_items prefix_source prefixes_used
presentation presentation_source print_forms privileged procedure procedure_name procedures procedures_count
properties query query_text raw_content read_status_complete reason ref ref_kind ref_object references region regions
register register_movements register_records registers related_scheduled_jobs resolved resources restart_on_failure
results return_type return_values_reuse returned right_names rights rights_by_object role_name role_rights roles root
root_url runtime_filtered scanned_extension_files scope sections server server_call set skipped_live source_count
source_kind source_name source_path source_root source_type source_type_sets source_types standard_objects status
structure subscriptions subsystem_content subsystems subsystems_found summary synonym tables tabular_sections target
target_hint target_method target_method_line target_owner template template_query template_type templates text
text_preview to top total total_extensions total_lines total_main total_objects total_procedures total_writers totals tree
triggers truncated truncated_targets ts_name type types undeclared_code_registers unique_extensions unique_methods
unique_object_methods unique_objects universal unknown unknown_receiver unqualified unresolved usages use used_in
used_in_suffix value_methods value_type values via visited with_text writers xml_options xml_total
""".split()
)


WORD = re.compile(r"[a-z_][a-z0-9_]*")  # ключ не такого вида - сами данные: имя объекта или файла


def path(p: str) -> str:
    p = p.replace("\\", "/").replace("../../ext/src/", "../ext/")
    p = p.replace("/Ext/Form/", "/").replace("/Ext/", "/")
    p = re.sub(r"(^|/)(\w+)/\2\.mdo$", r"\1\2.xml", p)
    return (
        p.replace("Form.form", "Form.xml")
        .replace("Rights.rights", "Rights.xml")
        .replace("Template.dcs", "Template.xml")
        .replace("Content.xml", "")
        .rstrip("/")
    )


def _xml_line(v: dict[str, Any]) -> bool:
    """Номер строки в файле описателя: у .xml и .mdo он разный."""
    return str(v.get("path") or v.get("file") or "").endswith((".xml", ".mdo", ".rights", ".form")) or "used_in" in v


def value(v: Any) -> Any:
    if isinstance(v, str):
        if re.search(r"\.(bsl|mdo|xml|form|rights|dcs|mxlx?|txt)$", v):
            return path(v)
        if "\n" in v:
            v = re.sub(r"[\w./]+\.bsl", lambda g: path(g[0]), v)
            head, *files = v.split("\n\n")
            # итог grep_summary: файлы идут в порядке диска, он ничего не значит
            return "\n\n".join([head, *sorted(files)]) if re.match(r"\d+ matches in ", v) else v
        v = re.sub(r"^(cfg|v8|xs|v8ui|xr):(?=[A-Z])", "", v)
        return TYPES.get(v, v)
    if isinstance(v, dict):
        return {
            re.sub(r"^cfg:", "", k): value(x)
            for k, x in v.items()
            if (k in FIELDS or not WORD.fullmatch(k))  # иначе ключ - сами данные: имя объекта
            and not (k == "line" and _xml_line(v))
            and not (k in ("path", "file") and _xml_line(v))
        }
    if isinstance(v, list):
        return sorted((value(x) for x in v), key=lambda x: json.dumps(x, ensure_ascii=False, sort_keys=True))
    return v


def delta(a: Any, b: Any, at: str = "", out: list[str] | None = None) -> list[str]:
    """Чем второй ответ отличается от первого, по-человечески."""
    out = [] if out is None else out
    s = lambda x: json.dumps(x, ensure_ascii=False)[:160]  # noqa: E731
    if len(out) > 7 or a == b:
        return out
    if isinstance(a, dict) and isinstance(b, dict):
        for k in list(dict.fromkeys([*a, *b])):
            if k not in a or k not in b:
                out.append(f"{at}{k}: " + (f"нет, должно быть {s(a[k])}" if k in a else f"лишнее {s(b[k])}"))
            else:
                delta(a[k], b[k], f"{at}{k}.", out)
    elif isinstance(a, list) and isinstance(b, list):
        x, y = (
            [json.dumps(i, ensure_ascii=False, sort_keys=True) for i in a],
            [json.dumps(i, ensure_ascii=False, sort_keys=True) for i in b],
        )
        lost, extra = [json.loads(i) for i in x if i not in y], [json.loads(i) for i in y if i not in x]
        if len(lost) == len(extra) and lost and all(isinstance(i, dict) for i in lost + extra):
            for p, q in zip(lost, extra):
                name = next(
                    (
                        str(p[k])
                        for k in (
                            "name",
                            "element",
                            "form_name",
                            "attr_name",
                            "item_name",
                            "caller_name",
                            "used_in",
                            "module_path",
                            "path",
                            "file",
                        )
                        if p.get(k)
                    ),
                    "",
                )
                delta(p, q, f"{at}{name}.", out)
        else:
            out.extend(
                [f"{at.rstrip('.')}: пропало {s(i)}" for i in lost[:4]]
                + [f"{at.rstrip('.')}: лишнее {s(i)}" for i in extra[:4]]
            )
    else:
        out.append(f"{at.rstrip('.')}: {s(a)} → {s(b)}")
    return out
