"""Сверка ответов с эталоном: модули, методы, вызовы, объекты, ссылки, запросы, расширение."""

from __future__ import annotations

import re
import time
import traceback
from pathlib import Path
from typing import Any

from . import bsltext, model as m, names, refs
from .effects import BASE, BY_OBJECT, CALLERS, CALLS, EFFECTS, INDEX_ONLY, USES
from .flaws import FLAWS, mend
from .lab import Answer, Lab, code
from .narrow import narrow
from .rows import EXT_FILES, FILES, familiar, line_of, owner
from .server import Down, Server
from .sweep import known_names
from .units import NEEDS_OTHER
from .whole import same, whole

MODULES = {p: t for p, t in FILES.items() if p.endswith(".bsl") and isinstance(t, str) and t.strip()}


def guard(lab: Lab, step: Any, *args: Any, area: str = "tool") -> None:
    """Сбой самой проверки не должен останавливать прогон: он попадает в отчёт. Если в прошлой версии его не было,
    изменилась форма ответа, и выпуск останавливается. area="source" на выпуск не влияет."""
    try:
        step(lab, *args)
    except Down as exc:
        lab.fallen.append(str(exc))
    except Exception as exc:
        where = traceback.extract_tb(exc.__traceback__)[-1]
        lab.add(
            f"scanner.crash.{step.__name__}.{where.name}.{where.lineno}",
            "Сбой проверки сканера",
            False,
            area=area,
            sev="major",
            cause="scanner-crash",
            expected="проверка выполняется",
            actual=f"{type(exc).__name__}: {exc} ({Path(where.filename).name}:{where.lineno})",
        )


def protocol(lab: Lab) -> None:
    """Серверы целы, журналы чистые. Все серверы здесь уже закрыты."""
    kw: dict[str, Any] = {"tool": "rlm_execute", "area": "contract"}
    if time.monotonic() > Server.until and not lab.fallen:  # каждый ответ уложился в свой срок, а прогон нет
        lab.fallen.append("время прогона вышло, программа отвечает слишком долго")
    lab.add(
        "server.alive",
        "Все серверы пережили проверки",
        not lab.fallen,
        sev="crit",
        cause="server-down",
        expected="процессы работают",
        actual="\n".join(lab.fallen),
        **kw,
    )
    lab.add(
        "server.exit",
        "Сервер выходит сам, когда клиент закрыл ввод",
        not lab.exits,
        crash=lab.fell_at_exit,
        cause="server-exit",
        expected="код 0 за 15 секунд",
        actual="\n".join(lab.exits),
        **kw,
    )
    lab.add(
        "server.stdout",
        "В stdout только сообщения протокола",
        not lab.junk,
        cause="stdout-junk",
        expected="каждая строка - JSON-RPC",
        actual=str(lab.junk),
        **kw,
    )
    lab.add(
        "server.log",
        "В журнале нет внутренних сбоев",
        not lab.traces,
        cause="server-trace",
        expected="нет строк Traceback",
        actual=str(lab.traces),
        **kw,
    )
    late = [a for a in lab.calls.values() if a.late]
    lab.add(
        "server.timeouts",
        "Каждый вызов получил ответ",
        not late,
        sev="crit",
        cause="server-down",
        call=late[0] if late else None,
        expected="ответ за 90 с",
        **{**kw, "tool": late[0].tool if late else "rlm_execute"},
    )


def base(lab: Lab) -> None:
    for t, args in BASE.items():
        lab.add(
            f"tool.{t}.exists",
            "Помощник есть",
            lab.has(t),
            tool=t,
            area="tool",
            sev="crit",
            cause="tool-missing",
            expected="подпись есть в ответе rlm_start",
            actual="в этой версии его нет. Если он убран намеренно, уберите его из BASE и строк P(…) в rlmmap/effects.py",
        )
        if lab.has(t):
            a = lab.call(t, args, keep=True)
            lab.add(
                f"tool.{t}",
                "Отвечает на обычный вызов",
                not a.error,
                tool=t,
                area="tool",
                sev="crit",
                cause="answer-error",
                call=a,
                expected="ответ без отказа",
            )


def params(lab: Lab) -> None:
    for e in EFFECTS:
        if not lab.has(e.tool, e.param):
            continue
        a, b = lab.call(e.tool, {**e.rest, e.param: e.value}, keep=True), lab.call(e.tool, e.rest)
        if a.error:
            lab.add(
                f"param.{e.tool}.{e.param}",
                f"{e.param}: {e.want}",
                False,
                tool=e.tool,
                param=e.param,
                area="param",
                sev=e.sev,
                cause="param-error",
                call=a,
                expected=e.want,
            )
        else:
            lab.try_(
                f"param.{e.tool}.{e.param}",
                f"{e.param}: {e.want}",
                lambda x, e=e, b=b: e.test(x.v, b.v),
                a,
                tool=e.tool,
                param=e.param,
                area="param",
                sev=e.sev,
                cause="param-no-effect" if a.v == b.v else "param-wrong",
                expected=e.want,
            )


def uncovered(lab: Lab) -> None:
    """Параметры без проверки: на карте серый знак вопроса."""
    seen = {(c.get("tool"), c.get("param")) for c in lab.checks}
    for t, s in lab.schema.items():
        for p in s["params"]:
            if (t, p) not in seen:
                n = lab.used.get((t, p), 0)
                why = (
                    f"параметр передан в успешных вызовах ({n}), но его действие отдельно не сверено"
                    if n
                    else NEEDS_OTHER.get(t, "действие параметра сканер не проверяет")
                )
                lab.add(
                    f"param.{t}.{p}",
                    f"{p}: отдельной проверки нет",
                    None,
                    tool=t,
                    param=p,
                    area="param",
                    sev="minor",
                    cause="no-check",
                    expected=why,
                )
        if not any(c.get("tool") == t for c in lab.checks):
            lab.add(
                f"tool.{t}.unchecked",
                "Нет проверки",
                None,
                tool=t,
                area="tool",
                sev="minor",
                cause="no-check",
                expected=NEEDS_OTHER.get(t, "сканер этот помощник не вызывает"),
            )


