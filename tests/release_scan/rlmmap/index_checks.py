"""Индекс после правки: `index update` обязан дать те же таблицы, что построение заново."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, NamedTuple

from . import model as m
from .lab import Lab, hide
from .server import Down, clean_env, command, program, remove
from .stands import commit, git, lay, write

SKIP_COLS = {"id", "mtime", "size"}
NAMES = {"modules": ("rel_path",), "methods": ("module_id", "name", "line")}  # чего хватает, чтобы узнать строку
TABLES_RU = {
    "modules": "модули",
    "methods": "методы",
    "calls": "вызовы",
    "regions": "области",
    "module_headers": "шапки модулей",
    "object_synonyms": "объекты и синонимы",
    "object_attributes": "реквизиты",
    "metadata_references": "ссылки между объектами",
    "metadata_code_usages": "использования в коде",
    "form_elements": "элементы форм",
    "role_rights": "права ролей",
    "subsystem_content": "состав подсистем",
    "event_subscriptions": "подписки",
    "predefined_items": "предопределённые",
    "file_paths": "файлы",
    "extension_overrides": "перехваты расширений",
    "register_movements": "движения",
    "templates": "макеты",
    "common_module_props": "свойства общих модулей",
    "enum_values": "перечисления",
    "index_meta": "сведения об индексе",
}


class Case(NamedTuple):
    key: str
    title: str
    edit: Callable[[Path, Path, bool], None]  # каталог конфигурации, каталог расширения, проект EDT
    both: bool = True  # годится и для EDT


def rel(path: str, edt: bool) -> str:
    """Путь выгрузки Конфигуратора → путь того же файла в проекте EDT."""
    if not edt:
        return path
    p = (
        path.replace("/Ext/Form/Module.bsl", "/Module.bsl")
        .replace("/Ext/Form.xml", "/Form.form")
        .replace("/Ext/Rights.xml", "/Rights.rights")
    )
    head, _, tail = p.rpartition("/")
    if tail.endswith(".xml") and "/Ext" not in p and tail != "Configuration.xml":
        return f"src/{head}/{tail[:-4]}/{tail[:-4]}.mdo"
    return "src/" + ("Configuration/Configuration.mdo" if p == "Configuration.xml" else p.replace("/Ext/", "/"))


def swap(
    path: str, old: str, new: str, ext: bool = False, edt_old: str = "", edt_new: str = ""
) -> Callable[[Path, Path, bool], None]:
    def edit(main: Path, extension: Path, edt: bool) -> None:
        f = (extension if ext else main) / rel(path, edt)
        a, b = (edt_old or old, edt_new or new) if edt else (old, new)
        t = f.read_bytes().decode("utf-8-sig")
        if a not in t:
            raise ValueError(f"В {path} нет текста {a!r}")
        f.write_bytes(t.replace(a, b, 1).encode("utf-8"))

    return edit


def add(files: dict[str, str]) -> Callable[[Path, Path, bool], None]:
    return lambda main, ext, edt: write(main, {rel(k, edt): v for k, v in files.items()})


def drop(*paths: str) -> Callable[[Path, Path, bool], None]:
    def edit(main: Path, ext: Path, edt: bool) -> None:
        for p in paths:
            f = main / rel(p, edt)
            shutil.rmtree(f) if f.is_dir() else f.unlink()

    return edit


def rename(main: Path, ext: Path, edt: bool) -> None:
    """Справочник «Склады» переименован: файл, его имя внутри и состав конфигурации."""
    (main / "Catalogs/Склады.xml").rename(main / "Catalogs/Хранилища.xml")
    for f, a, b in (
        ("Catalogs/Хранилища.xml", "<Name>Склады</Name>", "<Name>Хранилища</Name>"),
        ("Configuration.xml", "<Catalog>Склады</Catalog>", "<Catalog>Хранилища</Catalog>"),
    ):
        swap(f, a, b)(main, ext, edt)


def _new_module() -> dict[str, str]:
    o = m.common_module("Новый", 'Процедура ВНовом() Экспорт\n\tЦены.Курс("EUR");\nКонецПроцедуры\n')
    return {k: v for k, v in m.object_files(o).items() if isinstance(v, str)}


CALLS, PRICES, DOC = (
    "CommonModules/Запуск/Ext/Module.bsl",
    "CommonModules/Цены/Ext/Module.bsl",
    "Documents/ЗаказПокупателя.xml",
)
CASES = [
    Case(
        "body",
        "В метод добавлен вызов",
        swap(CALLS, "Процедура Прямо() Экспорт\n", 'Процедура Прямо() Экспорт\n\tЦены.Курс("USD");\n'),
    ),
    Case("method", "Метод переименован", swap(PRICES, "Функция Курс(", "Функция КурсВалюты(")),
    Case(
        "export",
        "С метода снят Экспорт",
        swap(PRICES, "Функция Курс(Знач Валюта) Экспорт", "Функция Курс(Знач Валюта)"),
    ),
    Case(
        "region", "Область переименована", swap(PRICES, "#Область ПрограммныйИнтерфейс", "#Область СлужебныйИнтерфейс")
    ),
    Case(
        "new-module",
        "У справочника появился модуль менеджера",
        add(
            {
                "Catalogs/Склады/Ext/ManagerModule.bsl": "Процедура Подобрать() Экспорт\n\tЦены.Пересчитать();\nКонецПроцедуры\n"
            }
        ),
    ),
    Case(
        "manager-target",
        "Появился метод, который уже вызывали",
        add({"Catalogs/Договоры/Ext/ManagerModule.bsl": "Процедура Подобрать() Экспорт\nКонецПроцедуры\n"}),
    ),
    Case("drop-module", "Модуль удалён", drop("CommonModules/Цены/Ext/Module.bsl")),
    Case(
        "new-object",
        "Добавлен общий модуль",
        lambda main, ext, edt: (
            add(_new_module())(main, ext, edt),
            swap(
                "Configuration.xml",
                "<CommonModule>Цены</CommonModule>",
                "<CommonModule>Цены</CommonModule><CommonModule>Новый</CommonModule>",
            )(main, ext, edt),
        ),
        False,
    ),
    Case("rename-object", "Справочник переименован", rename, False),
    Case(
        "attribute",
        "Реквизит переименован",
        swap(
            DOC,
            "<Name>Срочный</Name>",
            "<Name>ОченьСрочный</Name>",
            edt_old="<name>Срочный</name>",
            edt_new="<name>ОченьСрочный</name>",
        ),
    ),
    Case("type", "У реквизита сменился тип", swap(DOC, "CatalogRef.Склады", "CatalogRef.Договоры")),
    Case(
        "registers",
        "Документ перестал объявлять регистр",
        swap(DOC, "AccumulationRegister.ТоварыНаСкладах", "AccumulationRegister.Прочие"),
    ),
    Case(
        "rights",
        "У роли сменилось право",
        swap("Roles/Менеджер/Ext/Rights.xml", "<name>Read</name>", "<name>Update</name>"),
    ),
    Case(
        "form",
        "У события формы другой обработчик",
        swap(
            "Documents/ЗаказПокупателя/Forms/ФормаДокумента/Ext/Form.xml",
            ">КонтрагентПриИзменении<",
            ">КонтрагентИзменён<",
        ),
    ),
    Case(
        "subsystem",
        "Объект убран из подсистемы",
        swap("Subsystems/Склад.xml", "Catalog.Номенклатура", "Catalog.Договоры"),
    ),
    Case(
        "subscription",
        "Подписка переведена на другой метод",
        swap(
            "EventSubscriptions/ПриЗаписиЛюбогоСправочника.xml",
            "CommonModule.ОбщегоНазначения.ПриЗаписиСправочника",
            "CommonModule.РаботаСЗаказами.ПередЗаписьюЗаказа",
        ),
    ),
    Case(
        "job",
        "Регламентное задание вызывает другой метод",
        swap("ScheduledJobs/ЗагрузкаКурсов.xml", "ОбщегоНазначения.ОкруглитьСумму", "Цены.Пересчитать"),
    ),
    Case(
        "option",
        "Состав функциональной опции изменён",
        swap("FunctionalOptions/ВестиСклады.xml", "Catalog.Склады", "Catalog.Договоры"),
    ),
    Case(
        "enum",
        "Значение перечисления переименовано",
        swap(
            "Enums/ВидыЦен.xml",
            "<Name>Оптовая</Name>",
            "<Name>Закупочная</Name>",
            edt_old="<name>Оптовая</name>",
            edt_new="<name>Закупочная</name>",
        ),
    ),
    Case(
        "defined",
        "Состав определяемого типа изменён",
        swap("DefinedTypes/Владелец.xml", "CatalogRef.Контрагенты", "CatalogRef.Договоры"),
    ),
    Case("synonym", "Синоним объекта изменён", swap("Catalogs/Договоры.xml", "Договоры контрагентов", "Соглашения")),
    Case(
        "override",
        "В расширении добавлен перехват",
        swap(
            "CommonModules/ОбщегоНазначения/Ext/Module.bsl",
            '&Вместо("ОкруглитьСумму")',
            '&После("ПередатьДанные")\nПроцедура др_После(Данные)\nКонецПроцедуры\n\n&Вместо("ОкруглитьСумму")',
            ext=True,
        ),
    ),
    Case(
        "crlf",
        "Модуль пересохранён с CRLF",
        lambda main, ext, edt: (main / rel(PRICES, edt)).write_bytes(
            (main / rel(PRICES, edt)).read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        ),
    ),
]


def dump(db: Path) -> dict[str, list[str]]:
    """Содержимое индекса без времени и номеров строк базы: вместо ссылки на строку другой таблицы стоит она сама.

    Ссылка узнаётся по REFERENCES в схеме или по имени столбца (method_id - строка methods), время - по имени на _at."""
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        sql = "select name from sqlite_master where type='table' and name not like 'sqlite_%' and name not like '%fts%'"
        names, data, refs = sorted(t for (t,) in c.execute(sql)), {}, {}
        for t in names:
            cur = c.execute(f'select * from "{t}"')
            cols = [d[0] for d in cur.description]
            data[t] = [dict(zip(cols, r)) for r in cur]
            refs[t] = {k: x for k in cols for x in names if f"_{k}".endswith(f"_{x.removesuffix('s')}_id")}
            refs[t] |= {r[3]: r[2] for r in c.execute(f'pragma foreign_key_list("{t}")')}
    finally:
        c.close()
    rows = {t: {x["id"]: x for x in data[t] if "id" in x} for t in names}

    def plain(t: str, row: dict[str, Any], only: tuple[str, ...] = ()) -> dict[str, Any]:
        return {
            k: label(refs[t][k], v) if k in refs[t] else v
            for k, v in row.items()
            if k not in SKIP_COLS and not k.endswith("_at") and (k in only or not only)
        }

    def label(t: str, key: Any) -> Any:
        row = rows.get(t, {}).get(key)
        return "::".join(map(str, plain(t, row, NAMES.get(t, ())).values())) if row else key

    out = {t: sorted(json.dumps(plain(t, x), ensure_ascii=False, sort_keys=True) for x in data[t]) for t in names}
    keep = ("config_name", "config_version", "config_format", "builder_version")
    out["index_meta"] = [r for r in out.get("index_meta", []) if json.loads(r).get("key") in keep]
    return out


def database(home: Path) -> Path:
    return max((home / "index").rglob("bsl_index.db"), key=lambda p: p.stat().st_mtime)


class Refused(Exception):
    """Команда отказала сама: код возврата не ноль."""


MODES = {"plain": "без git", "worktree": "правка не закоммичена", "commit": "правка закоммичена"}


def one(venv: Path, box: Path, case: Case, mode: str, edt: bool) -> dict[str, Any]:
    """Построить индекс, внести правку, обновить, построить заново. Падение или зависание команды - Down."""
    home = box / "home"
    env = clean_env(home)

    def index(action: str) -> subprocess.CompletedProcess:
        r = command([program(venv, "rlm-bsl-index"), "index", action, str(root)], env, home)
        if r.returncode:
            raise Refused(f"{action}, код {r.returncode}: {(r.stderr or r.stdout)[-600:]}")
        return r

    try:
        main, ext = lay(box / "p", edt)
        root = main / "src" if edt else main
        if mode != "plain":
            commit(box / "p")
        index("build")
        case.edit(main, ext, edt)
        if mode == "commit":
            git(box / "p", "add", "-A")
            git(box / "p", "commit", "-qm", "правка")
        log = index("update").stdout[-1500:]
        updated = dump(database(home))
        remove(home / "index")
        index("build")
        return {"updated": updated, "built": dump(database(home)), "log": log}
    except Refused as exc:
        return {"error": str(exc)}
    except Down as exc:
        return {"down": str(exc)}
    finally:
        remove(box)


def run(lab: Lab, venv: Path, box: Path, workers: int = 4) -> None:
    has_git = bool(shutil.which("git"))
    todo = [
        (c, mode, edt)
        for c in CASES
        for mode in MODES
        if has_git or mode == "plain"
        for edt in (False, True)
        if c.both or not edt
        if not (edt and mode == "worktree")
    ]
    with ThreadPoolExecutor(workers) as pool:
        done = list(pool.map(lambda x: one(venv, box / f"{x[0].key}-{x[1]}-{'edt' if x[2] else 'cf'}", *x), todo))
    for (case, mode, edt), r in zip(todo, done):
        place = "EDT" if edt else "CF"
        cid = f"update.{case.key}.{'edt' if edt else 'cf'}.{mode}"
        call = {"code": f"rlm-bsl-index index build <каталог>\n# {case.title}\nrlm-bsl-index index update <каталог>"}
        kw: dict[str, Any] = {"tool": "rlm_index", "param": "action", "area": "index", "call": call}
        if "down" in r:
            lab.fallen.append(f"{cid}: {r['down']}")
            continue
        if "error" in r:
            lab.add(
                cid,
                f"{case.title} ({place}, {MODES[mode]}): индекс обновлён",
                False,
                sev="crit",
                cause="update-failed",
                expected="обновление без ошибки",
                actual=r["error"],
                **kw,
            )
            continue
        bad = {
            t: (
                sorted(set(r["built"].get(t, [])) - set(r["updated"].get(t, []))),
                sorted(set(r["updated"].get(t, [])) - set(r["built"].get(t, []))),
            )
            for t in sorted(set(r["built"]) | set(r["updated"]))
            if r["built"].get(t) != r["updated"].get(t)
        }
        text = "\n".join(
            f"{TABLES_RU.get(t, t)}: "
            + "; ".join(
                [f"не хватает {hide(x)[:260]}" for x in lost[:2]] + [f"лишнее {hide(x)[:260]}" for x in extra[:2]]
                or ["строки повторяются"]
            )
            for t, (lost, extra) in bad.items()
        )
        lab.add(
            cid,
            f"{case.title} ({place}, {MODES[mode]}): обновлённый индекс равен построенному",
            not bad,
            sev="major",
            cause="update-" + (next(iter(bad)) if bad else "ok"),
            expected="все таблицы совпали с индексом, построенным заново",
            actual=text,
            **kw,
        )
