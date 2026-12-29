"""Проверка самих проверок: на ответе без параметра и на испорченных данных они обязаны сработать."""

from __future__ import annotations

from pathlib import Path

from . import checks
from .effects import EFFECTS
from .lab import Lab
from .stands import Stand

# С этими значениями ответ и должен быть тем же, что без параметра: проверяется, что вызов не ломается.
SAME = {
    ("get_module_outline", "no_live"),
    ("get_object_modules", "no_live"),
    ("find_call_hierarchy", "direction"),
}
DAMAGE = {
    "Documents/ЗаказПокупателя.xml": ("<Name>Срочный</Name>", "<Name>Срочно</Name>"),
    "CommonModules/Запуск/Ext/Module.bsl": ("цены.ПЕРЕСЧИТАТЬ();", "А = 1;"),
    "CommonModules/Цены/Ext/Module.bsl": ("Функция Курс(Знач Валюта)", "Функция Курс(Валюта, Дата)"),
    "Enums/ВидыЦен.xml": ("<Name>Оптовая</Name>", "<Name>Прочая</Name>"),
    "Roles/Менеджер/Ext/Rights.xml": ("Document.ЗаказПокупателя", "Document.Черновик"),
    "ScheduledJobs/ЗагрузкаКурсов.xml": ("ОбщегоНазначения.ОкруглитьСумму", "Цены.Пересчитать"),
}
MUST_FAIL = [
    "calls.cf.Пересчитать",
    "fact.enum",
    "kind.Document.реквизиты.ЗаказПокупателя",
    "module.CommonModules/Цены/Module.bsl.методы",
    "module.CommonModules/Цены/Module.bsl.тело",
    "names.find_attributes",
    "ref.Document.ЗаказПокупателя.все",
    "rows.extract_procedures",
    "whole.jobs",
    "whole.roles",
]


def effects(lab: Lab) -> None:
    blind = []
    for e in EFFECTS:
        need = lab.schema.get(e.tool, {}).get("required", [])
        if not lab.has(e.tool, e.param) or not e.rest and e.param in need or (e.tool, e.param) in SAME:
            continue
        b = lab.call(e.tool, e.rest)
        try:
            if not b.error and e.test(b.v, b.v):
                blind.append(f"{e.tool}.{e.param}")
        except Exception:  # на ответе без параметра проверка и не должна проходить
            pass
    lab.add(
        "scanner.effects",
        "Проверки параметров не проходят без самого параметра",
        not blind,
        tool="help",
        area="source",
        sev="minor",
        cause="scanner",
        expected="каждая отличает ответ с параметром от ответа без него",
        actual=", ".join(blind),
    )


def damage(lab: Lab, venv: Path, box: Path) -> None:
    bad, stand = Lab([]), Stand("cf", venv, box / "bad", DAMAGE)
    bad.servers.append(stand.server)
    try:
        stand.open(venv)
        bad.stands["cf"], bad.schema = stand, lab.schema
        base = (checks.modules, checks.calls, checks.objects, checks.references, checks.facts)
        for step in (*base, checks.whole, checks.known_names):
            step(bad)
    finally:
        bad.close()
        lab.fallen += bad.fallen
    failed = {c["id"] for c in bad.checks if c["status"] == "fail"}
    good = {c["id"] for c in lab.checks if c["status"] == "pass"}
    missed = [i for i in MUST_FAIL if i in good and i not in failed]
    lab.add(
        "scanner.damage",
        "Проверки замечают испорченную выгрузку",
        not missed,
        tool="help",
        area="source",
        sev="minor",
        cause="scanner",
        expected="сбои: " + ", ".join(MUST_FAIL),
        actual="не заметили: " + ", ".join(missed),
    )