NAME_ARG = {
    "find_scheduled_jobs": "name",
    "find_http_services": "name",
    "find_web_services": "name",
    "find_xdto_packages": "name",
}


def negative(lab: Lab) -> None:
    """Несуществующее имя и неизвестный параметр: отказ или пустой ответ, но не внутренняя ошибка и не чужие данные."""
    for t, args in BASE.items():
        if not lab.has(t) or t in ("help", "get_index_info", "detect_extensions"):
            continue
        a = lab.call(t, {**args, "опечатка": 1})
        lab.add(
            f"extra.{t}",
            "О неизвестном параметре сказано",
            a.error and "опечатка" in a.text,
            tool=t,
            area="param",
            sev="minor",
            cause="extra-param",
            call=a,
            expected="отказ, где назван параметр",
        )
        name = next(iter(args), None) or NAME_ARG.get(t)
        if not name or name in ("sections", "pattern", "query", "paths", "task"):
            continue
        a = lab.call(t, {**args, name: "НетТакого"})
        quiet = (
            not a.error
            and "НетТакого" not in a.text
            and a.v not in ([], {}, None, "")
            and not (isinstance(a.v, dict) and a.v.get("callers") == [])
        )
        lab.add(
            f"unknown.{t}",
            f"{name}: несуществующее имя не даёт чужих данных",
            "НетТакого" in a.text if a.error else not quiet,
            tool=t,
            param=name,
            area="param",
            sev="major",
            cause="unknown-name",
            call=a,
            blank=True,
            expected="пусто или отказ, где названо имя",
        )


def _raw(a: Answer) -> bool:
    return bool(
        re.match(
            r"!(AttributeError|KeyError|IndexError|UnboundLocalError|OperationalError|RecursionError|AssertionError)",
            a.raw,
        )
    )


# ─────────────────────────── код ─────────────────────────────


def modules(lab: Lab) -> None:
    for path, text in MODULES.items():
        cat, name, form = owner(path)
        short = names.path(path)
        want = [(x["name"], x["line"] + 1, x["last"] + 1, x["export"], x["params"]) for x in bsltext.methods(text)]
        if name:
            a = lab.call("find_module", {"name": name})
            with lab.part(f"module.{short}.поиск", a):
                rows = [x for x in a.v or [] if x["path"] == path]
                lab.add(
                    f"module.{short}.поиск",
                    f"{short}: find_module находит",
                    bool(rows)
                    and all((x["category"], x["object_name"]) == (cat, name) for x in rows)
                    and (form is None or all(x["form_name"] == form for x in rows)),
                    tool="find_module",
                    param="name",
                    cause="module-missing",
                    call=a,
                    expected=f"строка с {cat}, {name}",
                    actual=str(rows) if rows else "",
                )
        a = lab.call("extract_procedures", {"path": path})
        with lab.part(f"module.{short}.методы", a):
            got = [(x["name"], x["line"], x["end_line"], x["is_export"], x["params"]) for x in a.v or []]
            lab.add(
                f"module.{short}.методы",
                f"{short}: методы, строки и параметры",
                got == want,
                tool="extract_procedures",
                param="path",
                sev="crit" if len(got) < len(want) else "major",
                cause="methods-wrong",
                call=a,
                expected=str(want)[:700],
                actual="; ".join(names.delta([list(x) for x in want], [list(x) for x in got]))[:900],
            )
        a = lab.call("get_module_outline", {"path": path})
        with lab.part(f"module.{short}.структура", a):
            t = (a.v or {}).get("totals", {})
            regions = bsltext.regions(text)
            lab.add(
                f"module.{short}.структура",
                f"{short}: число методов и областей",
                (t.get("methods"), t.get("exports"), t.get("regions"))
                == (len(want), sum(x[3] for x in want), len(regions)),
                tool="get_module_outline",
                param="path",
                cause="outline-wrong",
                call=a,
                expected=f"методов {len(want)}, экспортных {sum(x[3] for x in want)}, областей {len(regions)}",
                actual=str(t),
            )
        lines = text.split("\n")
        bad = []
        for n, line, last, *_ in want:
            r = lab.call("read_procedure", {"path": path, "proc_name": n})
            body = re.sub(r"(?m)^\s*\d+ \| ?", "", str(r.v))
            if not r.error and lines[last - 1].strip() in body and lines[line - 1].strip() in body:
                continue
            bad.append(n)
        lab.add(
            f"module.{short}.тело",
            f"{short}: read_procedure читает каждый метод целиком",
            not bad,
            tool="read_procedure",
            param="proc_name",
            cause="body-wrong",
            expected="от объявления до конца метода",
            actual="не прочитаны: " + ", ".join(bad),
        )
        a = lab.call("code_metrics", {"path": path})
        with lab.part(f"module.{short}.метрики", a):
            v = a.v or {}
            lab.add(
                f"module.{short}.метрики",
                f"{short}: code_metrics считает строки и методы",
                (v.get("procedures_count"), v.get("exports_count")) == (len(want), sum(x[3] for x in want))
                and v.get("total_lines") in (len(lines), len(text.splitlines())),
                tool="code_metrics",
                param="path",
                sev="minor",
                cause="metrics-wrong",
                call=a,
                expected=f"строк {len(text.splitlines())}, методов {len(want)}",
            )
    for path, text in MODULES.items():
        for x in bsltext.methods(text):
            if x["name"].startswith("Маркер"):
                continue
            a = lab.call("find_definition", {"name": x["name"]})
            with lab.part(f"definition.{names.path(path)}.{x['name']}", a):
                rows = [(d["file"], d["line"]) for d in (a.v or {}).get("definitions", [])]
                ok = (path, x["line"] + 1) in rows and all(x["name"] in line_of(*r) for r in rows)
                lab.add(
                    f"definition.{names.path(path)}.{x['name']}",
                    f"Определение {x['name']} найдено",
                    ok,
                    tool="find_definition",
                    param="name",
                    cause="definition-missing",
                    call=a,
                    expected=f"{path}, строка {x['line'] + 1}",
                )


def calls(lab: Lab) -> None:
    """Кто вызывает метод: ответ известен заранее."""
    for stand in ("cf", "cf-live"):
        if stand not in lab.stands:
            continue
        for target, (hint, want) in CALLERS.items():
            for h in {"", hint}:
                a = lab.call("find_callers_context", {"proc_name": target, "module_hint": h}, stand)
                tag = f"{stand}.{target}" + (".с подсказкой" if h else "")
                with lab.part(f"calls.{tag}", a):
                    got = {
                        (c["file"], c["caller_name"], c["line"])
                        for c in (a.v or {}).get("callers", [])
                        if c.get("call_kind", "call") in ("call", "background")  # остальное - привязки: форма, перехват
                        # у параметра с именем модуля строки либо нет, либо она помечена неточной
                        and (c["caller_name"] != "ОдноимённыйПараметр" or c.get("edge_exact") is not False)
                    }
                    lost, extra = want - got, got - want
                    soft = stand == "cf-live" and lost == {(USES, "ВФоне", 22)}
                    lab.add(
                        f"calls.{tag}",
                        f"Вызовы {target} найдены"
                        + (" с подсказкой модуля" if h else "")
                        + (" без индекса" if "live" in stand else ""),
                        a.error is False and (not lost or soft),
                        tool="find_callers_context",
                        param="module_hint" if h else "proc_name",
                        sev="crit",
                        cause="callers-missing",
                        call=a,
                        expected=f"вызовов {len(want)}",
                        actual="нет: " + str(sorted(lost)),
                    )
                    lab.add(
                        f"calls.{tag}.лишние",
                        f"Среди вызовов {target} нет чужих"
                        + (" с подсказкой модуля" if h else "")
                        + (" без индекса" if "live" in stand else ""),
                        not extra,
                        tool="find_callers_context",
                        param="module_hint" if h else "proc_name",
                        cause="callers-shadowed"
                        if all(x[1] == "ОдноимённыйПараметр" for x in extra)
                        else "callers-extra",
                        call=a,
                        expected="в «ОдноимённыйПараметр» имя Цены - параметр, а не модуль",
                        actual="лишние: " + str(sorted(extra)),
                    )
                    if target != "Пересчитать":
                        continue
                    shadow = [
                        (c["file"], c["line"], c.get("call_kind", "call"))
                        for c in (a.v or {}).get("callers", [])
                        if c["caller_name"] == "ОдноимённыйПараметр" and c.get("edge_exact") is not False
                    ]
                    other = [x for x in extra if x[1] != "ОдноимённыйПараметр"]
                    lab.add(
                        f"calls.{tag}.остальные",
                        f"Кроме «ОдноимённыйПараметр», среди вызовов {target} нет чужих: {tag}",
                        not a.error and not other and shadow in ([], [(CALLS, 29, "call")]),
                        tool="find_callers_context",
                        param="module_hint" if h else "proc_name",
                        cause="callers-extra",
                        call=a,
                        expected=f"только строка 29 в {CALLS} или ни одной",
                        actual=f"лишние: {other}, «ОдноимённыйПараметр»: {shadow}",
                    )
    for stand in ("cf", "edt"):
        if stand in lab.stands:
            a = lab.call("find_call_hierarchy", {"name": "КонтрагентНачалоВыбора", "include_triggers": True}, stand)
            lab.try_(
                f"calls.form.{stand}",
                f"Обработчик события формы: видно, что его вызывает форма ({stand.upper()})",
                lambda x: (
                    [(t["edge_type"], t["object_name"], t["source_name"]) for t in x.v["tree"][0]["triggers"]]
                    == [("form_event", "ЗаказПокупателя", "ФормаДокумента")]
                ),
                a,
                tool="find_call_hierarchy",
                param="include_triggers",
                cause="format-parse_form.events",
                expected="одно событие формы: ЗаказПокупателя, ФормаДокумента",
            )
    a = lab.call("find_callers", {"proc_name": "ОкруглитьСумму", "module_hint": "НетТакогоМодуля"})
    lab.add(
        "calls.hint.unknown",
        "Модуля из подсказки нет: ответ пуст или об этом сказано",
        "НетТакогоМодуля" in a.text if a.error else not a.v,
        tool="find_callers",
        param="module_hint",
        cause="callers-extra",
        call=a,
        blank=True,
        expected="пусто либо отказ, где назван этот модуль",
    )
    a = lab.call("find_callers_context", {"proc_name": "Пересчитать", "module_hint": "CommonModules/Цены"})
    b = lab.call("find_callers_context", {"proc_name": "Пересчитать", "module_hint": "CommonModule.Цены"})
    rows = lambda x: sorted((c["file"], c["line"]) for c in (x.v or {}).get("callers", []))  # noqa: E731
    with lab.part("calls.hint.folder", b):
        lab.add(
            "calls.hint.folder",
            "Подсказка «CommonModules/Цены» понята или отвергнута",
            rows(a) == rows(b) != []
            or "module_hint" in (a.text if a.error else str((a.v or {}).get("_meta", {}).get("hint", ""))),
            tool="find_callers_context",
            param="module_hint",
            cause="hint-lost",
            call=a,
            expected=f"те же {len(rows(b))} вызовов, что у «CommonModule.Цены», или слова о том, что подсказка не подошла",
        )
    a = lab.call("find_path", {"from_name": "Прямо", "to_name": "НикемНеВызывается"})
    lab.try_(
        "calls.nopath",
        "Пути нет - так и сказано",
        lambda x: x.v["found"] is False,
        a,
        tool="find_path",
        param="to_name",
        cause="path-wrong",
        expected="found: false",
    )
    a = lab.call("find_unresolved_calls", {})
    lab.try_(
        "calls.unresolved",
        "Вызовы несуществующих методов названы",
        lambda x: (
            {i["target"] for i in x.v["issues"]}
            == {"Catalog.Договоры.Подобрать", "Document.Оплата.ДобавитьКомандуСоздатьНаОсновании"}
        ),
        a,
        tool="find_unresolved_calls",
        param="layer",
        cause="unresolved-wrong",
        expected="два вызова методов менеджера, которых нет",
    )


# ─────────────────────────── метаданные ─────────────────────────────

GAPS = {"Language", "Configuration", "Style", "StyleItem"}


def objects(lab: Lab) -> None:
    """Каждый объект эталона находится по имени и по синониму, карточка показывает его реквизиты."""
    for o in m.OBJECTS:
        if o.kind in GAPS:
            continue
        full = f"{o.kind}.{o.name}"
        a = lab.call("search_objects", {"query": o.name})
        folder = m.KINDS[o.kind].folder
        rows = lambda a, o=o, folder=folder: [  # noqa: E731
            x["synonym"] for x in a.v or [] if (x["object_name"], x["category"], x["owner"]) == (o.name, folder, "main")
        ]
        own = lambda a, o=o, rows=rows: set(rows(a)) == {o.syn}  # noqa: E731 - одна верная строка неверную не прикрывает
        many = sum(p.name == o.name for p in m.OBJECTS)
        with lab.part(f"kind.{o.kind}.поиск.{o.name}", a):
            with lab.part(f"kind.{o.kind}.синоним.{o.name}", a):
                lab.add(
                    f"kind.{o.kind}.поиск.{o.name}",
                    f"{full}: найден по имени",
                    own(a),
                    tool="search_objects",
                    param="query",
                    cause="object-missing",
                    call=a,
                    expected=f"строка {folder}, {o.name}" + (f", одноимённых объектов {many}" if many > 1 else ""),
                )
            if o.syn and o.syn != o.name:
                a = lab.call("search_objects", {"query": o.syn})
                lab.add(
                    f"kind.{o.kind}.синоним.{o.name}",
                    f"{full}: найден по синониму",
                    own(a),
                    tool="search_objects",
                    param="query",
                    cause="object-missing",
                    call=a,
                    expected=f"строка с синонимом «{o.syn}»",
                )
        if not (o.attrs or o.dims or o.res or o.tabs):
            continue
        a = lab.call("get_object_full_structure", {"name": full})
        with lab.part(f"kind.{o.kind}.структура.{o.name}", a):
            v = familiar(a.v or {})
            want = {
                "attributes": [x[0] for x in o.attrs],
                "dimensions": [x[0] for x in o.dims],
                "resources": [x[0] for x in o.res],
                "tabular_sections": [x[0] for x in o.tabs],
            }
            got = {k: [x["name"] for x in v.get(k) or []] for k in want}
            base = {k: sorted(x for x in got[k] if not x.startswith("др_")) for k in want}  # др_ - поля расширения
            lab.add(
                f"kind.{o.kind}.структура.{o.name}",
                f"{full}: реквизиты, измерения, ресурсы, табличные части",
                not a.error and all(sorted(want[k]) == base[k] for k in want),
                tool="get_object_full_structure",
                param="name",
                cause="structure-wrong",
                call=a,
                expected=str(want),
                actual="; ".join(names.delta(want, got)) or a.raw[:400],
            )
        a = lab.call("find_attributes", {"object_name": o.name})
        with lab.part(f"kind.{o.kind}.реквизиты.{o.name}", a):
            rows2 = [
                (x["attr_name"], x.get("attr_kind"), x.get("ts_name"))
                for x in familiar(a.v or [])
                if x.get("category") == folder
            ]
            got2 = {x for x in rows2 if not x[0].startswith("др_")}
            need = {(c[0], "ts_attribute", t[0]) for t in o.tabs for c in t[1]}
            address = [(x,) for x in re.findall(r"<AddressingAttribute .*?<Name>(\w+)<", o.kids)]
            for kind, fields in (
                ("attribute", o.attrs),
                ("dimension", o.dims),
                ("resource", o.res),
                ("addressing_attribute", address),
            ):
                need |= {(x[0], kind, None) for x in fields}
            lab.add(
                f"kind.{o.kind}.реквизиты.{o.name}",
                f"{full}: find_attributes называет все поля",
                need == got2,
                tool="find_attributes",
                param="object_name",
                cause="attributes-missing",
                call=a,
                expected=str(sorted(need, key=str)),
                actual=f"нет: {sorted(need - got2, key=str)}; лишние: {sorted(got2 - need, key=str)}",
            )
    folders = ("ChartsOfAccounts", "AccountingRegisters")
    kinds = ("ChartOfAccounts|План[а-я]* ?счетов", "AccountingRegister|Регистр[а-я]* ?бухгалтерии")
    both = lambda a: (  # noqa: E731 - в удачном ответе вид объекта записан каталогом, в отказе может быть и словами
        all(k in a.raw for k in folders) or a.error and all(re.search(k, a.raw, re.I) for k in kinds)
    )
    twins = lab.call("get_object_full_structure", {"name": "Хозрасчетный"})
    lab.add(
        "kind.twins",
        "Имя есть у двух объектов: об этом сказано",
        both(twins),
        tool="get_object_full_structure",
        param="name",
        cause="twins-silent",
        call=twins,
        expected="назван и регистр бухгалтерии, и план счетов с тем же именем",
    )
    for t, arg in (("get_object_modules", "name"), ("analyze_object", "name")):
        a = lab.call(t, {arg: "Хозрасчетный"})
        lab.add(
            f"kind.twins.{t}",
            f"{t}: имя есть у двух объектов, об этом сказано",
            both(a),
            tool=t,
            param=arg,
            cause="twins-silent",
            call=a,
            expected="названы оба объекта",
        )
    for t, want in TWIN.items():  # пока назван один, сведения о нём всё равно должны быть верны
        a = lab.call(t, {"name": "Хозрасчетный"})
        lab.add(
            f"kind.twins.{t}.сведения",
            f"{t}: имя есть у двух объектов, сведения о названном верны",
            both(a) or same(a.v, want),
            tool=t,
            param="name",
            cause="whole-wrong",
            call=a,
            expected=f"названы оба объекта или {want}",
        )


# Что 1.53.0 отвечает на «Хозрасчетный»: сведения о регистре. О плане счетов она молчит, это kind.twins.
_BOOK = {"name": "Хозрасчетный", "category": "AccountingRegisters"}
_DIMS = {"dimensions": [{"name": "Организация"}], "resources": [{"name": "Сумма"}]}
_FILE = {"modules": [{"path": "AccountingRegisters/Хозрасчетный/Ext/RecordSetModule.bsl"}]}
_LINK = {"ref_object": "ChartOfAccounts.Хозрасчетный", "ref_kind": "linked_object", "used_in_suffix": "ChartOfAccounts"}
TWIN: dict[str, dict[str, Any]] = {
    "get_object_full_structure": {
        "object_name": "Хозрасчетный",
        "category": "AccountingRegisters",
        "attributes": [],
        "dimensions": [{"name": "Организация", "type": ["String"]}],
        "resources": [{"name": "Сумма", "type": ["Number"]}],
    },
    "get_object_modules": {**_FILE, "totals": {"modules": 1, "methods": 1, "exports": 1, "overrides": 0}},
    "analyze_object": {**_BOOK, **_FILE, "metadata": {**_DIMS, "name": "Хозрасчетный", "references": [_LINK]}},
}


# Объекты, о которых спрашивают find_references_to_object, и кто их называет, а программа этого пока не видит: по
# проверке на каждую такую ссылку, все описаны в known_issues.json. Остальные ссылки посчитаны по файлам, см. refs.
REFS: dict[str, tuple[str, ...]] = {
    "Catalog.Контрагенты": ("SessionParameter.ТекущийПользователь", "FunctionalOptionsParameter.ОрганизацияФО"),
    "Catalog.Номенклатура": (),
    "Catalog.Склады": ("Sequence.Партии",),
    "Catalog.Договоры": (),
    "Enum.ВидыЦен": (),
    "Document.ЗаказПокупателя": ("Sequence.Партии",),
    "AccumulationRegister.ТоварыНаСкладах": ("Document.ЗаказПокупателя", "Sequence.Партии"),
    "ChartOfAccounts.Хозрасчетный": (),
    "ChartOfCharacteristicTypes.ВидыСубконто": (),
    "Constant.ОсновнойСклад": (),
    "Task.ЗадачаИсполнителя": (),
    "CommonModule.ОбщегоНазначения": ("EventSubscription.ПриЗаписиВладельца", "ScheduledJob.ЗагрузкаКурсов"),
    "InformationRegister.ЦеныНоменклатуры": ("Task.ЗадачаИсполнителя",),
    "ChartOfCalculationTypes.ОсновныеНачисления": (),
}


USES_OF = ("Catalog.Контрагенты", "Document.ЗаказПокупателя", "Catalog.Номенклатура", "Constant.ОсновнойСклад")
USES_OF += ("Catalog.Склады", "Enum.ВидыЦен", "Catalog.Договоры", "InformationRegister.ЦеныНоменклатуры")
USES_OF += ("AccumulationRegister.ТоварыНаСкладах",)


def _compared(a: Answer) -> list[str]:
    """Чем ответ отличается от эталона. Отказ и пустой ответ - тоже отличие."""
    return [f"вместо ответа {a.raw}"] if a.error or not a.v else narrow(a, {})


def references(lab: Lab) -> None:
    for target, unseen in REFS.items():
        a = lab.call("find_references_to_object", {"object_ref": target})
        kw: dict[str, Any] = {"tool": a.tool, "param": "object_ref", "call": a}
        with lab.part(f"ref.{target}.лишние", a):
            used = [r["used_in"] for r in (a.v or {}).get("references", [])]
            for s in unseen:
                lab.add(
                    f"ref.{target}.{s}",
                    f"{target}: ссылка из {s}",
                    any(u == s or u.startswith(s + ".") for u in used),
                    cause="reference-missing",
                    expected=s,
                    actual="есть только: " + ", ".join(used),
                    **kw,
                )
            bad = _compared(a)
            for name, cause, title, rows in (
                ("все", "reference-missing", "ни одна ссылка не потеряна", [x for x in bad if x[:6] != "лишнее"]),
                (
                    "лишние",
                    "reference-extra",
                    "среди ссылок нет чужих и повторов",
                    [x for x in bad if x[:6] == "лишнее"],
                ),
            ):
                lab.add(
                    f"ref.{target}.{name}",
                    f"{target}: {title}",
                    not rows,
                    cause=cause,
                    expected="те же ссылки, что в файлах эталона",
                    actual="; ".join(rows),
                    **kw,
                )
    for target in USES_OF:
        a = lab.call("find_code_usages", {"object_ref": target})
        with lab.part(f"usage.{target}", a):
            bad = _compared(a)
            lab.add(
                f"usage.{target}",
                f"{target}: использования в коде",
                not bad,
                tool="find_code_usages",
                param="object_ref",
                cause="usage-wrong",
                call=a,
                expected="; ".join(map(str, refs.USED[target])),
                actual="; ".join(bad),
            )


FACTS: list[tuple[str, str, str, dict[str, Any], Any, str]] = [
    (
        "enum",
        "Значения перечисления с синонимами",
        "find_enum_values",
        {"enum_name": "ВидыЦен"},
        lambda v: (
            [(x["name"], x["synonym"]) for x in v["values"]]
            == [("Оптовая", "Оптовая цена"), ("Розничная", "Розничная цена")]
        ),
        "два значения",
    ),
    (
        "writers",
        "Регистр сведений пишет общий модуль: об этом сказано",
        "find_register_writers",
        {"register_name": "ЦеныНоменклатуры"},
        lambda v: "Использование" in str(v) or "общи" in v["hint"] and "модул" in v["hint"],
        "модуль «Использование» или слова о том, что общие модули не просмотрены",
    ),
    (
        "predefined",
        "Предопределённые: и вложенные в группу",
        "find_predefined",
        {"object_name": "Контрагенты"},
        lambda v: sorted(x["item_name"] for x in v) == ["Розница", "РозничныйПокупатель", "Служебный"],
        "три элемента, один из них в группе",
    ),
    (
        "templates",
        "Макеты: два общих и два у объектов",
        "find_templates",
        {},
        lambda v: (
            {(x["owner_ref"], x["name"]) for x in v["templates"]}
            == {
                ("", "МакетПечати"),
                ("", "ТекстПисьма"),
                ("Catalog.Контрагенты", "Карточка"),
                ("Report.АнализПродаж", "ОсновнаяСхема"),
            }
            and v["total"] == 4
        ),
        "четыре макета: МакетПечати, ТекстПисьма, Карточка и ОсновнаяСхема",
    ),
    (
        "ext.attribute",
        "Реквизит, добавленный расширением",
        "find_attributes",
        {"object_name": "ЗаказПокупателя"},
        lambda v: any(x["attr_name"] == "др_Поле" for x in v),
        "др_Поле среди реквизитов",
    ),
    (
        "ext.form",
        "Форма, добавленная расширением",
        "parse_form",
        {"object_name": "ЗаказПокупателя"},
        lambda v: {x["form_name"] for x in v} == {"ФормаДокумента", "ФормаСписка", "др_Форма"},
        "др_Форма среди форм",
    ),
]


def facts(lab: Lab) -> None:
    for cid, title, t, args, test, want in FACTS:
        if lab.has(t):
            lab.try_(
                f"fact.{cid}",
                title,
                lambda x, test=test: test(x.v),
                lab.call(t, args),
                tool=t,
                param=next(iter(args), None),
                cause=f"fact-{cid}",
                expected=want,
            )


# ─────────────────────────── CF и EDT, индекс и живое чтение ─────────────────────────────


def to_edt(v: Any) -> Any:
    if isinstance(v, str):
        v = re.sub(r"^(Documents|Catalogs)/(\w+)\.xml$", r"\1/\2/\2.mdo", v)
        return v.replace("/Ext/Form/Module.bsl", "/Module.bsl").replace("/Ext/", "/")
    if isinstance(v, list):
        return [to_edt(x) for x in v]
    return {k: to_edt(x) for k, x in v.items()} if isinstance(v, dict) else v


FILE_TOOLS = {
    "tree",
    "glob_files",
    "find_files",
    "read_file",
    "read_files",
    "grep",
    "grep_read",
    "grep_summary",
    "help",
    "detect_extensions",
    "find_ext_overrides",  # принимает каталог, а он у каждого стенда свой
    "get_index_info",
    "count_matches",
}
PROFILE = (
    [
        (t, {"name": f"{o.kind}.{o.name}"})
        for o in m.OBJECTS
        if o.attrs or o.tabs or o.dims or o.values
        for t in ("get_object_full_structure",)
    ]
    + [("find_predefined", {"object_name": n}) for n in ("Контрагенты", "Хозрасчетный", "ВидыСубконто")]
    + [("parse_form", {"object_name": "ЗагрузкаЦен", "form_name": "ФормаСобытий"})]
    + [("parse_form", {"object_name": n}) for n in ("ФормаВопроса", "АнализПродаж", "Контрагенты", "ЖурналПродаж")]
    + [("find_references_to_object", {"object_ref": t}) for t in REFS]
    + [
        ("find_event_subscriptions", {}),
        ("find_roles", {"object_name": "Документ"}),
        ("find_exchange_plan_content", {"name": "Филиалы"}),
        # строка на стенде одна: видно, что вызов с пределом не ломается, но не то, что предел действует
        ("find_functional_options", {"object_name": "Склады", "limit": 1}),
        ("get_overrides", {"method_name": "ОкруглитьСумму", "limit": 1}),
        ("find_register_movements", {"document_name": "ЗаказПокупателя", "posting_calls_offset": 100}),
    ]
)


def _admits(v: Any) -> bool:
    meta = v.get("_meta") if isinstance(v, dict) else None
    return (
        isinstance(v, dict)
        and (
            v.get("partial") is True
            or bool(meta)
            and (
                bool(meta.get("unsupported_kinds"))
                or meta.get("exact_available") is False
                or meta.get("precision") == "heuristic"
                or meta.get("unresolved_available") is False
            )
        )
        or isinstance(v, dict)
        and "tree" in v
        or isinstance(v, dict)
        and "register_movements" in v
    )


def same_calls() -> dict[str, tuple[str, dict[str, Any]]]:
    """Вызовы, которые сверяются между стендами. Ключ - сам вызов, поэтому имя проверки у каждого своё."""
    todo = [*BASE.items(), *PROFILE]
    skip = ("no_live", "limit", "offset", "max_files", "max_results", "details_limit")
    todo += [(e.tool, {**e.rest, e.param: e.value}) for e in EFFECTS if e.param not in skip]
    return {code(t, dict(sorted(args.items()))): (t, args) for t, args in todo if t not in FILE_TOOLS | {"git_search"}}


def parity(lab: Lab) -> None:
    """Тот же вопрос к проекту EDT и к конфигурации без индекса должен дать тот же ответ."""
    for call, (t, args) in same_calls().items():
        if not lab.has(t):
            continue
        a = lab.call(t, args)
        if a.error:
            continue
        for stand, title, kind in (("edt", "проект EDT", "format"), ("cf-live", "без индекса", "index")):
            if (
                stand not in lab.stands
                or stand == "cf-live"
                and (t in INDEX_ONLY or t in BY_OBJECT and "object_name" not in args)
            ):
                continue
            b = lab.call(t, to_edt(args) if stand == "edt" else args, stand)
            with lab.part(f"same.{stand}.{call}", b):
                (x, one), (y, two) = mend("cf", t, a.v, b.v), mend(stand, t, b.v, a.v)
                d = ["отказ: " + b.raw[:300]] if b.error else names.delta(*(names.value(familiar(z)) for z in (x, y)))
                short = bool(d) and stand == "cf-live" and _admits(b.v)  # сам предупреждает, что без индекса он неполон
                lab.add(
                    f"same.{stand}.{call}",
                    f"{call}: {title} - тот же ответ",
                    None if a.blank and b.blank else not d or short,  # пусто везде: это ещё не согласие
                    tool=t,
                    param=next(iter(args), None),
                    area=kind,
                    sev="major" if kind == "format" else "minor",
                    cause=f"{kind}-{t}",
                    call=b,
                    expected="ответ по выгрузке Конфигуратора с индексом: " + a.raw[:500],
                    actual="" if short else "\n".join(d),
                    note="Ответ без индекса сам предупреждает о неполноте." if short else "",
                )
                for f in (f for f in FLAWS if (f.pair, f.tool) == (stand, t) and not short):
                    lab.add(
                        f"same.{stand}.{call}.{f.name}",
                        f"{call}: {title} - {f.title}",
                        None if b.error else f.name not in one | two,
                        tool=t,
                        param=next(iter(args), None),
                        area=kind,
                        sev="major" if kind == "format" else "minor",
                        cause=f"{kind}-{t}.{f.name}",
                        call=a if "cf" in f.at else b,
                        expected=f.title,
                    )


def silent(lab: Lab) -> None:
    """Пустой ответ без объяснения там, где данные есть или имя неверно."""
    a = lab.call("parse_form", {"object_name": "ЗаказПокупателя", "form_name": "НетТакойФормы"})
    lab.add(
        "silent.form",
        "Формы с таким именем нет: об этом сказано",
        a.error and not _raw(a) and ("НетТакойФормы" in a.text or "ФормаДокумента" in a.text),
        tool="parse_form",
        param="form_name",
        cause="form-silent",
        call=a,
        expected="отказ с перечнем форм объекта, как при неверном имени объекта",
    )
    a = lab.call("find_attributes", {"category": "НетТакой"})
    lab.add(
        "silent.category",
        "Неизвестная категория отвергнута",
        a.error and not _raw(a) and "НетТакой" in a.text,
        tool="find_attributes",
        param="category",
        area="param",
        sev="minor",
        cause="bad-value",
        call=a,
        expected="отказ с перечнем, как у kind и у find_by_type",
    )


def text(lab: Lab) -> None:
    """Поиск по тексту сверен с прямым подсчётом по файлам эталона."""
    main = {**{k: v for k, v in FILES.items() if isinstance(v, str)}}
    bsl = {k: v for k, v in main.items() if k.endswith(".bsl")}
    ext = {k: v for k, v in EXT_FILES.items() if k.endswith(".bsl")}
    found = lambda a, w: {  # noqa: E731 - верные строки расширения не в счёт
        (x["file"], x["line"])
        for x in (a.v or {}).get("results", [])
        if x["file"] not in EXT_FILES or w not in line_of(x["file"], x["line"])
    }
    for word in ("Цены", "ЗаказПокупателя", "Экспорт", "Маркер", "НетТакогоСлова"):
        count = lambda files, w=word: sum(t.lower().count(w.lower()) for t in files.values())  # noqa: E731
        a = lab.call("count_matches", {"pattern": word})
        lab.try_(
            f"text.count.{word}",
            f"count_matches: «{word}» посчитан верно",
            lambda x, c=count, w=word: x.v["occurrences"] in (c(bsl), c({**bsl, **ext})),
            a,
            tool="count_matches",
            param="pattern",
            cause="count-wrong",
            expected=f"вхождений {count(bsl)}, с расширением {count({**bsl, **ext})}",
        )
        rows = {(k, i + 1) for k, t in main.items() for i, line in enumerate(t.split("\n")) if word in line}
        if lab.has("git_search"):
            a = lab.call("git_search", {"pattern": word, "max_results": 1000})
            with lab.part(f"text.git.{word}", a):
                got = found(a, word)
                lab.add(
                    f"text.git.{word}",
                    f"git_search: «{word}» - все строки",
                    got == rows and not a.error,
                    tool="git_search",
                    param="pattern",
                    cause="grep-wrong",
                    call=a,
                    expected=f"строк {len(rows)}",
                    actual=f"строк {len(got)}; нет {sorted(rows - got)[:3]}; лишние {sorted(got - rows)[:3]}",
                )
        a = lab.call("safe_grep", {"pattern": word, "max_files": 100})
        want = {(k, i + 1) for k, t in {**bsl, **ext}.items() for i, line in enumerate(t.split("\n")) if word in line}
        with lab.part(f"text.safe.{word}", a):
            got = {(x["file"], x["line"]) for x in (a.v or {}).get("results", [])}
            lab.add(
                f"text.safe.{word}",
                f"safe_grep: «{word}» - все строки",
                got == want and not a.error,  # модулей меньше 100, обрезать нечего
                tool="safe_grep",
                param="pattern",
                cause="grep-wrong",
                call=a,
                expected=f"строк {len(want)}",
                actual=f"строк {len(got)}; нет {sorted(want - got)[:3]}; лишние {sorted(got - want)[:3]}",
            )
    if lab.has("git_search"):
        a = lab.call("git_search", {"pattern": "Цены[.]Пере[а-я]+", "regex": True})
        want = {(k, i + 1) for k, t in main.items() for i, line in enumerate(t.split("\n")) if "Цены.Пере" in line}
        lab.try_(
            "text.git.range",
            "git_search: выражение с русским диапазоном [а-я]",
            lambda x: found(x, "Цены.Пере") == want,
            a,
            tool="git_search",
            param="regex",
            cause="git-range",
            expected="те же строки, что по «Цены.Пере»",
        )
    for mask in (
        "**/*.xml",
        "**/ManagerModule.bsl",
        "Documents/*.xml",
        "Documents/**/*.bsl",
        "CommonModules/*/Ext/Module.bsl",
        "**/Цены*",
        "*/Склад*.xml",
        "Subsystems/**",
        "**/Ext/*.xml",
        "Roles/*/Ext/Rights.xml",
        "**/*Форма*",
    ):
        a, b = (
            lab.call("glob_files", {"pattern": mask}),
            lab.call("glob_files", {"pattern": mask}, "cf-live") if "cf-live" in lab.stands else None,
        )
        if b and not a.error and not b.error:
            with lab.part(f"text.glob.{mask}", a):
                alike = sorted(a.v) == sorted(b.v)
                lab.add(
                    f"text.glob.{mask}",
                    f"glob_files {mask}: с индексом и без - одни файлы",
                    alike,
                    tool="glob_files",
                    param="pattern",
                    area="index",
                    cause="glob-differs",
                    call=a,
                    expected=f"файлов {len(b.v)}",
                    actual=f"файлов {len(a.v)}; нет {sorted(set(b.v) - set(a.v))[:3]}; лишние {sorted(set(a.v) - set(b.v))[:3]}",
                )


def extension(lab: Lab) -> None:
    """Сессия, открытая в самом расширении."""
    if "ext" not in lab.stands:
        return
    st = lab.stands["ext"].session.start
    lab.add(
        "ext.session.role",
        "Каталог распознан как расширение",
        (st.get("extension_context") or {}).get("is_extension") is True,
        tool="rlm_start",
        param="path",
        cause="ext-session",
        expected="is_extension: true",
        actual=str(st.get("extension_context"))[:500],
    )
    for cid, t, args, test, want in (
        (
            "module",
            "find_module",
            {"name": "др_Цены"},
            lambda v: v[0]["path"] == "CommonModules/др_Цены/Ext/Module.bsl",
            "модуль расширения",
        ),
        (
            "attribute",
            "find_attributes",
            {"object_name": "ЗаказПокупателя"},
            lambda v: [x["attr_name"] for x in v] == ["др_Поле"],
            "реквизит расширения",
        ),
        (
            "form",
            "parse_form",
            {"object_name": "ЗаказПокупателя"},
            lambda v: v[0]["commands"][0]["action"] == "др_Печать",
            "команда формы расширения",
        ),
        ("override", "find_definition", {"name": "др_ОкруглитьСумму"}, lambda v: v["total"] == 1, "метод-перехватчик"),
    ):
        lab.try_(
            f"ext.session.{cid}",
            f"Сессия расширения: {want}",
            lambda x, test=test: test(x.v),
            lab.call(t, args, "ext"),
            tool=t,
            param=next(iter(args)),
            cause="ext-session",
            expected=want,
        )


def crashes(lab: Lab) -> None:
    for a in {x.tool: x for x in lab.crashes if _raw(x)}.values():
        lab.add(
            f"crash.{a.tool}",
            f"{a.tool}: наружу не выходит внутренняя ошибка Python",
            False,
            tool=a.tool,
            area="contract",
            sev="major",
            cause="raw-exception",
            call=a,
            expected="понятный отказ",
        )


STEPS = (
    base,
    params,
    negative,
    modules,
    calls,
    objects,
    references,
    facts,
    silent,
    text,
    parity,
    extension,
    whole,
    known_names,
)
